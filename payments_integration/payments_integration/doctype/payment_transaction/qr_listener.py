"""Listens for the providers' payment notices on open QR codes and runs their due status checks.

One background job does this for every open QR code: it starts when a QR code is issued and
ends when none is left. The provider is asked about a QR code only when a check is due
(a payment notice, 2 minutes after a scan, the expiry); see PaymentTransaction.run_due_check.
"""

import asyncio
import time

import frappe
from frappe.utils import get_datetime, now_datetime
from frappe.utils.background_jobs import enqueue, is_job_enqueued
from frappe.utils.data import validate_egress_url
from websockets.asyncio.client import connect

from payments_integration.gateways.base import (
	CLOSED_STATES,
	NOTICE_PAID,
	NOTICE_REFUSED,
	NOTICE_SCANNED,
	OPEN_STATES,
)

JOB_ID = "payments_integration_qr_listener"
# The job ends after this; the scheduled ensure_listener starts the next one.
RUN_SECONDS = 50 * 60
# A QR code issued just before the job starts may not be committed yet.
IDLE_SECONDS = 30
LOOP_SECONDS = 2
RECONNECT_SECONDS = 5
NOTICE_HANDLERS = {
	NOTICE_SCANNED: lambda doc, notice: doc.record_scan(),
	NOTICE_REFUSED: lambda doc, notice: doc.record_refusal(),
	NOTICE_PAID: lambda doc, notice: doc.record_payment_notice(notice.amount),
}


def start_listener():
	"""Start the listener unless it is already queued or running.

	A failure here must not undo an issued QR code: ensure_listener tries again each minute.
	"""
	try:
		enqueue(
			f"{__name__}.listen",
			queue="short",
			timeout=RUN_SECONDS + 300,
			job_id=JOB_ID,
			deduplicate=True,
		)
	except Exception:
		frappe.log_error(title="Payment QR listener could not be started")


def ensure_listener():
	"""Scheduled: start the listener again after a worker restart. It asks no provider."""
	if not is_job_enqueued(JOB_ID) and _watched_transactions():
		start_listener()


def listen():
	asyncio.run(_listen())


async def _listen():
	notices = asyncio.Queue()
	sockets = {}
	stop_at = time.monotonic() + RUN_SECONDS
	idle_since = None
	try:
		while time.monotonic() < stop_at:
			# This job runs for up to 50 minutes: end its read snapshot, so QR codes issued
			# by other workers show up. It has written nothing uncommitted at this point.
			frappe.db.commit()  # nosemgrep
			_handle_notices(notices)
			rows = _watched_transactions()
			if rows:
				idle_since = None
			else:
				idle_since = idle_since or time.monotonic()
				if time.monotonic() - idle_since > IDLE_SECONDS:
					break
			_sync_sockets(sockets, rows, notices)
			_run_due_checks(rows)
			await asyncio.sleep(LOOP_SECONDS)
	finally:
		for task in sockets.values():
			task.cancel()


def _watched_transactions() -> list:
	"""Open QR codes that have a listener URL or a check to come, and closed QR codes whose
	late payment notice is to be checked again."""
	fields = ["name", "status", "listener_url", "next_check_at"]
	rows = frappe.get_all("Payment Transaction", filters={"status": ("in", OPEN_STATES)}, fields=fields)
	late = frappe.get_all(
		"Payment Transaction",
		filters={
			"status": ("in", CLOSED_STATES),
			"payment_notice_at": ("is", "set"),
			"next_check_at": ("is", "set"),
		},
		fields=fields,
	)
	return [row for row in rows if row.listener_url or row.next_check_at] + late


def _sync_sockets(sockets: dict, rows: list, notices: asyncio.Queue):
	wanted = {row.name: row.listener_url for row in rows if row.listener_url and row.status in OPEN_STATES}
	for name in set(sockets) - set(wanted):
		sockets.pop(name).cancel()
	for name, url in wanted.items():
		if name not in sockets and _allowed_url(name, url):
			sockets[name] = asyncio.create_task(_read_socket(name, url, notices))


def _allowed_url(name: str, url: str) -> bool:
	scheme, _sep, rest = url.partition("://")
	try:
		if scheme not in ("ws", "wss"):
			raise ValueError(f"Disallowed scheme: {scheme!r}")
		validate_egress_url(("https" if scheme == "wss" else "http") + "://" + rest)
	except ValueError:
		frappe.log_error(title=f"Listener URL refused for Payment Transaction {name}")
		return False
	return True


async def _read_socket(name: str, url: str, notices: asyncio.Queue):
	"""Pass every message on; connect again after a drop while the QR code is open."""
	logged = False
	while True:
		try:
			async with connect(url, open_timeout=10, max_size=2**16) as socket:
				async for message in socket:
					await notices.put((name, message))
		except asyncio.CancelledError:
			raise
		except Exception:
			# Once per QR code: without notices, payments wait for the expiry check.
			if not logged:
				frappe.log_error(title=f"Payment notices unavailable for Payment Transaction {name}")
				logged = True
		await asyncio.sleep(RECONNECT_SECONDS)


def _handle_notices(notices: asyncio.Queue):
	while not notices.empty():
		name, message = notices.get_nowait()
		try:
			doc = frappe.get_doc("Payment Transaction", name)
			notice = doc.get_client().parse_notice(message)
			if not notice:
				continue
			if notice.reference and notice.reference != doc.provider_reference:
				frappe.log_error(
					title=f"Payment notice for another QR code on Payment Transaction {name}",
					message=str(message),
				)
				continue
			NOTICE_HANDLERS[notice.kind](doc, notice)
			frappe.db.commit()
		except Exception:
			frappe.db.rollback()
			frappe.log_error(title=f"Payment notice failed for Payment Transaction {name}")


def _run_due_checks(rows: list):
	now = now_datetime()
	for row in rows:
		if not row.next_check_at or get_datetime(row.next_check_at) > now:
			continue
		try:
			frappe.get_doc("Payment Transaction", row.name).run_due_check()
			frappe.db.commit()
		except Exception:
			frappe.db.rollback()
			frappe.log_error(title=f"Payment Transaction check failed for {row.name}")

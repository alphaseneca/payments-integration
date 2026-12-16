frappe.listview_settings["Payment Transaction"] = {
	onload(listview) {
		listview.page.set_title(__("Payment Transactions"));
	},
	get_indicator(doc) {
		const colours = {
			Created: "blue",
			Initiated: "blue",
			Pending: "orange",
			"Verification Pending": "yellow",
			Paid: "green",
			"Needs Review": "orange",
			Failed: "red",
			Expired: "gray",
			Cancelled: "gray",
		};
		return [__(doc.status), colours[doc.status] || "gray", `status,=,${doc.status}`];
	},
};

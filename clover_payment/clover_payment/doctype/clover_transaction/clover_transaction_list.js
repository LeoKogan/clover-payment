// Colour-coded status pills in the Clover Transaction list.
frappe.listview_settings["Clover Transaction"] = {
	add_fields: ["status"],
	get_indicator(doc) {
		const colours = {
			Approved: "green",
			Declined: "red",
			Failed: "red",
			Cancelled: "grey",
			Unknown: "orange",
			"Waiting on Terminal": "blue",
			Created: "blue",
			Voided: "grey",
			"Partially Refunded": "purple",
			Refunded: "purple",
		};
		return [__(doc.status), colours[doc.status] || "grey", "status,=," + doc.status];
	},
};

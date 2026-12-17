// Copyright (c) 2026, Aradhya-Tripathi and contributors
// For license information, please see license.txt

frappe.ui.form.on("SeaweedFS Cluster", {
	refresh(frm) {
		if (frm.is_new()) return;

		frm.add_custom_button(__("Install SeaweedFS"), () =>
			frm
				.call("install")
				.then(() =>
					frappe.show_alert(
						__("Installing SeaweedFS {0} on every machine.", [
							frm.doc.seaweedfs_version,
						])
					)
				)
		);
	},
});

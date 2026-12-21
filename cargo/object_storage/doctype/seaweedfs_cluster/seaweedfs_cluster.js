// Copyright (c) 2026, Aradhya-Tripathi and contributors
// For license information, please see license.txt

frappe.ui.form.on("SeaweedFS Cluster", {
	refresh(frm) {
		if (frm.is_new()) return;

		if (["Draft", "Active"].includes(frm.doc.status)) {
			frm.add_custom_button(__("Add Machine"), () => add_machine(frm));
		}
		if (["Draft", "Setting Up"].includes(frm.doc.status) && frm.doc.machines.length) {
			frm.add_custom_button(__("Set Up Cluster"), () =>
				frappe.confirm(
					__(
						"Set up every machine now? Add the whole core first: it is fixed once set up."
					),
					() => frm.call("set_up_cluster").then(() => frm.reload_doc())
				)
			);
		}
	},
});

function add_machine(frm) {
	const dialog = new frappe.ui.Dialog({
		title: __("Add Machine"),
		fields: [
			{
				fieldname: "address",
				fieldtype: "Data",
				label: __("Address"),
				reqd: 1,
				description: __("The host's address on the internal network"),
			},
			{
				fieldname: "disk_type",
				fieldtype: "Select",
				label: __("Disk Type"),
				options: "ssd\nhdd",
				reqd: 1,
			},
			{ fieldname: "disk_size_gb", fieldtype: "Int", label: __("Disk Size (GB)"), reqd: 1 },
			{
				fieldname: "volume_directories",
				fieldtype: "Data",
				label: __("Volume Directories"),
				description: __(
					"Where the volume server stores data, comma separated, e.g. /mnt/hdd1,/mnt/hdd2"
				),
			},
		],
		primary_action_label: __("Add"),
		primary_action(values) {
			frm.call("add_machine", values).then(({ message }) => {
				dialog.hide();
				frm.reload_doc();
				const next_step =
					frm.doc.status === "Active"
						? __("Setup has started and continues once Cargo can reach it.")
						: __("It is set up with the rest when you click Set Up Cluster.");
				frappe.msgprint({
					title: __("Added {0}", [message.machine]),
					message: `<p>${__(
						"Append this key to /root/.ssh/authorized_keys on the host."
					)} ${next_step}</p><pre>${frappe.utils.escape_html(
						message.ssh_public_key
					)}</pre>`,
				});
			});
		},
	});
	dialog.show();
}

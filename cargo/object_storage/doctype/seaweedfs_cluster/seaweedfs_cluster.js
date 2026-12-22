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
		if (frm.doc.status === "Active" && !frm.doc.uploads_on_hdd) {
			frm.add_custom_button(__("Redirect Uploads to HDD"), () =>
				run_on_machine(
					frm,
					"redirect_uploads_to_hdd",
					__("Redirect Uploads to HDD"),
					__(
						"New uploads go to hdd until restored. Use it while an ssd machine is down."
					)
				)
			);
		}
		if (frm.doc.uploads_on_hdd && !frm.doc.uploads_frozen) {
			frm.add_custom_button(__("Restore Uploads to SSD"), () =>
				run_on_machine(
					frm,
					"restore_uploads_to_ssd",
					__("Restore Uploads to SSD"),
					__("New uploads go to ssd again. Use it once every ssd machine is back.")
				)
			);
		}
		if (frm.doc.status === "Active" && !frm.doc.uploads_frozen) {
			frm.add_custom_button(__("Freeze Uploads"), () =>
				run_on_machine(
					frm,
					"freeze_uploads",
					__("Freeze Uploads"),
					__("Every new upload is refused with AccessDenied. Reads and deletes go on.")
				)
			);
		}
		if (frm.doc.uploads_frozen) {
			frm.add_custom_button(__("Unfreeze Uploads"), () =>
				run_on_machine(
					frm,
					"unfreeze_uploads",
					__("Unfreeze Uploads"),
					__("Uploads are accepted again, still on hdd if they were redirected.")
				)
			);
		}
	},
});

function run_on_machine(frm, method, title, description) {
	frappe.prompt(
		{
			fieldname: "machine",
			fieldtype: "Select",
			label: __("Run On"),
			options: frm.doc.machines.map((row) => row.machine),
			reqd: 1,
			description: `${description} ${__("Pick a machine that is up.")}`,
		},
		({ machine }) => frm.call(method, { machine }).then(() => frm.reload_doc()),
		title,
		__("Run")
	);
}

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

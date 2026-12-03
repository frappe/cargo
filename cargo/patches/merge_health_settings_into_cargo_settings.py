import frappe

OLD_SETTINGS = "Object Storage Health Settings"
FIELDS = {
	"disk_degraded_percent": 20,
	"disk_critical_percent": 10,
	"node_offline_seconds": 120,
	"admin_timeout_seconds": 5,
	"history_hours": 6,
}


def execute():
	"""Carry the health thresholds over to Cargo Settings, then drop the old Single."""
	if not frappe.db.exists("DocType", OLD_SETTINGS):
		return

	saved = dict(
		frappe.db.sql(
			"select field, value from tabSingles where doctype = %s and field in %s",
			(OLD_SETTINGS, tuple(FIELDS)),
		)
	)
	for field, default in FIELDS.items():
		frappe.db.set_single_value("Cargo Settings", field, int(saved.get(field) or default))

	frappe.delete_doc_if_exists("DocType", OLD_SETTINGS, force=True)

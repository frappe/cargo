import frappe

DEFAULTS = {
	"minimum_master_machines": 3,
	"minimum_filer_machines": 2,
	"minimum_s3_machines": 2,
	"minimum_mariadb_machines": 2,
	"minimum_volume_machines": 2,
	"minimum_admin_machines": 1,
	"minimum_worker_machines": 2,
}


def execute():
	"""New Cargo Settings fields start empty on an existing site; give each its default."""
	for field, default in DEFAULTS.items():
		if not frappe.db.get_single_value("Cargo Settings", field):
			frappe.db.set_single_value("Cargo Settings", field, default)

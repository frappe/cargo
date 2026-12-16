import frappe


def execute():
	"""Every machine before Generic hosts was built by Atlas."""
	frappe.db.set_value(
		"Machine", {"provider": ("in", ("", None))}, "provider", "Atlas", update_modified=False
	)

import frappe


def execute():
	settings = frappe.get_single("Cargo Settings")
	if settings.signable_operations:
		return

	# What Central signs to browse, download, upload and delete; a large upload needs longer.
	for operation, parameters, expiry_seconds in (
		("list_objects_v2", "Prefix, Delimiter, MaxKeys, ContinuationToken", 300),
		("get_object", "Key", 300),
		("put_object", "Key, ContentType", 3600),
		("delete_objects", "", 300),
	):
		row = settings.append(
			"signable_operations",
			{"operation": operation, "parameters": parameters, "expiry_seconds": expiry_seconds},
		)
		# Rows only: a full save would re-check every other setting of an old site.
		row.db_insert()

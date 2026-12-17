# Copyright (c) 2026, Aradhya-Tripathi and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class SeaweedFSClusterService(Document):
	"""One systemd unit of a SeaweedFS cluster and the machine it runs on."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		directory: DF.Data | None
		machine: DF.Link
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
		port: DF.Int
		service: DF.Literal["master", "filer", "s3", "volume", "mariadb", "admin", "worker"]
		status: DF.Literal["Unknown", "Active", "Inactive", "Failed"]
		unit: DF.Data
	# end: auto-generated types

	pass

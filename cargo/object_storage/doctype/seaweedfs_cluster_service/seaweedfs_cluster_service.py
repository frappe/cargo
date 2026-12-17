# Copyright (c) 2026, Aradhya-Tripathi and contributors
# For license information, please see license.txt

from frappe.model.document import Document

# Config files each service needs besides its unit: (path, template, mode). Files holding a
# secret are readable by the seaweedfs group only.
CONFIG_FILES = {
	"filer": [("/etc/seaweedfs/filer.toml", "filer.toml", "640")],
	"s3": [("/etc/seaweedfs/s3.json", "s3.json", "640")],
	"admin": [
		("/etc/seaweedfs/admin.toml", "admin.toml", "640"),
		("/etc/seaweedfs/admin.env", "admin.env", "640"),
	],
	"mariadb": [("/etc/mysql/mariadb.conf.d/90-seaweedfs.cnf", "mariadb.cnf", "644")],
}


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

	@property
	def templates(self) -> list[tuple[str, str, str]]:
		"""(path, template, mode) of every file this service needs: its unit, unless its package
		ships one, then its config files."""
		templates = []
		if self.service != "mariadb":
			templates.append((f"/etc/systemd/system/{self.unit}", f"units/{self.service}.service", "644"))

		templates.extend(CONFIG_FILES.get(self.service, []))
		return templates

	@property
	def directories(self) -> list[str]:
		"""Where this service keeps its data. MariaDB keeps its own, in /var/lib/mysql."""
		if self.service == "mariadb":
			return []

		if self.directory:
			return self.directory.split(",")

		return [f"/var/lib/seaweedfs/{self.service}"]

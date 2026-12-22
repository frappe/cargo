# Copyright (c) 2026, Aradhya-Tripathi and contributors
# For license information, please see license.txt

import zlib
from typing import TYPE_CHECKING

import frappe
from frappe.model.document import Document

from cargo.object_storage.doctype.seaweedfs_cluster.seaweedfs_cluster import CONF

if TYPE_CHECKING:
	from cargo.object_storage.doctype.seaweedfs_cluster.seaweedfs_cluster import SeaweedFSCluster

# Config files each service needs besides its unit: (path, template, mode). Files holding a
# secret are readable by the seaweedfs group only.
CONFIG_FILES = {
	"filer": [("/etc/seaweedfs/filer.toml", f"cargo/{CONF}/filer.toml", "640")],
	"s3": [("/etc/seaweedfs/s3.json", f"cargo/{CONF}/s3.json", "640")],
	"admin": [
		("/etc/seaweedfs/admin.toml", f"cargo/{CONF}/admin.toml", "640"),
		("/etc/seaweedfs/admin.env", f"cargo/{CONF}/admin.env", "640"),
	],
	"mariadb": [("/etc/mysql/mariadb.conf.d/90-seaweedfs.cnf", f"cargo/{CONF}/mariadb.cnf", "644")],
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
			# Mariadb DB unit is managed by mariadb itself
			templates.append(
				(f"/etc/systemd/system/{self.unit}", f"cargo/{CONF}/units/{self.service}.service", "644")
			)
		# The reamining config files that need to go with this service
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

	def get_context(self) -> dict:
		"""What this service's unit and config files name, and nothing more: a service only sees
		the secrets it uses."""
		cluster: SeaweedFSCluster = self.parent_doc
		context = {
			"service": self.service,
			"weed": "/usr/local/bin/weed",
			"address": frappe.db.get_value("Machine", self.machine, "address"),
			"port": self.port,
			"directory": ",".join(self.directories),
		}
		match self.service:
			case "master":
				context["masters"] = cluster.get_endpoints("master")
				context["hdd_replication"] = cluster.hdd_replication
			case "volume":
				context["masters"] = cluster.get_endpoints("master")
				context["disk_type"] = next(
					machine.disk_type for machine in cluster.machines if machine.machine == self.machine
				)
			case "filer":
				context["masters"] = cluster.get_endpoints("master")
				context["mariadb_host"] = cluster.mariadb_host
				context["mariadb_password"] = cluster.get_password("mariadb_password")
				context["ssd_replication"] = cluster.ssd_replication
			case "s3":
				context["filers"] = cluster.get_endpoints("filer")
				context["s3_access_key"] = cluster.s3_access_key
				context["s3_secret_key"] = cluster.get_password("s3_secret_key")
			case "admin":
				context["masters"] = cluster.get_endpoints("master")
				context["admin_password"] = cluster.get_password("admin_password")
				context["admin_script"] = cluster.admin_script
				context["maintenance_interval_minutes"] = cluster.maintenance_interval_minutes
			case "worker":
				context["admin"] = cluster.get_endpoints("admin")
			case "mariadb":
				# Stable per machine and unique within the cluster, as replication needs; never 0.
				context["server_id"] = zlib.crc32(self.machine.encode()) % 4294967295 + 1
				context["read_only"] = self.machine != cluster.mariadb_primary
		return context

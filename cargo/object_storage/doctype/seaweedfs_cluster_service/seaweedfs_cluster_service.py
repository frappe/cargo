# Copyright (c) 2026, Aradhya-Tripathi and contributors
# For license information, please see license.txt

from dataclasses import dataclass
from typing import TYPE_CHECKING

import frappe
from frappe.model.document import Document

from cargo.atlas_client import host_port
from cargo.object_storage.doctype.seaweedfs_cluster.seaweedfs_cluster import CONF, GALERA_PORT
from cargo.object_storage.seaweedfs_pyinfra import stages

if TYPE_CHECKING:
	from cargo.object_storage.doctype.seaweedfs_cluster.seaweedfs_cluster import SeaweedFSCluster


@dataclass(frozen=True)
class ConfigFile:
	"""A file Cargo writes on a machine, rendered from a template in conf/seaweedfs."""

	path: str
	template: str
	# Files holding a secret are readable by the seaweedfs group only.
	mode: str = "644"

	def render(self, context: dict) -> str:
		# nosemgrep: frappe-ssti -- templates are fixed files shipped with the app.
		return frappe.render_template(f"cargo/{CONF}/{self.template}", context, is_path=True)


# Config files each service needs besides its unit.
CONFIG_FILES = {
	"filer": [
		ConfigFile(path="/etc/seaweedfs/filer.toml", template="filer.toml", mode="640"),
	],
	"s3": [
		ConfigFile(path="/etc/seaweedfs/s3.json", template="s3.json", mode="640"),
	],
	"admin": [
		ConfigFile(path="/etc/seaweedfs/admin.toml", template="admin.toml", mode="640"),
		ConfigFile(path="/etc/seaweedfs/admin.env", template="admin.env", mode="640"),
	],
	"mariadb": [
		ConfigFile(path="/etc/mysql/mariadb.conf.d/90-seaweedfs.cnf", template="mariadb.cnf"),
	],
	"nginx": [
		ConfigFile(path="/etc/nginx/conf.d/seaweedfs.conf", template="nginx.conf"),
	],
	"arbitrator": [
		ConfigFile(path="/etc/default/garb", template="garb"),
		ConfigFile(path="/etc/systemd/system/garb.service.d/restart.conf", template="garb-restart.conf"),
	],
}
# Units the packages ship; Cargo only writes their config. Every other service runs Cargo's
# seaweedfs-<service>.service.
PACKAGE_UNITS = {"mariadb": "mariadb.service", "arbitrator": "garb.service", "nginx": "nginx.service"}
METRICS_PORTS = {
	"master": 9324,
	"volume": 9325,
	"filer": 9326,
	"s3": 9327,
	"worker": 9328,
	"admin": 9329,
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
		service: DF.Literal[
			"master", "filer", "s3", "volume", "mariadb", "admin", "worker", "arbitrator", "nginx"
		]
		status: DF.Literal["Unknown", "Active", "Inactive", "Failed"]

	# end: auto-generated types
	@property
	def unit(self) -> str:
		return PACKAGE_UNITS.get(self.service, f"seaweedfs-{self.service}.service")

	@property
	def is_packaged(self) -> bool:
		"""Its package ships its unit, and it does not run `weed`."""
		return self.service in PACKAGE_UNITS

	@property
	def config_files(self) -> list[ConfigFile]:
		"""Every file this service needs: its unit, unless its package ships one, then its config."""
		config_files = []
		# If units are not shipped we will handle those units.
		if not self.is_packaged:
			config_files.append(
				ConfigFile(path=f"/etc/systemd/system/{self.unit}", template=f"units/{self.service}.service")
			)
		config_files.extend(CONFIG_FILES.get(self.service, []))
		return config_files

	@property
	def directories(self) -> list[str]:
		"""Where this service keeps its data. MariaDB keeps its own, in /var/lib/mysql; the
		arbitrator keeps none."""
		if self.is_packaged:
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
			"metrics_port": METRICS_PORTS.get(self.service),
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
				# The filer only runs where MariaDB does, and uses that node.
				context["mariadb_host"] = context["address"]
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
				context["cluster_name"] = cluster.name
				context["galera_nodes"] = cluster.galera_nodes
				context["node_address"] = host_port(context["address"], GALERA_PORT)
			case "arbitrator":
				context["cluster_name"] = cluster.name
				context["galera_nodes"] = cluster.galera_nodes
			case "nginx":
				s3 = next(row for row in cluster.get_machine_services(self.machine) if row.service == "s3")
				context["domain"] = cluster.s3_domain
				context["s3_upstream"] = host_port(context["address"], s3.port)
				context["certificate"] = stages.NGINX_CERTIFICATE
				context["certificate_key"] = stages.NGINX_CERTIFICATE_KEY
		return context

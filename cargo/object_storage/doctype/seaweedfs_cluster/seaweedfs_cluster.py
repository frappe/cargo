# Copyright (c) 2026, Aradhya-Tripathi and contributors
# For license information, please see license.txt

import base64
import math
import re
import shlex
import zlib
from typing import TYPE_CHECKING

import frappe
from cloudtoolkit.pipeline.doctype.pipeline.decorators import flow, task
from cloudtoolkit.pipeline.doctype.pipeline.pipeline_builder import PipelineBuilder
from cloudtoolkit.ssh.client import read_script
from frappe import _
from frappe.utils import cint, flt

from cargo.atlas_client import host_port

if TYPE_CHECKING:
	from cargo.cargo.doctype.machine.machine import Machine
	from cargo.object_storage.doctype.seaweedfs_cluster_service.seaweedfs_cluster_service import (
		SeaweedFSClusterService,
	)


REPLICATION_PATTERN = re.compile(r"^\d{3}$")

# Fewest machines each service must run on so an Active cluster survives losing one.
# Masters elect a leader over Raft, which needs three.
# One admin schedules maintenance; workers run it, so losing one worker only slows it down.
MINIMUM_MACHINES_PER_SERVICE = {
	"master": 3,
	"filer": 2,
	"s3": 2,
	"mariadb": 2,
	"volume": 2,
	"admin": 1,
	"worker": 2,
}

# Erasure coding splits a volume into 10 data and 4 parity shards and can rebuild from any 10.
ERASURE_CODING_SHARDS = 14
ERASURE_CODING_PARITY_SHARDS = 4

MINIMUM_MAINTENANCE_INTERVAL_MINUTES = 5

# The SeaweedFS scripts and templates, relative to the cargo app.
CONF = "object_storage/conf/seaweedfs"
INSTALL_TIMEOUT_SECONDS = 10 * 60
# Adding a machine starts its setup at once; this is how long it waits for the key to be added.
SSH_WAIT_SECONDS = 24 * 60 * 60

SERVICE_PORTS = {
	"master": 9333,
	"filer": 8888,
	"s3": 8333,
	"volume": 8080,
	"mariadb": 3306,
	"admin": 23646,
	"worker": None,
}


class SeaweedFSCluster(PipelineBuilder):
	"""A SeaweedFS cluster: its machines, and the services each one runs."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from cargo.object_storage.doctype.seaweedfs_cluster_machine.seaweedfs_cluster_machine import (
			SeaweedFSClusterMachine,
		)
		from cargo.object_storage.doctype.seaweedfs_cluster_service.seaweedfs_cluster_service import (
			SeaweedFSClusterService,
		)

		admin_password: DF.Password | None
		encode_full_percent: DF.Percent
		encode_quiet_for: DF.Duration | None
		hdd_erasure_coding: DF.Check
		hdd_replication: DF.Data
		machines: DF.Table[SeaweedFSClusterMachine]
		mariadb_host: DF.Data | None
		mariadb_password: DF.Password | None
		maintenance_interval_minutes: DF.Int
		move_full_percent: DF.Percent
		move_quiet_for: DF.Duration | None
		move_to_hdd: DF.Check
		s3_access_key: DF.Data | None
		s3_secret_key: DF.Password | None
		seaweedfs_version: DF.Data
		services: DF.Table[SeaweedFSClusterService]
		ssd_replication: DF.Data
		status: DF.Literal["Draft", "Active", "Broken"]
	# end: auto-generated types

	def validate(self) -> None:
		self.validate_version()
		self.validate_replication()
		self.validate_machines()
		self.validate_services()
		self.validate_admin()
		self.validate_high_availability()
		self.validate_volume_placement()
		self.validate_maintenance()

	def get_default_services(self, disk_type: str) -> list[str]:
		"""ssd machines serve and hold the metadata, hdd machines hold the bulk. The first three
		machines also run a master, the first ssd the admin, the first two hdd the workers."""
		count = {service: sum(row.service == service for row in self.services) for service in SERVICE_PORTS}
		services = ["filer", "s3", "mariadb", "volume"] if disk_type == "ssd" else ["volume"]
		if count["master"] < MINIMUM_MACHINES_PER_SERVICE["master"]:
			services.append("master")
		if disk_type == "ssd" and not count["admin"]:
			services.append("admin")
		if disk_type == "hdd" and count["worker"] < MINIMUM_MACHINES_PER_SERVICE["worker"]:
			services.append("worker")
		return services

	def before_insert(self) -> None:
		for fieldname in ("mariadb_password", "admin_password", "s3_secret_key"):
			if not self.get(fieldname):
				self.set(fieldname, frappe.generate_hash(length=32))

		if not self.s3_access_key:
			self.s3_access_key = frappe.generate_hash(length=20).upper()

	@frappe.whitelist()
	def add_machine(
		self, address: str, disk_type: str, disk_size_gb: int, volume_directories: str | None = None
	) -> dict[str, str]:
		"""Record a host we already run, give it the services its disk type calls for, and start
		setting it up. Nothing is provisioned: setup waits until the host accepts Cargo's key."""
		machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"provider": "Generic",
				"reference_doctype": self.doctype,
				"reference_name": self.name,
				"role": disk_type,
				"address": address,
				"disk_size_gb": cint(disk_size_gb),
			}
		).insert()
		self.append("machines", {"machine": machine.name, "disk_type": disk_type})
		for service in self.get_default_services(disk_type):
			self.append(
				"services",
				{
					"machine": machine.name,
					"service": service,
					"unit": "mariadb.service" if service == "mariadb" else f"seaweedfs-{service}.service",
					"port": SERVICE_PORTS.get(service),
					"directory": volume_directories if service == "volume" else None,
				},
			)
		self.save()
		self._set_up_machine.run_as_pipeline(machine.name)

		return {"machine": machine.name, "ssh_public_key": machine.ssh_public_key}

	@flow
	def _set_up_machine(self, machine: str) -> None:
		self.wait_for_ssh(machine)
		self.install_on_machine(machine)
		self.install_mariadb(machine)
		self.create_mariadb_database(machine)
		self.configure_machine(machine)

	@task
	def wait_for_ssh(self, machine: str) -> None:
		"""A host only accepts Cargo once its key is in authorized_keys, which is done by hand."""
		try:
			frappe.get_doc("Machine", machine).ssh_client.run("true", timeout_seconds=15)
		except Exception:
			self.wait(_("Waiting for {0} to accept Cargo's SSH key.").format(machine), for_=SSH_WAIT_SECONDS)

	@task(queue="long", timeout=INSTALL_TIMEOUT_SECONDS)
	def install_on_machine(self, machine: str) -> None:
		"""Idempotent: a machine already on this release downloads nothing."""
		frappe.get_doc("Machine", machine).ssh_client.run(
			read_script("cargo", CONF, "install.sh"),
			environment={"SEAWEEDFS_VERSION": self.seaweedfs_version},
			timeout_seconds=INSTALL_TIMEOUT_SECONDS,
		)

	@task(queue="long", timeout=INSTALL_TIMEOUT_SECONDS)
	def install_mariadb(self, machine: str) -> None:
		"""From the distribution's packages; a machine that already has it is left alone."""
		if self.has_service(machine, "mariadb"):
			frappe.get_doc("Machine", machine).ssh_client.run(
				read_script("cargo", CONF, "install_mariadb.sh"), timeout_seconds=INSTALL_TIMEOUT_SECONDS
			)

	@task
	def create_mariadb_database(self, machine: str) -> None:
		"""The filers' database and user, on the primary only: replication brings them to the
		replica, and creating them there too would leave it transactions the primary never had."""
		if machine == self.mariadb_primary:
			frappe.get_doc("Machine", machine).ssh_client.run(
				read_script("cargo", CONF, "create_database.sh"),
				environment={"MARIADB_PASSWORD": self.get_password("mariadb_password")},
			)

	@property
	def mariadb_primary(self) -> str | None:
		"""The first MariaDB machine, until failover makes the primary Cargo's to choose."""
		return next((row.machine for row in self.services if row.service == "mariadb"), None)

	def has_service(self, machine: str, service: str) -> bool:
		return any(row.machine == machine and row.service == service for row in self.services)

	@task(queue="long")
	def configure_machine(self, machine: str) -> None:
		"""Places every unit and config file of this machine's services and starts them, in one
		SSH call; records how each unit came up and fails on any that did not."""
		if self.has_service(machine, "filer") and not self.mariadb_host:
			frappe.throw(_("Set the MariaDB Host before setting up a filer."))

		service_units_on_machine = self.get_machine_services(machine)
		unit_states = self.write_services_on_machine(service_units_on_machine, machine)

		statuses = {"active": "Active", "inactive": "Inactive", "failed": "Failed"}
		for service in service_units_on_machine:
			status = statuses.get(unit_states.get(service.unit), "Unknown")
			frappe.db.set_value(service.doctype, service.name, "status", status)

		failed_units = [
			service.unit for service in service_units_on_machine if unit_states.get(service.unit) != "active"
		]
		if failed_units:
			frappe.throw(_("Could not start {0} on {1}.").format(", ".join(failed_units), machine))

	def write_services_on_machine(
		self, services: list["SeaweedFSClusterService"], machine: str
	) -> dict[str, str]:
		"""Runs configure.sh with every file of these services; the state each unit reached."""
		machine: Machine = frappe.get_doc("Machine", machine)
		files = []
		for service in services:
			for path, template, mode in service.templates:
				content = self.render(template, service)
				files.append(
					{
						"path": shlex.quote(path),
						"mode": mode,
						"unit": shlex.quote(service.unit),
						"content": base64.b64encode(content.encode()).decode(),
					}
				)

		directories = []
		for service in services:
			directories.extend(service.directories)

		script = frappe.render_template(
			f"cargo/{CONF}/configure.sh",
			{
				"directories": shlex.join(directories),
				"files": files,
				"units": shlex.join(service.unit for service in services),
			},
			is_path=True,
		)
		output = machine.ssh_client.run(script).output
		units = {service.unit for service in services}
		lines = (line.strip().partition(" ") for line in output.splitlines())
		return {unit: state for unit, _, state in lines if unit in units}

	def get_machine_services(self, machine: str) -> list["SeaweedFSClusterService"]:
		services = []
		for service in self.services:
			if service.machine == machine:
				services.append(service)

		return services

	def render(self, template: str, row: "SeaweedFSClusterService") -> str:
		return frappe.render_template(f"cargo/{CONF}/{template}", self.get_service_context(row), is_path=True)

	def get_service_context(self, row: "SeaweedFSClusterService") -> dict:
		"""Everything a service's unit and config templates may name."""
		addresses = dict(
			frappe.get_all(
				"Machine",
				filters={"name": ("in", [machine.machine for machine in self.machines])},
				fields=["name", "address"],
				as_list=True,
			)
		)

		def endpoints(service: str) -> str:
			return ",".join(
				host_port(addresses[other.machine], other.port)
				for other in self.services
				if other.service == service
			)

		return {
			"service": row.service,
			"weed": "/usr/local/bin/weed",
			"address": addresses[row.machine],
			"port": row.port,
			"directory": ",".join(row.directories),
			"disk_type": next(
				machine.disk_type for machine in self.machines if machine.machine == row.machine
			),
			"masters": endpoints("master"),
			"filers": endpoints("filer"),
			"admin": endpoints("admin"),
			"hdd_replication": self.hdd_replication,
			"mariadb_host": self.mariadb_host,
			"mariadb_password": self.get_password("mariadb_password", raise_exception=False),
			# Stable per machine and unique within the cluster, as replication needs; never 0.
			"server_id": zlib.crc32(row.machine.encode()) % 4294967295 + 1,
			"s3_access_key": self.s3_access_key,
			"s3_secret_key": self.get_password("s3_secret_key", raise_exception=False),
			"admin_password": self.get_password("admin_password", raise_exception=False),
		}

	@property
	def admin_script(self) -> str:
		"""The admin server's maintenance script, rendered from the cluster's knobs."""
		return frappe.render_template(
			f"cargo/{CONF}/admin_script.weed",
			{
				"move_to_hdd": self.move_to_hdd,
				"move_full_percent": f"{flt(self.move_full_percent):g}",
				"move_quiet_for": cint(self.move_quiet_for),
				"hdd_erasure_coding": self.hdd_erasure_coding,
				"encode_full_percent": f"{flt(self.encode_full_percent):g}",
				"encode_quiet_for": cint(self.encode_quiet_for),
			},
			is_path=True,
		)

	def validate_maintenance(self) -> None:
		if cint(self.maintenance_interval_minutes) < MINIMUM_MAINTENANCE_INTERVAL_MINUTES:
			frappe.throw(
				_("{0} must be at least {1}.").format(
					self.meta.get_label("maintenance_interval_minutes"), MINIMUM_MAINTENANCE_INTERVAL_MINUTES
				)
			)

		knobs = []
		if self.move_to_hdd:
			knobs.append(("move_full_percent", "move_quiet_for"))
		if self.hdd_erasure_coding:
			knobs.append(("encode_full_percent", "encode_quiet_for"))

		for full_percent, quiet_for in knobs:
			if not 0 < flt(self.get(full_percent)) <= 100:
				frappe.throw(_("{0} must be between 1 and 100.").format(self.meta.get_label(full_percent)))

			if flt(self.get(quiet_for)) <= 0:
				frappe.throw(_("{0} must be longer than zero.").format(self.meta.get_label(quiet_for)))

	def validate_admin(self) -> None:
		"""One admin schedules maintenance for every master, so a second would run each job twice."""
		admins = [row for row in self.services if row.service == "admin"]
		if len(admins) > 1:
			frappe.throw(_("A cluster runs one admin, found {0}.").format(len(admins)))

		ssd_machines = {row.machine for row in self.machines if row.disk_type == "ssd"}
		for row in admins:
			if row.machine not in ssd_machines:
				frappe.throw(_("Row {0}: the admin must run on an ssd machine.").format(row.idx))

	def validate_high_availability(self) -> None:
		"""An Active cluster runs every service on enough machines to lose one."""
		if self.status != "Active":
			return

		service_map = {}
		for service in self.services:
			if service.service not in service_map:
				service_map[service.service] = {service.machine}
			else:
				service_map[service.service].add(service.machine)

		for service, minimum in MINIMUM_MACHINES_PER_SERVICE.items():
			found = len(service_map.get(service, set()))
			if found < minimum:
				frappe.throw(
					_("{0} must run on at least {1} machines in an Active cluster, found {2}.").format(
						service, minimum, found
					)
				)

	def validate_volume_placement(self) -> None:
		"""Each disk type needs a volume server per copy. Volumes are replicated before they are
		erasure coded, so erasure-coded hdd also needs one per four shards, whichever is more."""
		if self.status != "Active":
			return

		volume_service_map = {"ssd": set(), "hdd": set()}
		machine_type_map = {
			"ssd": {machine.machine for machine in self.machines if machine.disk_type == "ssd"},
			"hdd": {machine.machine for machine in self.machines if machine.disk_type == "hdd"},
		}
		for service in self.services:
			if service.service == "volume":
				if service.machine in machine_type_map["ssd"]:
					volume_service_map["ssd"].add(service.machine)
				if service.machine in machine_type_map["hdd"]:
					volume_service_map["hdd"].add(service.machine)

		if volume_service_map["ssd"] and len(volume_service_map["ssd"]) < copies(self.ssd_replication):
			frappe.throw(
				_("ssd replication {0} needs volumes on at least {1} ssd machines, found {2}.").format(
					self.ssd_replication, copies(self.ssd_replication), len(volume_service_map["ssd"])
				)
			)

		if volume_service_map["hdd"] and len(volume_service_map["hdd"]) < copies(self.hdd_replication):
			frappe.throw(
				_("hdd replication {0} needs volumes on at least {1} hdd machines, found {2}.").format(
					self.hdd_replication, copies(self.hdd_replication), len(volume_service_map["hdd"])
				)
			)

		minimum_erasure_coding_machines = math.ceil(ERASURE_CODING_SHARDS / ERASURE_CODING_PARITY_SHARDS)
		if (
			self.hdd_erasure_coding
			and volume_service_map["hdd"]
			and len(volume_service_map["hdd"]) < minimum_erasure_coding_machines
		):
			frappe.throw(
				_("hdd erasure coding needs volumes on at least {0} hdd machines, found {1}.").format(
					minimum_erasure_coding_machines, len(volume_service_map["hdd"])
				)
			)

	def validate_version(self) -> None:
		"""A release tag of the open-source repository, such as 4.56; it becomes part of the download URL."""
		if not re.fullmatch(r"\d+\.\d+", self.seaweedfs_version or ""):
			frappe.throw(_("SeaweedFS Version must be a release number, like 4.56."))

	def validate_replication(self) -> None:
		"""Copies go to other servers only: machines carry no rack or data centre to spread across."""
		for fieldname in ("ssd_replication", "hdd_replication"):
			replication = self.get(fieldname) or ""
			if not REPLICATION_PATTERN.match(replication):
				frappe.throw(_("{0} must be three digits, like 001.").format(self.meta.get_label(fieldname)))

			if replication[:2] != "00":
				frappe.throw(
					_("{0} can only copy to other servers, like 001 or 002.").format(
						self.meta.get_label(fieldname)
					)
				)

	def validate_machines(self) -> None:
		machines = [row.machine for row in self.machines]
		duplicates = {machine for machine in machines if machines.count(machine) > 1}
		if duplicates:
			frappe.throw(_("Machines are listed more than once: {0}").format(", ".join(sorted(duplicates))))

	def validate_services(self) -> None:
		machines = {row.machine for row in self.machines}
		units = set()
		for row in self.services:
			if row.machine not in machines:
				frappe.throw(_("Row {0}: {1} is not a machine of this cluster.").format(row.idx, row.machine))

			if (row.machine, row.unit) in units:
				frappe.throw(
					_("Row {0}: {1} is already listed on {2}.").format(row.idx, row.unit, row.machine)
				)
			units.add((row.machine, row.unit))

			if row.service != "worker" and not row.port:
				frappe.throw(_("Row {0}: {1} needs the port it listens on.").format(row.idx, row.service))


def copies(replication: str) -> int:
	"""Replication xyz keeps the original plus x + y + z copies."""
	return 1 + sum(int(digit) for digit in replication)

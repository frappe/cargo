# Copyright (c) 2026, Aradhya-Tripathi and contributors
# For license information, please see license.txt

import math
import re
from typing import TYPE_CHECKING

import frappe
from cloudtoolkit.ssh.client import read_script
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt

if TYPE_CHECKING:
	from cargo.cargo.doctype.machine.machine import Machine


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


class SeaweedFSCluster(Document):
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

		encode_full_percent: DF.Percent
		encode_quiet_for: DF.Duration | None
		hdd_erasure_coding: DF.Check
		hdd_replication: DF.Data
		machines: DF.Table[SeaweedFSClusterMachine]
		maintenance_interval_minutes: DF.Int
		move_full_percent: DF.Percent
		move_quiet_for: DF.Duration | None
		move_to_hdd: DF.Check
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

	@frappe.whitelist()
	def install(self) -> None:
		"""Install the SeaweedFS binary on every machine, in the background."""
		frappe.enqueue_doc(self.doctype, self.name, "install_on_machines", queue="long")

	def install_on_machines(self) -> None:
		"""Idempotent: a machine already on this version only gets its user and directories checked."""
		for row in self.machines:
			machine: Machine = frappe.get_doc("Machine", row.machine)
			machine.ssh_client.run(
				read_script("cargo", CONF, "install.sh"),
				environment={"SEAWEEDFS_VERSION": self.seaweedfs_version},
				timeout_seconds=INSTALL_TIMEOUT_SECONDS,
			)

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


def copies(replication: str) -> int:
	"""Replication xyz keeps the original plus x + y + z copies."""
	return 1 + sum(int(digit) for digit in replication)

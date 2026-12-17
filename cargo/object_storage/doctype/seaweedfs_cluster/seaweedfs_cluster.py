# Copyright (c) 2026, Aradhya-Tripathi and contributors
# For license information, please see license.txt

import math
import re

import frappe
from frappe import _
from frappe.model.document import Document

REPLICATION_PATTERN = re.compile(r"^\d{3}$")

# Fewest machines each service must run on so an Active cluster survives losing one.
# Masters elect a leader over Raft, which needs three.
MINIMUM_MACHINES_PER_SERVICE = {"master": 3, "filer": 2, "s3": 2, "mariadb": 2, "volume": 2}

# Erasure coding splits a volume into 10 data and 4 parity shards and can rebuild from any 10.
ERASURE_CODING_SHARDS = 14
ERASURE_CODING_PARITY_SHARDS = 4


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

		hdd_erasure_coding: DF.Check
		hdd_replication: DF.Data
		machines: DF.Table[SeaweedFSClusterMachine]
		services: DF.Table[SeaweedFSClusterService]
		ssd_replication: DF.Data
		status: DF.Literal["Draft", "Active", "Broken"]
	# end: auto-generated types

	def validate(self) -> None:
		self.validate_replication()
		self.validate_machines()
		self.validate_services()
		self.validate_high_availability()
		self.validate_volume_placement()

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

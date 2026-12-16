# Copyright (c) 2026, Aradhya-Tripathi and contributors
# For license information, please see license.txt

from __future__ import annotations

import ipaddress
from typing import TYPE_CHECKING, Literal

import frappe
from cloudtoolkit.ssh.client import SSHClient, create_keypair
from frappe import _
from frappe.model.document import Document
from frappe.utils import now_datetime

from cargo.atlas_client import AUTO_PUBLIC_IP, IPVersion
from cargo.cargo.doctype.machine.backends import AtlasBackend, GenericBackend, MachineBackend
from cargo.client_models import NodeSpec, PlacementRule

MachineStatus = Literal["Draft", "Pending", "Running", "Stopped", "Paused", "Broken", "Terminated"]
DEAD_MACHINE_STATES = ("Broken", "Terminated")
POWER_ACTIONS = ("start", "stop", "pause", "resume", "restart")
FirewallRule = dict[str, str | list[str]]
BACKENDS: dict[str, type[MachineBackend]] = {"Atlas": AtlasBackend, "Generic": GenericBackend}


class Machine(Document):
	"""One host a service runs on: a VM Atlas created, or a Generic host registered by hand.
	Provider-specific work lives in its backend."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	if TYPE_CHECKING:
		from frappe.types import DF

		address: DF.Data | None
		cpu_millicores: DF.Int
		disk_size_gb: DF.Int
		error: DF.SmallText | None
		is_termination_protected: DF.Check
		last_synced_at: DF.Datetime | None
		provider: DF.Literal["Atlas", "Generic"]
		public_ipv4: DF.Data | None
		public_ipv6: DF.Data | None
		ram_gb: DF.Int
		reference_doctype: DF.Link
		reference_name: DF.DynamicLink
		role: DF.Data
		ssh_private_key: DF.Password | None
		ssh_public_key: DF.SmallText | None
		status: DF.Literal["Draft", "Pending", "Running", "Stopped", "Paused", "Broken", "Terminated"]
		vm_id: DF.Data | None
		zone: DF.Data | None
	# end: auto-generated types

	def before_insert(self) -> None:
		"""Its own keypair, unless the service handed one down: a machine can only ever be
		reached with the key it was built with."""
		if not self.ssh_public_key:
			self.ssh_public_key, self.ssh_private_key = create_keypair(self.reference_name)

	@property
	def backend(self) -> MachineBackend:
		return BACKENDS[self.provider](self)

	@classmethod
	def request(
		cls,
		owner: Document,
		spec: NodeSpec,
		*,
		base_image: str,
		zone: str = "",
		ssh_keypair: tuple[str, str] | None = None,
		tags: dict[str, str] | None = None,
		placement_rules: list[PlacementRule] | None = None,
		is_termination_protected: bool = False,
		has_public_ipv4: bool = False,
		is_privileged: bool = False,
	) -> Machine:
		"""Record a machine and ask Atlas to build it, returning the row. Throws with the
		row rolled back, so nothing is left claiming a VM that was never made."""
		public_key, private_key = ssh_keypair or (None, None)
		machine: Machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"reference_doctype": owner.doctype,
				"reference_name": owner.name,
				"role": spec.role,
				"cpu_millicores": spec.cpu_millicores,
				"ram_gb": spec.ram_gb,
				"disk_size_gb": spec.disk_gb,
				"zone": zone,
				"status": "Draft",
				"is_termination_protected": is_termination_protected,
				"ssh_public_key": public_key,
				"ssh_private_key": private_key,
			}
		).insert(ignore_permissions=True)

		machine.vm_id = machine.backend.build(
			spec,
			base_image,
			tags=tags,
			placement_rules=placement_rules,
			has_public_ipv4=has_public_ipv4,
			is_privileged=is_privileged,
		)
		machine.record("Pending")
		return machine

	def snapshot(self, title: str, tags: dict[str, str], **options) -> str:
		"""Photograph this machine and return the image it was filed under."""
		return self.backend.snapshot(title, tags, **options)

	def terminate(self, release_protection: bool = False) -> bool:
		return self.backend.terminate(release_protection)

	def sync(self) -> MachineStatus:
		"""Record this machine's state from its provider. Saves only on a change, so an open form
		is not outdated every minute."""
		before = self.synced_values
		self.status, self.error = self.backend.get_status()
		self.last_synced_at = now_datetime()

		if self.synced_values == before:
			self.db_set("last_synced_at", self.last_synced_at, update_modified=False)
		else:
			self.save(ignore_permissions=True)

		return self.status

	@property
	def synced_values(self) -> tuple:
		return (
			self.status,
			self.error,
			self.address,
			self.public_ipv4,
			self.public_ipv6,
			self.cpu_millicores,
			self.ram_gb,
			self.disk_size_gb,
			self.is_termination_protected,
		)

	@frappe.whitelist()
	def change_power_state(self, action: str) -> None:
		self.check_permission("write")
		if action not in POWER_ACTIONS:
			frappe.throw(_("Unknown power action {0}.").format(action))

		self.backend.change_power_state(action)

	@frappe.whitelist()
	def attach_public_ip(self, version: IPVersion, public_ip: str = AUTO_PUBLIC_IP) -> None:
		"""The sync records the address once it is attached."""
		self.check_permission("write")
		self.backend.attach_public_ip(version, public_ip)

	@frappe.whitelist()
	def detach_public_ip(self, version: IPVersion) -> None:
		self.check_permission("write")
		self.backend.detach_public_ip(version)

	@frappe.whitelist()
	def set_termination_protection(self, enabled: bool) -> None:
		self.check_permission("write")
		self.backend.set_termination_protection(enabled)

	@property
	def ssh_client(self) -> SSHClient:
		return SSHClient(self.address, private_key=self.get_password("ssh_private_key"))

	@property
	def tenant_network(self) -> str:
		"""The /64 around this machine's mesh address, which holds the region's tenant-0 VMs."""
		return str(ipaddress.IPv6Network(f"{self.address}/64", strict=False))

	def set_firewall(self, inbound: list[FirewallRule], outbound: list[FirewallRule]) -> None:
		"""Replace this machine's whole firewall."""
		self.backend.set_firewall(inbound, outbound)

	@frappe.whitelist()
	def grow_disk(self, disk_gb: int) -> None:
		self.check_permission("write")
		self.backend.grow_disk(int(disk_gb))

	@frappe.whitelist()
	def resize_machine(self, cpu_millicores: int, ram_gb: int, disk_gb: int) -> None:
		self.check_permission("write")
		self.backend.resize(int(cpu_millicores), int(ram_gb), int(disk_gb))

	def record(self, status: MachineStatus, error: str | None = None) -> MachineStatus:
		self.status = status
		self.error = error
		self.save(ignore_permissions=True)

		return self.status


def sync_all_machines() -> None:
	"""Refresh every Atlas machine not terminated and every Generic host, then let each owner whose
	machine changed status react."""
	changed: set[tuple[str, str]] = set()
	names = frappe.get_all(
		"Machine",
		filters={"status": ("!=", "Terminated")},
		or_filters={"vm_id": ("is", "set"), "provider": "Generic"},
		pluck="name",
	)

	for name in names:
		machine: Machine = frappe.get_doc("Machine", name)
		before = machine.status
		if machine.sync() != before:
			changed.add((machine.reference_doctype, machine.reference_name))

	for doctype, name in changed:
		try:
			frappe.get_doc(doctype, name).sync_machines()
		except Exception:
			frappe.log_error(title=f"{name} could not take its machines' new state")

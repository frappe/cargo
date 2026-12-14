from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

import frappe
from frappe import _
from frappe.utils import cint

from cargo.atlas_client import (
	AUTO_PUBLIC_IP,
	DEAD_STATES,
	MIB_PER_GB,
	PAUSED_STATE,
	RUNNING_STATE,
	STOPPED_STATE,
	AtlasError,
	AtlasNotFound,
	IPVersion,
)
from cargo.client_models import NodeSpec, PlacementRule

if TYPE_CHECKING:
	from cargo.atlas_client import AtlasClient
	from cargo.cargo.doctype.machine.machine import FirewallRule, Machine, MachineStatus

GENERIC_POWER_COMMANDS = {
	"stop": "systemd-run --on-active=5s systemctl poweroff",
	"restart": "systemd-run --on-active=5s systemctl reboot",
}
REACHABILITY_TIMEOUT_SECONDS = 15


class MachineBackend(ABC):
	"""What a provider does to a machine. Every provider reports status and handles power; any
	other operation it does not override raises NotImplementedError."""

	def __init__(self, machine: Machine) -> None:
		self.machine = machine

	def unsupported(self, operation: str) -> NotImplementedError:
		return NotImplementedError(
			f"{operation} is not supported on {self.machine.provider} machine {self.machine.name}"
		)

	@abstractmethod
	def get_status(self) -> tuple[MachineStatus, str | None]: ...

	@abstractmethod
	def change_power_state(self, action: str) -> None: ...

	def build(self, spec: NodeSpec, base_image: str, **options) -> str:
		raise self.unsupported("Build")

	def snapshot(self, title: str, tags: dict[str, str], **options) -> str:
		raise self.unsupported("Snapshot")

	def terminate(self, release_protection: bool) -> bool:
		raise self.unsupported("Terminate")

	def attach_public_ip(self, version: IPVersion, public_ip: str) -> None:
		raise self.unsupported("Attach public IP")

	def detach_public_ip(self, version: IPVersion) -> None:
		raise self.unsupported("Detach public IP")

	def set_termination_protection(self, enabled: bool) -> None:
		raise self.unsupported("Termination protection")

	def set_firewall(self, inbound: list[FirewallRule], outbound: list[FirewallRule]) -> None:
		raise self.unsupported("Firewall")

	def grow_disk(self, disk_gb: int) -> None:
		raise self.unsupported("Grow disk")

	def resize(self, cpu_millicores: int, ram_gb: int, disk_gb: int) -> None:
		raise self.unsupported("Resize")


class GenericBackend(MachineBackend):
	"""A host registered by hand. Cargo reaches it over SSH only."""

	def get_status(self) -> tuple[MachineStatus, str | None]:
		"""Running while it answers over SSH. A host Cargo stopped stays Stopped; any other silence is Broken."""
		try:
			self.machine.ssh_client.run("true", timeout_seconds=REACHABILITY_TIMEOUT_SECONDS)
		except Exception as exception:
			if self.machine.status == "Stopped":
				return "Stopped", None
			return "Broken", f"Not reachable over SSH: {exception}"

		return "Running", None

	def change_power_state(self, action: str) -> None:
		"""Scheduled on the host so the SSH call returns before the connection drops."""
		if action not in GENERIC_POWER_COMMANDS:
			raise self.unsupported(f"Power action {action}")

		self.machine.ssh_client.run(
			GENERIC_POWER_COMMANDS[action], timeout_seconds=REACHABILITY_TIMEOUT_SECONDS
		)
		if action == "stop":
			self.machine.record("Stopped")


class AtlasBackend(MachineBackend):
	"""A VM Atlas builds and manages."""

	@property
	def client(self) -> AtlasClient:
		from cargo.atlas_client import AtlasClient

		return AtlasClient.from_settings()

	@property
	def vm_id(self) -> str:
		return self.machine.vm_id

	def build(
		self,
		spec: NodeSpec,
		base_image: str,
		tags: dict[str, str] | None = None,
		placement_rules: list[PlacementRule] | None = None,
		has_public_ipv4: bool = False,
		is_privileged: bool = False,
	) -> str:
		"""Ask Atlas to build this machine, and return the id it goes by."""
		machine = self.machine
		client = self.client
		try:
			created = client.create_vm(
				image_id=base_image,
				cpu_millicores=spec.cpu_millicores,
				memory_mib=spec.ram_gb * MIB_PER_GB,
				disk_mib=spec.disk_gb * MIB_PER_GB,
				public_key=machine.ssh_public_key,
				hostname=machine.name,
				metadata={"role": machine.role},
				tags=tags,
				placement_rules=placement_rules,
				is_termination_protected=bool(machine.is_termination_protected),
				has_public_ipv4=has_public_ipv4,
				is_privileged=is_privileged,
			)
		except Exception:
			frappe.log_error(
				title=f"{machine.reference_name} could not add a {machine.role} machine",
				message=frappe.get_traceback(with_context=True),
			)
			frappe.throw(_("Atlas would not build this machine. See the Error Log."))

		return created["id"]

	def snapshot(
		self,
		title: str,
		tags: dict[str, str],
		image_type: str = "system",
		memory_snapshot: bool = True,
		cache_image: bool = True,
	) -> str:
		"""Cached and memory-backed, so a machine booted from it starts warm."""
		return self.client.create_snapshot(
			self.vm_id,
			title,
			image_type=image_type,
			cache_image=cache_image,
			memory_snapshot=memory_snapshot,
			tags=tags,
		)

	def terminate(self, release_protection: bool) -> bool:
		"""A refusal leaves it Broken rather than pretending it is gone, since it is still running
		and still costing money. A protected machine is refused unless the caller releases it."""
		machine = self.machine
		try:
			client = self.client
			if release_protection and machine.is_termination_protected:
				client.set_vm_termination_protection(self.vm_id, False)
				machine.is_termination_protected = 0
			client.terminate_vm(self.vm_id)
		except Exception:
			frappe.log_error(
				title=f"Could not terminate {machine.role} machine {machine.name}",
				message=frappe.get_traceback(with_context=True),
			)
			machine.record("Broken")
			return False

		machine.record("Terminated")

		return True

	def get_status(self) -> tuple[MachineStatus, str | None]:
		"""A machine Atlas no longer has is one whose termination finished, so 404 is an answer
		rather than a failure."""
		machine = self.machine
		client = self.client
		try:
			payload = client.get_vm(self.vm_id)
		except AtlasNotFound:
			return "Terminated", "Atlas no longer has this machine"
		except Exception as exception:
			return machine.status, str(exception)

		self.take_settings(payload)

		state = payload.get("current_state")
		if state in DEAD_STATES:
			return "Broken", f"Atlas reported {state}: {payload.get('error') or _('no reason given')}"
		if state == STOPPED_STATE:
			return "Stopped", None
		if state == PAUSED_STATE:
			return "Paused", None
		if state != RUNNING_STATE:
			return machine.status, None

		network = payload.get("network", {})
		machine.address = network.get("mesh_ipv6")
		machine.public_ipv4 = network.get("public_ipv4")
		machine.public_ipv6 = network.get("public_ipv6")
		if not machine.address:
			return "Broken", "Atlas reported no mesh address"

		return "Running", None

	def take_settings(self, payload: dict) -> None:
		"""Shape and protection, which change at Atlas without Cargo asking."""
		machine = self.machine
		if compute := payload.get("compute"):
			machine.cpu_millicores = compute["cpu_millicores"]
			machine.ram_gb = compute["memory_mib"] // MIB_PER_GB
		if disk := payload.get("disk"):
			machine.disk_size_gb = disk["size_mib"] // MIB_PER_GB
		if "is_termination_protected" in payload:
			machine.is_termination_protected = int(bool(payload["is_termination_protected"]))

	def change_power_state(self, action: str) -> None:
		try:
			self.client.set_power_state(self.vm_id, action)
		except AtlasError as exception:
			frappe.throw(_("Atlas would not {0} this machine: {1}").format(action, str(exception)))

	def attach_public_ip(self, version: IPVersion, public_ip: str) -> None:
		try:
			self.client.attach_public_ip(self.vm_id, version, public_ip or AUTO_PUBLIC_IP)
		except AtlasError as exception:
			frappe.throw(_("Atlas would not attach a public {0}: {1}").format(version, str(exception)))

	def detach_public_ip(self, version: IPVersion) -> None:
		try:
			self.client.detach_public_ip(self.vm_id, version)
		except AtlasError as exception:
			frappe.throw(_("Atlas would not detach the public {0}: {1}").format(version, str(exception)))

	def set_termination_protection(self, enabled: bool) -> None:
		enabled = bool(cint(enabled))
		try:
			self.client.set_vm_termination_protection(self.vm_id, enabled)
		except AtlasError as exception:
			frappe.throw(
				_("Atlas would not change this machine's termination protection: {0}").format(str(exception))
			)

		self.machine.db_set("is_termination_protected", enabled)

	def set_firewall(self, inbound: list[FirewallRule], outbound: list[FirewallRule]) -> None:
		"""Atlas answers before Metal applies it."""
		try:
			self.client.set_vm_firewall(
				self.vm_id, {"enabled": True, "inbound": inbound, "outbound": outbound}
			)
		except AtlasError as exception:
			frappe.throw(_("Atlas would not set this machine's firewall: {0}").format(str(exception)))

	def grow_disk(self, disk_gb: int) -> None:
		"""Grows without stopping the VM. The sync records the new size."""
		if disk_gb <= self.machine.disk_size_gb:
			frappe.throw(_("The new disk size must be larger than {0} GB.").format(self.machine.disk_size_gb))

		try:
			self.client.grow_disk(self.vm_id, disk_gb * MIB_PER_GB)
		except AtlasError as exception:
			frappe.throw(_("Atlas would not grow this machine's disk: {0}").format(str(exception)))

	def resize(self, cpu_millicores: int, ram_gb: int, disk_gb: int) -> None:
		"""Only a stopped VM, and the disk only grows. The sync records the new size."""
		if disk_gb < self.machine.disk_size_gb:
			frappe.throw(_("Disk size can only be increased, not decreased."))

		try:
			client = self.client
			state = client.get_vm(self.vm_id).get("current_state")
			if state != STOPPED_STATE:
				frappe.throw(_("Stop the machine before resizing it. Atlas reports it {0}.").format(state))

			client.resize_vm(
				self.vm_id,
				cpu_millicores=cpu_millicores,
				memory_mib=ram_gb * MIB_PER_GB,
				disk_mib=disk_gb * MIB_PER_GB,
			)
		except AtlasError as exception:
			frappe.throw(_("Atlas would not resize this machine: {0}").format(str(exception)))

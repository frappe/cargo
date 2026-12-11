import socket
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

import frappe
from cloudtoolkit.ssh.client import SSHClient, SSHError, read_script

from cargo.atlas_client import RUNNING_STATE, STOPPED_STATE, AtlasClient, AtlasError
from cargo.auditd import auditd_script
from cargo.client_models import BUILDER, NodeSpec

if TYPE_CHECKING:
	from cargo.cargo.doctype.machine.machine import Machine

PROVISION_SCRIPT = ("image_builder", "conf", "pilot", "provision.sh")
PROVISION_TIMEOUT = 3600
SSH_PROBE_TIMEOUT = 15
SSH_PORT = 22
NETWORK_PROBE_TIMEOUT = 2
FLUSH_TIMEOUT = 300
STOP_TIMEOUT = 300
STOP_INTERVAL = 5


def get_build_spec() -> NodeSpec:
	"""The build machine's shape, from Cargo Settings. Atlas records the snapshotted machine's
	shape as the warm-start template, so this is also the shape a baked image boots at."""
	settings = frappe.get_cached_doc("Cargo Settings")
	return NodeSpec(
		role=BUILDER,
		cpu_millicores=settings.build_machine_cpu,
		ram_gb=settings.build_machine_memory,
		disk_gb=settings.build_machine_disk_gb,
	)


class Builder:
	"""Runs the provision script on a build machine. The machine itself is a `Machine`
	record, which is what rents it, photographs it and lets it go."""

	def get_unreachable_reason(self, address: str, private_key: str) -> str | None:
		"""Why the machine cannot be built on yet, or None. Atlas reports a machine running before
		it has booted: it answers the network first, then SSH, then reaches the internet."""
		if not self.is_reachable(address):
			return frappe._("{0} is not reachable on the network yet.").format(address)
		if not self.is_accepting_ssh(address, private_key):
			return frappe._("{0} is reachable but does not accept SSH yet.").format(address)
		if not self.has_internet_access(address, private_key):
			return frappe._("{0} accepts SSH but cannot reach the internet yet.").format(address)
		return None

	def is_reachable(self, address: str) -> bool:
		"""Whether the machine answers a TCP connection to sshd. A refusal also proves the network is up.
		Not ICMP: ping needs a raw socket or unprivileged ICMP, which a sandboxed worker does not have."""
		try:
			socket.create_connection((address, SSH_PORT), timeout=NETWORK_PROBE_TIMEOUT).close()
		except ConnectionRefusedError:
			return True
		except OSError:
			return False
		return True

	def is_accepting_ssh(self, address: str, private_key: str) -> bool:
		"""Whether sshd answers a trivial command. A missing ssh binary or an unusable key
		raises: it will not fix itself, and its own error says more than a wait."""
		try:
			SSHClient(address, private_key=private_key).run("uptime", timeout_seconds=SSH_PROBE_TIMEOUT)
		except SSHError:
			return False
		return True

	def has_internet_access(self, address: str, private_key: str) -> bool:
		"""Whether the machine can resolve google.com and open HTTPS to it. A machine resumed from a
		memory snapshot answers SSH before its resolver works on the new network. Bash's /dev/tcp
		needs no ping, which some images lack."""
		client = SSHClient(address, private_key=private_key)
		return client.run(
			"timeout 5 bash -c '</dev/tcp/google.com/443'", timeout_seconds=SSH_PROBE_TIMEOUT, check=False
		).is_success

	def run_provision_script_on_build_machine(
		self,
		address: str,
		private_key: str,
		environment: dict[str, str],
		on_output: Callable[[str], None] | None = None,
	) -> str:
		"""Install auditd, then run the provision script on the machine. Each VM made from the image has auditd."""
		client = SSHClient(address, private_key=private_key)
		client.run(auditd_script(), timeout_seconds=PROVISION_TIMEOUT, on_output=on_output)
		return client.run(
			read_script("cargo", *PROVISION_SCRIPT, environment=environment),
			timeout_seconds=PROVISION_TIMEOUT,
			on_output=on_output,
		).output

	def flush_build_machine(self, address: str, private_key: str) -> None:
		"""Flush buffered filesystem writes before shutdown."""
		SSHClient(address, private_key=private_key).run("sync", timeout_seconds=FLUSH_TIMEOUT)

	def stop_build_machine(self, machine: "Machine", flush: bool = True) -> None:
		"""Flush and stop the builder before its disk is captured. Pass `flush=False` when the
		build already synced and SSH may no longer work."""
		client = AtlasClient.from_settings()
		state = client.get_vm(machine.vm_id).get("current_state")
		if state != STOPPED_STATE:
			if state != RUNNING_STATE:
				raise AtlasError(f"Cannot prepare the build machine for capture while Atlas reports {state}.")
			if flush:
				self.flush_build_machine(machine.address, machine.get_password("ssh_private_key"))
		client.set_power_state(machine.vm_id, "stop")
		deadline = time.monotonic() + STOP_TIMEOUT
		while True:
			state = client.get_vm(machine.vm_id).get("current_state")
			if state == STOPPED_STATE:
				return
			if state != RUNNING_STATE:
				raise AtlasError(f"Build machine did not stop: Atlas reports {state}.")
			if time.monotonic() >= deadline:
				raise AtlasError(
					f"Build machine did not stop within {STOP_TIMEOUT} seconds. No image was captured."
				)
			time.sleep(STOP_INTERVAL)

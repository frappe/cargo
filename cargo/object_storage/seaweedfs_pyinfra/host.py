import logging
import sys
from collections.abc import Callable
from typing import TYPE_CHECKING

from cloudtoolkit.ssh.client import private_key_file
from pyinfra.api import Config, Inventory, State
from pyinfra.api.connect import connect_all, disconnect_all
from pyinfra.api.exceptions import PyinfraError
from pyinfra.api.operations import run_ops
from pyinfra.context import ctx_host, ctx_state

if TYPE_CHECKING:
	from cargo.cargo.doctype.machine.machine import Machine


def run_stage[**P, R](machine: "Machine", stage: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
	"""Runs one stage of pyinfra operations on the machine, as root over its own key; what the
	stage returned. pyinfra's log goes to stdout, which the pipeline keeps on the task. Raises
	if a step failed that the stage did not choose to ignore."""
	log = logging.StreamHandler(sys.stdout)
	logging.getLogger("pyinfra").addHandler(log)
	logging.getLogger("pyinfra").setLevel(logging.INFO)
	try:
		with private_key_file(machine.get_password("ssh_private_key")) as key_path:
			inventory = Inventory(
				([machine.address], {}),
				override_data={
					"ssh_user": "root",
					"ssh_key": key_path,
					# As cloudtoolkit's SSHClient: trust a host on first sight, remember nothing.
					"ssh_known_hosts_file": "/dev/null",
					"ssh_strict_host_key_checking": "accept-new",
				},
			)
			state = State(inventory, Config())
			connect_all(state)
			try:
				host = inventory.get_host(machine.address)
				with ctx_state.use(state), ctx_host.use(host):
					result = stage(*args, **kwargs)
				run_ops(state)
			finally:
				disconnect_all(state)

		if state.failed_hosts:
			raise PyinfraError(f"A step failed on {machine.name}; its log is above.")
		return result
	finally:
		logging.getLogger("pyinfra").removeHandler(log)

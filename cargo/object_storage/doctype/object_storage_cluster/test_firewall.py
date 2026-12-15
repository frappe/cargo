import ipaddress
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, PropertyMock, patch

import frappe
from frappe.tests import UnitTestCase

from cargo.client_models import GATEWAY, STORAGE
from cargo.object_storage.doctype.object_storage_cluster.firewall import StorageFirewall

CARGO = "fdaa:1::4"
GATEWAY_ADDRESS = "fdaa:1::5de"
STORAGE_ADDRESSES = ("fdaa:1::7", "fdaa:1::2f")
STOPPED_STORAGE_ADDRESS = "fdaa:1::4e"


def node(role: str, address: str | None) -> Mock:
	return Mock(role=role, address=address, vm_id=f"vm-{address}")


class UnitTestStorageFirewall(UnitTestCase):
	"""Storage nodes take Garage and SSH only from the cluster's own machines and Cargo."""

	def setUp(self):
		self.gateway = node(GATEWAY, GATEWAY_ADDRESS)
		self.storage = [node(STORAGE, address) for address in STORAGE_ADDRESSES]
		self.stopped = node(STORAGE, STOPPED_STORAGE_ADDRESS)
		self.unbooted = node(STORAGE, None)
		storage_nodes = [*self.storage, self.stopped, self.unbooted]
		cluster = SimpleNamespace(
			rpc_port=3901,
			s3_port=3900,
			admin_port=3903,
			storage_nodes=storage_nodes,
			gateway_nodes=[self.gateway],
			all_nodes=[self.gateway, *storage_nodes],
		)
		self.firewall = StorageFirewall(cluster)
		self.enterContext(
			patch.object(StorageFirewall, "cargo_address", new_callable=PropertyMock, return_value=CARGO)
		)

	def rule(self, ports: str) -> dict:
		return next(rule for rule in self.firewall.inbound_rules if rule.get("ports") == ports)

	def test_garage_rpc_comes_from_every_machine_of_the_cluster(self):
		peers = [
			f"{address}/128" for address in (GATEWAY_ADDRESS, *STORAGE_ADDRESSES, STOPPED_STORAGE_ADDRESS)
		]

		self.assertEqual(self.rule("3901")["cidrs"], peers)

	def test_the_s3_and_admin_apis_come_from_the_gateways_and_cargo(self):
		for port in ("3900", "3903"):
			self.assertEqual(self.rule(port)["cidrs"], [f"{GATEWAY_ADDRESS}/128", f"{CARGO}/128"])

	def test_ssh_comes_from_cargo_only(self):
		self.assertEqual(self.rule("22")["cidrs"], [f"{CARGO}/128"])

	def test_no_port_is_open_to_a_whole_network(self):
		for rule in self.firewall.inbound_rules:
			if rule["protocol"] == "icmp":
				continue
			for cidr in rule["cidrs"]:
				self.assertEqual(ipaddress.ip_network(cidr).prefixlen, 128, rule)

	def test_every_storage_node_with_an_address_gets_the_rules(self):
		self.firewall.apply()

		for machine in (*self.storage, self.stopped):
			machine.set_firewall.assert_called_once()
		self.unbooted.set_firewall.assert_not_called()
		self.gateway.set_firewall.assert_not_called()


class UnitTestCargoAddress(UnitTestCase):
	"""Cargo names itself by the address it reaches the storage nodes from."""

	def firewall_reached_from(self, source: str) -> StorageFirewall:
		probe = MagicMock()
		probe.__enter__.return_value.getsockname.return_value = (source, 0, 0, 0)
		self.enterContext(
			patch(
				"cargo.object_storage.doctype.object_storage_cluster.firewall.socket.socket",
				return_value=probe,
			)
		)
		cluster = SimpleNamespace(storage_nodes=[node(STORAGE, STORAGE_ADDRESSES[0])])
		return StorageFirewall(cluster)

	def test_the_source_address_on_the_mesh_is_cargo(self):
		self.assertEqual(self.firewall_reached_from(CARGO).cargo_address, CARGO)

	def test_a_source_address_off_the_mesh_is_refused(self):
		with self.assertRaises(frappe.ValidationError):
			self.firewall_reached_from("fd00::1").cargo_address

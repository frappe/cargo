from __future__ import annotations

import ipaddress
import socket
import typing
from functools import cached_property

import frappe
from frappe import _

from cargo.atlas_client import ANYWHERE
from cargo.client_models import GATEWAY

if typing.TYPE_CHECKING:
	from cargo.cargo.doctype.machine.machine import FirewallRule, Machine
	from cargo.object_storage.doctype.object_storage_cluster.object_storage_cluster import (
		ObjectStorageCluster,
	)

SSH_PORT = 22
MESH_NETWORK = ipaddress.IPv6Network("fdaa::/16")
# Any port: connecting a UDP socket only picks the route and sends nothing.
ROUTE_PROBE_PORT = 9


class StorageFirewall:
	"""The Atlas firewall of a cluster's storage nodes. Garage RPC comes only from the cluster's
	machines, the S3 and admin APIs only from its gateways and Cargo, and SSH only from Cargo."""

	def __init__(self, cluster: ObjectStorageCluster) -> None:
		self.cluster = cluster

	def apply(self) -> None:
		"""Set the rules on every storage node Atlas has given an address. Setup runs this before
		any node joins, so the nodes already there admit the new one."""
		if not self.storage_nodes:
			return

		inbound = self.inbound_rules
		for machine in self.storage_nodes:
			machine.set_firewall(inbound=inbound, outbound=[{"protocol": "any", "cidrs": ANYWHERE}])

	@property
	def inbound_rules(self) -> list[FirewallRule]:
		cluster = self.cluster
		peers = [get_host_cidr(machine.address) for machine in self.addressed_nodes]
		gateways = [
			get_host_cidr(machine.address) for machine in self.addressed_nodes if machine.role == GATEWAY
		]
		cargo = get_host_cidr(self.cargo_address)
		tenant_network = str(ipaddress.IPv6Network(f"{self.cargo_address}/64", strict=False))
		return [
			{"protocol": "tcp", "ports": str(cluster.rpc_port), "cidrs": peers},
			{"protocol": "tcp", "ports": str(cluster.s3_port), "cidrs": [*gateways, cargo]},
			{"protocol": "tcp", "ports": str(cluster.admin_port), "cidrs": [*gateways, cargo]},
			{"protocol": "tcp", "ports": str(SSH_PORT), "cidrs": [cargo]},
			{"protocol": "icmp", "cidrs": [tenant_network]},
		]

	@cached_property
	def cargo_address(self) -> str:
		"""This Cargo's own mesh address: the source address of its route to a storage node."""
		with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as probe:
			probe.connect((self.storage_nodes[0].address, ROUTE_PROBE_PORT))
			address = probe.getsockname()[0]

		if ipaddress.IPv6Address(address) not in MESH_NETWORK:
			frappe.throw(
				_("Cargo reaches the storage nodes from {0}, which is not a mesh address.").format(address)
			)

		return address

	@property
	def storage_nodes(self) -> list[Machine]:
		return [machine for machine in self.cluster.storage_nodes if machine.address and machine.vm_id]

	@property
	def addressed_nodes(self) -> list[Machine]:
		"""Every machine of the cluster with an address, running or not, so a node that comes
		back is still a peer."""
		return [machine for machine in self.cluster.all_nodes if machine.address]


def get_host_cidr(address: str) -> str:
	return str(ipaddress.IPv6Network(f"{address}/128"))

# Copyright (c) 2026, Aradhya-Tripathi and contributors
# For license information, please see license.txt

from __future__ import annotations

import typing
from functools import cached_property

import frappe
from cloudtoolkit.pipeline.doctype.pipeline.decorators import flow, task
from cloudtoolkit.pipeline.doctype.pipeline.pipeline_builder import PipelineBuilder
from cloudtoolkit.ssh.client import DEFAULT_TIMEOUT_SECONDS, SSHConnectionError
from cloudtoolkit.ssh.output_log import OutputLog
from frappe import _
from frappe.utils import now_datetime

from cargo.atlas_client import base_image_id
from cargo.cargo.doctype.machine.machine import DEAD_MACHINE_STATES
from cargo.cargo.doctype.machine.machine import Machine as MachineDoc
from cargo.client_models import GATEWAY, STORAGE, NodeSpec, PlacementRule, Role
from cargo.object_storage.doctype.object_storage_cluster.firewall import StorageFirewall
from cargo.object_storage.doctype.object_storage_cluster.proxy import PROXY_SITE_NAMES, S3_SITE_NAME, Proxy
from cargo.object_storage.doctype.object_storage_cluster.setup import BACKUP_SSH_TIMEOUT, Setup
from cargo.object_storage.doctype.object_storage_cluster.utils import (
	CLUSTER_SECRETS,
	can_add_gateway_node,
	can_add_storage_node,
	can_release_machines,
	can_restore_metadata,
	can_trigger_setup,
	configure_storage_cluster_webhook,
	ensure_atlas_machines,
	ensure_no_other_active_cluster,
)
from cargo.object_storage.health import queue_cluster_metrics_exporters

if typing.TYPE_CHECKING:
	from cloudtoolkit.pipeline.doctype.pipeline.pipeline import Pipeline

	from cargo.cargo.doctype.cargo_settings.cargo_settings import CargoSettings

OBJECT_STORAGE_OS_VERSION = "24.04"
# Garage wants a 32-byte hex string for its rpc_secret, which is 64 characters of one.
SECRET_LENGTH = 64
MACHINE_STEP_TIMEOUT = 3 * DEFAULT_TIMEOUT_SECONDS
# Fetches run one machine after another: a gateway and up to four storage nodes.
FETCH_STEP_TIMEOUT = 5 * BACKUP_SSH_TIMEOUT
MIN_SCRAPE_SECONDS = 60
UNREACHABLE_NODE_WAIT_SECONDS = 15 * 60

if typing.TYPE_CHECKING:
	from cargo.cargo.doctype.machine.machine import Machine


class ObjectStorageCluster(PipelineBuilder):
	"""One Garage cluster: the machines it needs, and the secrets they run on."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from cargo.cargo.doctype.object_storage_node.object_storage_node import ObjectStorageNode

		activated_on: DF.Datetime | None
		admin_port: DF.Int
		admin_token: DF.Password | None
		auto_setup_attempts: DF.Int
		auto_spawn: DF.Check
		data_dir: DF.Data
		error: DF.LongText | None
		garage_arch: DF.Data
		garage_binary: DF.Data
		garage_version: DF.Data
		health: DF.Literal["Unknown", "Healthy", "Degraded", "Critical"]
		health_reason: DF.Data | None
		last_metadata_snapshot_at: DF.Datetime | None
		machines: DF.Table[ObjectStorageNode]
		metadata_backup_endpoint: DF.Data | None
		metadata_backup_region: DF.Data | None
		metadata_bucket_access_key: DF.Data | None
		metadata_bucket_secret_key: DF.Password | None
		metadata_dir: DF.Data
		metrics_scrape_seconds: DF.Int
		metrics_token: DF.Password | None
		replication_factor: DF.Int
		request_per_second: DF.Int
		rpc_port: DF.Int
		rpc_secret: DF.Password | None
		s3_port: DF.Int
		setup_log: DF.Code | None
		status: DF.Literal["Draft", "Setting Up", "Active", "Failed"]
	# end: auto-generated types

	@property
	def region(self) -> str:
		"""One Cargo to a region, so Cargo Settings owns it and no cluster carries its own."""
		return frappe.db.get_single_value("Cargo Settings", "region", cache=True)

	@cached_property
	def gateway_nodes(self) -> list[Machine]:
		"""Every machine that has the gateway role."""
		return [frappe.get_doc("Machine", row.machine) for row in self.machines if row.role == GATEWAY]

	@cached_property
	def storage_nodes(self) -> list[Machine]:
		"""Every machine that has the storage role."""
		return [frappe.get_doc("Machine", row.machine) for row in self.machines if row.role == STORAGE]

	@cached_property
	def all_nodes(self) -> list[Machine]:
		"""All machines in this cluster."""
		return [frappe.get_doc("Machine", row.machine) for row in self.machines]

	@property
	def running_gateways(self) -> list[Machine]:
		"""Gateways that run, in the order they were added. DNS names all of them."""
		return [gateway for gateway in self.gateway_nodes if gateway.status == "Running" and gateway.address]

	@property
	def gateway_addresses(self) -> list[str]:
		"""Where this cluster answers admin calls: every gateway that runs, tried in order."""
		addresses = [gateway.address for gateway in self.running_gateways]
		if not addresses:
			frappe.throw(_("This cluster has no running gateway to reach it at."))

		return addresses

	@cached_property
	def garage_setup(self) -> Setup:
		"""This cluster's Garage setup client"""
		return Setup(self)

	@cached_property
	def proxy(self) -> Proxy:
		return Proxy(self)

	@property
	def wildcard_domain(self) -> str:
		domain = frappe.db.get_single_value("Cargo Settings", "wildcard_domain", cache=True)
		if not domain:
			frappe.throw(_("Wildcard Domain must be set in Cargo Settings."))

		return domain

	@property
	def proxy_domains(self) -> tuple[str, ...]:
		return tuple(f"{site_name}.{self.wildcard_domain}" for site_name in PROXY_SITE_NAMES)

	@property
	def service_endpoint(self) -> str:
		"""The S3 URL users reach this cluster at, served by nginx on the gateways."""
		return f"https://{S3_SITE_NAME}.{self.wildcard_domain}"

	def validate(self) -> None:
		if self.status == "Active":
			ensure_no_other_active_cluster(self)

		ensure_atlas_machines(self)

		if self.metrics_scrape_seconds < MIN_SCRAPE_SECONDS:
			frappe.throw(
				_("Metrics Scrape Interval must be at least {0} seconds.").format(MIN_SCRAPE_SECONDS)
			)

		if self.request_per_second and self.request_per_second < 0:
			frappe.throw(_(f"Invalid request per second {self.request_per_second}"))

	def on_update(self) -> None:
		"""A new scrape interval only reaches the nodes when Vector is installed again."""
		if self.is_live and self.has_value_changed("metrics_scrape_seconds"):
			queue_cluster_metrics_exporters(self.name)

		if self.is_live and self.has_value_changed("request_per_second"):
			for machine in self.proxy.machines:
				config = self.proxy.render(machine)
				self.proxy.put_config(machine, config)

	def before_insert(self) -> None:
		if all(self.get(name) for name in CLUSTER_SECRETS):
			return

		for name in CLUSTER_SECRETS:
			if not self.get(name):
				self.update({name: frappe.generate_hash(length=SECRET_LENGTH)})

	def after_insert(self) -> None:
		"""Ensure webhook for this cluster is configured"""
		configure_storage_cluster_webhook(self)

	def add_node(self, role: Role, cpu_millicores: int, ram_gb: int, disk_gb: int) -> Machine:
		"""Ask Atlas for one machine and put it in this cluster. Throws, rolling the row back."""
		spec = NodeSpec(role=role, cpu_millicores=cpu_millicores, ram_gb=ram_gb, disk_gb=disk_gb)
		machine: Machine = MachineDoc.request(
			self,
			spec,
			base_image=base_image_id(os_version=OBJECT_STORAGE_OS_VERSION),
			zone=self.region,
			tags=self.get_node_tags(role),
			placement_rules=self.get_node_placement_rules(role),
			is_termination_protected=True,
			has_public_ipv4=role == GATEWAY,
			is_privileged=role == GATEWAY,
		)

		self.append("machines", {"machine": machine.name, "role": role})
		self.save()

		return machine

	def get_node_tags(self, role: Role) -> dict[str, str]:
		"""The Atlas tags on each node of this role in this cluster."""
		return {"cargo-storage-cluster": self.name, "role": role}

	def get_node_placement_rules(self, role: Role) -> list[PlacementRule]:
		"""Keep a new node away from the others of its role in this cluster, as Cargo Settings asks."""
		settings: CargoSettings = frappe.get_cached_doc("Cargo Settings")
		if settings.storage_node_spread == "Off":
			return []

		return [
			PlacementRule(
				resource="virtual_machine",
				operator="has_not",
				tags=self.get_node_tags(role),
				within=(settings.storage_node_spread_within or "").strip(),
			)
		]

	@frappe.whitelist()
	def add_gateway_node(self, cpu_millicores: int, ram_gb: int, disk_gb: int) -> None:
		"""Add a gateway node to this cluster. Setting up again puts it behind nginx."""
		can_add_gateway_node(self)

		self.add_node(GATEWAY, cpu_millicores=cpu_millicores, ram_gb=ram_gb, disk_gb=disk_gb)

	@frappe.whitelist()
	def add_storage_node(self, cpu_millicores: int, ram_gb: int, disk_gb: int) -> None:
		"""Add a storage node to this cluster."""
		can_add_storage_node(self)

		self.add_node(STORAGE, cpu_millicores=cpu_millicores, ram_gb=ram_gb, disk_gb=disk_gb)

	@frappe.whitelist()
	def setup(self) -> None:
		"""Set up what's not setup yet. THat's it idempotently called by the user whenever ready from desk."""
		can_trigger_setup(self)

		# Always the whole flow, even with every node joined: the proxy is re-applied on each
		# run, and a cluster is only Active once it serves.
		self.clear_logs()
		self.mark_cluster_status("Setting Up", None)
		self._setup.run_as_pipeline()

	@flow
	def _setup(self) -> None:
		self.apply_storage_firewall()
		machines_to_setup = self.discover_machines_to_setup()
		failed_storage_node_setup = []
		failed_gateway_node_setup = []
		for machine in machines_to_setup:
			machine_doc = frappe.get_doc("Machine", machine)
			was_successful = self.start_setup_on_machine(machine_doc)

			# The machines are left alone: setup is idempotent, so a retry picks up whatever
			# has not joined. Releasing them is the operator's call.
			if not was_successful and machine_doc.role == GATEWAY:
				failed_gateway_node_setup.append(machine_doc.name)

			if not was_successful and machine_doc.role == STORAGE:
				failed_storage_node_setup.append(machine_doc.name)

			if len(failed_gateway_node_setup) == len(self.gateway_nodes):
				self.mark_cluster_status(
					"Failed",
					_("Every gateway node failed to set up: {0}").format(
						", ".join(failed_gateway_node_setup)
					),
				)
				return

			if len(self.storage_nodes) - len(failed_storage_node_setup) < self.replication_factor:
				self.mark_cluster_status(
					"Failed",
					_(
						"Not enough storage nodes were setup successfully to satisfy the "
						"replication factor. Failed nodes: {0}"
					).format(", ".join(failed_storage_node_setup)),
				)
				return

		self.record_cluster_peers()
		self.apply_layout()

		if not self.verify_connected_nodes():
			return

		# The proxy last: it only routes to gateways ready to take their traffic.
		if not (self.install_proxy() and self.check_if_proxy_is_configured()):
			return

		self.mark_cluster_status("Active", None)

	@task
	def apply_storage_firewall(self) -> None:
		"""First, so the storage nodes already there admit a node that joins in this run."""
		StorageFirewall(self).apply()

	@task
	def discover_machines_to_setup(self) -> list[str]:
		"""Gateway first: every other node reaches the cluster through its admin API, so one
		set up before it has nothing to join."""
		healthy_nodes = self.garage_setup.healthy_nodes()
		machines_to_setup = [machine for machine in self.all_nodes if machine.name not in healthy_nodes]

		return [
			machine.name for machine in sorted(machines_to_setup, key=lambda machine: machine.role != GATEWAY)
		]

	@task(queue="long", timeout=MACHINE_STEP_TIMEOUT)
	def start_setup_on_machine(self, machine: Machine) -> bool:
		"""Install Garage on one machine and fold it into the cluster."""
		with OutputLog(self, "setup_log", append=True) as log:
			try:
				garage = self.garage_setup
				garage.setup_machine(garage.machine(machine.name), on_output=log.write)
			except Exception:
				frappe.log_error(
					title=f"{machine.name} failed to set up",
					message=frappe.get_traceback(with_context=True),
				)
				return False

			# Nothing hands the node a token later, so a node without one is not set up.
			try:
				garage.install_metrics_exporter(garage.machine(machine.name), on_output=log.write)
			except Exception:
				frappe.log_error(
					title=f"Could not install the metrics exporter on {machine.name}",
					message=frappe.get_traceback(with_context=True),
				)
				return False

		return True

	@task(queue="long", timeout=MACHINE_STEP_TIMEOUT)
	def install_proxy(self) -> bool:
		"""nginx on every gateway, in front of its Garage. Run on every setup, so setting up
		again is also how a failed one is retried."""
		with OutputLog(self, "setup_log", append=True) as log:
			try:
				self.proxy.install(on_output=log.write)
			except Exception:
				frappe.log_error(
					title=f"{self.name} proxy setup failed",
					message=frappe.get_traceback(with_context=True),
				)
				self.mark_cluster_status(
					"Failed",
					_(
						"Proxy (nginx) setup failed. Garage itself is up: see the Setup Log, then set up again."
					),
				)
				return False

		return True

	@task
	def check_if_proxy_is_configured(self) -> bool:
		"""Whether the cluster answers on its public domain over HTTPS."""
		if self.proxy.wait_until_serving():
			return True

		self.mark_cluster_status(
			"Failed",
			_(
				"{0} does not answer over HTTPS. Cargo pointed DNS for {1} at {2}. Set up again once it resolves."
			).format(
				self.service_endpoint,
				", ".join(self.proxy_domains),
				", ".join(gateway.public_ipv4 for gateway in self.proxy.machines),
			),
		)
		return False

	@task
	def record_cluster_peers(self) -> None:
		"""Give every node that joined the same peers, now that they all exist."""
		garage = self.garage_setup
		connected = garage.get_connected_nodes()
		if not connected.peers:
			return

		for machine in garage.machines:
			if machine["name"] in connected.machines:
				garage.record_peers(machine, connected.peers)

	@task
	def apply_layout(self) -> None:
		"""Give every node that joined its place. Part of setting up, not a step of its own:
		a joined node carries no storage role until this lands, so a cluster without it
		holds nothing."""
		self.garage_setup.apply_staged_layout()

	@task
	def verify_connected_nodes(self) -> bool:
		"""What actually joined, as Garage sees it. Health labels the rest; this only decides
		whether the cluster came up at all."""
		healthy_nodes = self.garage_setup.healthy_nodes()
		joined_storage = [node for node in self.storage_nodes if node.name in healthy_nodes]

		if len(joined_storage) < self.replication_factor:
			self.mark_cluster_status(
				"Failed",
				_("Only {0} storage nodes joined the cluster, {1} needed for a full copy.").format(
					len(joined_storage), self.replication_factor
				),
			)
			return False

		return True

	@frappe.whitelist()
	def update_dns_records(self) -> None:
		"""Point the S3 names at the gateway again."""
		self.check_permission("write")
		self.proxy.update_dns_records()

	@frappe.whitelist()
	def reveal_admin_token(self) -> str:
		"""The garage admin token"""
		frappe.only_for("System Manager")

		return self.get_password("admin_token")

	@frappe.whitelist()
	def release_machines(self, machines: list[str]) -> None:
		"""Hand the named machines back to Atlas and drop them from this cluster. A machine that
		joined Garage is drained first, so its data reaches the other nodes before it goes."""
		joined_machines = can_release_machines(self, machines)
		self.remove_gateways_from_dns(machines)

		unjoined_machines = []
		for name in machines:
			if name not in joined_machines:
				unjoined_machines.append(name)

		if unjoined_machines:
			self.terminate_machines(unjoined_machines)

		if joined_machines:
			self._drain_and_release.run_as_pipeline(joined_machines)

	def remove_gateways_from_dns(self, machines: list[str]) -> None:
		"""Take released gateways out of DNS before they drain, so traffic leaves them first."""
		if not self.is_live or not any(gateway.name in machines for gateway in self.gateway_nodes):
			return

		staying = [gateway for gateway in self.proxy.machines if gateway.name not in machines]
		if not staying:
			frappe.throw(_("No running gateway would stay in DNS. Start one before releasing these."))

		self.proxy.publish_dns(staying, self.proxy_domains)

	@flow
	def _drain_and_release(self, machines: list[str]) -> None:
		self.remove_from_layout(machines)
		self.wait_for_drain()
		self.terminate_machines(machines)

	@task(queue="short")
	def remove_from_layout(self, machines: list[str]) -> None:
		self.garage_setup.remove_machines_from_layout(machines)

	@task(queue="short")
	def wait_for_drain(self) -> None:
		"""Wait for Garage to move the metadata, then the blocks, off the removed nodes. A
		deferred task is run again about once a minute."""
		garage = self.garage_setup
		if garage.is_draining():
			# A removed node that died during the drain cannot hand anything over.
			garage.skip_dead_nodes_left_out_of_layout()
			self.defer_current_task(_("Garage is still moving metadata off the removed nodes."))
			return

		nodes_moving_blocks = garage.get_nodes_moving_blocks()
		if nodes_moving_blocks:
			self.defer_current_task(
				_("Garage is still moving blocks on nodes {0}. See `garage worker list`.").format(
					", ".join(nodes_moving_blocks)
				)
			)

	@task(queue="short")
	def terminate_machines(self, machines: list[str]) -> None:
		"""Terminate the machines at Atlas and drop their rows. Releasing is the one deliberate
		way out, so it lifts their termination protection. A machine Atlas refuses to
		terminate keeps its row."""
		failed_terminations = []
		for name in machines:
			machine_doc: Machine = frappe.get_doc("Machine", name)
			terminated = machine_doc.terminate(release_protection=True)
			if not terminated:
				failed_terminations.append(name)

		kept_rows = []
		for row in self.machines:
			if row.machine not in machines or row.machine in failed_terminations:
				kept_rows.append(row)

		self.machines = kept_rows
		self.save()

	@frappe.whitelist()
	def restore_metadata_snapshot(self, snapshot: str, machine: str) -> None:
		"""Roll one machine's metadata back to a snapshot Garage took. It catches up from its
		peers."""
		machines = can_restore_metadata(self, snapshot, machine)
		self._restore_metadata.run_as_pipeline(snapshot, machines)

	@flow
	def _restore_metadata(self, snapshot: str, machines: list[str]) -> None:
		self.fetch_metadata_snapshots(snapshot, machines)
		self.stop_garage_on_machines(machines)
		self.swap_in_metadata_snapshot(snapshot, machines)
		self.repair_metadata_tables(machines)

	@task(queue="long", timeout=FETCH_STEP_TIMEOUT)
	def fetch_metadata_snapshots(self, snapshot: str, machines: list[str]) -> None:
		"""Before anything stops, so a missing backup leaves every node serving."""
		garage = self.garage_setup
		with OutputLog(self, "setup_log", append=True) as log:
			for name in machines:
				log.write(f"\n=== fetching snapshot {snapshot} for {name} ===\n")
				garage.fetch_metadata_snapshot(garage.machine(name), snapshot, on_output=log.write)

	@task(queue="long", timeout=MACHINE_STEP_TIMEOUT)
	def stop_garage_on_machines(self, machines: list[str]) -> None:
		with OutputLog(self, "setup_log", append=True) as log:
			garage = self.garage_setup
			for name in machines:
				log.write(f"\n=== stopping Garage on {name} ===\n")
				garage.stop_garage(garage.machine(name), on_output=log.write)

	@task(queue="long", timeout=MACHINE_STEP_TIMEOUT)
	def swap_in_metadata_snapshot(self, snapshot: str, machines: list[str]) -> None:
		with OutputLog(self, "setup_log", append=True) as log:
			garage = self.garage_setup
			for name in machines:
				log.write(f"\n=== restoring {name} to snapshot {snapshot} ===\n")
				garage.restore_metadata(garage.machine(name), snapshot, on_output=log.write)

	@task(queue="long", timeout=MACHINE_STEP_TIMEOUT)
	def repair_metadata_tables(self, machines: list[str]) -> None:
		"""Only once every node is back: a node that restarts serves before its peers reconnect,
		and a repair started then has nothing to sync from."""
		garage = self.garage_setup
		running = set(garage.get_running_node_ids())
		if any(node_id not in running for node_id, _ in garage.get_layout_nodes()):
			self.defer_current_task(_("Waiting for every node to reconnect before repairing tables."))
			return

		with OutputLog(self, "setup_log", append=True) as log:
			for name in machines:
				log.write(f"\n=== repairing tables on {name} ===\n")
				garage.repair_tables(garage.machine(name), on_output=log.write)

	def on_pipeline_failure(self, pipeline: Pipeline) -> None:
		"""A failed growth is not retried, and Garage keeps the old capacities until it is fixed.
		A failed restore stops where it failed, with every swapped database kept beside it."""
		if pipeline.main_method_name == "_grow_storage_disks":
			frappe.log_error(
				f"Storage disk growth failed on {self.name}",
				message=f"Fix the cause; the next scheduled check grows the disks again.\n\n{pipeline.pipeline_traceback}",
				reference_doctype=pipeline.doctype,
				reference_name=pipeline.name,
			)

		if pipeline.main_method_name == "_restore_metadata":
			frappe.log_error(
				f"Metadata restore failed on {self.name}",
				message=(
					"A machine whose database was swapped keeps the old one as db.lmdb.bak-<time> in "
					f"its metadata directory. See the Setup Log.\n\n{pipeline.pipeline_traceback}"
				),
				reference_doctype=pipeline.doctype,
				reference_name=pipeline.name,
			)

	@flow
	def _grow_storage_disks(self, disk_gb: int) -> None:
		self.request_disk_growth(disk_gb)
		self.wait_for_disk_growth(disk_gb)
		self.grow_storage_filesystems()
		self.apply_storage_capacities()

	@task(queue="short")
	def request_disk_growth(self, disk_gb: int) -> None:
		"""Ask Atlas for the larger disk on every storage node still short of it. One refusal
		does not stop the rest: capacity is the smallest disk, so each node must be asked."""
		refused = []
		for machine in self.storage_nodes:
			if machine.status != "Running" or machine.disk_size_gb >= disk_gb:
				continue
			try:
				machine.grow_disk(disk_gb)
			except frappe.ValidationError as exception:
				refused.append(f"{machine.name}: {exception}")

		if refused:
			frappe.throw("\n".join(refused))

	@task(queue="short")
	def wait_for_disk_growth(self, disk_gb: int) -> None:
		"""Atlas grows a disk after it answers. Read each node now rather than wait for the sync."""
		short = []
		for machine in self.storage_nodes:
			if machine.status != "Running":
				continue
			machine.sync()
			if machine.disk_size_gb < disk_gb:
				short.append(machine.name)

		if short:
			self.defer_current_task(
				_("Atlas has not grown the disks of {0} to {1} GB yet.").format(", ".join(short), disk_gb)
			)

	@task(queue="long", timeout=MACHINE_STEP_TIMEOUT)
	def grow_storage_filesystems(self) -> None:
		"""Atlas has grown the disks already, so a node still booting is waited for, not failed.
		Growing again is a no-op, so every node is retried."""
		garage = self.garage_setup
		unreachable = []
		for machine in garage.machines:
			if machine["role"] != STORAGE:
				continue
			try:
				garage.grow_filesystem(machine)
			except SSHConnectionError:
				unreachable.append(machine["name"])

		if unreachable:
			self.wait(
				_("Waiting for {0} to accept SSH to grow their filesystems.").format(", ".join(unreachable)),
				for_=UNREACHABLE_NODE_WAIT_SECONDS,
			)

	@task(queue="short")
	def apply_storage_capacities(self) -> None:
		"""Garage weighs a node by the capacity in its layout, which still names the old disk."""
		garage = self.garage_setup
		if garage.stage_storage_capacities():
			garage.apply_layout(garage.layout_version() + 1)

	def sync_machines(self) -> None:
		"""What this cluster's machines changing status means for it. `sync_all_machines`
		calls this once one changes. A stopped node is not dead: the health refresh reports it."""
		# A cluster being built has promised nothing yet!
		if not self.is_live:
			return

		# Every gateway dead? One dead gateway is Degraded, which the health check reports.
		dead_gateways = [gateway for gateway in self.gateway_nodes if gateway.status in DEAD_MACHINE_STATES]
		if len(dead_gateways) == len(self.gateway_nodes):
			self.mark_cluster_status("Failed", _("Every gateway machine is dead."))
			return

		# Machines less than the replication factor are dead?
		if (
			len([node for node in self.storage_nodes if node.status not in DEAD_MACHINE_STATES])
			< self.replication_factor
		):
			self.mark_cluster_status(
				"Failed", _("Not enough storage nodes are alive to satisfy the replication factor.")
			)
			return

		# We will publish the dns routes incase of dead machines.
		if dead_gateways:
			self.proxy.publish_dns(self.proxy.machines, self.proxy_domains)

	@property
	def is_live(self) -> bool:
		"""A cluster that has served once. Past that, losing a machine is a real failure."""
		return bool(self.activated_on)

	def mark_cluster_status(self, status: str, reason: str | None = None) -> None:
		"""Mark the cluster's status and reason."""
		if status == "Active":
			if not self.activated_on:
				self.activated_on = now_datetime()

			# A cluster that served is worth automatic setup again if it later fails.
			self.auto_setup_attempts = 0

		self.status = status
		self.error = reason
		self.save()

	def clear_logs(self):
		self.setup_log = None

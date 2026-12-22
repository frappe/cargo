# Copyright (c) 2026, Aradhya-Tripathi and contributors
# For license information, please see license.txt

import math
import re
from typing import TYPE_CHECKING

import frappe
from cloudtoolkit.pipeline.doctype.pipeline.decorators import flow, task
from cloudtoolkit.pipeline.doctype.pipeline.pipeline_builder import PipelineBuilder
from frappe import _
from frappe.utils import cint, flt

from cargo.atlas_client import host_port
from cargo.issuer import generate_machine_token
from cargo.object_storage.doctype.object_storage_cluster.proxy import S3_SITE_NAME, Proxy
from cargo.object_storage.seaweedfs_pyinfra import stages
from cargo.object_storage.seaweedfs_pyinfra.host import run_stage

if TYPE_CHECKING:
	from cargo.cargo.doctype.cargo_settings.cargo_settings import CargoSettings
	from cargo.object_storage.doctype.seaweedfs_cluster_service.seaweedfs_cluster_service import (
		SeaweedFSClusterService,
	)
	from cargo.tls.doctype.service_certificate.service_certificate import ServiceCertificate


REPLICATION_PATTERN = re.compile(r"^\d{3}$")

# Erasure coding splits a volume into 10 data and 4 parity shards and can rebuild from any 10.
ERASURE_CODING_SHARDS = 14
ERASURE_CODING_PARITY_SHARDS = 4

# The SeaweedFS scripts and templates, relative to the cargo app.
CONF = "object_storage/conf/seaweedfs"
STAGE_TIMEOUT_SECONDS = 20 * 60
# Adding a machine starts its setup at once; this is how long it waits for the key to be added.
SSH_WAIT_SECONDS = 24 * 60 * 60

# Galera's group port, which the arbitrator listens on too.
GALERA_PORT = 4567

SERVICE_PORTS = {
	"master": 9333,
	"filer": 8888,
	"s3": 8333,
	"volume": 8080,
	"mariadb": 3306,
	"admin": 23646,
	"worker": None,
	"arbitrator": GALERA_PORT,
	"nginx": 443,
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
		status: DF.Literal["Draft", "Setting Up", "Active", "Broken"]
		uploads_frozen: DF.Check
		uploads_on_hdd: DF.Check
	# end: auto-generated types

	def validate(self) -> None:
		self.validate_replication()
		self.validate_machines()
		self.validate_services()

	def on_update(self) -> None:
		"""The admin only takes its maintenance script over its API, so a saved change is pushed to it."""
		before = self.get_doc_before_save()
		if self.status != "Active" or not before:
			return

		if (before.admin_script, before.maintenance_interval_minutes) != (
			self.admin_script,
			self.maintenance_interval_minutes,
		):
			self._apply_maintenance_settings.run_as_pipeline()

	def before_insert(self) -> None:
		for fieldname in (
			"mariadb_password",
			"admin_password",
			"s3_secret_key",
		):
			if not self.get(fieldname):
				self.set(fieldname, frappe.generate_hash(length=32))

		if not self.s3_access_key:
			self.s3_access_key = frappe.generate_hash(length=20).upper()

	@property
	def minimum_machines_per_service(self) -> dict[str, int]:
		"""Fewest machines each service runs on in an Active cluster, from Cargo Settings."""
		settings: CargoSettings = frappe.get_cached_doc("Cargo Settings")
		return {
			"master": settings.minimum_master_machines,
			"filer": settings.minimum_filer_machines,
			"s3": settings.minimum_s3_machines,
			"mariadb": settings.minimum_mariadb_machines,
			"volume": settings.minimum_volume_machines,
			"admin": settings.minimum_admin_machines,
			"worker": settings.minimum_worker_machines,
		}

	def get_default_services(self, disk_type: str) -> list[str]:
		"""ssd machines serve and hold the metadata, hdd machines hold the bulk. Machines also run a
		master, and hdd machines a worker, until Cargo Settings' minimums are met; the first ssd runs
		the admin and the first hdd the Galera arbitrator. Once the cluster is Active its core is
		fixed, so a machine only adds storage."""
		count = {"master": 0, "admin": 0, "worker": 0, "arbitrator": 0}
		for service in self.services:
			if service.service in count:
				count[service.service] += 1

		minimum = self.minimum_machines_per_service
		if self.status == "Active":
			services = ["volume"]
			if disk_type == "hdd" and count["worker"] < minimum["worker"]:
				services.append("worker")
			return services

		# Default services on a machine based on it's disk type.
		services = ["filer", "s3", "nginx", "mariadb", "volume"] if disk_type == "ssd" else ["volume"]
		# Additional services we are running based on the disk type and minimum service count.
		if count["master"] < minimum["master"]:
			services.append("master")
		if disk_type == "ssd" and not count["admin"]:
			services.append("admin")
		if disk_type == "hdd" and count["worker"] < minimum["worker"]:
			services.append("worker")
		if disk_type == "hdd" and not count["arbitrator"]:
			services.append("arbitrator")
		return services

	@frappe.whitelist()
	def add_machine(
		self, address: str, disk_type: str, disk_size_gb: int, volume_directories: str | None = None
	) -> dict[str, str]:
		"""Record a host we already run and give it the services its disk type calls for. Nothing
		is provisioned. A Draft cluster's machines wait for Set Up Cluster; an Active cluster's start
		setting up at once, and their setup waits until the host accepts Cargo's key."""
		if self.status not in ("Draft", "Active"):
			frappe.throw(_("Machines can only be added to a Draft or Active cluster."))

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
					"port": SERVICE_PORTS.get(service),
					"directory": volume_directories if service == "volume" else None,
				},
			)
		self.save()
		if self.status == "Active":
			self._set_up_machine.run_as_pipeline(machine.name)

		return {"machine": machine.name, "ssh_public_key": machine.ssh_public_key}

	@frappe.whitelist()
	def set_up_cluster(self) -> None:
		"""Sets up every machine at once. Each one is written knowing the whole core, so masters
		start with all their peers and no machine's lists change afterwards. Running it again while
		Setting Up retries every machine; setup only changes what differs."""
		if self.status not in ("Draft", "Setting Up"):
			frappe.throw(_("Only a Draft cluster can be set up."))
		if not self.machines:
			frappe.throw(_("Add the cluster's machines before setting it up."))

		running_setup = self.get_running_setup()
		if running_setup:
			frappe.throw(_("Wait for the setup in {0} to finish.").format(running_setup))

		self.status = "Setting Up"
		for row in self.machines:
			row.is_set_up = 0
		self.save()
		for row in self.machines:
			self._set_up_machine.run_as_pipeline(row.machine)

	@flow
	def _set_up_machine(self, machine: str) -> None:
		self.wait_for_ssh(machine)
		weed_changed = self.install_seaweedfs(machine)
		self.install_vector(machine)
		self.set_up_mariadb(machine)
		self.set_up_nginx(machine)
		self.start_services(machine, weed_changed)
		self.configure_admin(machine)
		self.finish_setup(machine)

	@flow
	def _apply_maintenance_settings(self) -> None:
		for row in self.services:
			if row.service == "admin":
				self.configure_admin(row.machine)

	@frappe.whitelist()
	def redirect_uploads_to_hdd(self, machine: str) -> None:
		"""While an ssd machine is down its copies can't be written, so new uploads go to hdd. Runs
		on `machine`, any machine still up; nothing restarts."""
		if self.status != "Active":
			frappe.throw(_("Only an Active cluster's uploads can be redirected."))
		if self.uploads_on_hdd:
			frappe.throw(_("Uploads already go to hdd."))
		if not any(row.machine == machine for row in self.machines):
			frappe.throw(_("{0} is not a machine of this cluster.").format(machine))

		self._redirect_uploads_to_hdd.run_as_pipeline(machine)

	@frappe.whitelist()
	def restore_uploads_to_ssd(self, machine: str) -> None:
		"""Once the ssd machine is back, new uploads go to ssd again. What was uploaded meanwhile
		stays on hdd with hdd replication."""
		if not self.uploads_on_hdd:
			frappe.throw(_("Uploads already go to ssd."))
		if self.uploads_frozen:
			frappe.throw(_("Unfreeze uploads first: restoring drops the whole bucket rule, freeze included."))
		if not any(row.machine == machine for row in self.machines):
			frappe.throw(_("{0} is not a machine of this cluster.").format(machine))

		self._restore_uploads_to_ssd.run_as_pipeline(machine)

	@frappe.whitelist()
	def freeze_uploads(self, machine: str) -> None:
		"""Refuses every new upload, wherever it would go; reads and deletes go on."""
		if self.status != "Active":
			frappe.throw(_("Only an Active cluster's uploads can be frozen."))
		if self.uploads_frozen:
			frappe.throw(_("Uploads are already frozen."))
		if not any(row.machine == machine for row in self.machines):
			frappe.throw(_("{0} is not a machine of this cluster.").format(machine))

		self._freeze_uploads.run_as_pipeline(machine)

	@frappe.whitelist()
	def unfreeze_uploads(self, machine: str) -> None:
		"""Lets uploads in again, to hdd if they were redirected there."""
		if not self.uploads_frozen:
			frappe.throw(_("Uploads are not frozen."))
		if not any(row.machine == machine for row in self.machines):
			frappe.throw(_("{0} is not a machine of this cluster.").format(machine))

		self._unfreeze_uploads.run_as_pipeline(machine)

	@flow
	def _redirect_uploads_to_hdd(self, machine: str) -> None:
		self.send_uploads_to_hdd(machine)

	@flow
	def _restore_uploads_to_ssd(self, machine: str) -> None:
		self.send_uploads_to_ssd(machine)

	@task(queue="long", timeout=STAGE_TIMEOUT_SECONDS)
	def send_uploads_to_hdd(self, machine: str) -> None:
		run_stage(
			frappe.get_doc("Machine", machine),
			stages.redirect_uploads_to_hdd,
			self.get_endpoints("master"),
			self.hdd_replication,
		)
		frappe.db.set_value(self.doctype, self.name, "uploads_on_hdd", 1)

	@task(queue="long", timeout=STAGE_TIMEOUT_SECONDS)
	def send_uploads_to_ssd(self, machine: str) -> None:
		run_stage(
			frappe.get_doc("Machine", machine), stages.restore_uploads_to_ssd, self.get_endpoints("master")
		)
		frappe.db.set_value(self.doctype, self.name, "uploads_on_hdd", 0)

	@flow
	def _freeze_uploads(self, machine: str) -> None:
		self.stop_uploads(machine)

	@flow
	def _unfreeze_uploads(self, machine: str) -> None:
		self.start_uploads(machine)

	@task(queue="long", timeout=STAGE_TIMEOUT_SECONDS)
	def stop_uploads(self, machine: str) -> None:
		run_stage(frappe.get_doc("Machine", machine), stages.freeze_uploads, self.get_endpoints("master"))
		frappe.db.set_value(self.doctype, self.name, "uploads_frozen", 1)

	@task(queue="long", timeout=STAGE_TIMEOUT_SECONDS)
	def start_uploads(self, machine: str) -> None:
		run_stage(frappe.get_doc("Machine", machine), stages.unfreeze_uploads, self.get_endpoints("master"))
		frappe.db.set_value(self.doctype, self.name, "uploads_frozen", 0)

	def get_running_setup(self) -> str | None:
		"""The machine setup pipeline still queued or running, if any."""
		pipelines = frappe.get_all(
			"Pipeline",
			filters={
				"linked_doctype": self.doctype,
				"linked_docname": self.name,
				"main_method_name": "_set_up_machine",
				"status": ("in", ["Queued", "Running"]),
			},
			pluck="name",
			limit=1,
		)
		return pipelines[0] if pipelines else None

	@task
	def wait_for_ssh(self, machine: str) -> None:
		"""A host only accepts Cargo once its key is in authorized_keys, which is done by hand."""
		machine_doc = frappe.get_doc("Machine", machine)
		try:
			machine_doc.ssh_client.run("true", timeout_seconds=15)
		except Exception:
			self.wait(_("Waiting for {0} to accept Cargo's SSH key.").format(machine), for_=SSH_WAIT_SECONDS)
			return
		if machine_doc.status != "Running":
			machine_doc.record("Running")

	def has_service(self, machine: str, service: str) -> bool:
		return any(row.machine == machine and row.service == service for row in self.services)

	@task(queue="long", timeout=STAGE_TIMEOUT_SECONDS)
	def install_seaweedfs(self, machine: str) -> bool:
		"""Whether `weed` changed, so the services restart onto it."""
		link = run_stage(frappe.get_doc("Machine", machine), stages.install_seaweedfs, self.seaweedfs_version)
		return link.did_change()

	@task(queue="long", timeout=STAGE_TIMEOUT_SECONDS)
	def install_vector(self, machine: str) -> None:
		machine_doc = frappe.get_doc("Machine", machine)
		machine_token = generate_machine_token(machine)
		settings: CargoSettings = frappe.get_cached_doc("Cargo Settings")
		datum_endpoint = frappe.get_single("Datum Server").service_endpoint
		run_stage(
			machine_doc,
			stages.install_vector,
			machine_token,
			settings.cargo_url,
			datum_endpoint,
		)

	@task(queue="long", timeout=STAGE_TIMEOUT_SECONDS)
	def set_up_mariadb(self, machine: str) -> None:
		"""The first MariaDB machine starts the Galera cluster and the others join it once it runs.
		The arbitrator only needs its package here; its unit starts with the other services."""
		if self.has_service(machine, "arbitrator"):
			run_stage(frappe.get_doc("Machine", machine), stages.install_arbitrator)

		if not self.has_service(machine, "mariadb"):
			return

		mariadb = next(row for row in self.get_machine_services(machine) if row.service == "mariadb")
		bootstrap_machine = self.galera_bootstrap_machine
		if machine == bootstrap_machine:
			run_stage(
				frappe.get_doc("Machine", machine),
				stages.start_galera_cluster,
				mariadb,
				self.get_password("mariadb_password"),
			)
			return

		bootstrap_status = frappe.db.get_value(
			"SeaweedFS Cluster Service",
			{"parent": self.name, "machine": bootstrap_machine, "service": "mariadb"},
			"status",
		)
		if bootstrap_status != "Active":
			self.wait(
				_("Waiting for {0} to start the Galera cluster.").format(bootstrap_machine),
				for_=SSH_WAIT_SECONDS,
			)

		run_stage(frappe.get_doc("Machine", machine), stages.join_galera_cluster, mariadb)

	@task(queue="long", timeout=STAGE_TIMEOUT_SECONDS)
	def set_up_nginx(self, machine: str) -> None:
		"""nginx serves the cluster's S3 on s3-svc, with the certificate the Garage gateways use for
		it; its config goes out with the other services."""
		if not self.has_service(machine, "nginx"):
			return

		if frappe.db.get_value("Service Certificate", Proxy.name, "status") != "Active":
			frappe.throw(_("nginx needs the Active {0} certificate.").format(Proxy.name))

		certificate = frappe.get_doc("Service Certificate", Proxy.name)
		run_stage(
			frappe.get_doc("Machine", machine),
			stages.install_nginx,
			certificate.certificate,
			certificate.get_password("private_key"),
		)

	def on_certificate_renewal(self, certificate: ServiceCertificate) -> None:
		"""Update the certificate on every nginx machine in this cluster."""
		failures = []
		for service in self.services:
			if service.service == "nginx":
				try:
					run_stage(
						frappe.get_doc("Machine", service.machine),
						stages.install_nginx,
						certificate.certificate,
						certificate.get_password("private_key"),
					)
				except Exception as exception:
					failures.append(exception)

		if failures:
			raise RuntimeError("The SeaweedFS certificate deployment failed.") from failures[0]

	@task(queue="long", timeout=STAGE_TIMEOUT_SECONDS)
	def start_services(self, machine: str, weed_changed: bool) -> None:
		"""Records whether each unit started and fails on any that did not."""
		services = self.get_machine_services(machine)
		started = run_stage(frappe.get_doc("Machine", machine), stages.start_services, services, weed_changed)

		failed_units = []
		for service in services:
			has_started = started[service.unit].did_succeed()
			frappe.db.set_value(
				service.doctype, service.name, "status", "Active" if has_started else "Failed"
			)
			if not has_started:
				failed_units.append(service.unit)

		if failed_units:
			frappe.throw(_("Could not start {0} on {1}.").format(", ".join(failed_units), machine))

	@task(queue="long", timeout=STAGE_TIMEOUT_SECONDS)
	def configure_admin(self, machine: str) -> None:
		for service in self.get_machine_services(machine):
			if service.service == "admin":
				run_stage(frappe.get_doc("Machine", machine), stages.configure_admin, service)

	@task
	def finish_setup(self, machine: str) -> None:
		"""Marks the machine set up; the last machine to finish makes the cluster Active."""
		# Locks the cluster, so two machines finishing together each see the other's mark.
		status = frappe.db.get_value(self.doctype, self.name, "status", for_update=True)
		row = next(row for row in self.machines if row.machine == machine)
		frappe.db.set_value(row.doctype, row.name, "is_set_up", 1)
		if status != "Setting Up":
			return

		marks = frappe.get_all("SeaweedFS Cluster Machine", filters={"parent": self.name}, pluck="is_set_up")
		if all(marks):
			frappe.db.set_value(self.doctype, self.name, "status", "Active")

	def get_machine_services(self, machine: str) -> list["SeaweedFSClusterService"]:
		services = []
		for service in self.services:
			if service.machine == machine:
				services.append(service)

		return services

	def get_endpoints(self, service: str, port: int | None = None) -> str:
		"""host:port of every row running the service, comma separated; `port` instead of each
		row's own, for a service's second port."""
		rows = [row for row in self.services if row.service == service]
		addresses = dict(
			frappe.get_all(
				"Machine",
				filters={"name": ("in", [row.machine for row in rows])},
				fields=["name", "address"],
				as_list=True,
			)
		)
		return ",".join(host_port(addresses[row.machine], port or row.port) for row in rows)

	@property
	def s3_domain(self) -> str:
		"""The S3 name the cluster serves, which it takes over from Garage."""
		domain = frappe.db.get_single_value("Cargo Settings", "wildcard_domain", cache=True)
		if not domain:
			frappe.throw(_("Wildcard Domain must be set in Cargo Settings."))

		return f"{S3_SITE_NAME}.{domain}"

	@property
	def galera_nodes(self) -> str:
		"""Every Galera member at its group port: the MariaDB machines and the arbitrator."""
		members = [self.get_endpoints("mariadb", GALERA_PORT), self.get_endpoints("arbitrator")]
		return ",".join(member for member in members if member)

	@property
	def galera_bootstrap_machine(self) -> str | None:
		"""The first MariaDB machine, which starts the Galera cluster when it is set up."""
		for row in self.services:
			if row.service == "mariadb":
				return row.machine
		return None

	@property
	def admin_script(self) -> str:
		"""The admin server's maintenance script, rendered from the cluster's knobs."""
		# nosemgrep: frappe-ssti -- a fixed template shipped with the app.
		return frappe.render_template(
			f"cargo/{CONF}/admin_script.weed",
			{
				"move_to_hdd": self.move_to_hdd,
				"move_full_percent": f"{flt(self.move_full_percent):g}",
				"move_quiet_for": cint(self.move_quiet_for),
				"hdd_replication": self.hdd_replication,
				"hdd_erasure_coding": self.hdd_erasure_coding,
				"encode_full_percent": f"{flt(self.encode_full_percent):g}",
				"encode_quiet_for": cint(self.encode_quiet_for),
			},
			is_path=True,
		)

	def validate_replication(self) -> None:
		"""Copies go to other servers only: machines carry no rack or data centre to spread across."""
		for fieldname in ("ssd_replication", "hdd_replication"):
			replication = self.get(fieldname) or ""
			if not REPLICATION_PATTERN.match(replication):
				frappe.throw(
					_("{0} must be three digits, like 001.").format(_(self.meta.get_label(fieldname)))
				)

			if replication[:2] != "00":
				frappe.throw(
					_("{0} can only copy to other servers, like 001 or 002.").format(
						_(self.meta.get_label(fieldname))
					)
				)

	def validate_machines(self) -> None:
		machines = [row.machine for row in self.machines]
		duplicates = {machine for machine in machines if machines.count(machine) > 1}
		if duplicates:
			frappe.throw(_("Machines are listed more than once: {0}").format(", ".join(sorted(duplicates))))

	def validate_services(self) -> None:
		machines = {row.machine for row in self.machines}
		listed = set()
		for row in self.services:
			if row.machine not in machines:
				frappe.throw(_("Row {0}: {1} is not a machine of this cluster.").format(row.idx, row.machine))

			if (row.machine, row.service) in listed:
				frappe.throw(
					_("Row {0}: {1} is already listed on {2}.").format(row.idx, row.service, row.machine)
				)
			listed.add((row.machine, row.service))

			if row.service == "filer" and not self.has_service(row.machine, "mariadb"):
				frappe.throw(_("Row {0}: a filer needs MariaDB on {1}.").format(row.idx, row.machine))

			if row.service == "nginx" and not self.has_service(row.machine, "s3"):
				frappe.throw(_("Row {0}: nginx needs the S3 gateway on {1}.").format(row.idx, row.machine))

			if row.service != "worker" and not row.port:
				frappe.throw(_("Row {0}: {1} needs the port it listens on.").format(row.idx, row.service))


def copies(replication: str) -> int:
	"""Replication xyz keeps the original plus x + y + z copies."""
	return 1 + sum(int(digit) for digit in replication)

# Copyright (c) 2026, Aradhya-Tripathi and Contributors
# See license.txt

import json
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from cloudtoolkit.pipeline.doctype.pipeline.decorators import BoundFlow
from cloudtoolkit.pipeline.doctype.pipeline.pipeline_builder import PipelineBuilder
from cloudtoolkit.ssh.client import SSHClient, SSHResult
from frappe.tests import IntegrationTestCase

from cargo.object_storage.doctype.seaweedfs_cluster import seaweedfs_cluster
from cargo.object_storage.seaweedfs_pyinfra import stages
from cargo.testing import use_test_settings


def render_unit(service) -> str:
	return frappe.render_template(
		f"cargo/{seaweedfs_cluster.CONF}/units/{service.service}.service", service.get_context(), is_path=True
	)


class IntegrationTestSeaweedFSCluster(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		use_test_settings()
		self.cluster = frappe.get_doc({"doctype": "SeaweedFS Cluster"}).insert()
		self.ssd = self.add_machine("ssd")
		self.hdd = self.add_machine("hdd")

	def add_machine(self, disk_type: str) -> str:
		machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"provider": "Generic",
				"reference_doctype": self.cluster.doctype,
				"reference_name": self.cluster.name,
				"role": disk_type,
				"disk_size_gb": 2000,
				"address": "10.0.0.1",
			}
		).insert()
		self.cluster.append("machines", {"machine": machine.name, "disk_type": disk_type})
		return machine.name

	def add_service(self, machine: str, service: str, port: int = 8080):
		self.cluster.append("services", {"machine": machine, "service": service, "port": port})

	def test_a_layout_of_ssd_and_hdd_services_saves(self):
		self.add_service(self.ssd, "master", 9333)
		self.add_service(self.ssd, "filer", 8888)
		self.add_service(self.ssd, "mariadb", 3306)
		self.add_service(self.hdd, "volume", 8080)
		self.cluster.save()

		services = {(row.machine, row.service) for row in self.cluster.reload().services}
		self.assertEqual(
			services,
			{(self.ssd, "master"), (self.ssd, "filer"), (self.ssd, "mariadb"), (self.hdd, "volume")},
		)
		self.assertTrue(all(row.status == "Unknown" for row in self.cluster.services))

	def test_replication_defaults_to_two_copies_with_hdd_erasure_coding(self):
		self.assertEqual(self.cluster.ssd_replication, "001")
		self.assertEqual(self.cluster.hdd_replication, "001")
		self.assertTrue(self.cluster.hdd_erasure_coding)

	def test_a_replication_that_is_not_three_digits_is_refused(self):
		self.cluster.ssd_replication = "two"

		with self.assertRaisesRegex(frappe.ValidationError, "SSD Replication"):
			self.cluster.save()

	def test_a_machine_listed_twice_is_refused(self):
		self.cluster.append("machines", {"machine": self.ssd, "disk_type": "ssd"})

		with self.assertRaisesRegex(frappe.ValidationError, self.ssd):
			self.cluster.save()

	def test_a_service_on_a_machine_outside_the_cluster_is_refused(self):
		outsider = self.add_machine("ssd")
		self.cluster.machines.pop()
		self.add_service(outsider, "master")

		with self.assertRaisesRegex(frappe.ValidationError, "not a machine of this cluster"):
			self.cluster.save()

	def test_the_same_unit_twice_on_one_machine_is_refused(self):
		self.add_service(self.hdd, "volume")
		self.add_service(self.hdd, "volume")

		with self.assertRaisesRegex(frappe.ValidationError, "already listed"):
			self.cluster.save()

	def test_the_same_unit_on_two_machines_saves(self):
		self.add_service(self.ssd, "s3", 8333)
		self.add_service(self.hdd, "s3", 8333)

		self.cluster.save()

	def add_highly_available_layout(self):
		ssd = self.add_machine("ssd")
		self.hdds = [self.hdd] + [self.add_machine("hdd") for _ in range(3)]
		for machine in (self.ssd, ssd):
			self.add_service(machine, "master", 9333)
			self.add_service(machine, "filer", 8888)
			self.add_service(machine, "s3", 8333)
			self.add_service(machine, "nginx", 443)
			self.add_service(machine, "mariadb", 3306)
		self.add_service(self.ssd, "admin", 23646)
		self.add_service(self.hdd, "master", 9333)
		self.add_service(self.hdd, "arbitrator", 4567)
		for machine in self.hdds:
			self.add_service(machine, "volume", 8080)
		for machine in self.hdds[:2]:
			self.add_service(machine, "worker")
		self.ssds = [self.ssd, ssd]

	def test_an_active_cluster_that_survives_losing_a_machine_saves(self):
		self.add_highly_available_layout()
		self.cluster.status = "Active"

		self.cluster.save()

	def test_a_draft_cluster_can_be_built_one_service_at_a_time(self):
		self.add_service(self.ssd, "master", 9333)

		self.cluster.save()

	def without_volume_on(self, machine: str) -> None:
		self.cluster.services = [
			row for row in self.cluster.services if not (row.machine == machine and row.service == "volume")
		]

	def test_three_hdd_volume_machines_save_without_erasure_coding(self):
		self.add_highly_available_layout()
		self.without_volume_on(self.hdds[-1])
		self.cluster.hdd_erasure_coding = 0
		self.cluster.status = "Active"

		self.cluster.save()

	def test_ssd_replication_is_ignored_without_ssd_volumes(self):
		self.add_highly_available_layout()
		self.cluster.ssd_replication = "002"
		self.cluster.status = "Active"

		self.cluster.save()

	def test_replication_across_racks_or_data_centres_is_refused(self):
		self.cluster.hdd_replication = "010"

		with self.assertRaisesRegex(frappe.ValidationError, "only copy to other servers"):
			self.cluster.save()

	def test_the_admin_script_erasure_codes_only_hdd_volumes_by_default(self):
		self.assertEqual(
			self.cluster.admin_script.splitlines(),
			[
				"ec.encode -collection=* -sourceDiskType=hdd -diskType=hdd -fullPercent=95 -quietFor=3600s",
				"ec.rebuild -apply",
				"volume.fix.replication -apply",
				"volume.deleteEmpty -quietFor=24h -apply",
				"s3.clean.uploads -timeAgo=24h",
			],
		)

	def test_the_admin_script_moves_quiet_ssd_volumes_to_hdd_before_encoding(self):
		self.cluster.move_to_hdd = 1
		self.cluster.move_full_percent = 90
		self.cluster.move_quiet_for = 2 * 24 * 3600

		commands = self.cluster.admin_script.splitlines()

		move = "volume.tier.move -fromDiskType=ssd -toDiskType=hdd -fullPercent=90 -quietFor=172800s -toReplication=001 -apply"
		self.assertEqual(commands[0], move)
		self.assertTrue(commands[1].startswith("ec.encode"))

	def test_the_admin_script_leaves_locking_and_worker_tasks_to_seaweedfs(self):
		self.cluster.move_to_hdd = 1
		commands = [line.split()[0] for line in self.cluster.admin_script.splitlines()]

		for command in ("lock", "unlock", "volume.balance", "ec.balance", "volume.vacuum"):
			self.assertNotIn(command, commands)

	def test_the_admin_script_without_erasure_coding_only_repairs_replicas(self):
		self.cluster.hdd_erasure_coding = 0

		self.assertEqual(
			self.cluster.admin_script.splitlines(),
			[
				"volume.fix.replication -apply",
				"volume.deleteEmpty -quietFor=24h -apply",
				"s3.clean.uploads -timeAgo=24h",
			],
		)

	def test_knobs_of_a_disabled_feature_are_not_checked(self):
		self.cluster.move_to_hdd = 0
		self.cluster.move_full_percent = 0

		self.cluster.save()

	def test_adding_a_machine_records_a_generic_host(self):
		self.cluster.save()

		with patch.object(BoundFlow, "run_as_pipeline"):
			added = self.cluster.add_machine("10.0.0.20", "hdd", 16000)

		machine = frappe.get_doc("Machine", added["machine"])
		self.assertEqual(machine.provider, "Generic")
		self.assertEqual(
			(machine.reference_doctype, machine.reference_name), (self.cluster.doctype, self.cluster.name)
		)
		self.assertEqual((machine.role, machine.address, machine.disk_size_gb), ("hdd", "10.0.0.20", 16000))
		self.assertFalse(machine.vm_id)
		self.assertEqual(added["ssh_public_key"], machine.ssh_public_key)
		self.assertIn(
			(machine.name, "hdd"), [(row.machine, row.disk_type) for row in self.cluster.reload().machines]
		)

	def test_adding_a_machine_asks_atlas_for_nothing(self):
		self.cluster.save()

		with patch("cargo.atlas_client.AtlasClient") as atlas, patch.object(BoundFlow, "run_as_pipeline"):
			self.cluster.add_machine("10.0.0.21", "ssd", 2000)

		atlas.assert_not_called()
		atlas.from_settings.assert_not_called()

	def units(self) -> dict[tuple[str, str], str]:
		self.add_highly_available_layout()
		for row in self.cluster.machines:
			frappe.db.set_value("Machine", row.machine, "address", f"10.0.0.{row.idx}")
		return {
			(row.service, row.machine): render_unit(row)
			for row in self.cluster.services
			if not row.is_packaged
		}

	def command(self, unit: str) -> str:
		return next(line for line in unit.splitlines() if line.startswith("ExecStart="))

	def test_a_master_unit_lists_every_master_as_a_peer(self):
		unit = self.units()[("master", self.ssd)]

		self.assertEqual(
			unit,
			"""[Unit]
Description=SeaweedFS master
Wants=network-online.target
After=network-online.target

[Service]
User=seaweedfs
Group=seaweedfs
ExecStart=/usr/local/bin/weed master -ip=10.0.0.1 -port=9333 -mdir=/var/lib/seaweedfs/master -peers=10.0.0.1:9333,10.0.0.3:9333,10.0.0.2:9333 -defaultReplication=001 -metricsPort=9324 -metricsIp=10.0.0.1
Restart=always
RestartSec=5
LimitNOFILE=1048576

[Install]
WantedBy=multi-user.target""",
		)

	def test_each_service_unit_points_at_the_services_it_needs(self):
		units = self.units()
		masters = "10.0.0.1:9333,10.0.0.3:9333,10.0.0.2:9333"

		self.assertEqual(
			self.command(units[("volume", self.hdd)]),
			f"ExecStart=/usr/local/bin/weed volume -ip=10.0.0.2 -port=8080 -dir=/var/lib/seaweedfs/volume -disk=hdd -master={masters} -max=0 -index=leveldb -metricsPort=9325 -metricsIp=10.0.0.2",
		)
		self.assertEqual(
			self.command(units[("filer", self.ssd)]),
			f"ExecStart=/usr/local/bin/weed filer -ip=10.0.0.1 -port=8888 -master={masters} -disk=ssd -defaultReplicaPlacement=001 -metricsPort=9326 -metricsIp=10.0.0.1",
		)
		self.assertEqual(
			self.command(units[("s3", self.ssd)]),
			"ExecStart=/usr/local/bin/weed s3 -ip.bind=10.0.0.1 -port=8333 -filer=10.0.0.1:8888,10.0.0.3:8888 -config=/etc/seaweedfs/s3.json -metricsPort=9327 -metricsIp=10.0.0.1",
		)
		self.assertEqual(
			self.command(units[("admin", self.ssd)]),
			f"ExecStart=/usr/local/bin/weed admin -ip=10.0.0.1 -port=23646 -master={masters} -dataDir=/var/lib/seaweedfs/admin -adminPassword=${{ADMIN_PASSWORD}} -metricsPort=9329 -metricsIp=10.0.0.1",
		)
		self.assertEqual(
			self.command(units[("worker", self.hdd)]),
			"ExecStart=/usr/local/bin/weed worker -admin=10.0.0.1:23646 -workingDir=/var/lib/seaweedfs/worker -metricsPort=9328 -metricsIp=10.0.0.2",
		)

	def test_each_weed_service_exposes_metrics_on_its_own_mesh_port(self):
		units = self.units()

		for service, machine, address, port in (
			("master", self.ssd, "10.0.0.1", 9324),
			("volume", self.hdd, "10.0.0.2", 9325),
			("filer", self.ssd, "10.0.0.1", 9326),
			("s3", self.ssd, "10.0.0.1", 9327),
			("worker", self.hdd, "10.0.0.2", 9328),
			("admin", self.ssd, "10.0.0.1", 9329),
		):
			command = self.command(units[(service, machine)])
			self.assertIn(f"-metricsPort={port}", command)
			self.assertIn(f"-metricsIp={address}", command)

	def test_an_ipv6_address_is_bracketed_where_a_port_follows(self):
		self.add_highly_available_layout()
		for row in self.cluster.machines:
			frappe.db.set_value("Machine", row.machine, "address", f"fd00::{row.idx}")
		worker = next(row for row in self.cluster.services if row.service == "worker")

		self.assertIn("-admin=[fd00::1]:23646", render_unit(worker))

	def test_a_volume_unit_uses_its_directories(self):
		self.add_highly_available_layout()
		volume = next(row for row in self.cluster.services if row.service == "volume")
		volume.directory = "/mnt/hdd1,/mnt/hdd2"

		self.assertIn("-dir=/mnt/hdd1,/mnt/hdd2 ", render_unit(volume))

	def test_mariadb_has_no_unit_of_ours(self):
		self.add_highly_available_layout()
		mariadb = next(row for row in self.cluster.services if row.service == "mariadb")

		paths = [config_file.path for config_file in mariadb.config_files]
		self.assertEqual(paths, ["/etc/mysql/mariadb.conf.d/90-seaweedfs.cnf"])

	def test_a_service_without_a_port_is_refused(self):
		self.add_service(self.ssd, "master", port=0)

		with self.assertRaisesRegex(frappe.ValidationError, "master needs the port"):
			self.cluster.save()


class IntegrationTestSeaweedFSMachineSetup(IntegrationTestCase):
	"""Setting up one machine over SSH: its files, its units, and what came up."""

	setUp = IntegrationTestSeaweedFSCluster.setUp
	add_machine = IntegrationTestSeaweedFSCluster.add_machine
	add_service = IntegrationTestSeaweedFSCluster.add_service
	add_highly_available_layout = IntegrationTestSeaweedFSCluster.add_highly_available_layout

	def add_certificate(self, status: str = "Active") -> None:
		"""The object-storage certificate nginx serves, as the Garage gateways have it."""
		frappe.db.delete("Service Certificate", {"name": "object-storage"})
		frappe.get_doc(
			{
				"doctype": "Service Certificate",
				"name": "object-storage",
				"domains": "s3-svc.example.test\ns3-admin-svc.example.test",
				"status": status,
				"certificate": "CERTIFICATE",
				"private_key": "PRIVATE KEY",
			}
		).insert()

	def set_up(
		self, machine: str, *, failed_units: tuple[str, ...] = (), weed_changed: bool = False
	) -> dict[str, tuple]:
		"""Runs the whole setup of one machine with pyinfra faked; each stage that ran, by name, with
		the machine it ran on and its arguments. Every unit starts except `failed_units`."""
		if not self.cluster.services:
			self.add_highly_available_layout()
			self.cluster.save()
		self.add_certificate()
		ran = {}

		def run_stage(machine_doc, stage, *args):
			ran[stage.__name__] = (machine_doc, *args)
			if stage is stages.install_seaweedfs:
				return SimpleNamespace(did_change=lambda: weed_changed)
			if stage is stages.start_services:
				return {
					service.unit: SimpleNamespace(
						did_succeed=lambda unit=service.unit: unit not in failed_units
					)
					for service in args[0]
				}

		with (
			patch.object(SSHClient, "run", return_value=SSHResult(output="", exit_code=0)),
			patch(f"{seaweedfs_cluster.__name__}.run_stage", side_effect=run_stage),
			patch(f"{seaweedfs_cluster.__name__}.generate_machine_token", return_value="machine-token"),
		):
			self.cluster._set_up_machine(machine)
		return ran

	def files(self, machine: str) -> dict[str, tuple[str, str]]:
		"""Every file the machine gets, by path: (mode, content)."""
		files = {}
		for service in self.cluster.get_machine_services(machine):
			for config_file in service.config_files:
				files[config_file.path] = (config_file.mode, config_file.render(service.get_context()))
		return files

	def test_an_ssd_machine_gets_its_units_and_their_config(self):
		self.set_up(self.ssd)

		self.assertEqual(
			set(self.files(self.ssd)),
			{
				"/etc/systemd/system/seaweedfs-master.service",
				"/etc/systemd/system/seaweedfs-filer.service",
				"/etc/systemd/system/seaweedfs-s3.service",
				"/etc/systemd/system/seaweedfs-admin.service",
				"/etc/seaweedfs/filer.toml",
				"/etc/seaweedfs/s3.json",
				"/etc/seaweedfs/admin.toml",
				"/etc/seaweedfs/admin.env",
				"/etc/nginx/conf.d/seaweedfs.conf",
				"/etc/mysql/mariadb.conf.d/90-seaweedfs.cnf",
			},
		)

	def test_each_stage_runs_on_the_machine_in_order(self):
		ran = self.set_up(self.ssd)

		self.assertEqual(
			list(ran),
			[
				"install_seaweedfs",
				"install_vector",
				"start_galera_cluster",
				"install_nginx",
				"start_services",
				"configure_admin",
			],
		)
		self.assertEqual({machine_doc.name for machine_doc, *_args in ran.values()}, {self.ssd})
		self.assertEqual(ran["install_seaweedfs"][1:], (self.cluster.seaweedfs_version,))
		self.assertEqual(
			ran["install_vector"][1:],
			(
				"machine-token",
				"http://cargo.test",
				"http://internal-telemetry-svc.example.test",
				[service.service for service in self.cluster.get_machine_services(self.ssd)],
			),
		)

	def test_an_hdd_machine_runs_only_the_arbitrator_of_galera(self):
		ran = self.set_up(self.hdd)

		self.assertEqual(
			list(ran), ["install_seaweedfs", "install_vector", "install_arbitrator", "start_services"]
		)
		_machine_doc, services, _weed_changed = ran["start_services"]
		self.assertEqual(
			[service.unit for service in services],
			[
				"seaweedfs-master.service",
				"garb.service",
				"seaweedfs-volume.service",
				"seaweedfs-worker.service",
			],
		)

	def test_an_hdd_machine_without_the_arbitrator_skips_galera(self):
		self.add_highly_available_layout()
		self.cluster.save()

		ran = self.set_up(self.hdds[1])

		self.assertEqual(list(ran), ["install_seaweedfs", "install_vector", "start_services"])

	def test_vector_starts_with_its_config_after_its_first_token_and_refresh_timer(self):
		with (
			patch.object(stages, "host") as host,
			patch.object(stages.files, "directory") as directory,
			patch.object(stages.files, "download") as download,
			patch.object(stages.files, "put") as put,
			patch.object(stages.apt, "deb") as install,
			patch.object(stages.files, "template") as template,
			patch.object(stages.systemd, "service") as service,
		):
			host.get_fact.return_value = "x86_64"
			host.name = "10.0.0.5"
			stages.install_vector(
				"unique-seaweedfs-token",
				"https://cargo.test",
				"http://datum.test",
				["master", "garb", "volume"],
			)

		directory.assert_any_call(name="Create Cargo's package cache", path="/var/cache/cargo", mode="755")
		directory.assert_any_call(
			name="Create Vector's configuration directory", path="/etc/vector", mode="755"
		)
		download.assert_called_once_with(
			name="Download Vector 0.59.0",
			src="https://github.com/vectordotdev/vector/releases/download/v0.59.0/vector_0.59.0-1_amd64.deb",
			dest="/var/cache/cargo/vector_0.59.0-1_amd64.deb",
			sha256sum="1dd9f52bda25d2364ab04d496a3b7edbc775b1a3cd02d9985eb81f3c174a245f",
		)
		install.assert_called_once_with(src="/var/cache/cargo/vector_0.59.0-1_amd64.deb", present=True)
		written = {call.kwargs["dest"]: call.kwargs for call in put.call_args_list}
		self.assertEqual(
			written["/etc/vector/cargo-machine-token"]["src"].getvalue(), "unique-seaweedfs-token\n"
		)
		self.assertEqual(written["/etc/vector/cargo-machine-token"]["mode"], "600")
		self.assertIn(
			"CARGO_URL=https://cargo.test", written["/etc/vector/datum-refresh.env"]["src"].getvalue()
		)
		self.assertIn(
			"DATUM_ENDPOINT=http://datum.test", written["/etc/vector/datum-refresh.env"]["src"].getvalue()
		)
		self.assertIn("/etc/systemd/system/vector.service.d/datum.conf", written)
		template.assert_called_once()
		self.assertEqual(template.call_args.kwargs["dest"], "/etc/vector/vector.yaml")
		self.assertEqual(
			template.call_args.kwargs["endpoints"],
			["http://10.0.0.5:9324/metrics", "http://10.0.0.5:9325/metrics"],
		)
		self.assertEqual(
			[call.kwargs for call in service.call_args_list],
			[
				{
					"name": "Fetch the first Datum token",
					"service": "datum-refresh.service",
					"running": True,
					"enabled": False,
					"daemon_reload": True,
				},
				{
					"name": "Renew the Datum token daily",
					"service": "datum-refresh.timer",
					"running": True,
					"enabled": True,
					"daemon_reload": True,
				},
				{
					"name": "Start Vector",
					"service": "vector.service",
					"running": True,
					"restarted": True,
					"enabled": True,
				},
			],
		)

	def test_each_machine_gets_its_own_token_and_refresh_timer(self):
		module = seaweedfs_cluster.__name__
		with (
			patch(f"{module}.run_stage") as run_stage,
			patch(
				f"{module}.generate_machine_token", side_effect=lambda machine: f"token-for-{machine}"
			) as generate,
		):
			self.cluster.install_vector(self.ssd)
			self.cluster.install_vector(self.hdd)

		self.assertEqual([call.args for call in generate.call_args_list], [(self.ssd,), (self.hdd,)])
		self.assertEqual(
			[call.args[1:] for call in run_stage.call_args_list],
			[
				(
					stages.install_vector,
					f"token-for-{self.ssd}",
					"http://cargo.test",
					"http://internal-telemetry-svc.example.test",
					[service.service for service in self.cluster.get_machine_services(self.ssd)],
				),
				(
					stages.install_vector,
					f"token-for-{self.hdd}",
					"http://cargo.test",
					"http://internal-telemetry-svc.example.test",
					[service.service for service in self.cluster.get_machine_services(self.hdd)],
				),
			],
		)

	def test_the_admin_is_loaded_with_the_cluster_script(self):
		_machine_doc, admin = self.set_up(self.ssd)["configure_admin"]
		context = admin.get_context()

		self.assertEqual(admin.service, "admin")
		self.assertEqual(context["admin_script"], self.cluster.admin_script)
		self.assertEqual(context["maintenance_interval_minutes"], self.cluster.maintenance_interval_minutes)

	def test_a_new_weed_restarts_the_services(self):
		self.assertTrue(self.set_up(self.hdd, weed_changed=True)["start_services"][-1])
		self.assertFalse(self.set_up(self.hdd, weed_changed=False)["start_services"][-1])

	def test_the_second_node_waits_for_the_cluster_to_start(self):
		self.add_highly_available_layout()
		self.cluster.save()

		with patch.object(PipelineBuilder, "wait") as wait:
			self.set_up(self.ssds[1])

		self.assertIn(f"Waiting for {self.ssd} to start the Galera cluster", wait.call_args.args[0])

	def test_the_last_machine_set_up_makes_the_cluster_active(self):
		self.add_highly_available_layout()
		self.cluster.status = "Setting Up"
		self.cluster.save()

		for machine in [row.machine for row in self.cluster.machines]:
			self.assertEqual(self.cluster.reload().status, "Setting Up")
			self.set_up(machine)

		self.assertEqual(self.cluster.reload().status, "Active")

	def test_running_services_alone_do_not_make_the_cluster_active(self):
		self.add_highly_available_layout()
		self.cluster.status = "Setting Up"
		self.cluster.save()
		for row in self.cluster.services:
			frappe.db.set_value(row.doctype, row.name, "status", "Active")

		with patch.object(
			seaweedfs_cluster.SeaweedFSCluster, "configure_admin", side_effect=frappe.ValidationError
		):
			with self.assertRaises(frappe.ValidationError):
				self.set_up(self.ssd)
		for row in self.cluster.machines:
			if row.machine != self.ssd:
				self.set_up(row.machine)

		self.assertEqual(self.cluster.reload().status, "Setting Up")
		self.assertFalse(next(row for row in self.cluster.machines if row.machine == self.ssd).is_set_up)

	def test_units_that_did_not_start_fail_the_setup(self):
		with self.assertRaisesRegex(frappe.ValidationError, "Could not start seaweedfs-worker.service on"):
			self.set_up(self.hdd, failed_units=("seaweedfs-worker.service",))

	def test_what_started_is_recorded_on_each_service(self):
		with self.assertRaises(frappe.ValidationError):
			self.set_up(self.hdd, failed_units=("seaweedfs-worker.service",))

		statuses = {
			row.service: row.status for row in self.cluster.reload().services if row.machine == self.hdd
		}
		self.assertEqual(
			statuses, {"master": "Active", "arbitrator": "Active", "volume": "Active", "worker": "Failed"}
		)

	def test_the_data_directories_belong_to_each_service(self):
		self.add_highly_available_layout()

		directories = {row.service: row.directories for row in self.cluster.get_machine_services(self.hdd)}
		self.assertEqual(
			directories,
			{
				"master": ["/var/lib/seaweedfs/master"],
				"arbitrator": [],
				"volume": ["/var/lib/seaweedfs/volume"],
				"worker": ["/var/lib/seaweedfs/worker"],
			},
		)

	def test_mariadb_keeps_its_own_data_and_unit(self):
		self.add_highly_available_layout()

		mariadb = next(row for row in self.cluster.services if row.service == "mariadb")
		self.assertEqual(mariadb.directories, [])
		self.assertEqual(
			[config_file.path for config_file in mariadb.config_files],
			["/etc/mysql/mariadb.conf.d/90-seaweedfs.cnf"],
		)

	def test_the_filer_uses_the_galera_node_on_its_machine_with_an_upsert_mariadb_parses(self):
		self.set_up(self.ssd)
		frappe.db.set_value("Machine", self.ssd, "address", "10.0.0.5")
		mode, filer = self.files(self.ssd)["/etc/seaweedfs/filer.toml"]

		self.assertEqual(mode, "640")
		self.assertIn('hostname = "10.0.0.5"', filer)
		self.assertIn(f'password = "{self.cluster.get_password("mariadb_password")}"', filer)
		self.assertIn("ON DUPLICATE KEY UPDATE `meta` = VALUES(`meta`)", filer)
		self.assertNotIn("AS `new`", filer)

	def test_the_gateway_only_lets_the_cluster_key_in(self):
		self.set_up(self.ssd)
		files = self.files(self.ssd)

		identity = json.loads(files["/etc/seaweedfs/s3.json"][1])["identities"][0]
		self.assertEqual(
			identity["credentials"],
			[
				{
					"accessKey": self.cluster.s3_access_key,
					"secretKey": self.cluster.get_password("s3_secret_key"),
				}
			],
		)
		self.assertIn("-config=/etc/seaweedfs/s3.json", files["/etc/systemd/system/seaweedfs-s3.service"][1])

	def test_the_admin_password_stays_out_of_the_unit(self):
		self.set_up(self.ssd)
		files = self.files(self.ssd)
		password = self.cluster.get_password("admin_password")

		unit = files["/etc/systemd/system/seaweedfs-admin.service"][1]
		self.assertNotIn(password, unit)
		self.assertIn("EnvironmentFile=/etc/seaweedfs/admin.env", unit)
		self.assertIn("-adminPassword=${ADMIN_PASSWORD}", unit)
		self.assertEqual(files["/etc/seaweedfs/admin.env"], ("640", f"ADMIN_PASSWORD={password}"))

	def test_workers_never_erasure_code(self):
		self.set_up(self.ssd)

		self.assertEqual(
			self.files(self.ssd)["/etc/seaweedfs/admin.toml"][1],
			"[maintenance.erasure_coding]\nenabled = false",
		)

	def galera_layout(self) -> None:
		"""The planned layout, with each machine at its own address."""
		self.add_highly_available_layout()
		self.cluster.save()
		for number, row in enumerate(self.cluster.machines, start=1):
			frappe.db.set_value("Machine", row.machine, "address", f"10.0.0.{number}")

	def test_mariadb_listens_on_the_machine_and_joins_galera(self):
		self.galera_layout()

		mode, config = self.files(self.ssd)["/etc/mysql/mariadb.conf.d/90-seaweedfs.cnf"]

		self.assertEqual(mode, "644")
		self.assertIn("bind-address = 10.0.0.1", config)
		self.assertIn("wsrep_on = ON", config)
		self.assertIn("wsrep_provider = /usr/lib/galera/libgalera_smm.so", config)
		self.assertIn(f"wsrep_cluster_name = {self.cluster.name}", config)
		self.assertIn("wsrep_node_address = 10.0.0.1:4567", config)
		self.assertIn("binlog_format = ROW", config)
		self.assertIn("innodb_autoinc_lock_mode = 2", config)

	def test_every_galera_member_lists_both_nodes_and_the_arbitrator(self):
		self.galera_layout()
		addresses = dict(frappe.get_all("Machine", fields=["name", "address"], as_list=True))
		members = ",".join(f"{addresses[machine]}:4567" for machine in (self.ssds[0], self.ssds[1], self.hdd))

		self.assertEqual(self.cluster.galera_nodes, members)
		for machine in self.ssds:
			config = self.files(machine)["/etc/mysql/mariadb.conf.d/90-seaweedfs.cnf"][1]
			self.assertIn(f"wsrep_cluster_address = gcomm://{members}", config)
		garb = self.files(self.hdd)["/etc/default/garb"][1]
		self.assertIn(f'GALERA_NODES="{members}"', garb)
		self.assertIn(f'GALERA_GROUP="{self.cluster.name}"', garb)

	def test_a_rejoining_node_copies_with_mariabackup_and_no_password(self):
		self.galera_layout()

		config = self.files(self.ssd)["/etc/mysql/mariadb.conf.d/90-seaweedfs.cnf"][1]

		self.assertIn("wsrep_sst_method = mariabackup", config)
		self.assertIn("wsrep_sst_auth = mysql:", config)

	def test_a_rejoining_node_keeps_enough_gcache_for_incremental_recovery(self):
		self.galera_layout()

		config = self.files(self.ssd)["/etc/mysql/mariadb.conf.d/90-seaweedfs.cnf"][1]

		self.assertIn('wsrep_provider_options = "gcache.size=10G;gcache.recover=yes"', config)

	def test_reads_wait_until_galera_has_applied_replicated_writes(self):
		self.galera_layout()

		config = self.files(self.ssd)["/etc/mysql/mariadb.conf.d/90-seaweedfs.cnf"][1]

		self.assertIn("wsrep_sync_wait = 1", config)

	def test_the_first_node_starts_the_cluster_and_the_other_joins_it(self):
		first = self.set_up(self.ssd)
		second = self.set_up(self.ssds[1])

		_machine, mariadb, database_password = first["start_galera_cluster"]
		self.assertEqual(
			(mariadb.machine, database_password), (self.ssd, self.cluster.get_password("mariadb_password"))
		)
		_machine, mariadb = second["join_galera_cluster"]
		self.assertEqual(mariadb.machine, self.ssds[1])
		self.assertNotIn("join_galera_cluster", first)
		self.assertNotIn("start_galera_cluster", second)

	def test_the_cluster_is_started_only_on_a_node_never_in_one(self):
		mariadb = SimpleNamespace(service="mariadb")
		with (
			patch.object(stages, "apt"),
			patch.object(stages, "mysql"),
			patch.object(stages, "write_files", return_value=False),
			patch.object(stages.server, "shell") as shell,
		):
			stages.start_galera_cluster(mariadb, "password")

		start = shell.call_args_list[0].kwargs["commands"][0]
		self.assertEqual(
			start,
			f"if {stages.NEVER_CLUSTERED}; then systemctl stop mariadb && galera_new_cluster;"
			" else systemctl start mariadb; fi",
		)

	def test_the_arbitrator_uses_the_package_unit_and_always_restarts(self):
		self.add_highly_available_layout()

		arbitrator = next(row for row in self.cluster.services if row.service == "arbitrator")
		self.assertEqual(arbitrator.directories, [])
		self.assertEqual(
			[config_file.path for config_file in arbitrator.config_files],
			["/etc/default/garb", "/etc/systemd/system/garb.service.d/restart.conf"],
		)
		restart = arbitrator.config_files[1].render(arbitrator.get_context())
		self.assertIn("Restart=always", restart)

	def test_a_filer_without_mariadb_on_its_machine_is_refused(self):
		self.add_service(self.hdd, "filer", 8888)

		with self.assertRaisesRegex(frappe.ValidationError, "a filer needs MariaDB"):
			self.cluster.save()

	def test_nginx_serves_s3_svc_over_tls_from_the_gateway_on_its_machine(self):
		self.galera_layout()

		mode, config = self.files(self.ssd)["/etc/nginx/conf.d/seaweedfs.conf"]

		self.assertEqual(mode, "644")
		self.assertIn("server_name s3-svc.example.test;", config)
		self.assertIn("return 301 https://$host$request_uri;", config)
		self.assertIn("ssl_certificate /etc/nginx/tls/object-storage.crt;", config)
		self.assertIn("ssl_certificate_key /etc/nginx/tls/object-storage.key;", config)
		self.assertIn("proxy_pass http://10.0.0.1:8333;", config)
		self.assertIn("proxy_set_header Host $http_host;", config)
		self.assertIn("client_max_body_size 0;", config)
		self.assertIn("proxy_read_timeout 600s;", config)
		self.assertIn("proxy_send_timeout 600s;", config)

	def test_certificate_renewal_updates_nginx_on_each_gateway(self):
		self.add_highly_available_layout()
		self.cluster.save()
		self.add_certificate()
		certificate = frappe.get_doc("Service Certificate", "object-storage")

		with patch(f"{seaweedfs_cluster.__name__}.run_stage") as run_stage:
			self.cluster.on_certificate_renewal(certificate)

		self.assertEqual(
			[(call.args[0].name, *call.args[1:]) for call in run_stage.call_args_list],
			[
				(self.ssds[0], stages.install_nginx, "CERTIFICATE", "PRIVATE KEY"),
				(self.ssds[1], stages.install_nginx, "CERTIFICATE", "PRIVATE KEY"),
			],
		)

	def test_nginx_gets_the_object_storage_certificate(self):
		_machine, certificate, private_key = self.set_up(self.ssd)["install_nginx"]

		self.assertEqual((certificate, private_key), ("CERTIFICATE", "PRIVATE KEY"))

	def test_nginx_waits_for_an_active_certificate(self):
		self.add_highly_available_layout()
		self.cluster.save()
		self.add_certificate(status="Failed")

		with patch(f"{seaweedfs_cluster.__name__}.run_stage") as run_stage:
			with self.assertRaisesRegex(frappe.ValidationError, "Active object-storage certificate"):
				self.cluster.set_up_nginx(self.ssd)

		run_stage.assert_not_called()

	def test_an_hdd_machine_skips_nginx(self):
		with patch(f"{seaweedfs_cluster.__name__}.run_stage") as run_stage:
			self.cluster.set_up_nginx(self.hdd)

		run_stage.assert_not_called()

	def test_nginx_without_the_gateway_on_its_machine_is_refused(self):
		self.add_service(self.hdd, "nginx", 443)

		with self.assertRaisesRegex(frappe.ValidationError, "nginx needs the S3 gateway"):
			self.cluster.save()

	def test_a_service_sees_only_the_secrets_it_uses(self):
		self.add_highly_available_layout()
		secrets = {"mariadb_password", "s3_secret_key", "admin_password"}

		seen = {row.service: secrets & set(row.get_context()) for row in self.cluster.services}

		self.assertEqual(seen["filer"], {"mariadb_password"})
		self.assertEqual(seen["s3"], {"s3_secret_key"})
		self.assertEqual(seen["admin"], {"admin_password"})
		for service in ("master", "volume", "worker", "mariadb", "arbitrator", "nginx"):
			self.assertEqual(seen[service], set(), service)

	def test_a_new_cluster_has_its_secrets(self):
		for fieldname in (
			"mariadb_password",
			"admin_password",
			"s3_secret_key",
		):
			self.assertEqual(len(self.cluster.get_password(fieldname)), 32)
		self.assertEqual(len(self.cluster.s3_access_key), 20)


class IntegrationTestSeaweedFSAddMachine(IntegrationTestCase):
	"""Adding a host is all it takes: its services follow from its disk type, and setup starts."""

	def setUp(self):
		frappe.set_user("Administrator")
		use_test_settings()
		self.cluster = frappe.get_doc({"doctype": "SeaweedFS Cluster"}).insert()

	def add(self, disk_type: str, volume_directories: str | None = None) -> str:
		"""Adds a machine; only an Active cluster starts setting it up."""
		with patch.object(BoundFlow, "run_as_pipeline") as run_as_pipeline:
			machine = self.cluster.add_machine("10.0.0.30", disk_type, 2000, volume_directories)["machine"]
		if self.cluster.status == "Active":
			run_as_pipeline.assert_called_once_with(machine)
		else:
			run_as_pipeline.assert_not_called()
		return machine

	def services(self, machine: str) -> set[str]:
		return {row.service for row in self.cluster.services if row.machine == machine}

	def test_two_ssd_and_four_hdd_machines_get_the_planned_layout(self):
		machines = [self.add(disk_type) for disk_type in ("ssd", "ssd", "hdd", "hdd", "hdd", "hdd")]

		self.assertEqual(
			[self.services(machine) for machine in machines],
			[
				{"master", "filer", "s3", "nginx", "mariadb", "volume", "admin"},
				{"master", "filer", "s3", "nginx", "mariadb", "volume"},
				{"master", "volume", "worker", "arbitrator"},
				{"volume", "worker"},
				{"volume"},
				{"volume"},
			],
		)

	def test_cargo_settings_decide_how_many_machines_run_a_service(self):
		frappe.db.set_single_value("Cargo Settings", "minimum_master_machines", 5)
		machines = [self.add(disk_type) for disk_type in ("ssd", "ssd", "hdd", "hdd", "hdd")]

		masters = [machine for machine in machines if "master" in self.services(machine)]
		self.assertEqual(masters, machines)

	def test_the_planned_layout_can_go_active(self):
		for disk_type in ("ssd", "ssd", "hdd", "hdd", "hdd", "hdd"):
			self.add(disk_type)
		self.cluster.status = "Active"

		self.cluster.save()

	def test_each_service_gets_its_unit_and_port(self):
		machine = self.add("ssd")

		rows = {row.service: (row.unit, row.port) for row in self.cluster.services if row.machine == machine}
		self.assertEqual(rows["master"], ("seaweedfs-master.service", 9333))
		self.assertEqual(rows["mariadb"], ("mariadb.service", 3306))
		self.assertEqual(rows["admin"], ("seaweedfs-admin.service", 23646))

	def test_the_first_hdd_runs_the_galera_arbitrator(self):
		self.add("ssd")
		machine = self.add("hdd")

		rows = {row.service: (row.unit, row.port) for row in self.cluster.services if row.machine == machine}
		self.assertEqual(rows["arbitrator"], ("garb.service", 4567))
		self.assertNotIn("arbitrator", self.services(self.add("hdd")))

	def test_the_volume_server_stores_in_the_given_directories(self):
		machine = self.add("hdd", "/mnt/hdd1,/mnt/hdd2")

		volume = next(
			row for row in self.cluster.services if row.machine == machine and row.service == "volume"
		)
		self.assertEqual(volume.directory, "/mnt/hdd1,/mnt/hdd2")

	def test_a_draft_cluster_waits_for_set_up_cluster(self):
		with patch.object(BoundFlow, "run_as_pipeline") as run_as_pipeline:
			self.cluster.add_machine("10.0.0.30", "ssd", 2000)

		run_as_pipeline.assert_not_called()

	def test_set_up_cluster_sets_up_every_machine(self):
		machines = [self.add(disk_type) for disk_type in ("ssd", "ssd", "hdd")]

		with patch.object(BoundFlow, "run_as_pipeline") as run_as_pipeline:
			self.cluster.set_up_cluster()

		self.assertEqual([call.args[0] for call in run_as_pipeline.call_args_list], machines)
		self.assertEqual(self.cluster.reload().status, "Setting Up")

	def test_set_up_cluster_waits_for_a_running_setup(self):
		self.add("ssd")
		pipeline = frappe.get_doc(
			{
				"doctype": "Pipeline",
				"linked_doctype": self.cluster.doctype,
				"linked_docname": self.cluster.name,
				"main_method_name": "_set_up_machine",
				"main_method_title": "Set up machine",
			}
		).insert(ignore_permissions=True)
		pipeline.db_set("status", "Running")
		self.cluster.status = "Setting Up"
		self.cluster.save()

		with self.assertRaisesRegex(frappe.ValidationError, f"Wait for the setup in {pipeline.name}"):
			self.cluster.set_up_cluster()

	def test_set_up_cluster_again_waits_for_every_machine_again(self):
		machine = self.add("ssd")
		self.cluster.machines[0].is_set_up = 1
		self.cluster.status = "Setting Up"
		self.cluster.save()

		with patch.object(BoundFlow, "run_as_pipeline"):
			self.cluster.set_up_cluster()

		self.assertEqual(self.cluster.reload().machines[0].machine, machine)
		self.assertFalse(self.cluster.machines[0].is_set_up)

	def test_a_maintenance_change_on_an_active_cluster_reaches_the_admin(self):
		self.cluster.status = "Active"
		self.cluster.save()
		self.cluster.hdd_erasure_coding = 0

		with patch.object(BoundFlow, "run_as_pipeline") as run_as_pipeline:
			self.cluster.save()

		run_as_pipeline.assert_called_once_with()

	def test_other_changes_leave_the_admin_alone(self):
		self.cluster.status = "Active"
		self.cluster.save()
		self.cluster.s3_access_key = "NEWACCESSKEY"

		with patch.object(BoundFlow, "run_as_pipeline") as run_as_pipeline:
			self.cluster.save()

		run_as_pipeline.assert_not_called()

	def test_a_draft_cluster_keeps_maintenance_changes_for_its_setup(self):
		self.cluster.hdd_erasure_coding = 0

		with patch.object(BoundFlow, "run_as_pipeline") as run_as_pipeline:
			self.cluster.save()

		run_as_pipeline.assert_not_called()

	def test_an_active_cluster_is_not_set_up_again(self):
		self.cluster.status = "Active"
		self.cluster.save()

		with self.assertRaisesRegex(frappe.ValidationError, "Only a Draft cluster"):
			self.cluster.set_up_cluster()

	def test_an_active_cluster_only_gets_storage_set_up_at_once(self):
		self.cluster.status = "Active"
		self.cluster.save()

		ssd = self.add("ssd")
		hdds = [self.add("hdd") for _ in range(3)]

		self.assertEqual(self.services(ssd), {"volume"})
		self.assertEqual(
			[self.services(machine) for machine in hdds],
			[{"volume", "worker"}, {"volume", "worker"}, {"volume"}],
		)

	def test_a_cluster_setting_up_takes_no_machines(self):
		self.cluster.status = "Setting Up"
		self.cluster.save()

		with self.assertRaisesRegex(frappe.ValidationError, "Draft or Active"):
			self.add("hdd")

	def test_setup_waits_while_the_host_refuses_cargos_key(self):
		machine = self.add("hdd")

		with (
			patch.object(SSHClient, "run", side_effect=Exception("Permission denied (publickey)")),
			patch.object(PipelineBuilder, "wait") as wait,
		):
			self.cluster.wait_for_ssh(machine)

		wait.assert_called_once()
		self.assertEqual(wait.call_args.kwargs["for_"], 24 * 60 * 60)

	def test_setup_goes_on_once_the_host_answers(self):
		machine = self.add("hdd")

		with (
			patch.object(SSHClient, "run", return_value=SimpleNamespace(output="")),
			patch.object(PipelineBuilder, "wait") as wait,
		):
			self.cluster.wait_for_ssh(machine)

		wait.assert_not_called()
		self.assertEqual(frappe.db.get_value("Machine", machine, "status"), "Running")


class IntegrationTestSeaweedFSUploadsOnHDD(IntegrationTestCase):
	"""While an ssd machine is down, new uploads go to hdd through a filer.conf rule; nothing restarts."""

	setUp = IntegrationTestSeaweedFSCluster.setUp
	add_machine = IntegrationTestSeaweedFSCluster.add_machine
	add_service = IntegrationTestSeaweedFSCluster.add_service
	add_highly_available_layout = IntegrationTestSeaweedFSCluster.add_highly_available_layout

	def activate(self) -> None:
		self.add_highly_available_layout()
		self.cluster.status = "Active"
		self.cluster.save()

	def run_task(self, task, machine: str) -> tuple:
		"""Runs the task with pyinfra faked; the stage it ran, with the machine and arguments."""
		ran = []

		def run_stage(machine_doc, stage, *args):
			ran.append((stage, machine_doc.name, *args))

		with patch(f"{seaweedfs_cluster.__name__}.run_stage", side_effect=run_stage):
			task(machine)
		self.assertEqual(len(ran), 1)
		return ran[0]

	def shell_command(self, stage, *args) -> str:
		with patch.object(stages.server, "shell") as shell:
			stage(*args)
		return shell.call_args.kwargs["commands"][0]

	def test_redirecting_sends_new_bucket_uploads_to_hdd_with_hdd_replication(self):
		command = self.shell_command(stages.redirect_uploads_to_hdd, "10.0.0.1:9333,10.0.0.2:9333", "001")

		self.assertEqual(
			command,
			"echo 'fs.configure -locationPrefix=/buckets/ -disk=hdd -replication=001 -apply'"
			" | weed shell -master=10.0.0.1:9333,10.0.0.2:9333",
		)

	def test_restoring_removes_the_rule(self):
		command = self.shell_command(stages.restore_uploads_to_ssd, "10.0.0.1:9333")

		self.assertEqual(
			command,
			"echo 'fs.configure -locationPrefix=/buckets/ -delete -apply' | weed shell -master=10.0.0.1:9333",
		)

	def test_an_ipv6_master_list_is_quoted(self):
		command = self.shell_command(stages.restore_uploads_to_ssd, "[fd00::1]:9333")

		self.assertTrue(command.endswith("weed shell -master='[fd00::1]:9333'"))

	def test_redirecting_runs_on_the_chosen_machine_with_every_master(self):
		self.activate()
		self.cluster.hdd_replication = "002"
		self.cluster.save()
		machine = self.ssds[1]

		stage, ran_on, masters, hdd_replication = self.run_task(self.cluster.send_uploads_to_hdd, machine)

		self.assertIs(stage, stages.redirect_uploads_to_hdd)
		self.assertEqual(ran_on, machine)
		self.assertEqual(masters, self.cluster.get_endpoints("master"))
		self.assertEqual(hdd_replication, "002")
		self.assertTrue(self.cluster.reload().uploads_on_hdd)

	def test_restoring_clears_the_mark(self):
		self.activate()
		self.cluster.db_set("uploads_on_hdd", 1)

		stage, ran_on, masters = self.run_task(self.cluster.send_uploads_to_ssd, self.ssd)

		self.assertIs(stage, stages.restore_uploads_to_ssd)
		self.assertEqual(ran_on, self.ssd)
		self.assertEqual(masters, self.cluster.get_endpoints("master"))
		self.assertFalse(self.cluster.reload().uploads_on_hdd)

	def test_a_failed_redirect_leaves_uploads_marked_on_ssd(self):
		self.activate()

		with (
			patch(f"{seaweedfs_cluster.__name__}.run_stage", side_effect=Exception("weed shell failed")),
			self.assertRaises(Exception),
		):
			self.cluster.send_uploads_to_hdd(self.ssd)

		self.assertFalse(self.cluster.reload().uploads_on_hdd)

	def test_redirecting_starts_a_pipeline_on_the_machine(self):
		self.activate()

		with patch.object(BoundFlow, "run_as_pipeline") as run_as_pipeline:
			self.cluster.redirect_uploads_to_hdd(self.ssd)

		run_as_pipeline.assert_called_once_with(self.ssd)

	def test_only_an_active_cluster_is_redirected(self):
		with self.assertRaisesRegex(frappe.ValidationError, "Only an Active cluster"):
			self.cluster.redirect_uploads_to_hdd(self.ssd)

	def test_a_redirected_cluster_is_not_redirected_again(self):
		self.activate()
		self.cluster.db_set("uploads_on_hdd", 1)

		with self.assertRaisesRegex(frappe.ValidationError, "already go to hdd"):
			self.cluster.redirect_uploads_to_hdd(self.ssd)

	def test_a_cluster_uploading_to_ssd_is_not_restored(self):
		self.activate()

		with self.assertRaisesRegex(frappe.ValidationError, "already go to ssd"):
			self.cluster.restore_uploads_to_ssd(self.ssd)

	def test_restoring_starts_a_pipeline_on_the_machine(self):
		self.activate()
		self.cluster.db_set("uploads_on_hdd", 1)

		with patch.object(BoundFlow, "run_as_pipeline") as run_as_pipeline:
			self.cluster.restore_uploads_to_ssd(self.hdd)

		run_as_pipeline.assert_called_once_with(self.hdd)

	def test_a_machine_outside_the_cluster_is_refused(self):
		self.activate()

		with self.assertRaisesRegex(frappe.ValidationError, "not a machine of this cluster"):
			self.cluster.redirect_uploads_to_hdd("MACHINE-ELSEWHERE")

	def test_new_clusters_install_seaweedfs_4_57(self):
		self.assertEqual(self.cluster.seaweedfs_version, "4.57")

	def test_freezing_merges_read_only_into_the_bucket_rule(self):
		command = self.shell_command(stages.freeze_uploads, "10.0.0.1:9333")

		self.assertEqual(
			command,
			"echo 'fs.configure -locationPrefix=/buckets/ -readOnly -apply' | weed shell -master=10.0.0.1:9333",
		)

	def test_unfreezing_lifts_read_only_and_keeps_the_rest_of_the_rule(self):
		command = self.shell_command(stages.unfreeze_uploads, "10.0.0.1:9333")

		self.assertIn("-readOnly=false -apply", command)
		self.assertNotIn("-delete", command)

	def test_freezing_marks_the_cluster_frozen(self):
		self.activate()

		stage, ran_on, masters = self.run_task(self.cluster.stop_uploads, self.ssd)

		self.assertIs(stage, stages.freeze_uploads)
		self.assertEqual(ran_on, self.ssd)
		self.assertEqual(masters, self.cluster.get_endpoints("master"))
		self.assertTrue(self.cluster.reload().uploads_frozen)

	def test_unfreezing_clears_the_mark_and_keeps_the_redirect(self):
		self.activate()
		self.cluster.db_set({"uploads_frozen": 1, "uploads_on_hdd": 1})

		stage, _ran_on, _masters = self.run_task(self.cluster.start_uploads, self.ssd)

		self.assertIs(stage, stages.unfreeze_uploads)
		self.cluster.reload()
		self.assertFalse(self.cluster.uploads_frozen)
		self.assertTrue(self.cluster.uploads_on_hdd)

	def test_freezing_starts_a_pipeline_on_the_machine(self):
		self.activate()

		with patch.object(BoundFlow, "run_as_pipeline") as run_as_pipeline:
			self.cluster.freeze_uploads(self.ssd)

		run_as_pipeline.assert_called_once_with(self.ssd)

	def test_only_an_active_cluster_is_frozen(self):
		with self.assertRaisesRegex(frappe.ValidationError, "Only an Active cluster"):
			self.cluster.freeze_uploads(self.ssd)

	def test_a_frozen_cluster_is_not_frozen_again(self):
		self.activate()
		self.cluster.db_set("uploads_frozen", 1)

		with self.assertRaisesRegex(frappe.ValidationError, "already frozen"):
			self.cluster.freeze_uploads(self.ssd)

	def test_a_cluster_that_is_not_frozen_is_not_unfrozen(self):
		self.activate()

		with self.assertRaisesRegex(frappe.ValidationError, "not frozen"):
			self.cluster.unfreeze_uploads(self.ssd)

	def test_a_frozen_cluster_can_still_be_redirected(self):
		self.activate()
		self.cluster.db_set("uploads_frozen", 1)

		with patch.object(BoundFlow, "run_as_pipeline") as run_as_pipeline:
			self.cluster.redirect_uploads_to_hdd(self.ssd)

		run_as_pipeline.assert_called_once_with(self.ssd)

	def test_restoring_waits_for_unfreezing(self):
		self.activate()
		self.cluster.db_set({"uploads_frozen": 1, "uploads_on_hdd": 1})

		with self.assertRaisesRegex(frappe.ValidationError, "Unfreeze uploads first"):
			self.cluster.restore_uploads_to_ssd(self.ssd)

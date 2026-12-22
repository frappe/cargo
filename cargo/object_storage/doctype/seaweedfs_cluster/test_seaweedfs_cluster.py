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

	def add_service(self, machine: str, service: str, unit: str, port: int = 8080):
		self.cluster.append("services", {"machine": machine, "service": service, "unit": unit, "port": port})

	def test_a_layout_of_ssd_and_hdd_services_saves(self):
		self.add_service(self.ssd, "master", "seaweedfs-master.service", 9333)
		self.add_service(self.ssd, "filer", "seaweedfs-filer.service", 8888)
		self.add_service(self.ssd, "mariadb", "mariadb.service", 3306)
		self.add_service(self.hdd, "volume", "seaweedfs-volume.service", 8080)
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
		self.add_service(outsider, "master", "seaweedfs-master.service")

		with self.assertRaisesRegex(frappe.ValidationError, "not a machine of this cluster"):
			self.cluster.save()

	def test_the_same_unit_twice_on_one_machine_is_refused(self):
		self.add_service(self.hdd, "volume", "seaweedfs-volume.service")
		self.add_service(self.hdd, "volume", "seaweedfs-volume.service")

		with self.assertRaisesRegex(frappe.ValidationError, "already listed"):
			self.cluster.save()

	def test_the_same_unit_on_two_machines_saves(self):
		self.add_service(self.ssd, "s3", "seaweedfs-s3.service", 8333)
		self.add_service(self.hdd, "s3", "seaweedfs-s3.service", 8333)

		self.cluster.save()

	def add_highly_available_layout(self):
		ssd = self.add_machine("ssd")
		self.hdds = [self.hdd] + [self.add_machine("hdd") for _ in range(3)]
		for machine in (self.ssd, ssd):
			self.add_service(machine, "master", "seaweedfs-master.service", 9333)
			self.add_service(machine, "filer", "seaweedfs-filer.service", 8888)
			self.add_service(machine, "s3", "seaweedfs-s3.service", 8333)
			self.add_service(machine, "mariadb", "mariadb.service", 3306)
		self.add_service(self.ssd, "admin", "seaweedfs-admin.service", 23646)
		self.add_service(self.hdd, "master", "seaweedfs-master.service", 9333)
		for machine in self.hdds:
			self.add_service(machine, "volume", "seaweedfs-volume.service", 8080)
		for machine in self.hdds[:2]:
			self.add_service(machine, "worker", "seaweedfs-worker.service")
		self.ssds = [self.ssd, ssd]

	def test_an_active_cluster_that_survives_losing_a_machine_saves(self):
		self.add_highly_available_layout()
		self.cluster.status = "Active"

		self.cluster.save()

	def test_a_draft_cluster_can_be_built_one_service_at_a_time(self):
		self.add_service(self.ssd, "master", "seaweedfs-master.service", 9333)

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
			if row.service != "mariadb"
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
ExecStart=/usr/local/bin/weed master -ip=10.0.0.1 -port=9333 -mdir=/var/lib/seaweedfs/master -peers=10.0.0.1:9333,10.0.0.3:9333,10.0.0.2:9333 -defaultReplication=001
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
			f"ExecStart=/usr/local/bin/weed volume -ip=10.0.0.2 -port=8080 -dir=/var/lib/seaweedfs/volume -disk=hdd -master={masters} -max=0 -index=leveldb",
		)
		self.assertEqual(
			self.command(units[("filer", self.ssd)]),
			f"ExecStart=/usr/local/bin/weed filer -ip=10.0.0.1 -port=8888 -master={masters} -disk=ssd -defaultReplicaPlacement=001",
		)
		self.assertEqual(
			self.command(units[("s3", self.ssd)]),
			"ExecStart=/usr/local/bin/weed s3 -ip.bind=10.0.0.1 -port=8333 -filer=10.0.0.1:8888,10.0.0.3:8888 -config=/etc/seaweedfs/s3.json",
		)
		self.assertEqual(
			self.command(units[("admin", self.ssd)]),
			f"ExecStart=/usr/local/bin/weed admin -ip=10.0.0.1 -port=23646 -master={masters} -dataDir=/var/lib/seaweedfs/admin -adminPassword=${{ADMIN_PASSWORD}}",
		)
		self.assertEqual(
			self.command(units[("worker", self.hdd)]),
			"ExecStart=/usr/local/bin/weed worker -admin=10.0.0.1:23646 -workingDir=/var/lib/seaweedfs/worker",
		)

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

		paths = [path for path, _template, _mode in mariadb.templates]
		self.assertEqual(paths, ["/etc/mysql/mariadb.conf.d/90-seaweedfs.cnf"])

	def test_a_service_without_a_port_is_refused(self):
		self.add_service(self.ssd, "master", "seaweedfs-master.service", port=0)

		with self.assertRaisesRegex(frappe.ValidationError, "master needs the port"):
			self.cluster.save()


class IntegrationTestSeaweedFSMachineSetup(IntegrationTestCase):
	"""Setting up one machine over SSH: its files, its units, and what came up."""

	setUp = IntegrationTestSeaweedFSCluster.setUp
	add_machine = IntegrationTestSeaweedFSCluster.add_machine
	add_service = IntegrationTestSeaweedFSCluster.add_service
	add_highly_available_layout = IntegrationTestSeaweedFSCluster.add_highly_available_layout

	def set_up(
		self, machine: str, *, failed_units: tuple[str, ...] = (), weed_changed: bool = False
	) -> dict[str, tuple]:
		"""Runs the whole setup of one machine with pyinfra faked; each stage that ran, by name, with
		the machine it ran on and its arguments. Every unit starts except `failed_units`."""
		if not self.cluster.services:
			self.add_highly_available_layout()
			self.cluster.mariadb_host = "mariadb.internal"
			self.cluster.save()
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
		):
			self.cluster._set_up_machine(machine)
		return ran

	def files(self, machine: str) -> dict[str, tuple[str, str]]:
		"""Every file the machine gets, by path: (mode, content)."""
		return {
			path: (mode, frappe.render_template(template, service.get_context(), is_path=True))
			for service in self.cluster.get_machine_services(machine)
			for path, template, mode in service.templates
		}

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
				"/etc/mysql/mariadb.conf.d/90-seaweedfs.cnf",
			},
		)

	def test_each_stage_runs_on_the_machine_in_order(self):
		ran = self.set_up(self.ssd)

		self.assertEqual(
			list(ran), ["install_seaweedfs", "set_up_mariadb_primary", "start_services", "configure_admin"]
		)
		self.assertEqual({machine_doc.name for machine_doc, *_args in ran.values()}, {self.ssd})
		self.assertEqual(ran["install_seaweedfs"][1:], (self.cluster.seaweedfs_version,))

	def test_an_hdd_machine_skips_mariadb(self):
		ran = self.set_up(self.hdd)

		self.assertEqual(list(ran), ["install_seaweedfs", "start_services"])
		_machine_doc, services, _weed_changed = ran["start_services"]
		self.assertEqual(
			[service.unit for service in services],
			["seaweedfs-master.service", "seaweedfs-volume.service", "seaweedfs-worker.service"],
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

	def test_the_replica_waits_for_the_primary_to_start(self):
		self.add_highly_available_layout()
		self.cluster.mariadb_host = "mariadb.internal"
		self.cluster.save()

		with patch.object(PipelineBuilder, "wait") as wait:
			self.set_up(self.ssds[1])

		self.assertIn("Waiting for the MariaDB primary", wait.call_args.args[0])

	def test_the_last_machine_set_up_makes_the_cluster_active(self):
		self.add_highly_available_layout()
		self.cluster.mariadb_host = "mariadb.internal"
		self.cluster.status = "Setting Up"
		self.cluster.save()

		for machine in [row.machine for row in self.cluster.machines]:
			self.assertEqual(self.cluster.reload().status, "Setting Up")
			self.set_up(machine)

		self.assertEqual(self.cluster.reload().status, "Active")

	def test_running_services_alone_do_not_make_the_cluster_active(self):
		self.add_highly_available_layout()
		self.cluster.mariadb_host = "mariadb.internal"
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
		self.assertEqual(statuses, {"master": "Active", "volume": "Active", "worker": "Failed"})

	def test_the_data_directories_belong_to_each_service(self):
		self.add_highly_available_layout()

		directories = {row.service: row.directories for row in self.cluster.get_machine_services(self.hdd)}
		self.assertEqual(
			directories,
			{
				"master": ["/var/lib/seaweedfs/master"],
				"volume": ["/var/lib/seaweedfs/volume"],
				"worker": ["/var/lib/seaweedfs/worker"],
			},
		)

	def test_mariadb_keeps_its_own_data_and_unit(self):
		self.add_highly_available_layout()

		mariadb = next(row for row in self.cluster.services if row.service == "mariadb")
		self.assertEqual(mariadb.directories, [])
		self.assertEqual(
			[path for path, _template, _mode in mariadb.templates],
			["/etc/mysql/mariadb.conf.d/90-seaweedfs.cnf"],
		)

	def test_the_filer_uses_mariadb_with_an_upsert_mariadb_parses(self):
		self.set_up(self.ssd)
		mode, filer = self.files(self.ssd)["/etc/seaweedfs/filer.toml"]

		self.assertEqual(mode, "640")
		self.assertIn('hostname = "mariadb.internal"', filer)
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

	def test_mariadb_listens_on_the_machine_and_keeps_a_binlog(self):
		self.add_highly_available_layout()
		self.cluster.mariadb_host = "mariadb.internal"
		frappe.db.set_value("Machine", self.ssd, "address", "10.0.0.5")

		mode, config = self.files(self.ssd)["/etc/mysql/mariadb.conf.d/90-seaweedfs.cnf"]

		self.assertEqual(mode, "644")
		self.assertIn("bind-address = 10.0.0.5", config)
		self.assertIn("log_bin = mariadb-bin", config)
		self.assertIn("gtid_strict_mode = ON", config)

	def test_each_mariadb_machine_has_its_own_server_id(self):
		self.add_highly_available_layout()
		self.cluster.mariadb_host = "mariadb.internal"

		server_ids = {
			next(line for line in self.files(machine)[path][1].splitlines() if line.startswith("server-id"))
			for machine in self.ssds
			for path in ["/etc/mysql/mariadb.conf.d/90-seaweedfs.cnf"]
		}
		self.assertEqual(len(server_ids), 2)
		self.assertNotIn("server-id = 0", server_ids)

	def test_the_primary_gets_the_database_and_the_replica_follows_it(self):
		primary = self.set_up(self.ssd)
		replica = self.set_up(self.ssds[1])
		replication_password = self.cluster.get_password("mariadb_replication_password")

		_machine, mariadb, database_password, password = primary["set_up_mariadb_primary"]
		self.assertEqual(
			(mariadb.machine, database_password, password),
			(self.ssd, self.cluster.get_password("mariadb_password"), replication_password),
		)
		_machine, mariadb, primary_address, password = replica["set_up_mariadb_replica"]
		self.assertEqual(
			(mariadb.machine, primary_address, password), (self.ssds[1], "10.0.0.1", replication_password)
		)
		self.assertNotIn("set_up_mariadb_replica", primary)
		self.assertNotIn("set_up_mariadb_primary", replica)

	def test_the_first_mariadb_machine_becomes_the_primary(self):
		self.add_highly_available_layout()
		self.cluster.save()
		self.assertEqual(self.cluster.mariadb_primary, self.ssd)

		self.cluster.mariadb_primary = self.ssds[1]
		self.cluster.save()
		self.assertEqual(self.cluster.reload().mariadb_primary, self.ssds[1])

	def test_a_primary_without_mariadb_is_refused(self):
		self.add_highly_available_layout()
		self.cluster.mariadb_primary = self.hdd

		with self.assertRaisesRegex(frappe.ValidationError, "does not run MariaDB"):
			self.cluster.save()

	def test_the_replica_follows_the_recorded_primary(self):
		self.add_highly_available_layout()
		self.cluster.mariadb_primary = self.ssds[1]
		self.cluster.mariadb_host = "mariadb.internal"
		self.cluster.save()

		primary = self.set_up(self.ssds[1])
		replica = self.set_up(self.ssd)

		self.assertIn("set_up_mariadb_primary", primary)
		self.assertIn("set_up_mariadb_replica", replica)

	def test_only_the_replica_is_read_only(self):
		self.add_highly_available_layout()
		self.cluster.mariadb_host = "mariadb.internal"
		self.cluster.save()
		path = "/etc/mysql/mariadb.conf.d/90-seaweedfs.cnf"

		self.assertNotIn("read_only", self.files(self.ssd)[path][1])
		self.assertIn("read_only = ON", self.files(self.ssds[1])[path][1])

	def test_a_filer_needs_the_mariadb_host(self):
		self.add_highly_available_layout()
		self.cluster.save()

		with patch(f"{seaweedfs_cluster.__name__}.run_stage"), patch.object(SSHClient, "run"):
			with self.assertRaisesRegex(frappe.ValidationError, "MariaDB Host"):
				self.cluster._set_up_machine(self.ssd)

	def test_a_service_sees_only_the_secrets_it_uses(self):
		self.add_highly_available_layout()
		self.cluster.mariadb_host = "mariadb.internal"
		secrets = {"mariadb_password", "s3_secret_key", "admin_password"}

		seen = {row.service: secrets & set(row.get_context()) for row in self.cluster.services}

		self.assertEqual(seen["filer"], {"mariadb_password"})
		self.assertEqual(seen["s3"], {"s3_secret_key"})
		self.assertEqual(seen["admin"], {"admin_password"})
		for service in ("master", "volume", "worker", "mariadb"):
			self.assertEqual(seen[service], set(), service)

	def test_a_new_cluster_has_its_secrets(self):
		for fieldname in (
			"mariadb_password",
			"mariadb_replication_password",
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
				{"master", "filer", "s3", "mariadb", "volume", "admin"},
				{"master", "filer", "s3", "mariadb", "volume"},
				{"master", "volume", "worker"},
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
		self.cluster.mariadb_host = "mariadb.internal"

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

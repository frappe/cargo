# Copyright (c) 2026, Aradhya-Tripathi and Contributors
# See license.txt

import json
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from cloudtoolkit.pipeline.doctype.pipeline.decorators import BoundFlow
from cloudtoolkit.pipeline.doctype.pipeline.pipeline_builder import PipelineBuilder
from cloudtoolkit.ssh.client import SSHClient, SSHResult
from frappe.tests import IntegrationTestCase


class IntegrationTestSeaweedFSCluster(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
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

	def test_an_active_cluster_with_two_masters_is_refused(self):
		self.add_highly_available_layout()
		self.cluster.services = [
			row for row in self.cluster.services if not (row.machine == self.hdd and row.service == "master")
		]
		self.cluster.status = "Active"

		with self.assertRaisesRegex(frappe.ValidationError, "master must run on at least 3 machines"):
			self.cluster.save()

	def test_an_active_cluster_with_one_filer_is_refused(self):
		self.add_highly_available_layout()
		self.cluster.services = [
			row for row in self.cluster.services if not (row.machine == self.ssd and row.service == "filer")
		]
		self.cluster.status = "Active"

		with self.assertRaisesRegex(frappe.ValidationError, "filer must run on at least 2 machines"):
			self.cluster.save()

	def test_a_draft_cluster_can_be_built_one_service_at_a_time(self):
		self.add_service(self.ssd, "master", "seaweedfs-master.service", 9333)

		self.cluster.save()

	def without_volume_on(self, machine: str) -> None:
		self.cluster.services = [
			row for row in self.cluster.services if not (row.machine == machine and row.service == "volume")
		]

	def test_erasure_coding_needs_four_hdd_volume_machines(self):
		self.add_highly_available_layout()
		self.without_volume_on(self.hdds[-1])
		self.cluster.status = "Active"

		with self.assertRaisesRegex(
			frappe.ValidationError, "hdd erasure coding needs volumes on at least 4 hdd machines"
		):
			self.cluster.save()

	def test_three_hdd_volume_machines_save_without_erasure_coding(self):
		self.add_highly_available_layout()
		self.without_volume_on(self.hdds[-1])
		self.cluster.hdd_erasure_coding = 0
		self.cluster.status = "Active"

		self.cluster.save()

	def test_hdd_replication_needs_a_volume_machine_per_copy(self):
		self.add_highly_available_layout()
		self.cluster.hdd_erasure_coding = 0
		self.cluster.hdd_replication = "004"
		self.cluster.status = "Active"

		with self.assertRaisesRegex(
			frappe.ValidationError, "hdd replication 004 needs volumes on at least 5 hdd machines"
		):
			self.cluster.save()

	def test_ssd_replication_002_needs_three_ssd_volume_machines(self):
		self.add_highly_available_layout()
		for machine in self.ssds:
			self.add_service(machine, "volume", "seaweedfs-volume.service", 8080)
		self.cluster.ssd_replication = "002"
		self.cluster.status = "Active"

		with self.assertRaisesRegex(
			frappe.ValidationError, "ssd replication 002 needs volumes on at least 3 ssd machines"
		):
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

	def test_erasure_coding_still_needs_a_volume_machine_per_copy(self):
		self.add_highly_available_layout()
		self.cluster.hdd_replication = "004"
		self.cluster.status = "Active"

		with self.assertRaisesRegex(
			frappe.ValidationError, "hdd replication 004 needs volumes on at least 5 hdd machines"
		):
			self.cluster.save()

	def test_an_active_cluster_without_mariadb_is_refused(self):
		self.add_highly_available_layout()
		self.cluster.services = [row for row in self.cluster.services if row.service != "mariadb"]
		self.cluster.status = "Active"

		with self.assertRaisesRegex(frappe.ValidationError, "mariadb must run on at least 2 machines"):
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

		move = "volume.tier.move -fromDiskType=ssd -toDiskType=hdd -fullPercent=90 -quietFor=172800s -apply"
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

	def test_an_active_cluster_without_an_admin_is_refused(self):
		self.add_highly_available_layout()
		self.cluster.services = [row for row in self.cluster.services if row.service != "admin"]
		self.cluster.status = "Active"

		with self.assertRaisesRegex(frappe.ValidationError, "admin must run on at least 1 machines"):
			self.cluster.save()

	def test_an_encode_threshold_above_100_percent_is_refused(self):
		self.cluster.encode_full_percent = 120

		with self.assertRaisesRegex(frappe.ValidationError, "Encode When Full must be between 1 and 100"):
			self.cluster.save()

	def test_a_move_without_a_quiet_period_is_refused(self):
		self.cluster.move_to_hdd = 1
		self.cluster.move_quiet_for = 0

		with self.assertRaisesRegex(
			frappe.ValidationError, "Move After No Writes For must be longer than zero"
		):
			self.cluster.save()

	def test_knobs_of_a_disabled_feature_are_not_checked(self):
		self.cluster.move_to_hdd = 0
		self.cluster.move_full_percent = 0

		self.cluster.save()

	def test_maintenance_more_often_than_every_five_minutes_is_refused(self):
		self.cluster.maintenance_interval_minutes = 1

		with self.assertRaisesRegex(frappe.ValidationError, "must be at least 5"):
			self.cluster.save()

	def test_a_second_admin_is_refused(self):
		ssd = self.add_machine("ssd")
		self.add_service(self.ssd, "admin", "seaweedfs-admin.service", 23646)
		self.add_service(ssd, "admin", "seaweedfs-admin.service", 23646)

		with self.assertRaisesRegex(frappe.ValidationError, "runs one admin, found 2"):
			self.cluster.save()

	def test_an_admin_on_an_hdd_machine_is_refused(self):
		self.add_service(self.hdd, "admin", "seaweedfs-admin.service", 23646)

		with self.assertRaisesRegex(frappe.ValidationError, "admin must run on an ssd machine"):
			self.cluster.save()

	def test_an_active_cluster_with_one_worker_is_refused(self):
		self.add_highly_available_layout()
		self.cluster.services = [
			row for row in self.cluster.services if not (row.service == "worker" and row.machine == self.hdd)
		]
		self.cluster.status = "Active"

		with self.assertRaisesRegex(frappe.ValidationError, "worker must run on at least 2 machines"):
			self.cluster.save()

	def test_installing_runs_the_install_script_with_the_pinned_version(self):
		self.cluster.save()

		with patch.object(SSHClient, "run") as run:
			self.cluster.install_on_machine(self.hdd)

		self.assertIn("linux_${arch}_large_disk.tar.gz", run.call_args.args[0])
		self.assertEqual(run.call_args.kwargs["environment"], {"SEAWEEDFS_VERSION": "4.56"})

	def test_a_version_that_is_not_a_release_number_is_refused(self):
		self.cluster.seaweedfs_version = "4.56/../enterprise"

		with self.assertRaisesRegex(frappe.ValidationError, "must be a release number"):
			self.cluster.save()

	def test_installing_downloads_only_from_the_open_source_releases(self):
		self.cluster.save()

		with patch.object(SSHClient, "run") as run:
			self.cluster.install_on_machine(self.hdd)

		script = run.call_args.args[0]
		self.assertIn("https://github.com/seaweedfs/seaweedfs/releases/download/$SEAWEEDFS_VERSION/", script)
		self.assertEqual(script.count("https://"), 1)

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
			(row.service, row.machine): self.cluster.render(f"units/{row.service}.service", row)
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
			f"ExecStart=/usr/local/bin/weed filer -ip=10.0.0.1 -port=8888 -master={masters}",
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

		self.assertIn(
			"-admin=[fd00::1]:23646", self.cluster.render(f"units/{worker.service}.service", worker)
		)

	def test_a_volume_unit_uses_its_directories(self):
		self.add_highly_available_layout()
		volume = next(row for row in self.cluster.services if row.service == "volume")
		volume.directory = "/mnt/hdd1,/mnt/hdd2"

		self.assertIn(
			"-dir=/mnt/hdd1,/mnt/hdd2 ", self.cluster.render(f"units/{volume.service}.service", volume)
		)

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

	def set_up(self, machine: str, *, states: dict[str, str] | None = None) -> list[tuple[str, dict]]:
		"""Runs the whole setup of one machine against a fake host, where every unit comes up
		unless `states` says otherwise; the scripts it was sent."""
		if not self.cluster.services:
			self.add_highly_available_layout()
			self.cluster.mariadb_host = "mariadb.internal"
			self.cluster.save()
		calls = []

		def run(script, **kwargs):
			calls.append((script, kwargs.get("environment") or {}))
			units = [row.unit for row in self.cluster.get_machine_services(machine)]
			report = "\n".join(f"{unit} {(states or {}).get(unit, 'active')}" for unit in units)
			return SSHResult(output=report if "systemctl enable --now" in script else "", exit_code=0)

		with patch.object(SSHClient, "run", side_effect=run):
			self.cluster._set_up_machine(machine)
		return calls

	def files(self, machine: str) -> dict[str, tuple[str, str]]:
		return {
			path: (mode, self.cluster.render(template, row))
			for row in self.cluster.get_machine_services(machine)
			for path, template, mode in row.templates
		}

	def scripts(self, calls) -> list[str]:
		return [script for script, _environment in calls]

	def configure_script(self, calls) -> str:
		[script] = [script for script in self.scripts(calls) if "systemctl enable --now" in script]
		return script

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

	def test_an_hdd_machine_gets_only_its_own_services(self):
		self.set_up(self.hdd)

		self.assertEqual(
			set(self.files(self.hdd)),
			{
				"/etc/systemd/system/seaweedfs-master.service",
				"/etc/systemd/system/seaweedfs-volume.service",
				"/etc/systemd/system/seaweedfs-worker.service",
			},
		)

	def test_one_script_places_every_file_and_starts_every_unit(self):
		script = self.configure_script(self.set_up(self.ssd))

		self.assertEqual(script.count("\nwrite "), 9)
		self.assertIn(
			"systemctl enable --now seaweedfs-master.service seaweedfs-filer.service seaweedfs-s3.service"
			" mariadb.service seaweedfs-admin.service",
			script,
		)

	def test_units_that_did_not_come_up_fail_the_setup(self):
		with self.assertRaisesRegex(frappe.ValidationError, "Could not start seaweedfs-worker.service on"):
			self.set_up(self.hdd, states={"seaweedfs-worker.service": "failed"})

	def test_the_database_exists_before_the_filer_starts(self):
		scripts = self.scripts(self.set_up(self.ssd))

		self.assertEqual(scripts[0], "true")
		self.assertIn("linux_${arch}_large_disk.tar.gz", scripts[1])
		self.assertIn("apt-get install -y -q mariadb-server", scripts[2])
		self.assertIn("CREATE DATABASE IF NOT EXISTS seaweedfs", scripts[3])
		self.assertIn("systemctl enable --now", scripts[4])

	def test_an_hdd_machine_does_not_get_mariadb(self):
		scripts = self.scripts(self.set_up(self.hdd))

		self.assertFalse(any("mariadb" in script for script in scripts))

	def test_the_data_directories_belong_to_seaweedfs(self):
		script = self.configure_script(self.set_up(self.hdd))

		self.assertIn(
			"install -d -o seaweedfs -g seaweedfs -m 750 /var/lib/seaweedfs/master /var/lib/seaweedfs/volume"
			" /var/lib/seaweedfs/worker",
			script,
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

	def test_the_database_is_created_on_the_primary_only(self):
		primary = self.set_up(self.ssd)
		replica = self.set_up(self.ssds[1])

		self.assertEqual(
			next(environment for script, environment in primary if "CREATE DATABASE" in script),
			{"MARIADB_PASSWORD": self.cluster.get_password("mariadb_password")},
		)
		self.assertFalse(any("CREATE DATABASE" in script for script in self.scripts(replica)))

	def test_what_came_up_is_recorded_on_each_service(self):
		with self.assertRaises(frappe.ValidationError):
			self.set_up(self.hdd, states={"seaweedfs-worker.service": "failed"})

		statuses = {
			row.service: row.status for row in self.cluster.reload().services if row.machine == self.hdd
		}
		self.assertEqual(statuses, {"master": "Active", "volume": "Active", "worker": "Failed"})

	def test_a_filer_needs_the_mariadb_host(self):
		self.add_highly_available_layout()
		self.cluster.save()

		with patch.object(SSHClient, "run", return_value=SSHResult(output="", exit_code=0)):
			with self.assertRaisesRegex(frappe.ValidationError, "MariaDB Host"):
				self.cluster._set_up_machine(self.ssd)

	def test_a_new_cluster_has_its_secrets(self):
		for fieldname in ("mariadb_password", "admin_password", "s3_secret_key"):
			self.assertEqual(len(self.cluster.get_password(fieldname)), 32)
		self.assertEqual(len(self.cluster.s3_access_key), 20)

	def run_configure_script(self, *, files_differ: bool) -> str:
		"""The machine's real configure script, with install, cmp and systemctl faked to echo."""
		script = self.configure_script(self.set_up(self.hdd))
		fakes = f"""
			install() {{ :; }}
			cmp() {{ return {0 if not files_differ else 1}; }}
			systemctl() {{
				if [ "$1" = is-active ]; then
					[ "$2" = seaweedfs-worker.service ] && echo failed && return 3
					echo active
				else
					echo "systemctl $*"
				fi
			}}
		"""
		return subprocess.run(
			["bash", "-c", fakes + script], capture_output=True, text=True, check=True
		).stdout

	def test_units_whose_files_changed_restart(self):
		output = self.run_configure_script(files_differ=True)

		for unit in self.hdd_units:
			self.assertIn(f"systemctl restart {unit}", output)

	def test_a_rerun_with_nothing_changed_restarts_nothing(self):
		output = self.run_configure_script(files_differ=False)

		self.assertIn("systemctl enable --now", output)
		self.assertNotIn("systemctl restart", output)

	def test_the_script_reports_every_unit_even_when_one_fails(self):
		output = self.run_configure_script(files_differ=False)

		self.assertIn("seaweedfs-master.service active\n", output)
		self.assertIn("seaweedfs-volume.service active\n", output)
		self.assertIn("seaweedfs-worker.service failed\n", output)

	hdd_units = ("seaweedfs-master.service", "seaweedfs-volume.service", "seaweedfs-worker.service")


class IntegrationTestSeaweedFSAddMachine(IntegrationTestCase):
	"""Adding a host is all it takes: its services follow from its disk type, and setup starts."""

	def setUp(self):
		frappe.set_user("Administrator")
		self.cluster = frappe.get_doc({"doctype": "SeaweedFS Cluster"}).insert()

	def add(self, disk_type: str, volume_directories: str | None = None) -> str:
		with patch.object(BoundFlow, "run_as_pipeline") as run_as_pipeline:
			machine = self.cluster.add_machine("10.0.0.30", disk_type, 2000, volume_directories)["machine"]
		run_as_pipeline.assert_called_once_with(machine)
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

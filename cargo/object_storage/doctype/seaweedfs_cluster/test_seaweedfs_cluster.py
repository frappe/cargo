# Copyright (c) 2026, Aradhya-Tripathi and Contributors
# See license.txt

from unittest.mock import patch

import frappe
from cloudtoolkit.ssh.client import SSHClient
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

	def add_service(self, machine: str, service: str, unit: str, port: int = 0):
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

	def test_installing_runs_the_install_script_on_every_machine(self):
		self.cluster.save()

		with patch.object(SSHClient, "run") as run:
			self.cluster.install_on_machines()

		self.assertEqual(run.call_count, 2)
		for call in run.call_args_list:
			self.assertIn("linux_${arch}_large_disk.tar.gz", call.args[0])
			self.assertEqual(call.kwargs["environment"], {"SEAWEEDFS_VERSION": "4.56"})

	def test_a_version_that_is_not_a_release_number_is_refused(self):
		self.cluster.seaweedfs_version = "4.56/../enterprise"

		with self.assertRaisesRegex(frappe.ValidationError, "must be a release number"):
			self.cluster.save()

	def test_installing_downloads_only_from_the_open_source_releases(self):
		self.cluster.save()

		with patch.object(SSHClient, "run") as run:
			self.cluster.install_on_machines()

		script = run.call_args.args[0]
		self.assertIn("https://github.com/seaweedfs/seaweedfs/releases/download/$SEAWEEDFS_VERSION/", script)
		self.assertEqual(script.count("https://"), 1)

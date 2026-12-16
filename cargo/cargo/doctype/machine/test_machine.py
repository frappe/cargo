# Copyright (c) 2026, Aradhya-Tripathi and Contributors
# See license.txt

from unittest.mock import Mock, patch

import frappe
from frappe.exceptions import FrappeTypeError
from frappe.tests import IntegrationTestCase
from frappe.utils import get_datetime

from cargo.atlas_client import AtlasError, AtlasNotFound
from cargo.cargo.doctype.machine.backends import GENERIC_POWER_COMMANDS
from cargo.cargo.doctype.machine.machine import Machine, sync_all_machines
from cargo.client_models import NodeSpec
from cargo.object_storage.doctype.object_storage_cluster.object_storage_cluster import ObjectStorageCluster
from cargo.testing import use_test_settings

MESH_ADDRESS = "fdaa:1:0:7::3"


def running_vm(mesh_ipv6: str | None = MESH_ADDRESS) -> dict:
	"""The parts of a `get_vm` reply Cargo reads, nested the way Atlas nests them."""
	return {
		"current_state": "running",
		"network": {"ipv4_internet_access": True, "mesh_ipv6": mesh_ipv6, "public_ipv4": None},
	}


class IntegrationTestMachine(IntegrationTestCase):
	"""How a Machine takes what Atlas reports about it."""

	def setUp(self):
		frappe.set_user("Administrator")
		use_test_settings()
		self.cluster = frappe.get_doc({"doctype": "Object Storage Cluster"}).insert()
		self.machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"reference_doctype": self.cluster.doctype,
				"reference_name": self.cluster.name,
				"role": "storage",
				"disk_size_gb": 20,
				"vm_id": f"vm-{frappe.generate_hash(length=8)}",
				"status": "Pending",
			}
		).insert()

	def sync(self, payload: dict | None = None, error: Exception | None = None) -> str:
		"""Sync against an Atlas that answers `get_vm` with this payload, or raises this error."""
		with patch("cargo.atlas_client.AtlasClient") as atlas:
			atlas.from_settings.return_value.get_vm.return_value = payload
			atlas.from_settings.return_value.get_vm.side_effect = error
			return self.machine.sync()

	def test_a_running_machine_takes_the_address_atlas_reports(self):
		status = self.sync(running_vm())

		self.assertEqual(status, "Running")
		self.assertEqual(self.machine.address, MESH_ADDRESS)

	def test_a_machine_still_booting_has_no_address_yet(self):
		status = self.sync({"current_state": "created"})

		self.assertEqual(status, "Pending")
		self.assertIsNone(self.machine.address)

	def test_a_running_machine_atlas_gave_no_address_for_is_broken(self):
		status = self.sync(running_vm(mesh_ipv6=None))

		self.assertEqual(status, "Broken")
		self.assertIn("mesh address", self.machine.error)

	def test_a_machine_atlas_reports_failed_is_broken(self):
		status = self.sync({"current_state": "failed", "error": "disk full"})

		self.assertEqual(status, "Broken")
		self.assertIn("disk full", self.machine.error)

	def test_a_machine_atlas_no_longer_has_is_terminated(self):
		self.assertEqual(self.sync(error=AtlasNotFound("gone")), "Terminated")

	def test_requesting_records_the_id_and_waits_for_the_address(self):
		with patch("cargo.atlas_client.AtlasClient") as atlas:
			atlas.from_settings.return_value.create_vm.return_value = {"id": "vm-00003"}
			machine = Machine.request(
				self.cluster,
				NodeSpec(role="gateway", cpu_millicores=2000, ram_gb=4, disk_gb=20),
				base_image="img-1",
			)

		self.assertEqual(machine.status, "Pending")
		self.assertEqual(machine.vm_id, "vm-00003")
		self.assertIsNone(machine.address)
		self.assertEqual((machine.cpu_millicores, machine.ram_gb, machine.disk_size_gb), (2000, 4, 20))

	def test_a_protected_request_asks_atlas_to_protect_the_machine(self):
		with patch("cargo.atlas_client.AtlasClient") as atlas:
			atlas.from_settings.return_value.create_vm.return_value = {"id": "vm-00004"}
			machine = Machine.request(
				self.cluster,
				NodeSpec(role="storage", cpu_millicores=1000, ram_gb=2, disk_gb=20),
				base_image="img-1",
				is_termination_protected=True,
			)

		self.assertTrue(
			atlas.from_settings.return_value.create_vm.call_args.kwargs["is_termination_protected"]
		)
		self.assertTrue(machine.is_termination_protected)

	def test_the_protection_atlas_reports_is_recorded(self):
		self.sync({**running_vm(), "is_termination_protected": True})

		self.assertEqual(frappe.db.get_value("Machine", self.machine.name, "is_termination_protected"), 1)

	def test_protecting_asks_atlas_and_records_it(self):
		with patch("cargo.atlas_client.AtlasClient") as atlas:
			self.machine.set_termination_protection(True)

		atlas.from_settings.return_value.set_vm_termination_protection.assert_called_once_with(
			self.machine.vm_id, True
		)
		self.assertEqual(frappe.db.get_value("Machine", self.machine.name, "is_termination_protected"), 1)

	def test_protection_atlas_refuses_is_not_recorded(self):
		with patch("cargo.atlas_client.AtlasClient") as atlas, self.assertRaises(frappe.ValidationError):
			atlas.from_settings.return_value.set_vm_termination_protection.side_effect = AtlasError("no")
			self.machine.set_termination_protection(True)

		self.assertEqual(frappe.db.get_value("Machine", self.machine.name, "is_termination_protected"), 0)

	def test_a_protected_machine_keeps_its_protection_unless_released(self):
		self.machine.db_set("is_termination_protected", 1)
		with patch("cargo.atlas_client.AtlasClient") as atlas:
			self.machine.terminate()

		atlas.from_settings.return_value.set_vm_termination_protection.assert_not_called()
		atlas.from_settings.return_value.terminate_vm.assert_called_once_with(self.machine.vm_id)

	def test_releasing_a_protected_machine_lifts_protection_before_terminating(self):
		self.machine.db_set("is_termination_protected", 1)
		with patch("cargo.atlas_client.AtlasClient") as atlas:
			client = atlas.from_settings.return_value
			calls = Mock()
			calls.attach_mock(client.set_vm_termination_protection, "protect")
			calls.attach_mock(client.terminate_vm, "terminate")
			self.assertTrue(self.machine.terminate(release_protection=True))

		self.assertEqual([call[0] for call in calls.mock_calls], ["protect", "terminate"])
		client.set_vm_termination_protection.assert_called_once_with(self.machine.vm_id, False)
		self.assertEqual(self.machine.status, "Terminated")
		self.assertFalse(self.machine.is_termination_protected)

	def test_a_machine_is_photographed_as_a_cached_system_image(self):
		"""Both flags are what lets a host build a warm template from the image."""
		tags = {"purpose": "pilot", "pilot_version": "1.2.3"}
		with patch("cargo.atlas_client.AtlasClient") as atlas:
			atlas.from_settings.return_value.create_snapshot.return_value = "img-9"
			self.assertEqual(self.machine.snapshot("IMG-0001-version-16", tags), "img-9")

		atlas.from_settings.return_value.create_snapshot.assert_called_once_with(
			self.machine.vm_id,
			"IMG-0001-version-16",
			image_type="system",
			cache_image=True,
			memory_snapshot=True,
			tags=tags,
		)

	def test_the_public_address_is_never_taken_for_the_mesh_one(self):
		"""Cargo reaches machines over the mesh only; the public address is for the proxy."""
		self.sync(running_vm())

		self.assertEqual(self.machine.address, MESH_ADDRESS)

	def test_a_running_machine_records_its_public_address(self):
		payload = running_vm()
		payload["network"]["public_ipv4"] = "203.0.113.10"

		self.sync(payload)

		self.assertEqual(self.machine.public_ipv4, "203.0.113.10")
		self.assertEqual(self.machine.address, MESH_ADDRESS)

	def test_a_public_address_is_asked_for_only_when_requested(self):
		with patch("cargo.atlas_client.AtlasClient") as atlas:
			create_vm = atlas.from_settings.return_value.create_vm
			create_vm.return_value = {"id": f"vm-{frappe.generate_hash(length=8)}"}
			spec = NodeSpec(role="proxy", cpu_millicores=1000, ram_gb=1, disk_gb=10)
			Machine.request(self.cluster, spec, base_image="img-1", has_public_ipv4=True)

		self.assertTrue(create_vm.call_args.kwargs["has_public_ipv4"])

	def test_resizing_asks_atlas_and_waits_for_the_sync_to_record_the_size(self):
		with patch("cargo.atlas_client.AtlasClient") as atlas:
			atlas.from_settings.return_value.get_vm.return_value = {"current_state": "stopped"}
			self.machine.resize_machine(cpu_millicores=4000, ram_gb=8, disk_gb=40)

		atlas.from_settings.return_value.resize_vm.assert_called_once_with(
			self.machine.vm_id, cpu_millicores=4000, memory_mib=8192, disk_mib=40960
		)
		self.machine.reload()
		self.assertEqual(self.machine.disk_size_gb, 20)

	def test_a_smaller_disk_is_refused_before_asking_atlas(self):
		with patch("cargo.atlas_client.AtlasClient") as atlas:
			with self.assertRaises(frappe.ValidationError):
				self.machine.resize_machine(cpu_millicores=4000, ram_gb=8, disk_gb=10)

		atlas.from_settings.return_value.resize_vm.assert_not_called()

	def test_a_machine_that_is_not_stopped_is_not_resized(self):
		with patch("cargo.atlas_client.AtlasClient") as atlas:
			atlas.from_settings.return_value.get_vm.return_value = {"current_state": "running"}
			with self.assertRaises(frappe.ValidationError):
				self.machine.resize_machine(cpu_millicores=4000, ram_gb=8, disk_gb=40)

		atlas.from_settings.return_value.resize_vm.assert_not_called()

	def test_a_resize_atlas_refuses_leaves_the_shape_unchanged(self):
		with patch("cargo.atlas_client.AtlasClient") as atlas:
			atlas.from_settings.return_value.get_vm.return_value = {"current_state": "stopped"}
			atlas.from_settings.return_value.resize_vm.side_effect = AtlasError("out_of_capacity")
			with self.assertRaises(frappe.ValidationError):
				self.machine.resize_machine(cpu_millicores=4000, ram_gb=8, disk_gb=40)

		self.machine.reload()
		self.assertEqual(self.machine.disk_size_gb, 20)

	def test_a_power_action_is_sent_to_atlas(self):
		with patch("cargo.atlas_client.AtlasClient") as atlas:
			self.machine.change_power_state("stop")

		atlas.from_settings.return_value.set_power_state.assert_called_once_with(self.machine.vm_id, "stop")

	def test_an_unknown_power_action_is_refused(self):
		with patch("cargo.atlas_client.AtlasClient") as atlas:
			with self.assertRaises(frappe.ValidationError):
				self.machine.change_power_state("delete")

		atlas.from_settings.return_value.set_power_state.assert_not_called()

	def test_a_firewall_sends_the_rules_it_is_given(self):
		inbound = [{"protocol": "tcp", "ports": "443", "cidrs": ["0.0.0.0/0", "::/0"]}]
		outbound = [{"protocol": "any", "cidrs": ["0.0.0.0/0", "::/0"]}]
		with patch("cargo.atlas_client.AtlasClient") as atlas:
			self.machine.set_firewall(inbound=inbound, outbound=outbound)

		atlas.from_settings.return_value.set_vm_firewall.assert_called_once_with(
			self.machine.vm_id, {"enabled": True, "inbound": inbound, "outbound": outbound}
		)

	def test_a_firewall_atlas_refuses_says_why(self):
		with patch("cargo.atlas_client.AtlasClient") as atlas:
			atlas.from_settings.return_value.set_vm_firewall.side_effect = AtlasError("409 vm_busy")
			with self.assertRaisesRegex(frappe.ValidationError, "vm_busy"):
				self.machine.set_firewall(inbound=[], outbound=[])

	def test_the_tenant_network_is_the_64_around_the_mesh_address(self):
		self.machine.address = MESH_ADDRESS

		self.assertEqual(self.machine.tenant_network, "fdaa:1:0:7::/64")

	def test_attaching_a_public_ip_asks_atlas_and_waits_for_the_sync(self):
		with patch("cargo.atlas_client.AtlasClient") as atlas:
			self.machine.attach_public_ip("IPv4")

		atlas.from_settings.return_value.attach_public_ip.assert_called_once_with(
			self.machine.vm_id, "IPv4", "auto"
		)
		self.machine.reload()
		self.assertIsNone(self.machine.public_ipv4)

	def test_a_reserved_allocation_is_passed_through(self):
		with patch("cargo.atlas_client.AtlasClient") as atlas:
			self.machine.attach_public_ip("IPv6", "alloc-7")

		atlas.from_settings.return_value.attach_public_ip.assert_called_once_with(
			self.machine.vm_id, "IPv6", "alloc-7"
		)

	def test_detaching_a_public_ip_asks_atlas(self):
		with patch("cargo.atlas_client.AtlasClient") as atlas:
			self.machine.detach_public_ip("IPv4")

		atlas.from_settings.return_value.detach_public_ip.assert_called_once_with(self.machine.vm_id, "IPv4")

	def test_an_unknown_ip_version_is_refused(self):
		"""`frappe.whitelist` checks the `IPVersion` literal before the method runs."""
		with patch("cargo.atlas_client.AtlasClient") as atlas:
			for call in (
				lambda: self.machine.attach_public_ip("IPv5"),
				lambda: self.machine.detach_public_ip("4"),
			):
				with self.assertRaises(FrappeTypeError):
					call()

		atlas.from_settings.assert_not_called()

	def test_atlas_refusing_an_attach_says_why(self):
		with patch("cargo.atlas_client.AtlasClient") as atlas:
			atlas.from_settings.return_value.attach_public_ip.side_effect = AtlasError(
				"409 ipv4_internet_access_required"
			)
			with self.assertRaisesRegex(frappe.ValidationError, "ipv4_internet_access_required"):
				self.machine.attach_public_ip("IPv4")

	def test_only_a_writer_can_attach_a_public_ip(self):
		frappe.set_user("Guest")
		self.addCleanup(frappe.set_user, "Administrator")

		with patch("cargo.atlas_client.AtlasClient") as atlas, self.assertRaises(frappe.PermissionError):
			self.machine.attach_public_ip("IPv4")

		atlas.from_settings.assert_not_called()

	def test_a_running_machine_records_its_public_ipv6(self):
		payload = running_vm()
		payload["network"]["public_ipv6"] = "2001:db8::7/128"

		self.sync(payload)

		self.assertEqual(self.machine.public_ipv6, "2001:db8::7/128")

	def test_growing_the_disk_asks_atlas_and_waits_for_the_sync_to_record_the_size(self):
		with patch("cargo.atlas_client.AtlasClient") as atlas:
			self.machine.grow_disk(30)

		atlas.from_settings.return_value.grow_disk.assert_called_once_with(self.machine.vm_id, 30720)
		self.machine.reload()
		self.assertEqual(self.machine.disk_size_gb, 20)

	def test_the_size_atlas_applied_is_recorded(self):
		vm = {
			**running_vm(),
			"compute": {"cpu_millicores": 4000, "memory_mib": 8192},
			"disk": {"size_mib": 40960},
		}
		self.sync(vm)

		self.machine.reload()
		self.assertEqual(
			(self.machine.cpu_millicores, self.machine.ram_gb, self.machine.disk_size_gb), (4000, 8, 40)
		)

	def test_a_disk_that_does_not_grow_is_refused(self):
		with patch("cargo.atlas_client.AtlasClient") as atlas:
			with self.assertRaises(frappe.ValidationError):
				self.machine.grow_disk(20)

		atlas.from_settings.return_value.grow_disk.assert_not_called()

	def test_a_stopped_machine_is_stopped_and_keeps_its_address(self):
		self.sync(running_vm())
		self.sync({"current_state": "stopped"})

		self.assertEqual(self.machine.status, "Stopped")
		self.assertEqual(self.machine.address, MESH_ADDRESS)

	def test_a_paused_machine_is_paused(self):
		self.sync({"current_state": "paused"})

		self.assertEqual(self.machine.status, "Paused")

	def test_an_unchanged_machine_is_not_saved_again(self):
		self.sync(running_vm())
		modified = self.machine.modified

		self.sync(running_vm())

		self.assertEqual(
			get_datetime(frappe.db.get_value("Machine", self.machine.name, "modified")),
			get_datetime(modified),
		)

	def test_every_machine_but_terminated_is_synced_and_changed_owners_told(self):
		self.machine.db_set("status", "Running")
		terminated = frappe.copy_doc(self.machine)
		terminated.status = "Terminated"
		terminated.vm_id = f"vm-{frappe.generate_hash(length=8)}"
		terminated.insert()

		with (
			patch("cargo.atlas_client.AtlasClient") as atlas,
			patch(f"{ObjectStorageCluster.__module__}.ObjectStorageCluster.sync_machines") as sync_machines,
		):
			atlas.from_settings.return_value.get_vm.return_value = {"current_state": "stopped"}
			sync_all_machines()

		synced = [call.args[0] for call in atlas.from_settings.return_value.get_vm.call_args_list]
		self.assertIn(self.machine.vm_id, synced)
		self.assertNotIn(terminated.vm_id, synced)
		self.assertEqual(frappe.db.get_value("Machine", self.machine.name, "status"), "Stopped")
		sync_machines.assert_called()


class IntegrationTestGenericMachine(IntegrationTestCase):
	"""A host registered by hand: reached over SSH, never through Atlas."""

	def setUp(self):
		frappe.set_user("Administrator")
		use_test_settings()
		self.cluster = frappe.get_doc({"doctype": "Object Storage Cluster"}).insert()
		self.machine: Machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"provider": "Generic",
				"reference_doctype": self.cluster.doctype,
				"reference_name": self.cluster.name,
				"role": "storage",
				"disk_size_gb": 2000,
				"address": MESH_ADDRESS,
				"status": "Running",
			}
		).insert()

	def ssh(self, side_effect=None):
		return patch(f"{Machine.__module__}.SSHClient.run", side_effect=side_effect)

	def test_a_system_manager_can_register_a_host(self):
		user = frappe.get_doc(
			{
				"doctype": "User",
				"email": f"{frappe.generate_hash(length=8)}@example.com",
				"first_name": "Generic",
				"send_welcome_email": 0,
				"roles": [{"role": "System Manager"}],
			}
		).insert()

		frappe.set_user(user.name)
		machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"provider": "Generic",
				"reference_doctype": self.cluster.doctype,
				"reference_name": self.cluster.name,
				"role": "storage",
				"disk_size_gb": 2000,
				"address": MESH_ADDRESS,
			}
		).insert()

		self.assertEqual(machine.owner, user.name)

	def test_a_host_that_answers_over_ssh_is_running(self):
		self.machine.db_set("status", "Draft")

		with self.ssh():
			status = self.machine.sync()

		self.assertEqual(status, "Running")

	def test_a_silent_host_is_broken(self):
		with self.ssh(side_effect=Exception("connection refused")):
			status = self.machine.sync()

		self.assertEqual(status, "Broken")
		self.assertIn("connection refused", self.machine.error)

	def test_a_host_cargo_stopped_stays_stopped_while_silent(self):
		self.machine.db_set("status", "Stopped")

		with self.ssh(side_effect=Exception("connection refused")):
			status = self.machine.sync()

		self.assertEqual(status, "Stopped")
		self.assertIsNone(self.machine.error)

	def test_stopping_powers_off_over_ssh_and_records_it(self):
		with self.ssh() as run, patch("cargo.atlas_client.AtlasClient") as atlas:
			self.machine.change_power_state("stop")

		self.assertEqual(run.call_args.args[0], GENERIC_POWER_COMMANDS["stop"])
		self.assertEqual(self.machine.status, "Stopped")
		atlas.from_settings.return_value.set_power_state.assert_not_called()

	def test_restarting_reboots_over_ssh(self):
		with self.ssh() as run:
			self.machine.change_power_state("restart")

		self.assertEqual(run.call_args.args[0], GENERIC_POWER_COMMANDS["restart"])
		self.assertEqual(self.machine.status, "Running")

	def test_power_actions_ssh_cannot_do_are_not_implemented(self):
		for action in ("start", "pause", "resume"):
			with self.subTest(action=action), self.assertRaises(NotImplementedError):
				self.machine.change_power_state(action)

	def test_atlas_operations_are_not_implemented(self):
		operations = {
			"grow_disk": lambda: self.machine.grow_disk(4000),
			"resize_machine": lambda: self.machine.resize_machine(4000, 8, 4000),
			"set_firewall": lambda: self.machine.set_firewall([], []),
			"attach_public_ip": lambda: self.machine.attach_public_ip("IPv4"),
			"detach_public_ip": lambda: self.machine.detach_public_ip("IPv4"),
			"set_termination_protection": lambda: self.machine.set_termination_protection(True),
			"terminate": lambda: self.machine.terminate(),
			"snapshot": lambda: self.machine.snapshot("image", {}),
		}
		with patch("cargo.atlas_client.AtlasClient") as atlas:
			for name, call in operations.items():
				with self.subTest(operation=name), self.assertRaises(NotImplementedError):
					call()

		self.assertEqual(atlas.from_settings.return_value.method_calls, [])
		self.assertEqual(frappe.db.get_value("Machine", self.machine.name, "status"), "Running")

	def test_the_periodic_sync_checks_generic_hosts_over_ssh(self):
		with (
			self.ssh(side_effect=Exception("no route to host")),
			patch("cargo.atlas_client.AtlasClient") as atlas,
			patch(f"{ObjectStorageCluster.__module__}.ObjectStorageCluster.sync_machines") as sync_machines,
		):
			atlas.from_settings.return_value.get_vm.return_value = {"current_state": "stopped"}
			sync_all_machines()

		self.assertEqual(frappe.db.get_value("Machine", self.machine.name, "status"), "Broken")
		sync_machines.assert_called()

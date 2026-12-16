# Copyright (c) 2026, Aradhya-Tripathi and Contributors
# See license.txt

import base64
import hashlib
import hmac
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import PropertyMock, patch

import frappe
from cloudtoolkit.ssh.client import DEFAULT_TIMEOUT_SECONDS
from frappe.integrations.doctype.webhook.webhook import (
	WEBHOOK_SECRET_HEADER,
	get_webhook_data,
	get_webhook_headers,
)
from frappe.tests import IntegrationTestCase
from frappe.utils import now_datetime
from frappe.utils.password import (
	delete_all_passwords_for,
	remove_encrypted_password,
	set_encrypted_password,
)

from cargo.cargo.doctype.machine.machine import Machine as MachineDoc
from cargo.client_models import GATEWAY, STORAGE
from cargo.object_storage.client import Client
from cargo.object_storage.doctype.object_storage_cluster.firewall import StorageFirewall
from cargo.object_storage.doctype.object_storage_cluster.object_storage_cluster import ObjectStorageCluster
from cargo.object_storage.doctype.object_storage_cluster.proxy import Proxy
from cargo.object_storage.doctype.object_storage_cluster.setup import Setup
from cargo.object_storage.doctype.object_storage_cluster.utils import (
	CLUSTER_SECRETS,
	REGION_HEADER,
	SOURCE,
	SOURCE_HEADER,
	configure_storage_cluster_webhook,
	ensure_no_other_cluster_serving_or_setting_up,
)
from cargo.testing import SETTINGS, use_test_settings


def garage_status(version: str) -> dict:
	return {"nodes": [{"id": "n1", "garageVersion": version, "isUp": True}]}


EXTRA_TEST_RECORD_DEPENDENCIES = []
IGNORE_TEST_RECORD_DEPENDENCIES = []


class IntegrationTestObjectStorageCluster(IntegrationTestCase):
	"""Releasing machines: a failed run leaves them alone, so the operator does it by hand."""

	def setUp(self):
		frappe.set_user("Administrator")
		use_test_settings()
		self.cluster = frappe.get_doc({"doctype": "Object Storage Cluster"}).insert()
		# vm_id is unique across the table, so it cannot be a fixed string per role.
		self.vm_ids: dict[str, str] = {}
		self.gateway = self.add_machine(GATEWAY)
		self.storage = self.add_machine(STORAGE)

	def add_machine(self, role: str) -> str:
		vm_id = f"vm-{role}-{frappe.generate_hash(length=8)}"
		machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"reference_doctype": self.cluster.doctype,
				"reference_name": self.cluster.name,
				"role": role,
				"disk_size_gb": 20,
				"vm_id": vm_id,
				"address": "10.0.0.1",
				"status": "Running",
			}
		).insert()
		self.vm_ids[machine.name] = vm_id
		self.cluster.append("machines", {"machine": machine.name, "role": role})
		self.cluster.save()

		return machine.name

	def _nothing_joined(self):
		"""Garage was never installed here, so nothing answers its address."""
		return patch.object(Setup, "healthy_nodes", return_value=set())

	def machine_names(self) -> set[str]:
		return {row.machine for row in frappe.get_doc("Object Storage Cluster", self.cluster.name).machines}

	def test_releasing_terminates_only_the_named_machines(self):
		with patch("cargo.atlas_client.AtlasClient") as atlas, self._nothing_joined():
			self.cluster.release_machines([self.storage])

		atlas.from_settings.return_value.terminate_vm.assert_called_once_with(self.vm_ids[self.storage])
		self.assertEqual(self.machine_names(), {self.gateway})
		self.assertEqual(frappe.db.get_value("Machine", self.storage, "status"), "Terminated")

	def test_releasing_lifts_the_termination_protection_first(self):
		frappe.db.set_value("Machine", self.storage, "is_termination_protected", 1)
		with patch("cargo.atlas_client.AtlasClient") as atlas, self._nothing_joined():
			self.cluster.release_machines([self.storage])

		client = atlas.from_settings.return_value
		client.set_vm_termination_protection.assert_called_once_with(self.vm_ids[self.storage], False)
		client.terminate_vm.assert_called_once_with(self.vm_ids[self.storage])

	def test_the_machine_row_outlives_the_release(self):
		with patch("cargo.atlas_client.AtlasClient"), self._nothing_joined():
			self.cluster.release_machines([self.storage])

		self.assertTrue(frappe.db.exists("Machine", self.storage))

	def test_a_machine_of_another_cluster_is_refused(self):
		with patch("cargo.atlas_client.AtlasClient") as atlas:
			with self.assertRaises(frappe.ValidationError):
				self.cluster.release_machines([self.storage, "not-ours"])

		atlas.from_settings.assert_not_called()
		self.assertEqual(self.machine_names(), {self.gateway, self.storage})

	def test_releasing_nothing_is_refused(self):
		with self.assertRaises(frappe.ValidationError):
			self.cluster.release_machines([])

	def test_a_cluster_being_set_up_cannot_be_released(self):
		self.cluster.db_set("status", "Setting Up")
		self.cluster.reload()

		with self.assertRaises(frappe.ValidationError):
			self.cluster.release_machines([self.storage])

		self.assertEqual(self.machine_names(), {self.gateway, self.storage})


class IntegrationTestClusterCredentials(IntegrationTestCase):
	"""Cargo mints its cluster's secrets itself, on the way in, and asks nobody for them."""

	def setUp(self):
		frappe.set_user("Administrator")
		use_test_settings()
		self.cluster = frappe.get_doc({"doctype": "Object Storage Cluster"}).insert()

	def secrets(self) -> dict[str, str]:
		return {name: self.cluster.get_password(name) for name in CLUSTER_SECRETS}

	def test_a_cluster_is_born_with_its_secrets(self):
		minted = self.secrets()

		self.assertEqual(len(set(minted.values())), len(CLUSTER_SECRETS))
		self.assertTrue(all(minted.values()))

	def test_saving_again_keeps_the_first_set(self):
		"""Every node of a cluster boots with the same secrets; re-minting would split it."""
		first = self.secrets()
		self.cluster.save()

		self.assertEqual(first, self.secrets())

	def test_a_node_cannot_be_installed_before_the_secrets_exist(self):
		delete_all_passwords_for("Object Storage Cluster", self.cluster.name)
		self.cluster.reload()

		with self.assertRaises(frappe.ValidationError) as raised:
			self.cluster.garage_setup.secrets

		self.assertIn("rpc_secret", str(raised.exception))

	def test_a_system_manager_can_see_the_admin_token(self):
		self.assertEqual(self.cluster.reveal_admin_token(), self.secrets()["admin_token"])

	def test_nobody_else_can_see_the_admin_token(self):
		frappe.set_user("Guest")
		self.addCleanup(frappe.set_user, "Administrator")

		with self.assertRaises(frappe.PermissionError):
			self.cluster.reveal_admin_token()


class IntegrationTestSingleActiveCluster(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		use_test_settings()
		self.cluster = frappe.get_doc({"doctype": "Object Storage Cluster"}).insert()
		self.vm_ids: dict[str, str] = {}
		self.gateway = self.add_machine(GATEWAY)
		frappe.db.set_value("Machine", self.gateway, "address", "fdaa:1::10")

	add_machine = IntegrationTestObjectStorageCluster.add_machine

	def test_a_second_active_cluster_is_refused(self):
		# A site that already serves has its own Active cluster, which would be refused first.
		frappe.db.set_value("Object Storage Cluster", {"status": "Active"}, "status", "Draft")
		self.cluster.db_set("status", "Active")
		other_cluster = frappe.get_doc({"doctype": "Object Storage Cluster"}).insert()
		other_cluster.status = "Active"

		with self.assertRaisesRegex(frappe.ValidationError, self.cluster.name):
			other_cluster.save()

	def test_a_generic_machine_cannot_join_a_cluster(self):
		generic = self.add_machine(STORAGE)
		frappe.db.set_value("Machine", generic, {"provider": "Generic", "vm_id": None})

		with self.assertRaisesRegex(frappe.ValidationError, generic):
			frappe.get_doc("Object Storage Cluster", self.cluster.name).save()

	def test_a_cluster_cannot_set_up_while_another_sets_up(self):
		frappe.db.set_value("Object Storage Cluster", {"status": "Setting Up"}, "status", "Draft")
		self.cluster.db_set("status", "Setting Up")
		other_cluster = frappe.get_doc({"doctype": "Object Storage Cluster"}).insert()

		with self.assertRaisesRegex(frappe.ValidationError, f"{self.cluster.name} is Setting Up"):
			ensure_no_other_cluster_serving_or_setting_up(other_cluster)


class IntegrationTestLiveClusterRelease(IntegrationTestCase):
	"""A cluster that has served holds data, so releasing a node can cost a copy."""

	def setUp(self):
		frappe.set_user("Administrator")
		use_test_settings()
		# Every test here activates a cluster, and the suite does not roll back between
		# tests. Only one cluster may be Active, so stand the earlier ones down.
		for name in frappe.get_all("Object Storage Cluster", filters={"status": "Active"}, pluck="name"):
			frappe.db.set_value("Object Storage Cluster", name, "status", "Draft")

		self.cluster = frappe.get_doc(
			{
				"doctype": "Object Storage Cluster",
				"replication_factor": 2,
				"rpc_secret": "rpc",
				"admin_token": "admin",
				"metrics_token": "metrics",
			}
		).insert()
		self.vm_ids: dict[str, str] = {}
		self.gateway = self.add_machine(GATEWAY)
		self.storage = [self.add_machine(STORAGE) for _ in range(3)]
		self.cluster.db_set({"status": "Active", "activated_on": frappe.utils.now_datetime()})
		self.cluster.reload()

	add_machine = IntegrationTestObjectStorageCluster.add_machine

	@contextmanager
	def _joined(self, names: list[str], is_draining: bool = False):
		with (
			patch.object(Setup, "healthy_nodes", return_value=set(names)),
			patch.object(Setup, "is_draining", return_value=is_draining),
		):
			yield

	def test_the_gateway_cannot_be_released(self):
		with self._joined(self.storage), self.assertRaises(frappe.ValidationError):
			self.cluster.release_machines([self.gateway])

	def test_a_released_gateway_leaves_dns_before_it_drains(self):
		second = self.add_machine(GATEWAY)
		frappe.db.set_value("Machine", self.gateway, "public_ipv4", "203.0.113.10")
		frappe.db.set_value("Machine", second, "public_ipv4", "203.0.113.11")
		self.cluster.reload()
		with (
			self._joined([self.gateway, second, *self.storage]),
			patch.object(ObjectStorageCluster, "_drain_and_release") as drain,
			patch("cargo.nginx.AtlasClient") as atlas,
		):
			atlas.from_settings.return_value.set_dns_records.side_effect = lambda *_, **__: (
				drain.run_as_pipeline.assert_not_called()
			)
			self.cluster.release_machines([self.gateway])

		drain.run_as_pipeline.assert_called_once_with([self.gateway])
		published = {
			call.args[0]: call.args[1]
			for call in atlas.from_settings.return_value.set_dns_records.call_args_list
		}
		self.assertEqual(published[f"s3-svc.{SETTINGS['wildcard_domain']}"], ["203.0.113.11"])

	def test_a_gateway_is_not_released_when_no_running_one_would_stay(self):
		second = self.add_machine(GATEWAY)
		frappe.db.set_value("Machine", self.gateway, "public_ipv4", "203.0.113.10")
		frappe.db.set_value("Machine", second, "status", "Stopped")
		self.cluster.reload()
		with (
			self._joined([self.gateway, second, *self.storage]),
			patch.object(ObjectStorageCluster, "_drain_and_release") as drain,
			self.assertRaisesRegex(frappe.ValidationError, "No running gateway would stay"),
		):
			self.cluster.release_machines([self.gateway])

		drain.run_as_pipeline.assert_not_called()

	def test_a_storage_node_cannot_come_before_the_gateway(self):
		cluster = frappe.get_doc({"doctype": "Object Storage Cluster"}).insert()

		with self.assertRaisesRegex(frappe.ValidationError, "gateway node before"):
			cluster.add_storage_node(cpu_millicores=1000, ram_gb=2, disk_gb=20)

	def test_any_dead_gateway_leaves_the_cluster_active_and_dns(self):
		second = self.add_machine(GATEWAY)
		frappe.db.set_value("Machine", second, "public_ipv4", "203.0.113.11")
		frappe.db.set_value("Machine", self.gateway, "status", "Terminated")
		self.cluster.reload()
		with patch("cargo.nginx.AtlasClient") as atlas:
			self.cluster.sync_machines()

		self.assertEqual(self.cluster.status, "Active")
		published = {
			call.args[0]: call.args[1]
			for call in atlas.from_settings.return_value.set_dns_records.call_args_list
		}
		self.assertEqual(published[f"s3-svc.{SETTINGS['wildcard_domain']}"], ["203.0.113.11"])

	def test_every_gateway_dead_fails_the_cluster(self):
		second = self.add_machine(GATEWAY)
		for gateway in (self.gateway, second):
			frappe.db.set_value("Machine", gateway, "status", "Terminated")
		self.cluster.reload()
		self.cluster.sync_machines()

		self.assertEqual(self.cluster.status, "Failed")

	def test_a_serving_node_is_drained_before_it_is_released(self):
		with (
			self._joined(self.storage),
			patch.object(ObjectStorageCluster, "_drain_and_release") as drain,
			patch("cargo.atlas_client.AtlasClient") as atlas,
		):
			self.cluster.release_machines([self.storage[0]])

		drain.run_as_pipeline.assert_called_once_with([self.storage[0]])
		atlas.from_settings.assert_not_called()
		self.assertEqual(frappe.db.get_value("Machine", self.storage[0], "status"), "Running")

	def test_serving_nodes_stay_when_too_few_copies_would_remain(self):
		with self._joined(self.storage), self.assertRaisesRegex(frappe.ValidationError, "replication"):
			self.cluster.release_machines([self.storage[0], self.storage[1]])

		self.assertEqual(frappe.db.get_value("Machine", self.storage[0], "status"), "Running")

	def test_a_running_pipeline_blocks_a_release(self):
		pipeline = frappe.get_doc(
			{
				"doctype": "Pipeline",
				"linked_doctype": self.cluster.doctype,
				"linked_docname": self.cluster.name,
				"main_method_name": "_drain_and_release",
				"main_method_title": "Drain and release",
				"status": "Running",
			}
		)
		with patch("cloudtoolkit.pipeline.doctype.pipeline.pipeline.enqueue_pipeline"):
			pipeline.insert(ignore_permissions=True)

		with self._joined(self.storage), self.assertRaisesRegex(frappe.ValidationError, "still running"):
			self.cluster.release_machines([self.storage[2]])

	def test_removing_from_the_layout_names_the_machines(self):
		with patch.object(Setup, "remove_machines_from_layout") as remove:
			self.cluster.remove_from_layout([self.storage[0]])

		remove.assert_called_once_with([self.storage[0]])

	def test_the_drain_waits_while_garage_moves_data(self):
		with (
			patch.object(Setup, "is_draining", return_value=True),
			patch.object(Setup, "skip_dead_nodes_left_out_of_layout") as skip,
			patch.object(ObjectStorageCluster, "defer_current_task") as defer,
		):
			self.cluster.wait_for_drain()

		skip.assert_called_once()
		defer.assert_called_once()

	def test_the_drain_waits_while_garage_moves_blocks(self):
		with (
			patch.object(Setup, "is_draining", return_value=False),
			patch.object(Setup, "get_nodes_moving_blocks", return_value=["one"]),
			patch.object(ObjectStorageCluster, "defer_current_task") as defer,
		):
			self.cluster.wait_for_drain()

		defer.assert_called_once()

	def test_the_drain_ends_once_garage_has_moved_the_data(self):
		with (
			patch.object(Setup, "is_draining", return_value=False),
			patch.object(Setup, "get_nodes_moving_blocks", return_value=[]),
			patch.object(ObjectStorageCluster, "defer_current_task") as defer,
		):
			self.cluster.wait_for_drain()

		defer.assert_not_called()

	def test_one_serving_node_refuses_the_whole_request(self):
		with self._joined(self.storage[:1]), self.assertRaises(frappe.ValidationError):
			self.cluster.release_machines([self.storage[0], self.storage[1]])

		self.assertEqual(frappe.db.get_value("Machine", self.storage[1], "status"), "Running")

	def test_a_node_out_of_the_layout_is_drained_while_garage_moves_data(self):
		"""A drain that failed leaves its machine behind, and its node no longer reads as
		joined. Releasing it again must still wait for Garage."""
		with (
			self._joined(self.storage[:2], is_draining=True),
			patch.object(ObjectStorageCluster, "_drain_and_release") as drain,
			patch("cargo.atlas_client.AtlasClient") as atlas,
		):
			self.cluster.release_machines([self.storage[2]])

		drain.run_as_pipeline.assert_called_once_with([self.storage[2]])
		atlas.from_settings.assert_not_called()

	def test_a_node_that_never_joined_can_be_released(self):
		with (
			self._joined(self.storage[:2]),
			patch("cargo.atlas_client.AtlasClient"),
		):
			self.cluster.release_machines([self.storage[2]])

		self.assertEqual(frappe.db.get_value("Machine", self.storage[2], "status"), "Terminated")

	def test_a_silent_garage_refuses_the_whole_thing(self):
		"""healthy_nodes() returns an empty set on Error, which must not read as
		"nothing is serving" on a cluster that has served."""
		with self._joined([]), self.assertRaises(frappe.ValidationError):
			self.cluster.release_machines([self.storage[0]])

	def test_a_cluster_that_never_served_may_release_a_broken_node(self):
		"""The setup case: Garage is unreachable because the run failed, and the machines
		it left behind are the whole reason this exists."""
		self.cluster.db_set("activated_on", None)
		self.cluster.reload()

		with self._joined([]), patch("cargo.atlas_client.AtlasClient"):
			self.cluster.release_machines([self.storage[0]])

		self.assertEqual(frappe.db.get_value("Machine", self.storage[0], "status"), "Terminated")


class IntegrationTestClusterPeers(IntegrationTestCase):
	"""Recording peers: one read of Garage, and only the machines that joined are written to."""

	def setUp(self):
		frappe.set_user("Administrator")
		use_test_settings()
		self.cluster = frappe.get_doc(
			{
				"doctype": "Object Storage Cluster",
				"rpc_secret": "rpc",
				"admin_token": "admin",
				"metrics_token": "metrics",
			}
		).insert()
		self.vm_ids: dict[str, str] = {}
		self.gateway = self.add_machine(GATEWAY)
		self.storage = self.add_machine(STORAGE)

	add_machine = IntegrationTestObjectStorageCluster.add_machine

	@contextmanager
	def _garage(self, joined: list[str]):
		"""Garage answering that `joined` are up, each tagged with its machine name."""
		nodes = {
			"nodes": [
				{"id": f"node{index}", "addr": "10.0.0.1:3901", "isUp": True, "role": {"tags": [name]}}
				for index, name in enumerate(joined)
			]
		}
		with (
			patch.object(Client, "status", return_value=nodes) as status,
			patch.object(Client, "layout", return_value={"stagedRoleChanges": []}) as layout,
			patch.object(Setup, "record_peers") as record,
		):
			yield SimpleNamespace(status=status, layout=layout), record

	def test_peers_are_read_once_and_written_to_joined_machines(self):
		with self._garage([self.gateway, self.storage]) as (admin, record):
			self.cluster.record_cluster_peers()

		self.assertEqual(admin.status.call_count, 1)
		self.assertEqual(admin.layout.call_count, 1)
		self.assertEqual(
			{call.args[0]["name"] for call in record.call_args_list}, {self.gateway, self.storage}
		)

	def test_a_machine_that_never_joined_is_not_written_to(self):
		with self._garage([self.gateway]) as (_, record):
			self.cluster.record_cluster_peers()

		self.assertEqual({call.args[0]["name"] for call in record.call_args_list}, {self.gateway})

	def test_nothing_is_written_when_garage_reports_no_peers(self):
		with self._garage([]) as (_, record):
			self.cluster.record_cluster_peers()

		record.assert_not_called()


class IntegrationTestClusterWebhook(IntegrationTestCase):
	"""A cluster reports its own status: inserting one points a webhook at Central."""

	def setUp(self):
		frappe.set_user("Administrator")
		use_test_settings()
		self.settings = frappe.get_doc("Cargo Settings")
		# Set per test: a test that takes it away must not leave the next one without one.
		self.set_secret("central-knows-this")

	def set_secret(self, secret: str) -> None:
		"""Written straight to the password store: this site's Cargo Settings is half filled
		in, so saving the whole thing would ask for every other field."""
		set_encrypted_password("Cargo Settings", "Cargo Settings", secret, "central_webhook_secret")
		frappe.clear_document_cache("Cargo Settings", "Cargo Settings")

	def webhook_of(self, cluster: ObjectStorageCluster):
		return frappe.get_doc("Webhook", f"object_storage_cluster-{cluster.name}")

	def insert_cluster(self) -> ObjectStorageCluster:
		return frappe.get_doc({"doctype": "Object Storage Cluster"}).insert()

	def test_a_new_cluster_gets_a_webhook_pointed_at_central(self):
		webhook = self.webhook_of(self.insert_cluster())

		self.assertEqual(webhook.webhook_doctype, "Object Storage Cluster")
		self.assertEqual(webhook.webhook_docevent, "on_update")
		self.assertEqual(webhook.request_method, "POST")
		self.assertEqual(webhook.request_url, SETTINGS["central_webhook_url"])
		self.assertTrue(webhook.request_url.startswith(self.settings.central_url))

	def test_only_a_settled_cluster_is_reported(self):
		webhook = self.webhook_of(self.insert_cluster())
		condition = webhook.condition

		self.assertTrue(frappe.safe_eval(condition, eval_locals={"doc": frappe._dict(status="Active")}))
		self.assertTrue(frappe.safe_eval(condition, eval_locals={"doc": frappe._dict(status="Failed")}))
		self.assertFalse(frappe.safe_eval(condition, eval_locals={"doc": frappe._dict(status="Setting Up")}))

	def test_the_report_names_the_region_and_the_cluster_state(self):
		cluster = self.insert_cluster()
		cluster.db_set("status", "Active")
		cluster.reload()

		report = get_webhook_data(cluster, self.webhook_of(cluster))

		self.assertEqual(report["region"], self.settings.region)
		self.assertEqual(report["region_id"], self.settings.region_id)
		self.assertEqual(report["service"], "storage")
		self.assertEqual(report["status"], "Available")
		self.assertEqual(report["service_endpoint"], f"https://s3-svc.{self.settings.wildcard_domain}")

	def test_the_delivery_names_cargo_as_its_sender(self):
		"""Central serves one endpoint for every plane, and routes on this header."""
		cluster = self.insert_cluster()

		headers = get_webhook_headers(cluster, self.webhook_of(cluster))

		self.assertEqual(headers[SOURCE_HEADER], SOURCE)
		self.assertEqual(headers[REGION_HEADER], self.settings.region)

	def test_a_failed_cluster_reports_itself_unavailable(self):
		cluster = self.insert_cluster()
		cluster.db_set("status", "Failed")
		cluster.reload()

		report = get_webhook_data(cluster, self.webhook_of(cluster))

		self.assertEqual(report["status"], "Not Available")

	def test_a_cargo_with_no_webhook_secret_makes_no_cluster(self):
		"""Nothing may post to Central unauthenticated, so the cluster does not get made."""
		remove_encrypted_password("Cargo Settings", "Cargo Settings", "central_webhook_secret")
		frappe.clear_document_cache("Cargo Settings", "Cargo Settings")

		with self.assertRaises(frappe.ValidationError):
			self.insert_cluster()

	def test_the_report_is_signed_with_the_secret_central_knows_this_cargo_by(self):
		"""Signed, not sent: the secret itself never leaves Cargo."""
		self.set_secret("shared-with-central")
		cluster = self.insert_cluster()
		webhook = self.webhook_of(cluster)

		self.assertTrue(webhook.enabled)
		self.assertTrue(webhook.enable_security)
		self.assertEqual(webhook.get_password("webhook_secret"), "shared-with-central")

		data = get_webhook_data(cluster, webhook)
		signature = base64.b64encode(
			hmac.new(b"shared-with-central", frappe.as_json(data).encode(), hashlib.sha256).digest()
		)

		# Frappe hands the signature back as bytes on some versions and str on others.
		header = get_webhook_headers(cluster, webhook)[WEBHOOK_SECRET_HEADER]

		self.assertEqual(frappe.as_unicode(header), signature.decode())

	def test_reconfiguring_rotates_the_secret_and_keeps_one_webhook(self):
		cluster = self.insert_cluster()
		self.set_secret("rotated")
		configure_storage_cluster_webhook(cluster)

		self.assertEqual(frappe.db.count("Webhook", {"name": f"object_storage_cluster-{cluster.name}"}), 1)
		self.assertEqual(self.webhook_of(cluster).get_password("webhook_secret"), "rotated")


class IntegrationTestProxyRouting(IntegrationTestCase):
	"""nginx on the gateways is the last step: a cluster is ready only once it serves, and
	setting up again is how a failed one is retried."""

	def setUp(self):
		frappe.set_user("Administrator")
		use_test_settings()
		# Only one cluster may be Active and these drive one there, without a rollback between
		# tests: stand the others down first, and this one down after.
		for name in frappe.get_all("Object Storage Cluster", filters={"status": "Active"}, pluck="name"):
			frappe.db.set_value("Object Storage Cluster", name, "status", "Draft")

		self.cluster = frappe.get_doc({"doctype": "Object Storage Cluster", "replication_factor": 1}).insert()
		self.addCleanup(frappe.db.set_value, "Object Storage Cluster", self.cluster.name, "status", "Draft")
		self.vm_ids: dict[str, str] = {}
		self.gateway = self.add_machine(GATEWAY)
		self.storage = self.add_machine(STORAGE)
		frappe.db.set_value("Machine", self.gateway, "public_ipv4", "203.0.113.10")
		self.cluster.reload()
		self.firewall = self.enterContext(patch.object(StorageFirewall, "apply"))

	add_machine = IntegrationTestObjectStorageCluster.add_machine

	@contextmanager
	def everything_joined(self, proxy=None, serving=True):
		"""Garage up on every node, so the flow has nothing to install and goes straight to
		verification and the proxy."""
		joined = {self.gateway, self.storage}
		with (
			patch.object(Setup, "healthy_nodes", return_value=joined),
			patch.object(Setup, "get_connected_nodes"),
			patch.object(Setup, "apply_staged_layout"),
			patch.object(Proxy, "install", **(proxy or {})) as installed,
			patch.object(Proxy, "is_serving", new_callable=PropertyMock, return_value=serving) as self.probe,
			patch("time.sleep"),
		):
			yield installed

	def run_flow(self):
		self.cluster._setup()
		self.cluster.reload()

	def test_every_gateway_failing_to_set_up_fails_the_cluster_and_names_them(self):
		with (
			patch.object(Setup, "healthy_nodes", return_value=set()),
			patch.object(ObjectStorageCluster, "start_setup_on_machine", return_value=False),
			patch.object(ObjectStorageCluster, "record_cluster_peers") as peers,
		):
			self.run_flow()

		self.assertEqual(self.cluster.status, "Failed")
		self.assertIn(self.gateway, self.cluster.error)
		peers.assert_not_called()

	def test_the_storage_firewall_is_set_before_any_node_joins(self):
		def set_up(machine):
			self.firewall.assert_called_once()
			return False

		with (
			patch.object(Setup, "healthy_nodes", return_value=set()),
			patch.object(ObjectStorageCluster, "start_setup_on_machine", side_effect=set_up) as started,
		):
			self.run_flow()

		started.assert_called()

	def test_a_cluster_is_ready_only_once_the_proxy_serves(self):
		with self.everything_joined() as installed:
			self.run_flow()

		installed.assert_called_once()
		self.assertEqual(self.cluster.status, "Active")

	def test_a_proxy_failure_fails_the_cluster_and_says_why(self):
		with self.everything_joined(proxy={"side_effect": RuntimeError("nginx -t failed")}):
			self.run_flow()

		self.assertEqual(self.cluster.status, "Failed")
		self.assertIn("nginx", self.cluster.error)
		self.assertIn("set up again", self.cluster.error)
		self.probe.assert_not_called()

	def test_a_proxy_that_never_answers_names_the_dns_to_point(self):
		with self.everything_joined(serving=False):
			self.run_flow()

		self.assertEqual(self.cluster.status, "Failed")
		self.assertIn("s3-svc.example.test", self.cluster.error)
		self.assertIn("203.0.113.10", self.cluster.error)

	def test_a_certificate_that_lands_late_still_counts(self):
		with self.everything_joined() as installed:
			self.probe.side_effect = [False, False, True]
			self.run_flow()

		installed.assert_called_once()
		self.assertEqual(self.cluster.status, "Active")

	def test_setting_up_again_retries_the_proxy_even_with_every_node_joined(self):
		with self.everything_joined(proxy={"side_effect": RuntimeError("apt mirror down")}):
			self.run_flow()
		self.assertEqual(self.cluster.status, "Failed")

		with self.everything_joined() as installed:
			self.run_flow()

		installed.assert_called_once()
		self.assertEqual(self.cluster.status, "Active")

	def test_setting_up_a_fully_joined_cluster_runs_the_flow_not_a_shortcut(self):
		with (
			patch.object(Setup, "status", return_value=garage_status("v2.3.0")),
			patch.object(Setup, "healthy_nodes", return_value={self.gateway, self.storage}),
			patch.object(ObjectStorageCluster, "_setup") as flow,
		):
			self.cluster.setup()

		flow.run_as_pipeline.assert_called_once()
		self.assertEqual(self.cluster.status, "Setting Up")

	def refused_setup(self, message: str):
		with (
			patch.object(ObjectStorageCluster, "_setup") as flow,
			self.assertRaisesRegex(frappe.ValidationError, message),
		):
			frappe.get_doc("Object Storage Cluster", self.cluster.name).setup()

		flow.run_as_pipeline.assert_not_called()

	def test_setup_is_refused_before_the_gateway_has_a_public_address(self):
		frappe.db.set_value("Machine", self.gateway, "public_ipv4", None)

		self.refused_setup("public IPv4")

	def test_a_live_cluster_whose_gateway_has_no_public_address_stays_active(self):
		"""Its traffic still flows the old way, so a refused setup must not fail it."""
		self.cluster.mark_cluster_status("Active")
		frappe.db.set_value("Machine", self.gateway, "public_ipv4", None)

		self.refused_setup("public IPv4")

		self.assertEqual(frappe.db.get_value("Object Storage Cluster", self.cluster.name, "status"), "Active")

	def test_a_live_cluster_on_an_older_garage_is_not_set_up_and_stays_active(self):
		"""Setup's nginx leaves CORS to Garage, and an older Garage would drop every bucket's
		rules, the dashboard's among them."""
		self.cluster.mark_cluster_status("Active")

		with patch.object(Setup, "status", return_value=garage_status("v2.1.0")):
			self.refused_setup("v2.1.0")

		self.assertEqual(frappe.db.get_value("Object Storage Cluster", self.cluster.name, "status"), "Active")

	def test_only_the_gateway_asks_atlas_for_a_public_address(self):
		with (
			patch("cargo.object_storage.doctype.object_storage_cluster.object_storage_cluster.base_image_id"),
			patch.object(MachineDoc, "request") as request,
			patch.object(ObjectStorageCluster, "save"),
		):
			self.cluster.add_node(GATEWAY, cpu_millicores=1000, ram_gb=1, disk_gb=10)
			self.cluster.add_node(STORAGE, cpu_millicores=1000, ram_gb=1, disk_gb=10)

		gateway_call, storage_call = request.call_args_list
		self.assertTrue(gateway_call.kwargs["has_public_ipv4"])
		self.assertFalse(storage_call.kwargs["has_public_ipv4"])

	def test_every_node_boots_on_ubuntu_24_04(self):
		with (
			patch(
				"cargo.object_storage.doctype.object_storage_cluster.object_storage_cluster.base_image_id"
			) as base_image,
			patch.object(MachineDoc, "request"),
			patch.object(ObjectStorageCluster, "save"),
		):
			self.cluster.add_node(GATEWAY, cpu_millicores=1000, ram_gb=1, disk_gb=10)
			self.cluster.add_node(STORAGE, cpu_millicores=1000, ram_gb=1, disk_gb=10)

		self.assertEqual([call.kwargs for call in base_image.call_args_list], [{"os_version": "24.04"}] * 2)

	def test_steps_that_install_over_ssh_outlast_the_ssh_calls_they_make(self):
		"""The worker's default is 300s against SSH's 600s, so an unmarked step would be
		killed partway through an install SSH would still have let finish."""
		for method in ("start_setup_on_machine", "install_proxy"):
			step = ObjectStorageCluster.__dict__[method]
			with self.subTest(method=method):
				self.assertEqual(step._queue, "long")
				self.assertGreater(step._timeout, DEFAULT_TIMEOUT_SECONDS)

	def test_a_metrics_exporter_that_will_not_install_fails_the_node(self):
		"""Nothing hands the node a token later, so setup is the only chance."""
		with (
			patch.object(Setup, "setup_machine"),
			patch.object(Setup, "install_metrics_exporter", side_effect=RuntimeError("vector refused")),
		):
			self.assertFalse(self.cluster.start_setup_on_machine(frappe.get_doc("Machine", self.gateway)))

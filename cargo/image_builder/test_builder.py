# Copyright (c) 2026, Aradhya-Tripathi and Contributors
# See license.txt

from unittest.mock import Mock, patch

from cloudtoolkit.ssh.client import SSHError, SSHResult
from frappe.tests import IntegrationTestCase

from cargo.atlas_client import AtlasError
from cargo.image_builder.doctype.pilot_image.builder import Builder


class IntegrationTestBuilder(IntegrationTestCase):
	"""How a build waits for a machine that Atlas calls running before it has booted."""

	def setUp(self):
		self.builder = Builder()

	def connect(self, **kwargs):
		return patch("cargo.image_builder.doctype.pilot_image.builder.socket.create_connection", **kwargs)

	def test_a_machine_that_answers_or_refuses_sshd_is_reachable(self):
		with self.connect() as connect:
			self.assertTrue(self.builder.is_reachable("fdaa:1::1d"))
		connect.assert_called_once_with(("fdaa:1::1d", 22), timeout=2)

		with self.connect(side_effect=ConnectionRefusedError):
			self.assertTrue(self.builder.is_reachable("fdaa:1::1d"))

	def test_a_machine_without_network_is_not_reachable(self):
		for error in (TimeoutError, OSError("No route to host")):
			with self.subTest(error=error), self.connect(side_effect=error):
				self.assertFalse(self.builder.is_reachable("fdaa:1::1d"))

	def test_sshd_that_is_not_up_yet_is_not_accepting_ssh(self):
		with patch("cloudtoolkit.ssh.client.SSHClient.run", side_effect=SSHError("refused")):
			self.assertFalse(self.builder.is_accepting_ssh("fdaa:1::1d", "key"))

	def test_a_local_failure_keeps_its_own_error(self):
		"""A missing ssh binary says more than a wait, so it is not treated as not ready."""
		with patch("cloudtoolkit.ssh.client.SSHClient.run", side_effect=FileNotFoundError("ssh")):
			with self.assertRaises(FileNotFoundError):
				self.builder.is_accepting_ssh("fdaa:1::1d", "key")

	def test_a_machine_that_cannot_resolve_names_has_no_internet_access(self):
		"""A machine resumed from a memory snapshot answers SSH before it can resolve names."""
		with patch("cloudtoolkit.ssh.client.SSHClient.run", return_value=SSHResult("unknown host", 2)) as run:
			self.assertFalse(self.builder.has_internet_access("fdaa:1::1d", "key"))

		self.assertIn("google.com", run.call_args.args[0])

	def test_each_check_names_why_the_machine_is_not_ready(self):
		cases = (
			((False, True, True), "network"),
			((True, False, True), "SSH"),
			((True, True, False), "internet"),
		)
		for (is_reachable, accepts_ssh, has_internet), reason in cases:
			with (
				self.subTest(reason=reason),
				patch.object(Builder, "is_reachable", return_value=is_reachable),
				patch.object(Builder, "is_accepting_ssh", return_value=accepts_ssh),
				patch.object(Builder, "has_internet_access", return_value=has_internet),
			):
				self.assertIn(reason, self.builder.get_unreachable_reason("fdaa:1::1d", "key"))

	def test_a_ready_machine_has_no_reason(self):
		with (
			patch.object(Builder, "is_reachable", return_value=True),
			patch.object(Builder, "is_accepting_ssh", return_value=True),
			patch.object(Builder, "has_internet_access", return_value=True),
		):
			self.assertIsNone(self.builder.get_unreachable_reason("fdaa:1::1d", "key"))

	def test_each_image_installs_auditd_before_it_provisions(self):
		with patch("cloudtoolkit.ssh.client.SSHClient.run") as run:
			self.builder.run_provision_script_on_build_machine("fdaa:1::1d", "key", {})

		self.assertEqual(run.call_count, 2)
		self.assertIn("augenrules --load", run.call_args_list[0].args[0])
		self.assertIn("IMAGE_TYPE", run.call_args_list[1].args[0])

	def test_a_baked_machine_is_flushed_before_it_is_photographed(self):
		"""Atlas snapshots a paused disk, so what is only in the page cache is lost."""
		with patch("cloudtoolkit.ssh.client.SSHClient.run") as run:
			self.builder.flush_build_machine("fdaa:1::1d", "key")

		self.assertEqual(run.call_args.args[0], "sync")

	def test_stop_waits_for_atlas_after_flushing(self):
		machine = Mock(vm_id="vm-builder", address="fdaa:1::1d")
		with (
			patch("cargo.atlas_client.AtlasClient.from_settings") as atlas,
			patch.object(Builder, "flush_build_machine") as flush,
			patch("cargo.image_builder.doctype.pilot_image.builder.time.sleep") as sleep,
		):
			client = atlas.return_value
			client.get_vm.side_effect = [
				{"current_state": state} for state in ("running", "running", "stopped")
			]
			client.set_power_state.side_effect = lambda *_: self.assertTrue(flush.called)
			self.builder.stop_build_machine(machine)

		client.set_power_state.assert_called_once_with("vm-builder", "stop")
		self.assertEqual(client.get_vm.call_count, 3)
		sleep.assert_called_once()

	def test_stopped_builder_does_not_need_ssh_on_retry(self):
		with (
			patch("cargo.atlas_client.AtlasClient.from_settings") as atlas,
			patch.object(Builder, "flush_build_machine") as flush,
		):
			atlas.return_value.get_vm.return_value = {"current_state": "stopped"}
			self.builder.stop_build_machine(Mock(vm_id="vm-builder"))
		flush.assert_not_called()

	def test_stop_without_flush_does_not_need_ssh(self):
		with (
			patch("cargo.atlas_client.AtlasClient.from_settings") as atlas,
			patch.object(Builder, "flush_build_machine") as flush,
		):
			atlas.return_value.get_vm.side_effect = [
				{"current_state": "running"},
				{"current_state": "stopped"},
			]
			self.builder.stop_build_machine(Mock(vm_id="vm-builder"), flush=False)
		flush.assert_not_called()
		atlas.return_value.set_power_state.assert_called_once_with("vm-builder", "stop")

	def test_failed_flush_does_not_request_stop(self):
		with (
			patch("cargo.atlas_client.AtlasClient.from_settings") as atlas,
			patch.object(Builder, "flush_build_machine", side_effect=SSHError("flush failed")),
		):
			atlas.return_value.get_vm.return_value = {"current_state": "running"}
			with self.assertRaisesRegex(SSHError, "flush failed"):
				self.builder.stop_build_machine(Mock())
		atlas.return_value.set_power_state.assert_not_called()

	def test_stop_timeout_fails_capture_preparation(self):
		with (
			patch("cargo.atlas_client.AtlasClient.from_settings") as atlas,
			patch.object(Builder, "flush_build_machine"),
			patch("cargo.image_builder.doctype.pilot_image.builder.time.monotonic", side_effect=[0, 301]),
		):
			atlas.return_value.get_vm.return_value = {"current_state": "running"}
			with self.assertRaisesRegex(AtlasError, "did not stop within"):
				self.builder.stop_build_machine(Mock())

	def test_failed_or_unknown_machine_state_is_not_captured(self):
		for state in ("failed", "paused", None):
			with self.subTest(state=state), patch("cargo.atlas_client.AtlasClient.from_settings") as atlas:
				atlas.return_value.get_vm.side_effect = [
					{"current_state": "running"},
					{"current_state": state},
				]
				with (
					patch.object(Builder, "flush_build_machine"),
					self.assertRaisesRegex(AtlasError, "did not stop"),
				):
					self.builder.stop_build_machine(Mock())

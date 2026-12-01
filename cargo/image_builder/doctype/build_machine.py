import frappe
from frappe import _
from frappe.utils import now_datetime

from cargo.atlas_client import AtlasClient, AtlasNotFound
from cargo.cargo.doctype.machine.machine import DEAD_MACHINE_STATES, Machine
from cargo.client_models import BUILDER
from cargo.image_builder.doctype.pilot_image.builder import Builder, get_build_spec

BUILDING_STATUSES = ("Provisioning", "Building", "Snapshotting")


class BuildMachineOwner:
	"""An image doctype that rents one build machine, builds on it and snapshots it. It needs
	`status`, `error`, `machine`, `snapshot_id` and `built_at` fields, plus `get_boot_image()`,
	`get_atlas_tags()`, `is_warm_image` and a `create_image()` that runs its pipeline.

	`take_snapshot` and `wait_for_snapshot` are plain here: the pipeline only tracks tasks a
	class declares itself, so each image declares them as `@task` and calls `super()`."""

	is_warm_image = False
	has_ssh_after_build = True

	@property
	def build_machine(self) -> Machine | None:
		if not self.machine:
			return None

		return frappe.get_doc("Machine", self.machine)

	def request_build_machine(self) -> None:
		"""Rent a machine to build on. `sync_machines` starts the build once it is running."""
		machine = Machine.request(owner=self, spec=get_build_spec(), base_image=self.get_boot_image()).name
		self.db_set({"machine": machine, "status": "Provisioning"})

	def sync_machines(self) -> None:
		"""Once the machine is live we can start the initial build process."""
		# Past this, the pipeline owns the machine: a finished build terminates it on purpose.
		if self.status != "Provisioning":
			return

		machine_status = frappe.db.get_value("Machine", self.machine, "status")
		if machine_status in DEAD_MACHINE_STATES:
			self.status = "Failed"
			self.error = f"Machine {self.machine} is dead. Status: {machine_status}"
			self.save()
			return

		if machine_status == "Running":
			self.status = "Building"
			self.save()
			self.create_image()
			return

		# Any thing other than Dead and Running is a transient state, wait for it.
		return

	def take_snapshot(self) -> None:
		"""Stop the build machine, then ask Atlas to capture its disk."""
		machine = self.build_machine
		Builder().stop_build_machine(machine, flush=self.has_ssh_after_build)

		self.snapshot_id = machine.snapshot(
			self.name,
			self.get_atlas_tags(),
			cache_image=self.is_warm_image,
			memory_snapshot=self.is_warm_image,
		)
		self.status = "Snapshotting"
		self.save()

	def wait_for_snapshot(self) -> None:
		"""Wait for Atlas to make the image. A deferred task is run again about once a minute."""
		atlas_image = AtlasClient.from_settings().get_snapshot(self.snapshot_id)
		status = atlas_image.get("status")
		if status in ("failed", "deleting", "archived"):
			frappe.throw(
				_("Atlas image {0} is {1}: {2}").format(
					self.snapshot_id, status, atlas_image.get("transfer_error") or _("Atlas gave no reason.")
				)
			)

		if status != "available":
			self.defer_current_task(_("Atlas is still making image {0}.").format(self.snapshot_id))
			return

		self.built_at = now_datetime()
		self.save()

	def on_pipeline_failure(self, pipeline) -> None:
		"""The pipeline engine has given up on this image. The machine is still running, but
		the image is not going to be built."""
		failed = frappe.db.get_value(
			"Pipeline Task",
			{"pipeline": pipeline.name, "status": "Failure"},
			["method_title", "traceback"],
			order_by="creation desc",
			as_dict=True,
		)
		stage = failed.method_title if failed else _("Build")
		if pipeline.is_force_failure_requested:
			stage = _("Stopped by request during: {0}").format(stage)
		traceback = ((failed and failed.traceback) or pipeline.pipeline_traceback or "").strip()

		# Recorded before the machine goes, so a failed release cannot hide why the build failed.
		self.status = "Failed"
		self.error = f"{stage}\n{traceback}"
		self.save()

		self.release_failed_build_machine()
		self.delete_atlas_image()

	def on_pipeline_success(self, pipeline) -> None:
		"""Record the completed image and release its stopped build machine."""
		self.status = "Completed"
		self.error = None
		self.save()

		self.release_build_machine()

	def release_build_machine(self) -> None:
		"""Let the build machine go. A refusal leaves it Broken and in the Error Log, which
		`Machine.terminate` records."""
		machine = self.build_machine
		if machine and machine.status != "Terminated":
			machine.terminate()

	def release_failed_build_machine(self) -> None:
		"""Let a failed build's machine go, unless Cargo Settings keeps it to debug.
		`terminate_kept_build_machines` lets it go once the setting is off."""
		if not frappe.db.get_single_value("Cargo Settings", "keep_failed_build_machines"):
			self.release_build_machine()

	def retire(self) -> None:
		"""Delete this image's Atlas image and mark it Retired. Throws while Atlas keeps it,
		leaving the image as it was for a later run."""
		if self.status not in ("Completed", "Failed"):
			frappe.throw(_("Only a finished build can be retired."))

		self.delete_atlas_image()
		self.status = "Retired"
		self.save()

	def delete_atlas_image(self) -> None:
		"""Delete the Atlas image this build took, so it cannot be booted. Throws while Atlas
		still has it, so the caller can try again."""
		if not self.snapshot_id:
			return

		client = AtlasClient.from_settings()
		try:
			# The snapshot is a System image, which Atlas protects from deletion.
			client.set_image_termination_protection(self.snapshot_id, enabled=False)
			client.delete_snapshot(self.snapshot_id)
			status = client.get_snapshot(self.snapshot_id).get("status")
		except AtlasNotFound:
			status = "deleted"

		# Atlas reclaims a deleting or archived image itself, and boots neither.
		if status not in ("deleted", "deleting", "archived"):
			frappe.throw(_("Atlas still has image {0}, which is {1}.").format(self.snapshot_id, status))

		self.db_set("snapshot_id", None)


def terminate_kept_build_machines() -> None:
	"""Terminate the build machines kept after failed builds, once Cargo Settings stops keeping them.
	A machine stays only while its image is still building on it."""
	if frappe.db.get_single_value("Cargo Settings", "keep_failed_build_machines"):
		return

	machines = frappe.get_all(
		"Machine",
		filters={"role": BUILDER, "status": ("not in", DEAD_MACHINE_STATES)},
		fields=["name", "reference_doctype", "reference_name"],
	)
	for machine in machines:
		image = frappe.db.get_value(
			machine.reference_doctype, machine.reference_name, ["status", "machine"], as_dict=True
		)
		if image and image.machine == machine.name and image.status in BUILDING_STATUSES:
			continue

		frappe.get_doc("Machine", machine.name).terminate()
		# One machine's termination must not roll back another's, which Atlas already let go.
		frappe.db.commit()  # nosemgrep

# Copyright (c) 2026, Aradhya-Tripathi and contributors
# For license information, please see license.txt
import json
import typing
from datetime import datetime

import frappe
from cloudtoolkit.pipeline.doctype.pipeline.decorators import flow, task
from cloudtoolkit.pipeline.doctype.pipeline.pipeline_builder import PipelineBuilder
from cloudtoolkit.pipeline.utils import deadlock_retry
from cloudtoolkit.ssh.client import read_script
from cloudtoolkit.ssh.output_log import OutputLog
from frappe import _
from frappe.utils import add_to_date, now_datetime

from cargo.atlas_client import PILOT_IMAGE_OS_TAGS, base_image_id
from cargo.cargo.doctype.machine.machine import Machine as MachineDoc
from cargo.image_builder.doctype.build_machine import BuildMachineOwner
from cargo.image_builder.doctype.pilot_image.apps import (
	get_apps_image_install_order,
	get_assets_url,
	get_latest_compatible_release,
	get_release_at,
	is_published,
)
from cargo.image_builder.doctype.pilot_image.builder import PROVISION_TIMEOUT, Builder
from cargo.image_builder.doctype.pilot_image.releases import (
	FRAPPE_REPO,
	PILOT_TARBALL_URL,
	get_frappe_head_commit,
	get_frappe_release,
	get_latest_pilot_release,
)

if typing.TYPE_CHECKING:
	from cargo.cargo.doctype.cargo_settings.cargo_settings import CargoSettings

# The readiness probes run in the task too.
BUILD_TIMEOUT = PROVISION_TIMEOUT + 60
DOMAIN_PROVIDER = ("image_builder", "conf", "pilot", "domain_provider.py")


class PilotImage(BuildMachineOwner, PipelineBuilder):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from cargo.image_builder.doctype.pilot_image_app.pilot_image_app import PilotImageApp

		app_commit: DF.Data
		apps: DF.Table[PilotImageApp]
		auto_retry_count: DF.Int
		build_log: DF.Code | None
		built_at: DF.Datetime | None
		error: DF.LongText | None
		frappe_branch: DF.Data
		frappe_commit: DF.Data
		frappe_version: DF.Data | None
		image_type: DF.Literal["Base", "Site", "Apps"]
		machine: DF.Link | None
		manually_failed: DF.Check
		pilot_version: DF.Data
		signup_app: DF.Data
		snapshot_id: DF.Data | None
		status: DF.Literal["Provisioning", "Building", "Snapshotting", "Completed", "Failed", "Retired"]
	# end: auto-generated types

	"""One build machine, provisioned and snapshotted into one Atlas image."""

	def before_insert(self) -> None:
		if self.frappe_branch not in get_frappe_branches():
			frappe.throw(_("Frappe branch {0} is not listed in Cargo Settings.").format(self.frappe_branch))

		if not self.frappe_commit:
			if self.image_type != "Base":
				frappe.throw(
					_("{0} images need the Frappe commit of the image they boot on.").format(self.image_type)
				)
			self.frappe_commit = get_frappe_head_commit(self.frappe_branch)

		if self.image_type == "Apps" and not (self.signup_app and self.app_commit):
			frappe.throw(_("Apps images need a signup app and its release commit."))

	def after_insert(self) -> None:
		"""Request a build machine from atlas."""
		self.request_build_machine()

	def get_boot_image(self) -> str:
		"""Base boots on Ubuntu, or on the branch's newest Base image when Cargo Settings updates
		Pilot in place. Site boots on the Base image of its build, and Apps on its Site image."""
		if self.image_type == "Base":
			return self.previous_base_image or base_image_id(minimal=True)

		boot_image_type = "Base" if self.image_type == "Site" else "Site"
		snapshot_id = frappe.db.get_value(
			"Pilot Image",
			{
				"pilot_version": self.pilot_version,
				"frappe_branch": self.frappe_branch,
				"frappe_commit": self.frappe_commit,
				"image_type": boot_image_type,
				"status": "Completed",
			},
			"snapshot_id",
		)

		if not snapshot_id:
			frappe.throw(
				_("The {0} image of Pilot {1} on Frappe {2} at {3} has not built yet.").format(
					boot_image_type, self.pilot_version, self.frappe_branch, self.frappe_commit[:7]
				)
			)

		return snapshot_id

	@property
	def build_settings(self) -> "CargoSettings":
		return frappe.get_cached_doc("Cargo Settings")

	@property
	def previous_base_image(self) -> str | None:
		"""The snapshot of the branch's newest completed Base image, which may be of an older
		Pilot release or Frappe commit. None unless Cargo Settings updates Pilot in place."""
		if not self.build_settings.update_pilot_in_base_image:
			return None

		return frappe.db.get_value(
			"Pilot Image",
			{"image_type": "Base", "status": "Completed", "frappe_branch": self.frappe_branch},
			"snapshot_id",
			order_by="creation desc",
		)

	def create_image(self) -> None:
		"""Build the pilot image on the machine."""
		if self.status != "Building":
			frappe.throw(_("Cannot build a pilot image that is not in 'Building' status."))

		self._create_image.run_as_pipeline()

	@frappe.whitelist()
	def stop_build(self) -> None:
		"""Stop the build."""
		if self.status == "Provisioning":
			self.status = "Failed"
			self.error = _("Build stopped by {0}.").format(frappe.session.user)
			self.manually_failed = True
			self.save()
			self.release_build_machine()
			return

		if self.status not in ("Building", "Snapshotting"):
			frappe.throw(_("Only a build in progress can be stopped."))

		pipeline = frappe.db.get_value(
			"Pipeline",
			{
				"linked_doctype": self.doctype,
				"linked_docname": self.name,
				"status": ("in", ("Queued", "Running")),
			},
		)
		if not pipeline:
			# Finished, with its callback still to run. The callback records the result.
			frappe.throw(_("The build has already finished. Its result is being recorded."))

		frappe.get_doc("Pipeline", pipeline).force_fail()
		self.manually_failed = True
		self.save()
		self.release_build_machine()

	@frappe.whitelist()
	def restart_build(self, automatic: bool = False) -> None:
		"""Build this image again from the start, on a new machine. Only a restart by the
		scheduler counts towards its automatic retries."""
		if self.status != "Failed":
			frappe.throw(_("Cannot restart a build that is not in 'Failed' status."))

		self.delete_atlas_image()
		self.release_failed_build_machine()

		self.apps = []
		self.built_at = None
		self.error = None
		self.build_log = None
		self.frappe_version = None
		self.manually_failed = False
		if automatic:
			self.auto_retry_count += 1
		self.save()
		self.request_build_machine()

	@frappe.whitelist()
	def set_auto_retry_count(self, count: int) -> None:
		"""Set how many automatic retries this image has used, such as 0 to let the scheduler
		retry it again."""
		if count < 0:
			frappe.throw(_("Automatic retries cannot be below 0."))

		self.auto_retry_count = count
		self.save()

	@flow
	def _create_image(self):
		# Pinned first: the provision script fetches the releases pinned here.
		self.pin_releases()
		self.run_provision_script()
		self.take_snapshot()
		self.wait_for_snapshot()

	@task(queue="long", timeout=3600)
	def take_snapshot(self) -> None:
		"""Stop the build machine, then ask Atlas to capture its disk."""
		super().take_snapshot()

	@task(queue="short")
	def wait_for_snapshot(self) -> None:
		"""Wait for Atlas to make the image."""
		super().wait_for_snapshot()

	@task(queue="short")
	@deadlock_retry(times=3)
	def pin_releases(self) -> None:
		"""Record the Frappe version, and the app releases an Apps image installs."""
		self.frappe_version = get_frappe_release(self.frappe_commit)

		self.apps = []
		if self.image_type == "Apps":
			release = get_release_at(self.signup_app, self.app_commit)
			for app in get_apps_image_install_order(release, self.frappe_version):
				self.append(
					"apps",
					{
						"app": app.name,
						"version": app.version,
						"branch": app.branch,
						"commit": app.commit,
						"repo": app.repo,
					},
				)

		self.save()

	@property
	def has_build_booting_on_it(self) -> bool:
		"""Whether a Site image is building on this Base image, or an Apps image on this Site image."""
		child_type = {"Base": "Site", "Site": "Apps"}.get(self.image_type)
		return bool(
			child_type
			and frappe.db.exists(
				"Pilot Image",
				{
					"image_type": child_type,
					"pilot_version": self.pilot_version,
					"frappe_branch": self.frappe_branch,
					"frappe_commit": self.frappe_commit,
					"status": ("in", ("Provisioning", "Building", "Snapshotting")),
				},
			)
		)

	@property
	def is_warm_image(self) -> bool:
		"""Base and Apps images are captured with memory; a Site image is disk only."""
		return self.image_type != "Site"

	def get_atlas_tags(self) -> dict[str, str]:
		"""The image's specification, which is what a search at Atlas asks for."""
		tags = {
			"purpose": "pilot",
			"pilot_version": self.pilot_version,
			"frappe_version": self.frappe_branch,
			"has_site": str(int(self.image_type != "Base")),
			**PILOT_IMAGE_OS_TAGS,
		}
		if self.signup_app:
			tags["app"] = self.signup_app

		for app in self.apps:
			tags[f"app_{app.app}"] = app.version

		return tags

	@task(queue="long", timeout=BUILD_TIMEOUT)
	def run_provision_script(self) -> None:
		"""Based on the image type run the provision script on the machine."""
		machine: MachineDoc = self.build_machine
		private_key = machine.get_password("ssh_private_key")
		builder = Builder()
		if reason := builder.get_unreachable_reason(machine.address, private_key):
			self.wait(reason, for_=300)
			return

		# Creating site is handled by the PilotImage doctype itself if required.
		with OutputLog(self, "build_log") as log:
			builder.run_provision_script_on_build_machine(
				machine.address,
				private_key,
				self.get_provision_environment(),
				on_output=log.write,
			)

	def get_provision_environment(self) -> dict[str, str]:
		"""What provision.sh reads. The bench, site and admin domain are the same for every
		image, so the script names those itself."""
		proxy_subnet = f"fdaa:{int(self.build_settings.region_id or 0):x}::/64"
		domain_provider = (
			read_script("cargo", *DOMAIN_PROVIDER)
			.replace('"__WILDCARD_DOMAIN__"', json.dumps(f"*.{self.build_settings.wildcard_domain}"))
			.replace('"__PROXY_SUBNET__"', json.dumps(proxy_subnet))
		)

		return {
			"VERSION": self.pilot_version,
			"FRAPPE_BRANCH": self.frappe_branch,
			"FRAPPE_COMMIT": self.frappe_commit,
			"WILDCARD_DOMAIN": self.build_settings.wildcard_domain or "",
			"PROXY_SUBNET": proxy_subnet,
			"DOMAIN_PROVIDER": domain_provider,
			"IMAGE_TYPE": self.image_type,
			"REQUIRED_APPS": "\n".join(
				f"{app.app} {app.repo} {app.branch} {app.commit}" for app in self.apps
			),
		}


def get_frappe_branches() -> list[str]:
	"""The Frappe branches listed in Cargo Settings."""
	return frappe.get_all(
		"Frappe Branch",
		filters={"parenttype": "Cargo Settings", "parentfield": "frappe_branches"},
		pluck="branch",
		order_by="idx asc",
	)


def get_newest_completed_image(image_type: str, frappe_branch: str) -> dict | None:
	return frappe.db.get_value(
		"Pilot Image",
		{"image_type": image_type, "frappe_branch": frappe_branch, "status": "Completed"},
		["pilot_version", "frappe_branch", "frappe_commit", "frappe_version"],
		order_by="creation desc",
		as_dict=True,
	)


def start_image(image: dict[str, str]) -> str | None:
	"""Insert `image`, which rents its build machine, unless it already has a build. Returns
	the image started."""
	if frappe.db.exists("Pilot Image", image):
		return None

	try:
		name = frappe.get_doc({"doctype": "Pilot Image", **image}).insert().name
		# Inserting rents a machine at Atlas, which a later rollback cannot give back.
		frappe.db.commit()  # nosemgrep
	except frappe.UniqueValidationError:
		# A run alongside this one inserted it first, before any machine was rented here.
		frappe.db.rollback()
		return None
	except Exception:
		frappe.db.rollback()
		frappe.log_error(
			title=f"Could not start a {image['image_type']} image of Pilot {image['pilot_version']}"
		)
		return None

	return name


def start_base_images(force: bool = False) -> list[str]:
	"""Start a Base image of the newest Pilot release on the head commit of each Frappe branch.
	A new Pilot release and a new Frappe commit both lead here, and the image is built once.
	`force` runs it while release tracking is off, and asks GitHub again for the release files."""
	if not (force or frappe.db.get_single_value("Cargo Settings", "track_pilot_releases")):
		return []

	pilot_version = get_latest_pilot_release()
	started = []
	for frappe_branch in get_frappe_branches():
		image = {
			"pilot_version": pilot_version,
			"frappe_branch": frappe_branch,
			"frappe_commit": get_frappe_head_commit(frappe_branch),
			"image_type": "Base",
		}
		assets = [
			PILOT_TARBALL_URL.format(version=pilot_version),
			get_assets_url(FRAPPE_REPO, "frappe", frappe_branch, image["frappe_commit"]),
		]
		if not all(is_published(url, use_cache=not force) for url in assets):
			continue
		if name := start_image(image):
			started.append(name)

	return started


def start_site_image() -> list[str]:
	"""Start a Site image on the newest completed Base image of each Frappe branch, when it has none."""
	started = []
	for frappe_branch in get_frappe_branches():
		base_image = get_newest_completed_image("Base", frappe_branch)
		if not base_image:
			continue

		site_image = {
			"pilot_version": base_image.pilot_version,
			"frappe_branch": frappe_branch,
			"frappe_commit": base_image.frappe_commit,
			"image_type": "Site",
		}
		existing_site_image = frappe.db.exists(
			"Pilot Image",
			{**site_image, "status": ("in", ["Completed", "Snapshotting", "Provisioning", "Building"])},
		)
		if existing_site_image:
			continue

		if name := start_image(site_image):
			started.append(name)

	return started


def start_app_images() -> list[str]:
	"""Start an Apps image of each signup app on the newest completed Site image of its Frappe branch."""
	started = []
	cargo_settings: CargoSettings = frappe.get_doc("Cargo Settings")
	for app in cargo_settings.signup_apps:
		site_image = get_newest_completed_image("Site", app.frappe_branch)
		if not site_image:
			continue

		release = get_latest_compatible_release(app.app, site_image.frappe_version)
		if not release:
			continue

		app_image = {
			"pilot_version": site_image.pilot_version,
			"frappe_branch": app.frappe_branch,
			"frappe_commit": site_image.frappe_commit,
			"image_type": "Apps",
			"signup_app": app.app,
			"app_commit": release.commit,
		}
		if name := start_image(app_image):
			started.append(name)

	return started


def retire_images() -> list[str]:
	"""Retire each kind of image its successor has replaced: Base and Site on each Frappe branch,
	and Apps for each signup app of the branch."""
	retirement_age = frappe.db.get_single_value("Cargo Settings", "image_retirement_age") or 0
	cutoff = add_to_date(now_datetime(), seconds=-retirement_age)
	retired = []
	for frappe_branch in get_frappe_branches():
		signup_apps = frappe.get_all("Signup App", {"frappe_branch": frappe_branch}, pluck="app")
		kinds = [{"image_type": "Base"}, {"image_type": "Site"}]
		kinds += [{"image_type": "Apps", "signup_app": app} for app in signup_apps]
		for kind in kinds:
			retired += retire_replaced_images({"frappe_branch": frappe_branch, **kind}, cutoff)

	return retired


def retire_replaced_images(filters: dict, cutoff: datetime) -> list[str]:
	"""Retire the finished images matching `filters` older than the newest completed one available
	since `cutoff`, so a warm image is always left. An image a build is still booting on waits for it."""
	successor_created = frappe.db.get_value(
		"Pilot Image",
		{**filters, "status": "Completed", "built_at": ("<=", cutoff)},
		"creation",
		order_by="creation desc",
	)
	if not successor_created:
		return []

	older_images = frappe.get_all(
		"Pilot Image",
		# This successor creation already accounts for the retirement age.
		{**filters, "status": ("in", ("Completed", "Failed")), "creation": ("<", successor_created)},
		pluck="name",
	)
	retired = []
	for name in older_images:
		image: PilotImage = frappe.get_doc("Pilot Image", name)
		if image.has_build_booting_on_it:
			continue

		try:
			image.retire()
			frappe.db.commit()  # nosemgrep
		except Exception:
			frappe.db.rollback()
			frappe.log_error(title=f"Could not retire Pilot Image {name}")
			continue

		retired.append(name)

	return retired


def on_doctype_update():
	# Earlier keys left out the Frappe commit and the signup app, and would refuse a new build.
	for old_key in ("unique_pilot_image_variant", "unique_pilot_image_build"):
		if frappe.db.has_index("tabPilot Image", old_key):
			frappe.db.sql_ddl(f"ALTER TABLE `tabPilot Image` DROP INDEX `{old_key}`")

	frappe.db.add_unique(
		"Pilot Image",
		["pilot_version", "image_type", "frappe_branch", "frappe_commit", "signup_app", "app_commit"],
		constraint_name="unique_pilot_image",
	)

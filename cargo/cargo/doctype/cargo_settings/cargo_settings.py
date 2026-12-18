# Copyright (c) 2026, Aradhya-Tripathi and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from cargo.image_builder.doctype.pilot_image.pilot_image import start_base_images


class CargoSettings(Document):
	"""Where Cargo reaches Atlas, Proxy, and Central. Shared by every service."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from cargo.cargo.doctype.frappe_branch.frappe_branch import FrappeBranch
		from cargo.cargo.doctype.signup_app.signup_app import SignupApp
		from cargo.image_builder.doctype.compliance_app.compliance_app import ComplianceApp
		from cargo.object_storage.doctype.signable_operation.signable_operation import SignableOperation

		admin_timeout_seconds: DF.Int
		atlas_tenant_id: DF.Int
		atlas_token: DF.Password
		atlas_url: DF.Data
		build_machine_cpu: DF.Int
		build_machine_disk_gb: DF.Int
		build_machine_memory: DF.Int
		cargo_url: DF.Data
		central_report_secret: DF.Password | None
		central_url: DF.Data
		central_webhook_enabled: DF.Check
		central_webhook_secret: DF.Password
		central_webhook_url: DF.Data | None
		compliance_apps: DF.Table[ComplianceApp]
		disk_critical_percent: DF.Int
		disk_degraded_percent: DF.Int
		first_storage_disk_growth_percent: DF.Percent
		frappe_branches: DF.Table[FrappeBranch]
		history_hours: DF.Int
		image_retirement_age: DF.Int
		is_letsencrypt_staging: DF.Check
		jwks_url: DF.Data
		keep_failed_build_machines: DF.Check
		last_repository_refresh: DF.Datetime | None
		last_usage_sample_at: DF.Datetime | None
		letsencrypt_account_key: DF.Password | None
		letsencrypt_email: DF.Data | None
		max_storage_node_disk: DF.Int
		minimum_admin_machines: DF.Int
		minimum_filer_machines: DF.Int
		minimum_mariadb_machines: DF.Int
		minimum_master_machines: DF.Int
		minimum_s3_machines: DF.Int
		minimum_volume_machines: DF.Int
		minimum_worker_machines: DF.Int
		node_offline_seconds: DF.Int
		one_click_repository_branch: DF.Data | None
		one_click_repository_url: DF.Data | None
		pause_usage_report: DF.Check
		region: DF.Data
		region_id: DF.Int
		signable_operations: DF.Table[SignableOperation]
		signing_key_id: DF.Data | None
		signing_private_key: DF.Password | None
		signup_apps: DF.Table[SignupApp]
		storage_disk_min_hours_between_growth: DF.Float
		storage_disk_predict_hours: DF.Int
		storage_node_spread: DF.Literal["Separate hosts", "Off"]
		storage_node_spread_within: DF.Data | None
		track_pilot_releases: DF.Check
		update_pilot_in_base_image: DF.Check
		usage_sample_minutes: DF.Int
		wildcard_domain: DF.Data
	# end: auto-generated types

	def validate(self) -> None:
		# Every consumer builds a domain from this, so it is canonicalised once, here.
		self.wildcard_domain = (self.wildcard_domain or "").strip().strip(".").lower()
		self.validate_signup_apps()
		self.validate_health_thresholds()
		self.validate_signable_operations()
		self.validate_seaweedfs_minimums()

	def validate_signup_apps(self) -> None:
		branches = {row.branch for row in self.frappe_branches}
		seen = set()
		for row in self.signup_apps:
			if row.frappe_branch not in branches:
				frappe.throw(
					_("Signup app {0} is on Frappe branch {1}, which is not listed.").format(
						row.app, row.frappe_branch
					)
				)
			if (row.app, row.frappe_branch) in seen:
				frappe.throw(_("Signup app {0} is listed twice on {1}.").format(row.app, row.frappe_branch))
			seen.add((row.app, row.frappe_branch))

	def validate_signable_operations(self) -> None:
		seen = set()
		for row in self.signable_operations:
			row.validate_operation()
			if row.operation in seen:
				frappe.throw(_("Signable operation {0} is listed twice.").format(row.operation))
			seen.add(row.operation)

	def validate_health_thresholds(self) -> None:
		for fieldname in ("disk_degraded_percent", "disk_critical_percent"):
			if not 1 <= self.get(fieldname) <= 100:
				frappe.throw(_("{0} must be between 1 and 100.").format(_(self.meta.get_label(fieldname))))

		for fieldname in ("node_offline_seconds", "admin_timeout_seconds", "history_hours"):
			if self.get(fieldname) < 1:
				frappe.throw(_("{0} must be at least 1.").format(_(self.meta.get_label(fieldname))))

		if self.disk_critical_percent >= self.disk_degraded_percent:
			frappe.throw(_("Disk Critical Percent must be lower than Disk Degraded Percent."))

	def validate_seaweedfs_minimums(self) -> None:
		fieldnames = (
			"minimum_master_machines",
			"minimum_filer_machines",
			"minimum_s3_machines",
			"minimum_mariadb_machines",
			"minimum_volume_machines",
			"minimum_admin_machines",
			"minimum_worker_machines",
		)
		for fieldname in fieldnames:
			if self.get(fieldname) < 1:
				frappe.throw(_("{0} must be at least 1.").format(_(self.meta.get_label(fieldname))))

	@frappe.whitelist()
	def build_base_images(self) -> list[str]:
		"""Start a Base image of the newest Pilot release on each Frappe branch head, if it has none."""
		return start_base_images(force=True)

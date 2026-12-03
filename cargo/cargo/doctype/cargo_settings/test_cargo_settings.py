# Copyright (c) 2026, Aradhya-Tripathi and Contributors
# See license.txt

import frappe
from frappe.tests import IntegrationTestCase

from cargo.testing import use_test_settings

# On IntegrationTestCase, the doctype test records and all
# link-field test record dependencies are recursively loaded
# Use these module variables to add/remove to/from that list
EXTRA_TEST_RECORD_DEPENDENCIES = []  # eg. ["User"]
IGNORE_TEST_RECORD_DEPENDENCIES = []  # eg. ["User"]


class IntegrationTestCargoSettings(IntegrationTestCase):
	"""Every service builds its domains from these settings, so they hold one canonical form."""

	def setUp(self) -> None:
		use_test_settings()

	def test_the_wildcard_domain_is_stored_in_one_canonical_form(self) -> None:
		settings = frappe.get_doc("Cargo Settings")

		for written in (" .Example.COM. ", "example.com ", ".example.com", "EXAMPLE.com"):
			settings.wildcard_domain = written
			settings.validate()

			self.assertEqual(settings.wildcard_domain, "example.com", f"from {written!r}")

	def test_an_empty_wildcard_domain_stays_empty(self) -> None:
		settings = frappe.get_doc("Cargo Settings")
		settings.wildcard_domain = None
		settings.validate()

		self.assertEqual(settings.wildcard_domain, "")

	def test_a_signup_app_must_be_on_a_listed_frappe_branch(self) -> None:
		settings = frappe.get_doc("Cargo Settings")
		settings.append("signup_apps", {"app": "erpnext", "frappe_branch": "version-14"})

		with self.assertRaises(frappe.ValidationError):
			settings.validate()

	def test_a_signup_app_is_listed_once_per_frappe_branch(self) -> None:
		settings = frappe.get_doc("Cargo Settings")
		row = settings.signup_apps[0]
		settings.append("signup_apps", {"app": row.app, "frappe_branch": row.frappe_branch})

		with self.assertRaises(frappe.ValidationError):
			settings.validate()

	def is_valid(self, **changes) -> bool:
		settings = frappe.get_doc("Cargo Settings")
		settings.update(changes)
		try:
			settings.validate()
			return True
		except frappe.ValidationError:
			return False

	def test_sane_health_thresholds_are_accepted(self) -> None:
		self.assertTrue(self.is_valid())
		self.assertTrue(self.is_valid(disk_critical_percent=1, disk_degraded_percent=100))

	def test_a_disk_percent_outside_one_to_one_hundred_is_refused(self) -> None:
		self.assertFalse(self.is_valid(disk_critical_percent=101, disk_degraded_percent=102))
		self.assertFalse(self.is_valid(disk_critical_percent=0))

	def test_disk_critical_must_be_lower_than_disk_degraded(self) -> None:
		self.assertFalse(self.is_valid(disk_critical_percent=25))

	def test_a_health_duration_of_zero_is_refused(self) -> None:
		self.assertFalse(self.is_valid(node_offline_seconds=0))
		self.assertFalse(self.is_valid(admin_timeout_seconds=0))
		self.assertFalse(self.is_valid(history_hours=0))

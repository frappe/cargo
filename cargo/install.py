import os
import typing

import frappe
from frappe import _

from cargo.issuer import initialize_signing_key

if typing.TYPE_CHECKING:
	from cargo.cargo.doctype.cargo_settings.cargo_settings import CargoSettings


ENROLMENT_VARS = (
	"CENTRAL_URL",
	"ATLAS_URL",
	"CARGO_URL",
	"REGION_ID",
	"REGION",
	"ATLAS_TOKEN",
	"ATLAS_TENANT_ID",
	"WILDCARD_DOMAIN",
	"CENTRAL_WEBHOOK_SECRET",
	"JWKS_URL",
)


def after_install() -> None:
	"""Take the upstreams setup.sh passed in. CI installs the app with none, so it skips
	this."""
	if os.getenv("CI"):
		return

	missing = [name for name in ENROLMENT_VARS if not os.getenv(name)]
	if missing:
		print(_("Set {0} before installing Cargo.").format(", ".join(missing)))

	record_upstreams()
	initialize_signing_key()
	complete_setup_wizard()
	keep_scheduler_awake()


def complete_setup_wizard() -> None:
	"""Frappe holds the desk at the setup wizard until someone walks it, and a Cargo host has
	nobody to. Nothing is answered: the site serves one app and took its configuration from
	the environment above."""
	if frappe.is_setup_complete():
		return

	from frappe.desk.page.setup_wizard.setup_wizard import setup_complete

	setup_complete({})


def keep_scheduler_awake() -> None:
	"""Frappe pauses the scheduler of a site under a Frappe Cloud domain when no user signed
	in for `dormant_days`. Nobody signs in to Cargo, and its jobs keep the region running."""
	frappe.db.set_single_value("System Settings", "dormant_days", 0)


def record_upstreams() -> None:
	"""Record the service URLs and credentials that the provisioner supplies."""
	settings: CargoSettings = frappe.get_single("Cargo Settings")
	settings.central_url = os.getenv("CENTRAL_URL")
	settings.atlas_url = os.getenv("ATLAS_URL")
	settings.cargo_url = os.getenv("CARGO_URL")
	settings.region_id = os.getenv("REGION_ID")
	settings.region = os.getenv("REGION")
	settings.atlas_token = os.getenv("ATLAS_TOKEN")
	settings.atlas_tenant_id = os.getenv("ATLAS_TENANT_ID")
	settings.wildcard_domain = os.getenv("WILDCARD_DOMAIN")
	settings.central_webhook_secret = os.getenv("CENTRAL_WEBHOOK_SECRET")
	settings.jwks_url = os.getenv("JWKS_URL")
	settings.letsencrypt_email = os.getenv("LETSENCRYPT_EMAIL")
	settings.save(ignore_permissions=True)

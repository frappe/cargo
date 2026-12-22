from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import frappe
from cloudtoolkit.ssh.client import SSHClient
from frappe.utils.password import remove_encrypted_password, set_encrypted_password

SETTINGS = {
	"central_url": "http://central.test",
	"central_webhook_url": "http://central.test/api/method/central.api.state_delivery.receive",
	"central_webhook_enabled": 1,
	"atlas_url": "http://atlas.test",
	"cargo_url": "http://cargo.test",
	"jwks_url": "http://atlas.test/api/atlas/jwks.json",
	"wildcard_domain": "example.test",
	"region_id": 1,
	"region": "test-region",
	"atlas_tenant_id": 0,
	# Release tracking is off unless a test turns it on, whatever ran before it.
	"track_pilot_releases": 0,
	"image_retirement_age": 3600,
	"update_pilot_in_base_image": 0,
	"storage_node_spread": "Separate hosts",
	"storage_node_spread_within": "",
	"disk_degraded_percent": 20,
	"disk_critical_percent": 10,
	"node_offline_seconds": 120,
	"admin_timeout_seconds": 5,
	"history_hours": 6,
	"minimum_master_machines": 3,
	"minimum_filer_machines": 2,
	"minimum_s3_machines": 2,
	"minimum_mariadb_machines": 2,
	"minimum_volume_machines": 2,
	"minimum_admin_machines": 1,
	"minimum_worker_machines": 2,
}
SECRETS = {
	"atlas_token": "test-atlas-token",
	"central_webhook_secret": "test-webhook-secret",
}
FRAPPE_BRANCHES = ("version-16", "develop")
SIGNUP_APPS = ("erpnext", "hrms", "helpdesk", "gameplan", "raven", "builder")
DATUM_SECRETS = ("datum_user_password", "insights_user_password", "default_user_password")


def use_test_settings() -> None:
	"""Stand Cargo Settings up for one test: a cluster cannot be inserted without them.

	Written inside the test's transaction, so it is rolled back with everything else and no
	site is left holding a made-up token."""
	for field, value in SETTINGS.items():
		frappe.db.set_single_value("Cargo Settings", field, value)

	for field, secret in SECRETS.items():
		set_encrypted_password("Cargo Settings", "Cargo Settings", secret, field)
		frappe.db.set_single_value("Cargo Settings", field, "*" * len(secret))

	set_frappe_branches(FRAPPE_BRANCHES)
	set_signup_apps(SIGNUP_APPS)
	set_compliance_apps({})
	set_signable_operations(
		(
			("list_objects_v2", "Prefix, Delimiter, MaxKeys, ContinuationToken", 300),
			("get_object", "Key", 300),
			("put_object", "Key, ContentType", 3600),
			("delete_objects", "", 300),
		)
	)
	frappe.clear_document_cache("Cargo Settings", "Cargo Settings")


def set_frappe_branches(branches: tuple[str, ...]) -> None:
	set_settings_rows("frappe_branches", "Frappe Branch", "branch", branches)


def set_signup_apps(apps: tuple[str, ...], frappe_branch: str = FRAPPE_BRANCHES[0]) -> None:
	set_settings_rows("signup_apps", "Signup App", "app", apps, frappe_branch=frappe_branch)


def set_compliance_apps(compliance_apps: dict[str, str]) -> None:
	"""Replace the compliance apps of each signup app, given as a comma separated list."""
	frappe.db.delete("Compliance App", {"parenttype": "Cargo Settings", "parentfield": "compliance_apps"})
	for index, (signup_app, apps) in enumerate(compliance_apps.items(), start=1):
		frappe.get_doc(
			{
				"doctype": "Compliance App",
				"parent": "Cargo Settings",
				"parenttype": "Cargo Settings",
				"parentfield": "compliance_apps",
				"idx": index,
				"signup_app": signup_app,
				"compliance_apps": apps,
			}
		).db_insert()


def set_signable_operations(rows: tuple[tuple[str, str, int], ...]) -> None:
	frappe.db.delete("Signable Operation", {"parenttype": "Cargo Settings"})
	for index, (operation, parameters, expiry_seconds) in enumerate(rows, start=1):
		frappe.get_doc(
			{
				"doctype": "Signable Operation",
				"parent": "Cargo Settings",
				"parenttype": "Cargo Settings",
				"parentfield": "signable_operations",
				"idx": index,
				"operation": operation,
				"parameters": parameters,
				"expiry_seconds": expiry_seconds,
			}
		).db_insert()
	frappe.clear_document_cache("Cargo Settings", "Cargo Settings")


def set_settings_rows(
	parentfield: str, doctype: str, column: str, values: tuple[str, ...], **fields: str
) -> None:
	"""Replace the rows of a Cargo Settings table, without saving the whole Single."""
	frappe.db.delete(doctype, {"parenttype": "Cargo Settings", "parentfield": parentfield})
	for index, value in enumerate(values, start=1):
		frappe.get_doc(
			{
				"doctype": doctype,
				"parent": "Cargo Settings",
				"parenttype": "Cargo Settings",
				"parentfield": parentfield,
				"idx": index,
				column: value,
				**fields,
			}
		).db_insert()


def reset_datum_server() -> None:
	"""Clear the datum host between tests: a Single has no row to delete, and its secrets
	live apart."""
	frappe.db.delete("Singles", {"doctype": "Datum Server"})
	for field in DATUM_SECRETS:
		remove_encrypted_password("Datum Server", "Datum Server", field)

	frappe.clear_document_cache("Datum Server", "Datum Server")


@contextmanager
def nginx_over_ssh() -> Generator[tuple[Mock, dict[str, str]]]:
	"""SSH that runs nothing, a certificate that is already issued, and the nginx config each host
	would have been sent, by host."""
	configs: dict[str, str] = {}

	def put(client: SSHClient, source: Path, destination: str, **_) -> None:
		if destination.endswith(".conf"):
			configs[client.host] = Path(source).read_text()

	certificate = Mock(certificate="certificate-pem")
	certificate.get_password.return_value = "private-key-pem"
	with (
		patch.object(SSHClient, "run", autospec=True) as run,
		patch.object(SSHClient, "rsync", autospec=True, side_effect=put),
		patch("cargo.nginx.get_service_certificate", return_value=certificate),
	):
		yield run, configs

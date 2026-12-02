import json
from dataclasses import dataclass
from pathlib import Path

import frappe
import requests
from frappe import _
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import Version


@dataclass(frozen=True)
class AppRelease:
	"""One marketplace release, pinned to the commit the image installs."""

	name: str
	version: str
	repo: str
	commit: str
	branch: str
	requires: tuple[str, ...]


def get_registry_path() -> Path:
	"""Pilot keeps the marketplace registry here and refreshes it on its own."""
	return Path(frappe.utils.get_bench_path()).parent.parent / "system" / "registry-cache"


def get_assets_url(repo: str, app: str, branch: str, commit: str) -> str:
	"""The checksum Pilot reads first when it downloads an app's prebuilt assets."""
	tag = f"assets-{branch.replace('/', '-')}"
	return f"{repo.removesuffix('.git')}/releases/download/{tag}/{app}-{commit}.tar.gz.sha256"


def is_published(url: str, use_cache: bool = True) -> bool:
	"""Whether a GitHub release file exists. `use_cache=False` asks GitHub again."""
	# The image starters ask on every run until the file is published, so keep each answer a while.
	cache_key = f"cargo:prebuilt-assets:{url}"
	exists = frappe.cache.get_value(cache_key) if use_cache else None
	if exists is None:
		exists = ask_github_if_published(url)
		frappe.cache.set_value(cache_key, exists, expires_in_sec=600)

	return exists


def ask_github_if_published(url: str) -> bool:
	# GitHub redirects a published file to its storage and answers 404 for a missing one.
	response = requests.head(url, timeout=10)
	if response.is_redirect:
		return True

	if response.status_code != 404:
		frappe.log_error(
			title="Could not check a release file on GitHub",
			message=f"HEAD {url} answered {response.status_code}:\n{response.text[:1000]}",
		)

	return False


def get_registry_releases(app: str) -> list[dict]:
	app_registry_file = get_registry_path() / "apps" / f"{app}.json"
	if not app_registry_file.exists():
		frappe.throw(_("App registry file not found for {0}.").format(app))

	return json.loads(app_registry_file.read_text())["releases"]


def to_app_release(app: str, release: dict) -> AppRelease:
	"""The release, with the repository the marketplace lists for `app`: apps such as compliance
	apps live outside the frappe org."""
	listed_apps = json.loads((get_registry_path() / "apps.json").read_text())
	repo = next((listed["repo"] for listed in listed_apps if listed["name"] == app), None)
	if not repo:
		frappe.throw(_("{0} has no repository in the marketplace registry.").format(app))

	return AppRelease(
		name=app,
		version=release["version"],
		repo=repo,
		commit=release["commit"],
		branch=release["branch"],
		requires=tuple(release.get("dependencies") or {}),
	)


def is_compatible(release: dict, frappe_version: Version) -> bool:
	# A develop Frappe reports a pre-release, which only matches when allowed, as in Pilot.
	try:
		return bool(release.get("frappe_core")) and frappe_version in SpecifierSet(
			release["frappe_core"], prereleases=True
		)
	except InvalidSpecifier:
		return False


def get_latest_compatible_release(app: str, frappe_version: str) -> AppRelease | None:
	"""The newest release of `app` that runs on `frappe_version`, if it has one."""
	version = Version(frappe_version)
	compatible = [release for release in get_registry_releases(app) if is_compatible(release, version)]
	if not compatible:
		return None

	return to_app_release(app, max(compatible, key=lambda release: Version(release["version"])))


def get_release_at(app: str, commit: str) -> AppRelease:
	"""The release of `app` made from `commit`."""
	for release in get_registry_releases(app):
		if release["commit"] == commit:
			return to_app_release(app, release)

	frappe.throw(_("{0} has no release at commit {1}.").format(app, commit))


def get_signup_apps() -> list[str]:
	"""The signup apps listed in Cargo Settings."""
	return frappe.get_all(
		"Signup App",
		filters={"parenttype": "Cargo Settings", "parentfield": "signup_apps"},
		pluck="app",
		order_by="idx asc",
	)


def get_compliance_apps(signup_app: str) -> list[str]:
	"""The compliance apps Cargo Settings lists for `signup_app`."""
	compliance_apps = frappe.db.get_value(
		"Compliance App",
		{"parenttype": "Cargo Settings", "parentfield": "compliance_apps", "signup_app": signup_app},
		"compliance_apps",
	)
	return [app.strip() for app in (compliance_apps or "").split(",") if app.strip()]


def get_apps_image_install_order(release: AppRelease, frappe_version: str) -> list[AppRelease]:
	"""The install order of signup app `release`, then of each compliance app listed for it at
	its newest compatible release."""
	install_order = {app.name: app for app in get_install_order(release, frappe_version)}
	for compliance_app in get_compliance_apps(release.name):
		compliance_release = get_latest_compatible_release(compliance_app, frappe_version)
		if not compliance_release:
			frappe.throw(
				_("Compliance app {0} of {1} has no compatible release for Frappe {2}.").format(
					compliance_app, release.name, frappe_version
				)
			)

		for app in get_install_order(compliance_release, frappe_version):
			# Keyed by name, so an app already pinned at the signup app's commit keeps that pin.
			install_order.setdefault(app.name, app)

	return list(install_order.values())


def get_install_order(release: AppRelease, frappe_version: str) -> list[AppRelease]:
	"""`release` and every app it requires, each after what it requires. A requirement takes
	its newest compatible release."""
	install_order = []
	for requirement in release.requires:
		requirement_release = get_latest_compatible_release(requirement, frappe_version)
		if not requirement_release:
			frappe.throw(
				_("{0} requires {1}, which has no compatible release for Frappe {2}.").format(
					release.name, requirement, frappe_version
				)
			)

		for required in get_install_order(requirement_release, frappe_version):
			if required not in install_order:
				install_order.append(required)

	install_order.append(release)
	return install_order

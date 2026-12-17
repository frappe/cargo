"""The steps that set up a SeaweedFS machine, as pyinfra operations. Each stage runs on one
machine through `host.run_stage`, as its own pipeline task."""

import io
import json
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import frappe
from pyinfra import host
from pyinfra.api.operation import OperationMeta
from pyinfra.facts.server import Arch
from pyinfra.operations import apt, files, mysql, server, systemd

from cargo.atlas_client import host_port

if TYPE_CHECKING:
	from cargo.object_storage.doctype.seaweedfs_cluster_service.seaweedfs_cluster_service import (
		SeaweedFSClusterService,
	)

ARCHITECTURES = {"x86_64": "amd64", "aarch64": "arm64"}
ADMIN_LOGIN = "/etc/seaweedfs/admin.login"
ADMIN_SCRIPT_CONFIG = "/etc/seaweedfs/admin_script.json"


def install_seaweedfs(version: str) -> OperationMeta:
	"""The open-source (Apache-2.0) release from GitHub, checked against its published md5. The
	large_disk build lifts the 30 GB volume size limit. Returns the step that points `weed` at it,
	which changes when the version does."""
	architecture = ARCHITECTURES[host.get_fact(Arch)]
	url = f"https://github.com/seaweedfs/seaweedfs/releases/download/{version}/linux_{architecture}_large_disk.tar.gz"
	release = f"/opt/seaweedfs/{version}"

	server.user(
		name="Add the seaweedfs user",
		user="seaweedfs",
		system=True,
		shell="/usr/sbin/nologin",
		ensure_home=False,
	)
	files.directory(name="Create /etc/seaweedfs", path="/etc/seaweedfs", mode="755")
	files.directory(name=f"Create {release}", path=release, mode="755")
	files.download(name=f"Download SeaweedFS {version}", src=url, dest=f"{release}/weed.tar.gz")
	unpack = (
		f"test -x {release}/weed || {{"
		f' [ "$(md5sum {release}/weed.tar.gz | cut -d" " -f1)" = "$(curl -fsSL {url}.md5 | cut -d" " -f1)" ]'
		f" && tar -xzf {release}/weed.tar.gz -C {release} weed"
		f" || {{ rm -f {release}/weed.tar.gz; exit 1; }}; }}"
	)
	server.shell(name=f"Unpack SeaweedFS {version}", commands=[unpack])
	return files.link(
		name="Point /usr/local/bin/weed at it", path="/usr/local/bin/weed", target=f"{release}/weed"
	)


def set_up_mariadb(database_password: str | None) -> None:
	"""The filers' metadata store, hardened as Pilot's secure_installation does before anything
	uses it. The database and user only on the primary, given its password: replication brings
	them to the replica."""
	apt.packages(name="Install MariaDB", packages=["mariadb-server"], update=True, cache_time=3600)
	systemd.service(name="Start MariaDB", service="mariadb.service", running=True, enabled=True)
	# Root keeps logging in over the local socket only, as Debian sets it up.
	mysql.sql(
		name="Secure MariaDB",
		sql="DROP USER IF EXISTS ''@'localhost'; DROP USER IF EXISTS ''@'%'; DROP DATABASE IF EXISTS test;",
	)
	if not database_password:
		return

	mysql.database(
		name="Create the seaweedfs database", database="seaweedfs", charset="utf8mb4", collate="utf8mb4_bin"
	)
	mysql.user(
		name="Create the seaweedfs user", user="seaweedfs", user_hostname="%", password=database_password
	)
	mysql.privileges(
		name="Grant it the seaweedfs database",
		user="seaweedfs",
		user_hostname="%",
		privileges=["ALL"],
		database="seaweedfs",
	)


def start_services(services: list["SeaweedFSClusterService"], weed_changed: bool) -> dict[str, OperationMeta]:
	"""Each service's directories, files and unit, then starts it. A unit restarts when its files
	changed, or when `weed` did. Returns each unit's start step: one failing does not stop the rest."""
	started = {}
	for service in services:
		for directory in service.directories:
			files.directory(
				name=f"Create {directory}", path=directory, user="seaweedfs", group="seaweedfs", mode="750"
			)

		files_changed = False
		for path, template, mode in service.templates:
			put = files.put(
				name=f"Write {path}",
				# nosemgrep: frappe-ssti -- template paths are fixed files shipped with the app.
				src=io.StringIO(frappe.render_template(template, service.get_context(), is_path=True)),
				dest=path,
				user="root",
				group="seaweedfs",
				mode=mode,
			)
			files_changed = put.will_change or files_changed

		started[service.unit] = systemd.service(
			name=f"Start {service.unit}",
			service=service.unit,
			running=True,
			enabled=True,
			daemon_reload=True,
			restarted=files_changed or (weed_changed and service.service != "mariadb"),
			_ignore_errors=True,
		)
	return started


def configure_admin(admin: "SeaweedFSClusterService") -> OperationMeta:
	"""Loads Cargo's maintenance script into the admin over its HTTP API, the only way in:
	admin.toml has no admin_script section. Logs in as the login page does, reading the password
	from a root-only file so it stays off the command line. The config replaces the job's whole
	config, so it keeps the job enabled too."""
	context = admin.get_context()
	config = {
		"adminRuntime": {"enabled": True},
		"adminConfigValues": {
			"script": {"stringValue": context["admin_script"]},
			"run_interval_minutes": {"int64Value": str(context["maintenance_interval_minutes"])},
		},
	}
	files.put(
		name="Write the admin login",
		src=io.StringIO(urlencode({"username": "admin", "password": context["admin_password"]})),
		dest=ADMIN_LOGIN,
		user="root",
		group="root",
		mode="600",
	)
	files.put(
		name="Write the admin script config",
		src=io.StringIO(json.dumps(config)),
		dest=ADMIN_SCRIPT_CONFIG,
		user="root",
		group="root",
		mode="600",
	)

	url = f"http://{host_port(context['address'], context['port'])}"
	load = (
		"jar=$(mktemp) && trap 'rm -f \"$jar\"' EXIT"
		f' && token=$(curl -fsS --retry 10 --retry-connrefused --retry-delay 3 -c "$jar" {url}/login'
		' | grep -o \'name="csrf_token" value="[^"]*"\' | cut -d\'"\' -f4)'
		f' && curl -fsS -b "$jar" -c "$jar" -o /dev/null -d @{ADMIN_LOGIN} -d "csrf_token=$token" {url}/login'
		f' && curl -fsS -b "$jar" -o /dev/null -X PUT -H "Content-Type: application/json"'
		f" --data-binary @{ADMIN_SCRIPT_CONFIG} {url}/api/plugin/job-types/admin_script/config"
	)
	return server.shell(name="Load the admin script", commands=[load])

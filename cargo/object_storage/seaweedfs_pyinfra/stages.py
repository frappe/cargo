"""The steps that set up a SeaweedFS machine, as pyinfra operations. Each stage runs on one
machine through `host.run_stage`, as its own pipeline task."""

import io
import json
import shlex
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
REPLICATION_SQL = "/etc/mysql/replicate-primary.sql"
REPLICATION_USER = "replicator"
# Where the S3 gateways keep every bucket in the filer.
BUCKETS = "/buckets/"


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


def set_up_mariadb(mariadb: "SeaweedFSClusterService") -> None:
	"""MariaDB with Cargo's config, hardened as Pilot's secure_installation does. The config, and
	with it the binlog, is in place before anything is written, so a replica can replay it all."""
	apt.packages(name="Install MariaDB", packages=["mariadb-server"], update=True, cache_time=3600)
	config_changed = write_files(mariadb)
	systemd.service(
		name="Start MariaDB", service="mariadb.service", running=True, enabled=True, restarted=config_changed
	)
	# Root keeps logging in over the local socket only, as Debian sets it up. Kept out of the
	# binlog: each machine does this itself, and a replica's own writes would break replication.
	mysql.sql(
		name="Secure MariaDB",
		sql=(
			"SET SESSION sql_log_bin = 0;"
			" DROP USER IF EXISTS ''@'localhost'; DROP USER IF EXISTS ''@'%'; DROP DATABASE IF EXISTS test;"
		),
	)


def set_up_mariadb_primary(
	mariadb: "SeaweedFSClusterService", database_password: str, replication_password: str
) -> None:
	"""The database and user the filers use, and the user a replica copies them with. Replication
	brings both users to the replica."""
	set_up_mariadb(mariadb)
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
	mysql.user(
		name="Create the replication user",
		user=REPLICATION_USER,
		user_hostname="%",
		password=replication_password,
	)
	mysql.privileges(
		name="Let it read the binlog",
		user=REPLICATION_USER,
		user_hostname="%",
		privileges=["REPLICATION SLAVE"],
	)


def set_up_mariadb_replica(
	mariadb: "SeaweedFSClusterService", primary_address: str, replication_password: str
) -> None:
	"""Replays the primary's binlog from the start, and keeps following it. Replication is set up
	once; the password goes through a root-only file, off the command line. Fails unless both
	replication threads run."""
	set_up_mariadb(mariadb)
	change_master = (
		f"CHANGE MASTER TO MASTER_HOST='{primary_address}', MASTER_PORT={mariadb.port},"
		f" MASTER_USER='{REPLICATION_USER}', MASTER_PASSWORD='{replication_password}',"
		" MASTER_USE_GTID=slave_pos;\nSTART SLAVE;\n"
	)
	files.put(
		name="Write the replication setup",
		src=io.StringIO(change_master),
		dest=REPLICATION_SQL,
		user="root",
		group="root",
		mode="600",
	)
	replicate = f"[ -n \"$(mariadb -NBe 'SHOW SLAVE STATUS')\" ] || mariadb < {REPLICATION_SQL}"
	server.shell(name="Replicate the primary", commands=[replicate])
	check = (
		"for attempt in $(seq 30); do"
		" status=$(mariadb -e 'SHOW SLAVE STATUS\\G');"
		' echo "$status" | grep -q "Slave_IO_Running: Yes"'
		' && echo "$status" | grep -q "Slave_SQL_Running: Yes" && exit 0;'
		" sleep 2;"
		' done; echo "$status" | grep -E "Running:|Last_.*Error:"; exit 1'
	)
	server.shell(name="Check that replication runs", commands=[check])


def write_files(service: "SeaweedFSClusterService") -> bool:
	"""Writes the service's unit and config files; whether any changed."""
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
	return files_changed


def start_services(services: list["SeaweedFSClusterService"], weed_changed: bool) -> dict[str, OperationMeta]:
	"""Each service's directories, files and unit, then starts it. A unit restarts when its files
	changed, or when `weed` did. Returns each unit's start step: one failing does not stop the rest."""
	started = {}
	for service in services:
		for directory in service.directories:
			files.directory(
				name=f"Create {directory}", path=directory, user="seaweedfs", group="seaweedfs", mode="750"
			)

		files_changed = write_files(service)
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


def configure_buckets(name: str, masters: str, options: str) -> OperationMeta:
	"""Changes the filer.conf rule on every bucket, which running filers reload; nothing restarts.
	The rule is one per prefix: options merge into it, and -delete drops all of it."""
	command = f"fs.configure -locationPrefix={BUCKETS} {options} -apply"
	return server.shell(name=name, commands=[f"echo '{command}' | weed shell -master={shlex.quote(masters)}"])


def redirect_uploads_to_hdd(masters: str, hdd_replication: str) -> OperationMeta:
	"""A rule's disk and replication win over the filer's own -disk and -defaultReplicaPlacement."""
	return configure_buckets("Redirect uploads to hdd", masters, f"-disk=hdd -replication={hdd_replication}")


def restore_uploads_to_ssd(masters: str) -> OperationMeta:
	"""Drops the whole rule, so the filers' own ssd settings apply again."""
	return configure_buckets("Restore uploads to ssd", masters, "-delete")


def freeze_uploads(masters: str) -> OperationMeta:
	"""Refuses every new upload with AccessDenied; reads and deletes go on."""
	return configure_buckets("Freeze uploads", masters, "-readOnly")


def unfreeze_uploads(masters: str) -> OperationMeta:
	"""readOnly merges with OR, so only an explicit false lifts it; the rest of the rule stays."""
	return configure_buckets("Unfreeze uploads", masters, "-readOnly=false")

"""The steps that set up a SeaweedFS machine, as pyinfra operations. Each stage runs on one
machine through `host.run_stage`, as its own pipeline task."""

import io
import json
import shlex
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlencode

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
VECTOR_VERSION = "0.59.0"
VECTOR_SHA256 = {
	"amd64": "1dd9f52bda25d2364ab04d496a3b7edbc775b1a3cd02d9985eb81f3c174a245f",
	"arm64": "5779afdc9abf08373c09b6656c933c8e1da34926c9b646cd80e76d96d7d64133",
}
VECTOR_FILES = Path(__file__).parents[1] / "conf" / "seaweedfs" / "vector"
METRICS_PORTS = {
	"master": 9324,
	"volume": 9325,
	"filer": 9326,
	"s3": 9327,
	"worker": 9328,
	"admin": 9329,
}
ADMIN_LOGIN = "/etc/seaweedfs/admin.login"
ADMIN_SCRIPT_CONFIG = "/etc/seaweedfs/admin_script.json"
GRASTATE = "/var/lib/mysql/grastate.dat"
# True on a node that has never been in a Galera cluster: no grastate, or one with a zero uuid.
NEVER_CLUSTERED = (
	f"! grep -q '^uuid:' {GRASTATE} || grep -q '^uuid: *00000000-0000-0000-0000-000000000000' {GRASTATE}"
)
# The s3-svc certificate, in a folder only root reads.
NGINX_CERTIFICATE_DIRECTORY = "/etc/nginx/tls"
NGINX_CERTIFICATE = f"{NGINX_CERTIFICATE_DIRECTORY}/object-storage.crt"
NGINX_CERTIFICATE_KEY = f"{NGINX_CERTIFICATE_DIRECTORY}/object-storage.key"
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


def install_vector(machine_token: str, cargo_url: str, datum_endpoint: str, services: list[str]) -> None:
	"""Vector, then the script and daily timer that fetch its Datum token, then its config. Vector
	starts, or restarts on a rerun."""
	architecture = ARCHITECTURES[host.get_fact(Arch)]
	package = f"vector_{VECTOR_VERSION}-1_{architecture}.deb"
	package_path = f"/var/cache/cargo/{package}"
	files.directory(name="Create Cargo's package cache", path="/var/cache/cargo", mode="755")
	files.download(
		name=f"Download Vector {VECTOR_VERSION}",
		src=f"https://github.com/vectordotdev/vector/releases/download/v{VECTOR_VERSION}/{package}",
		dest=package_path,
		sha256sum=VECTOR_SHA256[architecture],
	)
	apt.deb(src=package_path, present=True)
	files.directory(name="Create Vector's configuration directory", path="/etc/vector", mode="755")
	files.put(
		name="Write this machine's Cargo token",
		src=io.StringIO(f"{machine_token}\n"),
		dest="/etc/vector/cargo-machine-token",
		mode="600",
	)
	files.put(
		name="Write the Datum refresh endpoints",
		src=io.StringIO(f"CARGO_URL={cargo_url.rstrip('/')}\nDATUM_ENDPOINT={datum_endpoint.rstrip('/')}\n"),
		dest="/etc/vector/datum-refresh.env",
		mode="600",
	)
	for source, destination, mode in (
		("datum-refresh", "/usr/local/bin/datum-refresh", "755"),
		("datum-refresh.service", "/etc/systemd/system/datum-refresh.service", "644"),
		("datum-refresh.timer", "/etc/systemd/system/datum-refresh.timer", "644"),
		("vector.conf", "/etc/systemd/system/vector.service.d/datum.conf", "644"),
	):
		files.put(
			name=f"Install {source}",
			src=str(VECTOR_FILES / source),
			dest=destination,
			mode=mode,
			create_remote_dir=True,
		)
	systemd.service(
		name="Fetch the first Datum token",
		service="datum-refresh.service",
		running=True,
		enabled=False,
		daemon_reload=True,
	)
	systemd.service(
		name="Renew the Datum token daily",
		service="datum-refresh.timer",
		running=True,
		enabled=True,
		daemon_reload=True,
	)

	endpoints = [
		f"http://{host_port(host.name, METRICS_PORTS[service])}/metrics"
		for service in services
		if service in METRICS_PORTS
	]
	files.template(
		name="Write Vector's config",
		src=str(VECTOR_FILES / "vector.yaml"),
		dest="/etc/vector/vector.yaml",
		mode="644",
		endpoints=endpoints,
	)
	systemd.service(
		name="Start Vector",
		service="vector.service",
		running=True,
		restarted=True,
		enabled=True,
	)


def install_mariadb(mariadb: "SeaweedFSClusterService") -> bool:
	"""MariaDB with Galera, and mariabackup so a node that rejoins copies the data without
	blocking writes on the node it copies from. Whether Cargo's config changed."""
	apt.packages(
		name="Install MariaDB with Galera",
		packages=["mariadb-server", "galera-4", "mariadb-backup", "socat"],
		update=True,
		cache_time=3600,
	)
	return write_files(mariadb)


def start_galera_cluster(mariadb: "SeaweedFSClusterService", database_password: str) -> None:
	"""The first MariaDB machine starts the cluster, once: a node that has been in a cluster only
	restarts, and rejoins it. Then the database and users, which Galera copies to every node."""
	config_changed = install_mariadb(mariadb)
	restart = "systemctl restart mariadb" if config_changed else "systemctl start mariadb"
	server.shell(
		name="Start the Galera cluster",
		commands=[
			f"if {NEVER_CLUSTERED}; then systemctl stop mariadb && galera_new_cluster; else {restart}; fi"
		],
	)
	check_galera_synced()
	# Root keeps logging in over the local socket only, as Debian sets it up. Copies to a node
	# that rejoins go through mariabackup as the mysql user, over the socket, with no password.
	mysql.sql(
		name="Secure MariaDB and let mariabackup copy it",
		sql=(
			"DROP USER IF EXISTS ''@'localhost'; DROP USER IF EXISTS ''@'%'; DROP DATABASE IF EXISTS test;"
			" CREATE USER IF NOT EXISTS 'mysql'@'localhost' IDENTIFIED VIA unix_socket;"
			" GRANT RELOAD, PROCESS, LOCK TABLES, BINLOG MONITOR ON *.* TO 'mysql'@'localhost';"
		),
	)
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


def join_galera_cluster(mariadb: "SeaweedFSClusterService") -> None:
	"""Restarting with Cargo's config joins the cluster; Galera picks a full copy or only the
	writes this node missed."""
	config_changed = install_mariadb(mariadb)
	systemd.service(
		name="Join the Galera cluster",
		service="mariadb.service",
		running=True,
		enabled=True,
		restarted=config_changed,
	)
	check_galera_synced()


def check_galera_synced() -> None:
	"""Fails unless the node is Synced within 5 minutes; a full copy of a large database may need
	the setup run again."""
	check = (
		"for attempt in $(seq 60); do"
		" state=$(mariadb -NBe \"SHOW STATUS LIKE 'wsrep_local_state_comment'\" | cut -f2);"
		' [ "$state" = Synced ] && exit 0; sleep 5;'
		' done; echo "Galera state: $state"; exit 1'
	)
	server.shell(name="Check that the node is Synced", commands=[check])


def install_arbitrator() -> None:
	"""garbd votes in the Galera cluster and stores nothing. It runs as the package's garb.service,
	from the config Cargo writes with the other services."""
	apt.packages(
		name="Install the Galera arbitrator", packages=["galera-arbitrator-4"], update=True, cache_time=3600
	)


def install_nginx(certificate: str, private_key: str) -> None:
	"""nginx from Ubuntu, without its default site, and the certificate it serves. A new
	certificate reloads nginx; its config is written, and nginx restarted, with the services."""
	apt.packages(name="Install nginx", packages=["nginx"], update=True, cache_time=3600)
	files.file(name="Remove nginx's default site", path="/etc/nginx/sites-enabled/default", present=False)
	files.directory(
		name=f"Create {NGINX_CERTIFICATE_DIRECTORY}",
		path=NGINX_CERTIFICATE_DIRECTORY,
		user="root",
		group="root",
		mode="700",
	)
	certificate_put = files.put(
		name="Write the certificate",
		src=io.StringIO(certificate),
		dest=NGINX_CERTIFICATE,
		user="root",
		group="root",
		mode="600",
	)
	key_put = files.put(
		name="Write the certificate key",
		src=io.StringIO(private_key),
		dest=NGINX_CERTIFICATE_KEY,
		user="root",
		group="root",
		mode="600",
	)
	systemd.service(
		name="Reload nginx onto the certificate",
		service="nginx.service",
		running=True,
		enabled=True,
		reloaded=certificate_put.will_change or key_put.will_change,
	)


def write_files(service: "SeaweedFSClusterService") -> bool:
	"""Writes the service's unit and config files; whether any changed."""
	files_changed = False
	for config_file in service.config_files:
		put = files.put(
			name=f"Write {config_file.path}",
			src=io.StringIO(config_file.render(service.get_context())),
			dest=config_file.path,
			user="root",
			group="seaweedfs",
			mode=config_file.mode,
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
			restarted=files_changed or (weed_changed and not service.is_packaged),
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

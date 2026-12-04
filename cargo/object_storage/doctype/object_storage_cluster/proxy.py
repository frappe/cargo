from __future__ import annotations

import typing
from collections.abc import Callable
from pathlib import Path

import frappe
from frappe import _

from cargo.atlas_client import host_port
from cargo.nginx import Nginx, answers, put_file, require_public
from cargo.object_storage.doctype.object_storage_cluster.utils import (
	ensure_no_other_cluster_serving_or_setting_up,
)

if typing.TYPE_CHECKING:
	from cargo.cargo.doctype.machine.machine import Machine
	from cargo.object_storage.doctype.object_storage_cluster.object_storage_cluster import (
		ObjectStorageCluster,
	)

S3_SITE_NAME = "s3-svc"
S3_ADMIN_SITE_NAME = "s3-admin-svc"
PROXY_SITE_NAMES = (S3_SITE_NAME, S3_ADMIN_SITE_NAME)
RATE_LIMITER = ("object_storage", "conf", "nginx", "key_based_rps.lua")
LUA_DIRECTORY = "/etc/openresty/lua"


class Proxy(Nginx):
	"""nginx on each gateway: public TLS for the cluster's domains, routed to that gateway's own
	Garage. DNS names every running gateway."""

	name = "object-storage"
	template = ("object_storage", "conf", "nginx", "object-storage.conf")
	install_script = ("object_storage", "conf", "nginx", "install.sh")
	config_directory = "/etc/openresty/conf.d"
	certificate_directory = "/etc/openresty/tls"
	reload_command = "openresty -t && systemctl reload openresty"

	def __init__(self, cluster: ObjectStorageCluster) -> None:
		self.cluster = cluster

	@property
	def machines(self) -> list[Machine]:
		gateways = self.cluster.running_gateways
		if not gateways:
			frappe.throw(_("The gateway is not running."))

		return [require_public(gateway, _("gateway")) for gateway in gateways]

	@property
	def health_check_url(self) -> str:
		return f"https://{S3_ADMIN_SITE_NAME}.{self.cluster.wildcard_domain}/health"

	@property
	def domains(self) -> tuple[str, ...]:
		return self.cluster.proxy_domains

	def publish_dns(self, machines: list[Machine], domains: tuple[str, ...]) -> None:
		ensure_no_other_cluster_serving_or_setting_up(self.cluster)
		super().publish_dns(machines, domains)

	def get_context(self, machine: Machine) -> dict[str, str]:
		return {
			"domain": self.cluster.wildcard_domain,
			"s3_upstream": host_port(machine.address, self.cluster.s3_port),
			"admin_upstream": host_port(machine.address, self.cluster.admin_port),
			"rps": self.cluster.request_per_second,
			"admin_token": self.cluster.get_password("admin_token"),
		}

	def put_config(
		self, machine: Machine, config: str, on_output: Callable[[str], None] | None = None
	) -> None:
		"""Ship the rate limiter the config loads, readable by the workers, and keep the config,
		which holds the admin token, readable by root alone."""
		rate_limiter_config = Path(frappe.get_app_path("cargo", *RATE_LIMITER)).read_text()
		rate_limiter_path = f"{LUA_DIRECTORY}/{RATE_LIMITER[-1]}"
		config_path = f"{self.config_directory}/{self.name}.conf"
		put_file(machine, rate_limiter_config, rate_limiter_path, on_output=on_output)
		put_file(machine, config, config_path, on_output=on_output)
		machine.ssh_client.run(
			f"chmod 644 {rate_limiter_path} && chmod 600 {config_path} && {self.reload_command}",
			on_output=on_output,
		)

	@property
	def is_serving(self) -> bool:
		"""Whether both domains answer over public DNS with a valid certificate."""
		domain = self.cluster.wildcard_domain
		admin = answers(f"https://{S3_ADMIN_SITE_NAME}.{domain}/health")
		s3 = answers(f"https://{S3_SITE_NAME}.{domain}/", method="HEAD")

		# S3 has no health route and refuses an unsigned call; nginx answers 502 for a dead Garage.
		return bool(admin and admin.ok and s3 is not None and s3.status_code < 500)

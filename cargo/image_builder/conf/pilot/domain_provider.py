#!/usr/bin/env python3
"""Route custom domains for this bench through Frappe Central."""

import argparse
import contextlib
import json
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

WILDCARD_DOMAINS = ["__WILDCARD_DOMAIN__"]
PROXY_SERVERS = ["__PROXY_SUBNET__"]

# The edge terminates TLS for a wildcard hostname. Any other domain keeps its TLS here.
SITE_ROUTE = {
	"public_scheme": "https",
	"origin_scheme": "http",
	"client_ip_source": "x_forwarded_for",
}
DOMAIN_ROUTE = {
	"public_scheme": "https",
	"origin_scheme": "https",
	"client_ip_source": "proxy_protocol_v2",
}

METADATA = "http://169.254.169.254/latest"
# Pilot stops this command after 30 seconds. The last try must start early enough to end before that.
TIMEOUT_SECONDS = 8
DNS_TIMEOUT_SECONDS = 2
RETRY_WINDOW_SECONDS = 18
RETRY_DELAY_SECONDS = 1
# Cloudflare refuses the default Python-urllib user agent with HTTP 403.
USER_AGENT = "bench-domain-provider/1"

# Pilot reads these exit codes: 2 is a refusal, and 75 means "no answer, try again later".
REFUSED_EXIT_CODE = 2
UNAVAILABLE_EXIT_CODE = 75


class CentralResolver:
	"""Finds the address of Central by DNS, or in the VM metadata when DNS gives no answer.

	A VM that resumes from a memory snapshot can run before its DNS works. DNS is always the first
	choice, so a change of Central's address needs no change here. TLS still checks the host name."""

	def __init__(self, host: str, addresses: list[str]):
		self.host = host
		self.addresses = addresses
		self.system_lookup = socket.getaddrinfo

	def install(self) -> None:
		"""Make each connection of this process use the resolver."""
		socket.getaddrinfo = self.find

	def find(self, host, port, *arguments, **options) -> list[tuple]:
		"""The answer of `socket.getaddrinfo`."""
		if host != self.host:
			return self.system_lookup(host, port, *arguments, **options)

		return self.find_by_dns(host, port, *arguments, **options) or [
			(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, port))
			for address in self.addresses
		]

	def find_by_dns(self, *arguments, **options) -> list[tuple]:
		"""The DNS answer, or an empty list. A lookup has no time limit of its own, so it runs in a thread."""
		answers = []

		def look_up() -> None:
			with contextlib.suppress(OSError):
				answers.extend(self.system_lookup(*arguments, **options))

		thread = threading.Thread(target=look_up, daemon=True)
		thread.start()
		thread.join(DNS_TIMEOUT_SECONDS)
		return list(answers)


def read_metadata(path: str, headers: dict, method: str = "GET") -> str:
	request = urllib.request.Request(f"{METADATA}/{path}", headers=headers, method=method)
	with urllib.request.urlopen(request, timeout=2) as response:
		return response.read().decode()


def read_attribute(name: str) -> dict:
	token = read_metadata("api/token", {"X-metadata-token-ttl-seconds": "21600"}, "PUT")
	return json.loads(read_metadata(f"meta-data/attributes/{name}", {"X-metadata-token": token}))


def credentials() -> tuple[str, str]:
	"""The Central endpoint and token this VM was handed at boot."""
	payload = read_attribute("pilot-central")
	return payload["central_endpoint"].rstrip("/"), payload["central_auth_token"]


def use_central_addresses() -> None:
	"""Let the calls to Central work before DNS does. An older VM has no addresses and uses only DNS."""
	with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
		central = read_attribute("pilot-central-address")
		CentralResolver(central["host"], central["ipv4"]).install()


def call(method: str, http_method: str, domain: str):
	"""Call one central.api.pilot method and return its message."""
	endpoint, token = credentials()
	url = f"{endpoint}/api/method/central.api.pilot.{method}"
	headers = {"X-Pilot-Token": token, "Accept": "application/json", "User-Agent": USER_AGENT}
	body = None
	if http_method == "GET":
		url = f"{url}?{urllib.parse.urlencode({'domain': domain})}"
	else:
		body = json.dumps({"domain": domain}).encode()
		headers["Content-Type"] = "application/json"

	request = urllib.request.Request(url, data=body, headers=headers, method=http_method)
	with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
		return json.loads(response.read() or b"{}").get("message")


def call_with_retry(method: str, http_method: str, domain: str):
	"""Retry network errors and 5xx; Central's domain register and deregister are safe to repeat."""
	deadline = time.monotonic() + RETRY_WINDOW_SECONDS
	while True:
		try:
			return call(method, http_method, domain)
		except OSError as error:
			is_refused = isinstance(error, urllib.error.HTTPError) and error.code < 500
			if is_refused or time.monotonic() + RETRY_DELAY_SECONDS > deadline:
				raise
		time.sleep(RETRY_DELAY_SECONDS)


def read_error(error: urllib.error.HTTPError) -> dict:
	"""The error Frappe sent, or an empty one when the reply is not from Frappe."""
	try:
		payload = json.loads(error.read())
	except ValueError:
		return {}
	return payload if isinstance(payload, dict) else {}


def exit_code(error: urllib.error.HTTPError, payload: dict) -> int:
	"""A proxy that is not ready answers 417 like a reserved name, so its exception name tells them apart."""
	if error.code in (403, 409):
		return REFUSED_EXIT_CODE
	if error.code >= 500 or payload.get("exc_type") == "ProxyError":
		return UNAVAILABLE_EXIT_CODE
	return 1


def error_message(error: urllib.error.HTTPError, payload: dict) -> str:
	"""The first user-facing message Frappe sent, without the traceback."""
	try:
		messages = json.loads(payload.get("_server_messages") or "[]")
		if messages:
			return json.loads(messages[0]).get("message", "")
		return payload.get("exception", "").split(":", 1)[-1].strip()
	except ValueError:
		return f"Central returned HTTP {error.code}."


def route_policy(domain: str) -> dict:
	"""The route Pilot must use for a registered hostname."""
	name = domain.strip().lower().rstrip(".")
	for pattern in WILDCARD_DOMAINS:
		suffix = pattern.strip().lower().removeprefix("*").rstrip(".")
		if name != suffix.lstrip(".") and name.endswith(suffix):
			return SITE_ROUTE
	return DOMAIN_ROUTE


def run(arguments: argparse.Namespace) -> int:
	if arguments.command in ("generate-dns-records", "register", "deregister"):
		use_central_addresses()

	if arguments.command == "generate-dns-records":
		print(json.dumps(call("domain_records", "GET", arguments.domain) or {}))
	elif arguments.command == "register":
		call_with_retry("register_domain", "POST", arguments.domain)
		print(json.dumps(route_policy(arguments.domain)))
	elif arguments.command == "deregister":
		try:
			call_with_retry("deregister_domain", "POST", arguments.domain)
		except (OSError, ValueError, KeyError, TypeError) as error:
			print(f"Warning: could not release {arguments.domain}: {error}", file=sys.stderr)
	elif arguments.command == "proxy-servers":
		print(json.dumps(PROXY_SERVERS))
	elif arguments.command == "wildcard-domains":
		print(json.dumps(WILDCARD_DOMAINS))
	return 0


def main() -> int:
	parser = argparse.ArgumentParser(description=__doc__)
	commands = parser.add_subparsers(dest="command", required=True)

	records = commands.add_parser("generate-dns-records", help="DNS records a domain needs")
	records.add_argument("site")
	records.add_argument("domain")
	commands.add_parser("register", help="claim a domain").add_argument("domain")
	commands.add_parser("deregister", help="release a domain").add_argument("domain")
	commands.add_parser("proxy-servers", help="edge proxy addresses Pilot must trust")
	commands.add_parser("wildcard-domains", help="wildcard domains the edge serves")

	arguments = parser.parse_args()
	try:
		return run(arguments)
	except urllib.error.HTTPError as error:
		payload = read_error(error)
		print(error_message(error, payload) or f"Central returned HTTP {error.code}.", file=sys.stderr)
		return exit_code(error, payload)
	except OSError as error:
		print(f"Domain provider is not available: {error}", file=sys.stderr)
		return UNAVAILABLE_EXIT_CODE
	except (ValueError, KeyError) as error:
		print(f"Domain provider is not available: {error}", file=sys.stderr)
		return 1


if __name__ == "__main__":
	sys.exit(main())

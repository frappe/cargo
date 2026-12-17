import contextlib
import importlib.util
import io
import json
import socket
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import ClassVar
from unittest import TestCase
from unittest.mock import patch

import cargo

PROVIDER_PATH = Path(cargo.__file__).parent / "image_builder" / "conf" / "pilot" / "domain_provider.py"


def load_provider():
	specification = importlib.util.spec_from_file_location("domain_provider", PROVIDER_PATH)
	module = importlib.util.module_from_spec(specification)
	specification.loader.exec_module(module)
	return module


def http_error(code: int) -> urllib.error.HTTPError:
	return urllib.error.HTTPError("https://central.test", code, "error", {}, None)


class Clock:
	"""A clock that only moves when the command waits."""

	def __init__(self):
		self.now = 0.0

	def monotonic(self) -> float:
		return self.now

	def sleep(self, seconds: float) -> None:
		self.now += seconds


class TestDomainProviderRetry(TestCase):
	def setUp(self):
		self.provider = load_provider()
		self.sleep = patch.object(self.provider.time, "sleep").start()
		self.addCleanup(patch.stopall)

	def test_retries_a_network_error_until_it_succeeds(self):
		failure = urllib.error.URLError("Temporary failure in name resolution")
		with patch.object(self.provider, "call", side_effect=[failure, failure, "ok"]) as call:
			self.assertEqual(self.provider.call_with_retry("register_domain", "POST", "a.test"), "ok")

		self.assertEqual(call.call_count, 3)
		self.sleep.assert_called_with(self.provider.RETRY_DELAY_SECONDS)

	def test_retries_a_server_error(self):
		with patch.object(self.provider, "call", side_effect=[http_error(502), "ok"]) as call:
			self.provider.call_with_retry("deregister_domain", "POST", "a.test")

		self.assertEqual(call.call_count, 2)

	def test_does_not_retry_a_refusal(self):
		with patch.object(self.provider, "call", side_effect=http_error(409)) as call:
			with self.assertRaises(urllib.error.HTTPError):
				self.provider.call_with_retry("register_domain", "POST", "a.test")

		self.assertEqual(call.call_count, 1)
		self.sleep.assert_not_called()

	def test_gives_up_before_pilot_stops_the_command(self):
		for call_seconds in (0, 10):
			with self.subTest(call_seconds=call_seconds):
				clock = Clock()

				def time_out(*arguments, clock=clock, call_seconds=call_seconds):
					clock.sleep(call_seconds)
					raise TimeoutError

				with (
					patch.object(self.provider, "time", clock),
					patch.object(self.provider, "call", side_effect=time_out) as call,
					self.assertRaises(TimeoutError),
				):
					self.provider.call_with_retry("register_domain", "POST", "a.test")

				self.assertLess(clock.now, 30)
				self.assertGreater(call.call_count, 1)


class CentralServer(BaseHTTPRequestHandler):
	"""Central on this machine. It keeps the host name of each call."""

	hosts: ClassVar[list[str]] = []

	def do_GET(self):
		self.hosts.append(self.headers["Host"])
		self.send_response(200)
		self.end_headers()
		self.wfile.write(b'{"message": {"cname": []}}')

	def log_message(self, *arguments):
		pass


class TestCallWithoutDNS(TestCase):
	"""Runs the real command against a local Central, with its DNS lookup replaced."""

	def setUp(self):
		self.provider = load_provider()
		self.server = HTTPServer(("127.0.0.1", 0), CentralServer)
		threading.Thread(target=self.server.serve_forever, daemon=True).start()
		self.addCleanup(self.server.server_close)
		self.addCleanup(self.server.shutdown)
		CentralServer.hosts.clear()

		# The command replaces the lookup of its process, so put the real one back.
		self.system_lookup = socket.getaddrinfo
		self.addCleanup(setattr, socket, "getaddrinfo", self.system_lookup)

		self.port = self.server.server_address[1]
		self.attributes = {
			"pilot-central": {
				"central_endpoint": f"http://central.test:{self.port}",
				"central_auth_token": "token",
			},
			"pilot-central-address": {"host": "central.test", "ipv4": ["127.0.0.1"]},
		}

	def run_command(self, *arguments: str, dns) -> tuple[int, str]:
		"""The exit code and stderr. `dns` is the address that DNS returns, or a function that replaces it."""

		def look_up(host, port, *rest, **options):
			if host != "central.test":
				return self.system_lookup(host, port, *rest, **options)
			return self.system_lookup(dns() if callable(dns) else dns, port, *rest, **options)

		socket.getaddrinfo = look_up
		stderr = io.StringIO()
		with (
			patch.object(self.provider, "read_metadata", side_effect=self.read_metadata),
			patch.object(self.provider, "DNS_TIMEOUT_SECONDS", 0.1),
			patch.object(self.provider, "RETRY_DELAY_SECONDS", 0),
			patch("sys.argv", ["bench-domain-provider", *arguments]),
			contextlib.redirect_stdout(io.StringIO()),
			contextlib.redirect_stderr(stderr),
		):
			return self.provider.main(), stderr.getvalue()

	def read_metadata(self, path: str, headers: dict, method: str = "GET") -> str:
		if path == "api/token":
			return "session"
		name = path.removeprefix("meta-data/attributes/")
		if name not in self.attributes:
			raise http_error(404)
		return json.dumps(self.attributes[name])

	@staticmethod
	def no_dns():
		raise socket.gaierror(-3, "Temporary failure in name resolution")

	def test_a_call_uses_the_metadata_address_while_dns_fails(self):
		code, _ = self.run_command("generate-dns-records", "a.test", "a.test", dns=self.no_dns)

		self.assertEqual(code, 0)
		self.assertEqual(CentralServer.hosts, [f"central.test:{self.port}"])

	def test_a_call_uses_the_metadata_address_while_dns_hangs(self):
		release, has_dns_ended = threading.Event(), threading.Event()
		self.addCleanup(release.set)

		def hang():
			release.wait(5)
			has_dns_ended.set()
			return self.no_dns()

		code, _ = self.run_command("generate-dns-records", "a.test", "a.test", dns=hang)

		self.assertEqual(code, 0)
		self.assertFalse(has_dns_ended.is_set())

	def test_each_metadata_address_is_tried(self):
		# Nothing listens on 127.0.0.2, so the first connection is refused.
		self.attributes["pilot-central-address"]["ipv4"] = ["127.0.0.2", "127.0.0.1"]

		code, _ = self.run_command("generate-dns-records", "a.test", "a.test", dns=self.no_dns)

		self.assertEqual(code, 0)

	def test_dns_wins_over_an_old_metadata_address(self):
		self.attributes["pilot-central-address"]["ipv4"] = ["127.0.0.2"]

		code, _ = self.run_command("generate-dns-records", "a.test", "a.test", dns="127.0.0.1")

		self.assertEqual(code, 0)

	def test_no_dns_and_no_metadata_address_means_try_again_later(self):
		del self.attributes["pilot-central-address"]

		code, stderr = self.run_command("generate-dns-records", "a.test", "a.test", dns=self.no_dns)

		self.assertEqual(code, 75)
		self.assertIn("Temporary failure in name resolution", stderr)

	def test_deregister_never_fails(self):
		self.attributes.clear()

		code, _ = self.run_command("deregister", "a.test", dns=self.no_dns)

		self.assertEqual(code, 0)


class TestExitCode(TestCase):
	def test_only_a_temporary_error_means_try_again_later(self):
		cases = (
			(409, "DuplicateEntryError", 2),
			(403, "PermissionError", 2),
			(503, "", 75),
			(417, "ProxyError", 75),
			(417, "ValidationError", 1),
			(401, "AuthenticationError", 1),
		)
		provider = load_provider()
		for status, exception, expected in cases:
			with self.subTest(status=status, exception=exception):
				self.assertEqual(provider.exit_code(http_error(status), {"exc_type": exception}), expected)

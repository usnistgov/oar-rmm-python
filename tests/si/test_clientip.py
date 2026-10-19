import unittest
from unittest.mock import patch

from pydantic import SecretStr
from starlette.requests import Request

from app.config import settings
from app.si import clientip


def make_request(headers, client=("198.51.100.1", 5000)):
    return Request({"type": "http", "headers": headers, "client": client, "method": "GET", "path": "/"})


class TestClientIp(unittest.TestCase):
    def test_forwarded_header_ignored_without_trusted_hops(self):
        req = make_request([(b"x-forwarded-for", b"6.6.6.6")])
        with patch.object(settings, "SI_TRUSTED_PROXY_HOPS", 0):
            self.assertEqual(clientip.client_ip(req), "198.51.100.1")

    def test_single_line_takes_entry_from_the_right(self):
        req = make_request([(b"x-forwarded-for", b"6.6.6.6, 203.0.113.9")])
        with patch.object(settings, "SI_TRUSTED_PROXY_HOPS", 1):
            self.assertEqual(clientip.client_ip(req), "203.0.113.9")
        with patch.object(settings, "SI_TRUSTED_PROXY_HOPS", 2):
            self.assertEqual(clientip.client_ip(req), "6.6.6.6")

    def test_proxy_appended_as_separate_header_line_is_not_spoofable(self):
        req = make_request([(b"x-forwarded-for", b"10.0.0.5"), (b"x-forwarded-for", b"203.0.113.9")])
        with patch.object(settings, "SI_TRUSTED_PROXY_HOPS", 1):
            self.assertEqual(clientip.client_ip(req), "203.0.113.9")

    def test_too_few_entries_falls_back_to_socket_peer(self):
        req = make_request([(b"x-forwarded-for", b"203.0.113.9")])
        with patch.object(settings, "SI_TRUSTED_PROXY_HOPS", 3):
            self.assertEqual(clientip.client_ip(req), "198.51.100.1")


class TestClientKey(unittest.TestCase):
    def test_ipv4_unchanged(self):
        self.assertEqual(clientip.client_key("203.0.113.7"), "203.0.113.7")

    def test_ipv6_collapses_to_slash_64(self):
        a = clientip.client_key("2001:db8:1:2::1")
        self.assertEqual(a, clientip.client_key("2001:db8:1:2:ffff:ffff:ffff:ffff"))
        self.assertNotEqual(a, clientip.client_key("2001:db8:1:3::1"))

    def test_ipv4_mapped_ipv6_uses_ipv4(self):
        self.assertEqual(clientip.client_key("::ffff:203.0.113.7"), "203.0.113.7")

    def test_non_ip_values_pass_through(self):
        self.assertEqual(clientip.client_key("testclient"), "testclient")
        self.assertEqual(clientip.client_key("unknown"), "unknown")


class TestHashIp(unittest.TestCase):
    def test_empty_salt_never_produces_a_hash(self):
        with patch.object(settings, "IP_HASH_SALT", SecretStr("")):
            with self.assertRaises(ValueError):
                clientip.hash_ip("203.0.113.7")

    def test_explicit_empty_salt_rejected(self):
        with self.assertRaises(ValueError):
            clientip.hash_ip("203.0.113.7", salt="")

    def test_keyed_hash_is_stable_and_salt_dependent(self):
        with patch.object(settings, "IP_HASH_SALT", SecretStr("s1")):
            first = clientip.hash_ip("203.0.113.7")
            self.assertEqual(first, clientip.hash_ip("203.0.113.7"))
        with patch.object(settings, "IP_HASH_SALT", SecretStr("s2")):
            self.assertNotEqual(first, clientip.hash_ip("203.0.113.7"))


if __name__ == "__main__":
    unittest.main()

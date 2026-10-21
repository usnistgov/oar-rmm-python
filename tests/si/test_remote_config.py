import os
import unittest
from unittest.mock import MagicMock, patch

from pydantic import SecretStr

from app.config import Settings
from app.si import admin_auth

DIGEST = admin_auth.hash_key("example-key")

# Flat dotted keys exactly as Spring Cloud Config serves them from oar-rmm.yml.
SOURCE = {
    "oar.mongodb.read.user": "oarop",
    "oar.mongodb.read.password": "mongo-secret",
    "oar.mongodb.port": "27017",
    "oar.mongodb.host": "mongohost",
    "oar.mongodb.database.name": "TestDB",
    "oar.si.enabled": "true",
    "oar.si.provider": "openai",
    "oar.si.model": "gpt-4o-mini",
    "oar.si.api.key": "sk-remote-secret",
    "oar.si.ip.hash.salt": "remote-salt",
    "oar.si.trusted.proxy.hops": "1",
    "oar.si.llm.timeout": "6.5",
    "oar.si.log.retention.days": "30",
    "oar.si.admin.keys": "alice=%s" % DIGEST,
    "oar.si.admin.allowed.cidrs": "10.0.0.0/8",
}


def load(source):
    response = MagicMock()
    response.json.return_value = {"propertySources": [{"source": source}]}
    with patch("app.config.requests.get", return_value=response):
        return Settings.from_remote_url("http://config.example/oar-rmm/dev")


class TestRemoteConfig(unittest.TestCase):
    def test_si_and_admin_values_are_typed(self):
        s = load(SOURCE)
        self.assertIs(s.SI_ENABLED, True)
        self.assertIsInstance(s.ADMIN_KEYS, SecretStr)
        self.assertIsInstance(s.SI_API_KEY, SecretStr)
        self.assertIsInstance(s.IP_HASH_SALT, SecretStr)
        self.assertEqual(s.SI_API_KEY.get_secret_value(), "sk-remote-secret")
        self.assertEqual(s.SI_TRUSTED_PROXY_HOPS, 1)
        self.assertEqual(s.SI_LLM_TIMEOUT_S, 6.5)
        self.assertEqual(s.SI_LOG_RETENTION_DAYS, 30)
        self.assertEqual(s.ADMIN_ALLOWED_CIDRS, "10.0.0.0/8")

    def test_admin_keys_from_remote_config_authenticate(self):
        s = load(SOURCE)
        with patch.object(admin_auth, "settings", s):
            self.assertEqual(admin_auth.configured_keys(), {"alice": DIGEST})

    def test_missing_si_keys_keep_safe_defaults(self):
        # Ignore any SI settings from the developer's shell or app/.env.
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("SI_", "ADMIN_", "IP_HASH_"))}
        with patch.dict(os.environ, clean, clear=True):
            s = load({k: v for k, v in SOURCE.items() if "oar.si" not in k})
        self.assertFalse(s.SI_ENABLED)
        self.assertEqual(s.ADMIN_KEYS.get_secret_value(), "")

    def test_invalid_numbers_are_ignored_not_fatal(self):
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("SI_", "ADMIN_", "IP_HASH_"))}
        with patch.dict(os.environ, clean, clear=True):
            s = load({**SOURCE, "oar.si.trusted.proxy.hops": "many", "oar.si.llm.timeout": "fast"})
        self.assertEqual(s.SI_TRUSTED_PROXY_HOPS, 0)
        self.assertEqual(s.SI_LLM_TIMEOUT_S, 8.0)

    def test_secrets_not_in_dump_config(self):
        s = load(SOURCE)
        with self.assertLogs("app.config", level="INFO") as cm:
            s.dump_config()
        text = "\n".join(cm.output)
        for secret in ("sk-remote-secret", "remote-salt", DIGEST):
            self.assertNotIn(secret, text)


if __name__ == "__main__":
    unittest.main()

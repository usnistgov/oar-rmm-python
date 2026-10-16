"""Shared fixtures for SI tests: in-memory Mongo, enabled settings, FakeProvider."""
import unittest
from contextlib import ExitStack
from unittest.mock import patch

import mongomock
from pydantic import SecretStr

from app.config import settings
from app.si import control, store
from app.si.providers import set_provider
from app.si.providers.fake_provider import FakeProvider

ADMIN_KEY = "test-admin-key-1"
OTHER_KEY = "test-admin-key-2"


class SITestCase(unittest.TestCase):
    """Each test gets a fresh mongomock DB and SI switched on (env + salt)."""

    env_enabled = True

    def setUp(self):
        self.db = mongomock.MongoClient().db
        store.set_db(self.db)
        control.invalidate()
        self._stack = ExitStack()
        self.addCleanup(self._stack.close)
        for name, value in {
            "SI_ENABLED": self.env_enabled,
            "SI_PROVIDER": "fake",
            "IP_HASH_SALT": SecretStr("test-salt"),
            "SI_CONTROL_CACHE_TTL_S": 0.0,
            "SI_LLM_TIMEOUT_S": 2.0,
        }.items():
            self._stack.enter_context(patch.object(settings, name, value))
        self.provider = FakeProvider()
        set_provider(self.provider)
        self.addCleanup(set_provider, None)
        self.addCleanup(store.set_db, None)
        self.addCleanup(control.invalidate)

    def use_settings(self, **values):
        for name, value in values.items():
            self._stack.enter_context(patch.object(settings, name, value))

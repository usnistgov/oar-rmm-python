"""Shared fixtures for SI tests: in-memory Mongo, enabled settings, FakeProvider."""
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import mongomock
from pydantic import SecretStr

from app.config import settings
from app.si import control, store, vocabulary
from app.si.providers import set_provider
from app.si.providers.fake_provider import FakeProvider

OFFICIAL = "https://data.nist.gov/od/dm/nist-themes/v1.1"
ADMIN_KEY = "test-admin-key-1"
OTHER_KEY = "test-admin-key-2"


class SITestCase(unittest.TestCase):
    """Each test gets a fresh mongomock DB and SI switched on (env + salt)."""

    env_enabled = True

    def setUp(self):
        self.db = mongomock.MongoClient().db
        store.set_db(self.db)
        vocabulary.set_vocabulary(vocabulary.Vocabulary())
        self.addCleanup(vocabulary.set_vocabulary, None)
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


def _record(ediid, title, types, topics, keywords, fn, components, modified):
    return {
        "ediid": ediid, "title": title, "description": "About %s" % title.lower(),
        "@type": ["nrdp:%s" % t for t in types] + ["nrdp:PublicDataResource"],
        "topic": [{"tag": t, "scheme": OFFICIAL} for t in topics], "keyword": keywords,
        "contactPoint": {"fn": fn},
        "components": [{"@type": ["nrdp:%s" % c]} for c in components],
        "modified": modified,
    }


RECORDS = [
    _record("e1", "Entropy of alloys", ["DataPublication"], ["Materials: Alloys"], ["entropy", "alloys"],
            "Jack Smith", ["DataFile", "Subcollection"], "2020-05-01"),
    _record("e2", "Entropy toolkit", ["SoftwarePublication"], ["Physics: Thermodynamics"], ["entropy", "code"],
            "Jane Doe", ["DataFile"], "2022-03-01"),
    _record("e3", "Entropy in glass", ["DataPublication"], ["Materials: Glass", "Materials: Optics", "Physics: Optics"],
            ["entropy"], "Jane Doe", ["Hidden"], "2023-08-01"),
    _record("e4", "Alloy hardness", ["DataPublication"], ["Materials: Alloys"], ["alloys"],
            "Jack Smith", ["DataFile"], "2018-01-01"),
    _record("e5", "Entropy of galaxies", ["DataPublication"], ["Astronomy"], ["entropy"],
            "Levine", ["DataFile"], "2024-06-01"),
]
# Mongomock cannot run $text, so the full-text fallback is stood in for by a fixed match.
FULLTEXT_IDS = ["e1", "e2", "e4"]


class RecordsCase(SITestCase):
    """SITestCase plus a seeded records collection behind the search engine."""

    def setUp(self):
        super().setUp()
        self.records = self.db["record"]
        self.records.insert_many([dict(r) for r in RECORDS])
        vocabulary.set_vocabulary(vocabulary.build(RECORDS))
        for target, value in (
            ("app.si.executor.record_crud", SimpleNamespace(collection=self.records)),
            ("app.si.executor.fulltext_query", lambda phrase: {"ediid": {"$in": FULLTEXT_IDS}}),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def ids(data):
        return sorted(r["ediid"] for r in data["ResultData"])

import unittest
from unittest.mock import patch

from app.config import settings
from app.si import store


class TestSIUri(unittest.TestCase):
    def use(self, **values):
        base = {"SI_MONGO_URI": "", "MONGO_RW_USER": "", "MONGO_RW_PASSWORD": "",
                "MONGO_URI": "mongodb://reader:pw@db:27017/oar", "MONGO_HOST": "db",
                "MONGO_PORT": 27017, "DB_NAME": "oar"}
        base.update(values)
        for name, value in base.items():
            patcher = patch.object(settings, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_explicit_override_wins(self):
        self.use(SI_MONGO_URI="mongodb://explicit/si", MONGO_RW_USER="rw", MONGO_RW_PASSWORD="pw")
        self.assertEqual(store._si_uri(), "mongodb://explicit/si")

    def test_uses_readwrite_user_with_escaped_credentials(self):
        self.use(MONGO_RW_USER="rw user", MONGO_RW_PASSWORD="p@ss:w/rd")
        self.assertEqual(store._si_uri(), "mongodb://rw+user:p%40ss%3Aw%2Frd@db:27017/oar")

    def test_falls_back_to_main_uri_without_readwrite_user(self):
        self.use(MONGO_RW_USER="rw")
        self.assertEqual(store._si_uri(), "mongodb://reader:pw@db:27017/oar")

import json
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app.main import app
from app.routers.admin_ui import UI_DIR
from app.si import stats, store, translator
from app.si.providers.base import DETAIL_MAX, ProviderError, scrub
from app.si.providers.openai_provider import OpenAIProvider
from tests.si.helpers import SITestCase

KEY = "ABSKQmVkcm9ja1NlY3JldEtleTEyMzQ1Njc4OQ=="


class TestScrub(SITestCase):
    def test_removes_configured_secret_and_credential_shapes(self):
        text = ("denied for %s, Authorization: Bearer abc.def-123 AKIAABCDEFGHIJKLMNOP "
                "api_key=supersecretvalue1 sk-abcdefghijklmnopqrstuv") % KEY
        out = scrub(text, [KEY])
        for leaked in (KEY, "abc.def-123", "AKIAABCDEFGHIJKLMNOP", "supersecretvalue1", "sk-abcdefghijklmnopqrstuv"):
            self.assertNotIn(leaked, out)
        self.assertIn("[redacted]", out)

    def test_keeps_the_useful_message_and_truncates(self):
        msg = "User: arn:aws:iam::123456789012:user/x is not authorized to perform: bedrock:InvokeModel"
        self.assertIn("is not authorized to perform: bedrock:InvokeModel", scrub(msg))
        self.assertEqual(len(scrub("x" * 5000)), DETAIL_MAX)

    def test_collapses_control_characters(self):
        self.assertNotIn("\n", scrub("line1\nline2\x00end"))


class TestProviderDetail(SITestCase):
    def post_returning(self, status, body):
        resp = MagicMock(status_code=status, text=body)
        resp.json.side_effect = ValueError("not json")
        return patch("app.si.providers.openai_provider.requests.post", return_value=resp)

    def test_http_error_keeps_status_and_scrubbed_body(self):
        body = json.dumps({"error": {"message": "not authorized to perform: bedrock:InvokeModel", "key": KEY}})
        with self.post_returning(403, body):
            with self.assertRaises(ProviderError) as cm:
                OpenAIProvider(KEY, "m").translate("q", {"system_prompt": "s"})
        err = cm.exception
        self.assertEqual(err.status, 403)
        self.assertIn("not authorized to perform", err.detail)
        self.assertNotIn(KEY, err.detail)
        self.assertNotIn(KEY, err.describe())
        self.assertNotIn(KEY, str(err))

    def test_unexpected_shape_keeps_body(self):
        with self.post_returning(200, '{"nope": 1}'):
            with self.assertRaises(ProviderError) as cm:
                OpenAIProvider("k-secret-12", "m").translate("q", {"system_prompt": "s"})
        self.assertIn("nope", cm.exception.detail)

    def test_ca_bundle_oserror_is_a_provider_error_not_a_crash(self):
        boom = OSError("Could not find a suitable TLS CA certificate bundle, invalid path: /x/cacert.pem")
        with patch("app.si.providers.openai_provider.requests.post", side_effect=boom):
            with self.assertRaises(ProviderError) as cm:
                OpenAIProvider("k-secret-12", "m").translate("q", {"system_prompt": "s"})
        self.assertIn("CA certificate bundle", cm.exception.detail)

    def test_full_endpoint_in_base_url_is_not_doubled(self):
        for base in ("https://h/openai/v1", "https://h/openai/v1/", "https://h/openai/v1/chat/completions"):
            self.assertEqual(OpenAIProvider("k", "m", base)._url, "https://h/openai/v1/chat/completions")


class TestTranslatorDetail(SITestCase):
    def test_provider_detail_reaches_translation_error(self):
        class Failing:
            name, model = "f", "m"

            def translate(self, q, ctx):
                raise ProviderError("provider returned HTTP 400", status=400, detail="bad request: max_tokens")

        with self.assertRaises(translator.TranslationError) as cm:
            translator.translate("q", Failing())
        self.assertEqual(cm.exception.error_class, "ProviderError")
        self.assertIn("HTTP 400", cm.exception.detail)
        self.assertIn("max_tokens", cm.exception.detail)

    def test_unexpected_exception_detail_is_scrubbed(self):
        class Failing:
            name, model = "f", "m"

            def translate(self, q, ctx):
                raise RuntimeError("boom with Bearer abc123token")

        with self.assertRaises(translator.TranslationError) as cm:
            translator.translate("q", Failing())
        self.assertIn("RuntimeError", cm.exception.detail)
        self.assertNotIn("abc123token", cm.exception.detail)

    def test_timeout_has_a_readable_detail(self):
        from app.config import settings
        from app.si.providers.fake_provider import FakeProvider
        with patch.object(settings, "SI_LLM_TIMEOUT_S", 0.2):
            with self.assertRaises(translator.TranslationError) as cm:
                translator.translate("q", FakeProvider(sleep_s=1.0))
        self.assertIn("no answer within", cm.exception.detail)


class TestEndToEnd(SITestCase):
    def setUp(self):
        super().setUp()
        self.client = TestClient(app)
        crud = MagicMock()
        result = {"ResultCount": 1, "ResultData": [{"ediid": "x"}], "PageSize": 10, "Facets": {}}
        crud.search.side_effect = lambda **kw: dict(result)
        crud.run_query.return_value = dict(result)
        patcher = patch("app.si.executor.record_crud", crud)
        patcher.start()
        self.addCleanup(patcher.stop)

    def failing_provider(self):
        class Failing:
            name, model = "openai", "openai.gpt-oss-120b-1:0"

            def translate(self, q, ctx):
                raise ProviderError("provider returned HTTP 403", status=403,
                                    detail="not authorized to perform: bedrock:InvokeModel with " + KEY)

        from app.si.providers import set_provider
        set_provider(Failing())

    def test_detail_is_logged_for_admins_and_never_returned_to_clients(self):
        self.failing_provider()
        res = self.client.post("/search/nl", json={"query": "about entropy"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["nl2filter"]["fallback"], "llm_unavailable")
        self.assertNotIn("not authorized", res.text)
        self.assertNotIn("error_detail", res.text)

        doc = self.db[store.QUERY_LOG].find_one()
        self.assertEqual(doc["error_class"], "ProviderError")
        self.assertIn("HTTP 403", doc["error_detail"])
        self.assertIn("not authorized to perform", doc["error_detail"])

        page = stats.query_logs()
        self.assertIn("HTTP 403", page["items"][0]["error_detail"])

    def test_detail_is_in_the_json_app_log(self):
        self.failing_provider()
        with self.assertLogs("app.si", level="INFO") as cm:
            self.client.post("/search/nl", json={"query": "about entropy"})
        line = [m for m in cm.output if "si_request" in m][0]
        self.assertIn("error_detail", line)
        self.assertIn("HTTP 403", line)

    def test_secret_never_reaches_the_log_document(self):
        self.use_settings(SI_API_KEY=__import__("pydantic").SecretStr(KEY))
        self.failing_provider()
        self.client.post("/search/nl", json={"query": "about entropy"})
        self.assertNotIn(KEY, json.dumps(self.db[store.QUERY_LOG].find_one(), default=str))

    def test_successful_requests_have_no_detail(self):
        self.client.post("/search/nl", json={"query": "about entropy"})
        self.assertIsNone(self.db[store.QUERY_LOG].find_one()["error_detail"])


class TestConsoleShowsDetail(SITestCase):
    def test_console_renders_error_detail_as_text(self):
        js = (UI_DIR / "app.js").read_text(encoding="utf-8")
        self.assertIn("item.error_detail", js)
        self.assertIn("What went wrong", js)

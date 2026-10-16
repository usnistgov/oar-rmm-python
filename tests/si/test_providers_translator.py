import json
import threading
import unittest
from unittest.mock import MagicMock, patch

from app.config import settings
from app.si import translator
from app.si.providers.base import LLMProvider, ProviderError
from app.si.providers.fake_provider import FakeProvider
from app.si.providers.openai_provider import OpenAIProvider
from app.si.validator import validate_llm_output


class TestFakeProvider(unittest.TestCase):
    def test_satisfies_protocol(self):
        self.assertIsInstance(FakeProvider(), LLMProvider)
        self.assertIsInstance(OpenAIProvider("k"), LLMProvider)

    def test_spec_example_validates(self):
        q = ("all datasets and code about entropy from 2019 to 2023 "
             "written by either Jack Smith or Jane Doe")
        res = FakeProvider().translate(q, {"system_prompt": "x"})
        out = validate_llm_output(res.text)
        self.assertTrue(out.ok, out.errors)
        self.assertEqual(out.model.dateRange.start.year, 2019)
        self.assertEqual(out.model.dateRange.end.year, 2023)
        fields = {c.field: c for c in out.model.filters}
        self.assertEqual(fields["contactPoint.fn"].value, ["Jack Smith", "Jane Doe"])
        self.assertEqual(fields["topic.tag"].value, "entropy")

    def test_deterministic(self):
        a = FakeProvider().translate("about entropy", {"system_prompt": "x"}).text
        b = FakeProvider().translate("about entropy", {"system_prompt": "x"}).text
        self.assertEqual(a, b)


class TestOpenAIProvider(unittest.TestCase):
    @patch("app.si.providers.openai_provider.requests.post")
    def test_parses_response_and_hides_key(self, post):
        post.return_value = MagicMock(status_code=200, json=lambda: {
            "choices": [{"message": {"content": "{}"}}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 3},
        })
        res = OpenAIProvider("sk-secret", "gpt-4o-mini").translate("q", {"system_prompt": "s"})
        self.assertEqual((res.tokens_in, res.tokens_out, res.text), (11, 3, "{}"))
        self.assertEqual(post.call_args.kwargs["json"]["messages"][1]["content"], "q")

    @patch("app.si.providers.openai_provider.requests.post")
    def test_errors_do_not_leak_key(self, post):
        post.return_value = MagicMock(status_code=401, text="bad key sk-secret")
        with self.assertRaises(ProviderError) as cm:
            OpenAIProvider("sk-secret").translate("q", {"system_prompt": "s"})
        self.assertNotIn("sk-secret", str(cm.exception))

    def test_missing_key(self):
        with self.assertRaises(ProviderError):
            OpenAIProvider("").translate("q", {"system_prompt": "s"})


class TestTranslator(unittest.TestCase):
    def test_prompt_is_versioned_and_rendered(self):
        prompt = translator.load_system_prompt("nl2filter_v1")
        self.assertIn("topic.tag", prompt)
        self.assertNotIn("{schema}", prompt)
        self.assertNotIn("{today}", prompt)

    def test_prompt_version_path_traversal_rejected(self):
        with self.assertRaises(translator.TranslationError):
            translator.load_system_prompt("../config")

    def test_sanitize_query(self):
        self.assertEqual(translator.sanitize_query("a\x00b\n\tc  d", 100), "a b c d")
        self.assertEqual(len(translator.sanitize_query("x" * 500, 300)), 300)

    def test_provider_error_maps_to_translation_error(self):
        with self.assertRaises(translator.TranslationError) as cm:
            translator.translate("FAKE_ERROR", FakeProvider())
        self.assertEqual(cm.exception.error_class, "ProviderError")

    def test_hard_timeout(self):
        with patch.object(settings, "SI_LLM_TIMEOUT_S", 0.2):
            with self.assertRaises(translator.TranslationError) as cm:
                translator.translate("q", FakeProvider(sleep_s=1.0))
        self.assertEqual(cm.exception.error_class, "Timeout")

    def test_concurrency_cap(self):
        gate = threading.Event()

        class Slow:
            name, model = "slow", "m"

            def translate(self, q, ctx):
                gate.wait(2)
                return FakeProvider().translate(q, ctx)

        with patch.object(settings, "SI_LLM_MAX_CONCURRENCY", 1), patch.object(settings, "SI_LLM_TIMEOUT_S", 0.3):
            with self.assertRaises(translator.TranslationError):
                translator.translate("q", Slow())  # times out, still holding the slot
            with self.assertRaises(translator.TranslationError) as cm:
                translator.translate("q", Slow())
            self.assertEqual(cm.exception.error_class, "ConcurrencyLimit")
            gate.set()

    def test_no_retry(self):
        p = FakeProvider()
        with self.assertRaises(translator.TranslationError):
            translator.translate("FAKE_ERROR", p)
        self.assertEqual(len(p.calls), 1)


if __name__ == "__main__":
    unittest.main()

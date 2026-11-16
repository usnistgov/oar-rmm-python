import json
import unittest
from unittest.mock import MagicMock, patch

from app.si.providers.base import ProviderError
from app.si.providers.openai_provider import OpenAIProvider

CTX = {"system_prompt": "s", "max_output_tokens": 123, "timeout_s": 8.0}


def reply(status, body):
    resp = MagicMock(status_code=status, text=json.dumps(body))
    resp.json.return_value = body
    return resp


def rejected(param):
    return reply(400, {"error": {"message": "Unsupported parameter: '%s'" % param, "param": param,
                                 "code": "unsupported_parameter"}})


OK = reply(200, {"choices": [{"message": {"content": "{}"}}], "usage": {"prompt_tokens": 5, "completion_tokens": 2}})


def sent(post):
    return [c.kwargs["json"] for c in post.call_args_list]


class TestParameterAdaptation(unittest.TestCase):
    def test_sends_max_completion_tokens_first(self):
        with patch("app.si.providers.openai_provider.requests.post", return_value=OK) as post:
            OpenAIProvider("k-secret-12", "m").translate("q", CTX)
        body = sent(post)[0]
        self.assertEqual(body["max_completion_tokens"], 123)
        self.assertNotIn("max_tokens", body)

    def test_server_that_only_knows_max_tokens_is_adapted_and_remembered(self):
        with patch("app.si.providers.openai_provider.requests.post",
                   side_effect=[rejected("max_completion_tokens"), OK, OK]) as post:
            provider = OpenAIProvider("k-secret-12", "m")
            provider.translate("q", CTX)
            provider.translate("q", CTX)
        first, second, third = sent(post)
        self.assertIn("max_completion_tokens", first)
        self.assertEqual(second["max_tokens"], 123)
        self.assertNotIn("max_completion_tokens", second)
        self.assertEqual(third["max_tokens"], 123)  # remembered, no second rejection
        self.assertEqual(post.call_count, 3)

    def test_model_that_rejects_max_tokens_gets_the_new_name(self):
        provider = OpenAIProvider("k-secret-12", "m")
        provider._token_param = "max_tokens"
        with patch("app.si.providers.openai_provider.requests.post",
                   side_effect=[rejected("max_tokens"), OK]) as post:
            provider.translate("q", CTX)
        self.assertEqual(sent(post)[1]["max_completion_tokens"], 123)

    def test_unsupported_temperature_is_dropped(self):
        with patch("app.si.providers.openai_provider.requests.post",
                   side_effect=[rejected("temperature"), OK]) as post:
            OpenAIProvider("k-secret-12", "m").translate("q", CTX)
        first, second = sent(post)
        self.assertEqual(first["temperature"], 0)
        self.assertNotIn("temperature", second)

    def test_unsupported_response_format_is_dropped(self):
        with patch("app.si.providers.openai_provider.requests.post",
                   side_effect=[rejected("response_format"), OK]) as post:
            OpenAIProvider("k-secret-12", "m").translate("q", CTX)
        self.assertNotIn("response_format", sent(post)[1])

    def test_several_rejections_in_a_row_are_handled(self):
        with patch("app.si.providers.openai_provider.requests.post",
                   side_effect=[rejected("max_completion_tokens"), rejected("temperature"), OK]) as post:
            result = OpenAIProvider("k-secret-12", "m").translate("q", CTX)
        self.assertEqual(result.tokens_out, 2)
        self.assertEqual(post.call_count, 3)

    def test_unrelated_400_is_not_retried(self):
        other = reply(400, {"error": {"message": "model not found", "param": "model"}})
        with patch("app.si.providers.openai_provider.requests.post", return_value=other) as post:
            with self.assertRaises(ProviderError) as cm:
                OpenAIProvider("k-secret-12", "m").translate("q", CTX)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(cm.exception.status, 400)
        self.assertIn("model not found", cm.exception.detail)

    def test_server_refusing_both_token_names_stops_and_reports(self):
        with patch("app.si.providers.openai_provider.requests.post",
                   side_effect=[rejected("max_completion_tokens"), rejected("max_tokens")]) as post:
            with self.assertRaises(ProviderError) as cm:
                OpenAIProvider("k-secret-12", "m").translate("q", CTX)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(cm.exception.status, 400)

    def test_non_json_400_is_not_retried(self):
        resp = MagicMock(status_code=400, text="<html>bad</html>")
        resp.json.side_effect = ValueError("no json")
        with patch("app.si.providers.openai_provider.requests.post", return_value=resp) as post:
            with self.assertRaises(ProviderError):
                OpenAIProvider("k-secret-12", "m").translate("q", CTX)
        self.assertEqual(post.call_count, 1)


if __name__ == "__main__":
    unittest.main()

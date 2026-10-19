import json
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app.main import app
from app.si import blocklist, control, store
from tests.si.helpers import SITestCase

FULL = {"ResultCount": 7, "ResultData": [{"ediid": "full"}], "PageSize": 10,
        "Facets": {}, "Metrics": {"ElapsedTime": 0.0}}
STRUCT = {"ResultCount": 3, "ResultData": [{"ediid": "s"}], "PageSize": 10,
          "Facets": {}, "Metrics": {"ElapsedTime": 0.0}}
SPEC_QUERY = ("all datasets and code about entropy from 2019 to 2023 "
              "written by either Jack Smith or Jane Doe")


class NLEndpointCase(SITestCase):
    def setUp(self):
        super().setUp()
        self.client = TestClient(app)
        crud = MagicMock()
        crud.run_query.return_value = dict(STRUCT)
        crud.search.side_effect = lambda **kw: dict(FULL)
        self.crud = crud
        patcher = patch("app.si.executor.record_crud", crud)
        patcher.start()
        self.addCleanup(patcher.stop)

    def post(self, query, **extra):
        return self.client.post("/search/nl", json={"query": query, **extra})

    def last_log(self):
        return self.db[store.QUERY_LOG].find_one(sort=[("timestamp", -1)])


class TestSuccess(NLEndpointCase):
    def test_structured_success_with_interpretation(self):
        res = self.post(SPEC_QUERY)
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["ResultCount"], 3)
        self.assertIsNone(data["nl2filter"]["fallback"])
        interp = data["nl2filter"]["interpretation"]
        self.assertIn({"label": "Topic", "value": "entropy"}, interp)
        self.assertIn({"label": "Type", "value": "Datasets, Software"}, interp)
        self.assertIn({"label": "Years", "value": "2019 \u2013 2023"}, interp)
        self.crud.search.assert_not_called()

    def test_query_passed_to_mongo_is_built_not_raw(self):
        self.post(SPEC_QUERY)
        query = self.crud.run_query.call_args.args[0]
        self.assertIn("$and", query)
        self.assertNotIn("entropy from 2019", json.dumps(query))

    def test_paging_forwarded(self):
        self.post("about entropy", page=3, size=20)
        kwargs = self.crud.run_query.call_args.kwargs
        self.assertEqual((kwargs["skip"], kwargs["limit"]), (40, 20))

    def test_raw_llm_output_never_returned(self):
        res = self.post(SPEC_QUERY)
        self.assertNotIn("raw_llm_output", res.text)
        self.assertNotIn("collection", res.json()["nl2filter"])
        self.assertEqual(set(res.json()["nl2filter"]), {"fallback", "interpretation"})

    def test_log_document_contents(self):
        self.post(SPEC_QUERY + " contact me at a.b@nist.gov", )
        doc = self.last_log()
        self.assertEqual(doc["provider"], "fake")
        self.assertEqual(doc["model"], "fake-1")
        self.assertEqual(doc["prompt_version"], "nl2filter_v1")
        self.assertTrue(doc["validation_ok"])
        self.assertIsNone(doc["fallback"])
        self.assertEqual(doc["result_count"], 3)
        self.assertGreater(doc["tokens_in"], 0)
        self.assertGreater(doc["est_cost_usd"], 0)
        self.assertEqual(doc["generated_filter"]["collection"], "records")
        self.assertIn("raw_llm_output", doc)
        self.assertNotIn("a.b@nist.gov", doc["query_text"])
        self.assertEqual(len(doc["request_id"]), 32)
        self.assertEqual(len(doc["client_ip_hash"]), 32)
        self.assertNotEqual(doc["client_ip_hash"], "testclient")
        self.assertNotIn("client_ip", doc)
        self.assertNotIn("a.b@nist.gov", json.dumps(doc, default=str))
        self.assertIsNotNone(doc["total_latency_ms"])

    def test_long_query_truncated_in_log(self):
        self.post("about " + "x" * 5000)
        self.assertLessEqual(len(self.last_log()["query_text"]), control.get_limits().max_query_length)

    def test_request_validation_is_client_error_only_for_malformed_body(self):
        self.assertEqual(self.client.post("/search/nl", json={}).status_code, 400)


class TestFallbacks(NLEndpointCase):
    def fb(self, res):
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["ResultData"], FULL["ResultData"])
        self.assertEqual(data["nl2filter"]["interpretation"], [])
        return data["nl2filter"]["fallback"]

    def test_disabled_by_db_flag(self):
        control.set_enabled(False, "maintenance", "alice")
        self.assertEqual(self.fb(self.post("about entropy")), "disabled")
        self.assertEqual(self.provider.calls, [])

    def test_disabled_by_env(self):
        self.use_settings(SI_ENABLED=False)
        self.assertEqual(self.fb(self.post("about entropy")), "disabled")
        self.assertEqual(self.provider.calls, [])

    def test_control_state_unreadable_serves_fulltext(self):
        with patch.object(control.store, "col", side_effect=RuntimeError("mongo down")):
            control.invalidate()
            res = self.post("about entropy")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["nl2filter"]["fallback"], "disabled")

    def test_rate_limited_returns_200_not_429(self):
        control.update_limits(control.LimitsPatch(rate_limit_per_min=1), "t")
        self.assertIsNone(self.post("about entropy").json()["nl2filter"]["fallback"])
        res = self.post("about entropy")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.fb(res), "rate_limited")
        self.assertEqual(self.last_log()["blocked_reason"], "rate_limit_client")

    def test_blocklisted_client(self):
        from app.si.clientip import hash_ip
        blocklist.add(hash_ip("testclient"), "abuse", "alice")
        res = self.post("about entropy")
        self.assertEqual(self.fb(res), "rate_limited")
        self.assertEqual(self.last_log()["blocked_reason"], "blocklist")
        self.assertEqual(self.provider.calls, [])

    def test_budget_exceeded(self):
        from app.si import usage
        control.update_limits(control.LimitsPatch(daily_token_budget=1000), "t")
        usage.record_usage(5000, 0, control.get_limits())
        self.assertEqual(self.fb(self.post("about entropy")), "budget_exceeded")
        self.assertEqual(self.provider.calls, [])

    def test_llm_error(self):
        res = self.post("FAKE_ERROR about entropy")
        self.assertEqual(self.fb(res), "llm_unavailable")
        self.assertEqual(self.last_log()["error_class"], "ProviderError")
        self.assertEqual(len(self.provider.calls), 1)  # no retry

    def test_llm_timeout(self):
        self.use_settings(SI_LLM_TIMEOUT_S=0.2)
        res = self.post("FAKE_TIMEOUT")
        self.assertEqual(self.fb(res), "llm_unavailable")
        self.assertEqual(self.last_log()["error_class"], "Timeout")

    def test_invalid_json(self):
        res = self.post("FAKE_BADJSON")
        self.assertEqual(self.fb(res), "invalid_json")
        doc = self.last_log()
        self.assertFalse(doc["validation_ok"])
        self.assertIn("not valid JSON", doc["validation_errors"][0])
        self.assertIn("not json", doc["raw_llm_output"])
        self.assertNotIn("not json", res.text)

    def test_off_schema_filter_rejected(self):
        res = self.post("FAKE_INJECT")
        self.assertEqual(self.fb(res), "invalid_json")
        self.crud.run_query.assert_not_called()
        self.assertFalse(self.last_log()["validation_ok"])

    def test_no_results_falls_back(self):
        self.crud.run_query.return_value = {**STRUCT, "ResultCount": 0, "ResultData": []}
        self.assertEqual(self.fb(self.post("about entropy")), "no_results")
        self.crud.search.assert_called_once()

    def test_executor_failure_falls_back(self):
        self.crud.run_query.side_effect = RuntimeError("mongo hiccup")
        self.assertEqual(self.fb(self.post("about entropy")), "llm_unavailable")

    def test_unexpected_internal_error_falls_back(self):
        with patch("app.si.service.translator.sanitize_query", wraps=lambda t, n: t), \
             patch("app.si.service.guards.check", side_effect=RuntimeError("bug")):
            res = self.post("about entropy")
        self.assertEqual(self.fb(res), "llm_unavailable")

    def test_query_with_path_traversal_still_searches(self):
        from app.middleware.exceptions import IllegalArgumentException
        self.use_settings(SI_ENABLED=False)
        res = self.post("../../etc/passwd")
        self.assertEqual(res.status_code, 200)
        self.assertNotIn("../", self.crud.search.call_args.kwargs.get("searchphrase", ""))

    def test_fulltext_rejection_returns_empty_not_error(self):
        from app.middleware.exceptions import IllegalArgumentException
        self.use_settings(SI_ENABLED=False)
        self.crud.search.side_effect = IllegalArgumentException("bad")
        res = self.post("anything")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["ResultCount"], 0)

    def test_every_request_is_logged_when_switched_off_in_db(self):
        control.set_enabled(False, "maintenance", "alice")
        self.post("a")
        self.post("b")
        self.assertEqual(self.db[store.QUERY_LOG].count_documents({"fallback": "disabled"}), 2)

    def test_nothing_is_stored_when_si_is_not_opted_in(self):
        self.use_settings(SI_ENABLED=False)
        self.post("my query a.b@nist.gov")
        self.assertEqual(self.db[store.QUERY_LOG].count_documents({}), 0)

    def test_nothing_is_stored_and_no_unsalted_hash_without_salt(self):
        from pydantic import SecretStr
        self.use_settings(IP_HASH_SALT=SecretStr(""))
        res = self.post("about entropy")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["nl2filter"]["fallback"], "disabled")
        self.assertEqual(self.db[store.QUERY_LOG].count_documents({}), 0)

    def test_same_ipv6_allocation_shares_one_rate_limit_bucket(self):
        control.update_limits(control.LimitsPatch(rate_limit_per_min=2), "t")
        results = []
        for host in ("2001:db8:1:2::1", "2001:db8:1:2::2", "2001:db8:1:2:ffff::3"):
            with patch("app.routers.nl_search.clientip.client_ip", return_value=host):
                results.append(self.post("about entropy").json()["nl2filter"]["fallback"])
        self.assertEqual(results, [None, None, "rate_limited"])

    def test_mongo_log_failure_does_not_break_response(self):
        with patch("app.si.service.query_log.write", return_value=False):
            self.assertEqual(self.post("about entropy").status_code, 200)

    def test_breaker_trips_after_repeated_llm_failures(self):
        control.update_limits(control.LimitsPatch(breaker_min_samples=3, breaker_error_rate_pct=50), "t")
        for _ in range(3):
            self.post("FAKE_ERROR x")
        self.assertFalse(control.is_enabled())
        self.assertEqual(control.get_state(force=True).tripped_by, "auto")
        self.assertEqual(self.post("about entropy").json()["nl2filter"]["fallback"], "disabled")


class TestStatusEndpoint(NLEndpointCase):
    def test_enabled_shape_and_cache_header(self):
        res = self.client.get("/search/nl/status")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"enabled": True})
        self.assertEqual(res.headers["cache-control"], "public, max-age=30")

    def test_disabled_reveals_no_reason(self):
        control.set_enabled(False, "secret maintenance reason", "alice")
        res = self.client.get("/search/nl/status")
        self.assertEqual(res.json(), {"enabled": False})
        self.assertNotIn("secret", res.text)

    def test_default_off_without_env(self):
        self.use_settings(SI_ENABLED=False)
        self.assertEqual(self.client.get("/search/nl/status").json(), {"enabled": False})

    def test_unauthenticated_and_no_mongo_per_request(self):
        self.use_settings(SI_CONTROL_CACHE_TTL_S=60.0)
        control.invalidate()
        self.client.get("/search/nl/status")
        with patch.object(control.store, "col", side_effect=AssertionError("hit mongo")):
            self.assertEqual(self.client.get("/search/nl/status").json(), {"enabled": True})

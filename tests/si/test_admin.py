from datetime import timedelta
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.main import app
from app.si import admin_auth, control, query_log, store
from tests.si.helpers import ADMIN_KEY, OTHER_KEY, SITestCase

ADMIN_ROUTES = [
    ("GET", "/admin/status"), ("POST", "/admin/disable"), ("POST", "/admin/enable"),
    ("GET", "/admin/stats"), ("GET", "/admin/logs"), ("GET", "/admin/blocklist"),
    ("POST", "/admin/blocklist"), ("DELETE", "/admin/blocklist"),
    ("GET", "/admin/limits"), ("PATCH", "/admin/limits"),
    ("GET", "/admin/timeseries"), ("GET", "/admin/audit"),
]
H = {"X-Admin-Key": ADMIN_KEY}
HASH_A = "a" * 32
HASH_B = "b" * 32


class AdminCase(SITestCase):
    def setUp(self):
        super().setUp()
        self.use_settings(
            ADMIN_KEYS=SecretStr("alice=%s,bob=%s" % (admin_auth.hash_key(ADMIN_KEY), admin_auth.hash_key(OTHER_KEY))),
            ADMIN_ALLOWED_CIDRS="", ADMIN_MAX_FAILED_AUTH=5, ADMIN_LOCKOUT_MINUTES=15,
            ADMIN_RATE_LIMIT_PER_MIN=60,
        )
        self.client = TestClient(app)

    def audit_docs(self):
        return list(self.db[store.AUDIT].find().sort("timestamp", 1))


class TestAuth(AdminCase):
    def test_valid_key_ok(self):
        res = self.client.get("/admin/status", headers=H)
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["enabled"])

    def test_missing_and_wrong_key_identical(self):
        missing = self.client.get("/admin/status")
        wrong = self.client.get("/admin/status", headers={"X-Admin-Key": "nope"})
        self.assertEqual((missing.status_code, missing.json()), (401, {"detail": "Unauthorized"}))
        self.assertEqual((wrong.status_code, wrong.json()), (missing.status_code, missing.json()))

    def test_no_keys_configured_every_route_404(self):
        self.use_settings(ADMIN_KEYS=SecretStr(""))
        for method, path in ADMIN_ROUTES:
            res = self.client.request(method, path, headers=H, json={})
            self.assertEqual(res.status_code, 404, path)

    def test_malformed_key_config_is_ignored_fail_closed(self):
        self.use_settings(ADMIN_KEYS=SecretStr("alice=plaintext-not-a-hash"))
        self.assertEqual(self.client.get("/admin/status", headers=H).status_code, 404)

    def test_every_route_requires_auth(self):
        for method, path in ADMIN_ROUTES:
            res = self.client.request(method, path, json={})
            self.assertEqual(res.status_code, 401, path)

    def test_failed_attempts_lock_out_even_valid_key(self):
        for _ in range(5):
            self.assertEqual(self.client.get("/admin/status", headers={"X-Admin-Key": "bad"}).status_code, 401)
        locked = self.client.get("/admin/status", headers=H)
        self.assertEqual((locked.status_code, locked.json()), (401, {"detail": "Unauthorized"}))

    def test_lockout_covers_the_whole_ipv6_allocation(self):
        for host in ("2001:db8:9:9::1", "2001:db8:9:9::2", "2001:db8:9:9::3", "2001:db8:9:9::4", "2001:db8:9:9::5"):
            with patch("app.si.admin_auth.clientip.client_ip", return_value=host):
                self.client.get("/admin/status", headers={"X-Admin-Key": "bad"})
        with patch("app.si.admin_auth.clientip.client_ip", return_value="2001:db8:9:9:aaaa::7"):
            self.assertEqual(self.client.get("/admin/status", headers=H).status_code, 401)
        with patch("app.si.admin_auth.clientip.client_ip", return_value="2001:db8:9:8::1"):
            self.assertEqual(self.client.get("/admin/status", headers=H).status_code, 200)

    def test_no_sleep_on_failed_auth(self):
        self.assertFalse(hasattr(admin_auth, "time"))

    def test_second_named_key_works_and_is_attributed(self):
        h2 = {"X-Admin-Key": OTHER_KEY}
        self.client.post("/admin/disable", headers=h2, json={"reason": "by bob"})
        self.assertEqual(self.audit_docs()[-1]["who"], "bob")

    def test_ip_allow_list(self):
        self.use_settings(ADMIN_ALLOWED_CIDRS="10.0.0.0/8")
        self.assertEqual(self.client.get("/admin/status", headers=H).status_code, 404)

    def test_ip_allow_list_permits_match(self):
        self.use_settings(ADMIN_ALLOWED_CIDRS="10.0.0.0/8, testclient")  # invalid entry ignored
        with patch("app.si.admin_auth.clientip.client_ip", return_value="10.1.2.3"):
            self.assertEqual(self.client.get("/admin/status", headers=H).status_code, 200)

    def test_admin_rate_limit(self):
        self.use_settings(ADMIN_RATE_LIMIT_PER_MIN=2)
        codes = [self.client.get("/admin/status", headers=H).status_code for _ in range(3)]
        self.assertEqual(codes, [200, 200, 429])

    def test_backend_failure_fails_closed(self):
        with patch.object(admin_auth.ratelimit, "count", side_effect=RuntimeError("down")):
            self.assertEqual(self.client.get("/admin/status", headers=H).status_code, 503)

    def test_routes_absent_from_openapi_and_docs(self):
        for url in ("/openapi.json", "/rmm/openapi.json"):
            body = self.client.get(url).text
            self.assertNotIn("/admin", body)
            self.assertNotIn("X-Admin-Key", body)
        self.assertNotIn("/admin", [getattr(r, "path", "") for r in app.openapi()["paths"]])

    def test_hash_key_matches_shasum(self):
        self.assertEqual(admin_auth.hash_key("abc"),
                         "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")


class TestKillSwitchRoutes(AdminCase):
    def test_disable_requires_reason(self):
        self.assertEqual(self.client.post("/admin/disable", headers=H, json={}).status_code, 400)
        self.assertEqual(self.client.post("/admin/disable", headers=H, json={"reason": ""}).status_code, 400)
        self.assertTrue(control.is_enabled())

    def test_disable_enable_cycle_with_audit(self):
        res = self.client.post("/admin/disable", headers=H, json={"reason": "cost spike"})
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.json()["enabled"])
        self.assertEqual(res.json()["reason"], "cost spike")
        self.assertEqual(res.json()["changed_by"], "alice")
        self.assertFalse(self.client.get("/search/nl/status").json()["enabled"])

        res = self.client.post("/admin/enable", headers=H)
        self.assertTrue(res.json()["enabled"])
        self.assertTrue(self.client.get("/search/nl/status").json()["enabled"])

        entries = self.audit_docs()
        self.assertEqual([e["action"] for e in entries], ["disable", "enable"])
        self.assertEqual(entries[0]["who"], "alice")
        self.assertIn("source_ip", entries[0])
        self.assertIsNotNone(entries[0]["timestamp"])
        self.assertEqual(entries[0]["new"]["reason"], "cost spike")
        self.assertFalse(entries[1]["old"]["enabled"])
        self.assertTrue(entries[1]["new"]["enabled"])

    def test_enable_after_auto_trip(self):
        control.trip("llm_error_rate 80%")
        status = self.client.get("/admin/status", headers=H).json()
        self.assertFalse(status["enabled"])
        self.assertEqual(status["tripped_by"], "auto")
        self.assertTrue(status["breaker"]["tripped"])
        self.assertTrue(self.client.post("/admin/enable", headers=H).json()["enabled"])

    def test_enable_notes_env_override(self):
        self.use_settings(SI_ENABLED=False)
        res = self.client.post("/admin/enable", headers=H).json()
        self.assertFalse(res["enabled"])
        self.assertIn("SI_ENABLED", res["note"])

    def test_status_contents(self):
        data = self.client.get("/admin/status", headers=H).json()
        for key in ("enabled", "reason", "changed_by", "changed_at", "budget", "breaker"):
            self.assertIn(key, data)
        self.assertIn("used", data["budget"])

    def test_audit_write_failure_does_not_block_disable(self):
        with patch("app.si.audit.store") as audit_store:
            audit_store.col.side_effect = RuntimeError("audit down")
            res = self.client.post("/admin/disable", headers=H, json={"reason": "emergency"})
        self.assertEqual(res.status_code, 200)
        self.assertFalse(control.is_enabled())


class TestLimitsRoutes(AdminCase):
    def test_get_and_patch_with_audit(self):
        self.assertIn("rate_limit_per_min", self.client.get("/admin/limits", headers=H).json())
        res = self.client.patch("/admin/limits", headers=H, json={"rate_limit_per_min": 4})
        self.assertEqual(res.json()["rate_limit_per_min"], 4)
        entry = self.audit_docs()[-1]
        self.assertEqual(entry["action"], "limits_update")
        self.assertEqual(entry["new"]["rate_limit_per_min"], 4)
        self.assertNotEqual(entry["old"]["rate_limit_per_min"], 4)

    def test_bounds_and_unknown_fields_rejected(self):
        for bad in ({"rate_limit_per_min": 0}, {"max_query_length": 100000}, {"nope": 1}, {}):
            res = self.client.patch("/admin/limits", headers=H, json=bad)
            self.assertEqual(res.status_code, 400, bad)
        self.assertEqual(self.audit_docs(), [])


class TestBlocklistRoutes(AdminCase):
    def test_add_list_remove_with_audit(self):
        res = self.client.post("/admin/blocklist", headers=H, json={"client_ip_hash": HASH_A, "reason": "scraper"})
        self.assertEqual(res.status_code, 200)
        items = self.client.get("/admin/blocklist", headers=H).json()["items"]
        self.assertEqual([i["client_ip_hash"] for i in items], [HASH_A])
        self.assertEqual(items[0]["created_by"], "alice")
        self.assertEqual(self.client.delete("/admin/blocklist?client_ip_hash=" + HASH_A, headers=H).status_code, 200)
        self.assertEqual(self.client.get("/admin/blocklist", headers=H).json()["items"], [])
        self.assertEqual([e["action"] for e in self.audit_docs()], ["blocklist_add", "blocklist_remove"])

    def test_expiry_must_be_future_and_is_stored(self):
        past = (store.utcnow() - timedelta(hours=1)).isoformat()
        future = (store.utcnow() + timedelta(hours=1)).isoformat()
        body = {"client_ip_hash": HASH_A, "reason": "x"}
        self.assertEqual(self.client.post("/admin/blocklist", headers=H, json={**body, "expires_at": past}).status_code, 400)
        self.assertEqual(self.client.post("/admin/blocklist", headers=H, json={**body, "expires_at": future}).status_code, 200)
        self.assertIsNotNone(self.client.get("/admin/blocklist", headers=H).json()["items"][0]["expires_at"])

    def test_invalid_hash_rejected_and_missing_delete_404(self):
        self.assertEqual(self.client.post("/admin/blocklist", headers=H, json={"client_ip_hash": "1.2.3.4", "reason": "x"}).status_code, 400)
        self.assertEqual(self.client.delete("/admin/blocklist?client_ip_hash=" + HASH_B, headers=H).status_code, 404)

    def test_blocklisted_client_is_actually_blocked(self):
        from app.si.clientip import hash_ip
        self.client.post("/admin/blocklist", headers=H, json={"client_ip_hash": hash_ip("testclient"), "reason": "x"})
        with patch("app.si.executor.record_crud") as crud:
            crud.search.return_value = {"ResultCount": 0, "ResultData": [], "PageSize": 10}
            res = self.client.post("/search/nl", json={"query": "about entropy"})
        self.assertEqual(res.json()["nl2filter"]["fallback"], "rate_limited")


def seed(**fields):
    base = dict(request_id="r", client_ip_hash=HASH_A, query_text="q", fallback=None,
                total_latency_ms=100, llm_latency_ms=50, tokens_in=10, tokens_out=5, est_cost_usd=0.001)
    base.update(fields)
    query_log.write(query_log.build_doc(300, **base))


class TestStatsAndLogs(AdminCase):
    def test_stats(self):
        for ms in (10, 20, 30, 40, 1000):
            seed(total_latency_ms=ms)
        seed(fallback="rate_limited", blocked_reason="blocklist", client_ip_hash=HASH_B, llm_latency_ms=None)
        seed(fallback="rate_limited", blocked_reason="blocklist", client_ip_hash=HASH_B, llm_latency_ms=None)
        seed(fallback="no_results", timestamp=store.utcnow() - timedelta(hours=5))
        data = self.client.get("/admin/stats?window=1h", headers=H).json()
        self.assertEqual(data["requests"], 7)
        self.assertEqual(data["fallbacks"], {"none": 5, "rate_limited": 2})
        self.assertEqual(data["tokens"], {"in": 70, "out": 35})
        self.assertAlmostEqual(data["est_cost_usd"], 0.007)
        self.assertEqual(data["top_blocked_clients"], [{"client_ip_hash": HASH_B, "count": 2}])
        self.assertIsNotNone(data["latency_ms"]["total_p95"])
        self.assertEqual(self.client.get("/admin/stats?window=24h", headers=H).json()["requests"], 8)

    def test_stats_window_validated(self):
        self.assertEqual(self.client.get("/admin/stats?window=30d", headers=H).status_code, 400)

    def test_logs_filters(self):
        seed(request_id="a", query_text="entropy of mixing")
        seed(request_id="b", query_text="other", fallback="invalid_json", client_ip_hash=HASH_B)
        get = lambda qs: self.client.get("/admin/logs?" + qs, headers=H).json()["items"]
        self.assertEqual([i["request_id"] for i in get("fallback=invalid_json")], ["b"])
        self.assertEqual([i["request_id"] for i in get("fallback=none")], ["a"])
        self.assertEqual([i["request_id"] for i in get("client_ip_hash=" + HASH_A)], ["a"])
        self.assertEqual([i["request_id"] for i in get("q=ENTROPY")], ["a"])
        self.assertEqual(get("q=.*"), [])  # regex metacharacters are escaped
        future = (store.utcnow() + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S")
        self.assertEqual(get("since=" + future), [])

    def test_cursor_pagination_and_max_page_size(self):
        for i in range(5):
            seed(request_id="r%d" % i, timestamp=store.utcnow() - timedelta(seconds=10 - i))
        first = self.client.get("/admin/logs?limit=2", headers=H).json()
        self.assertEqual([i["request_id"] for i in first["items"]], ["r4", "r3"])
        second = self.client.get("/admin/logs?limit=2&cursor=" + first["next_cursor"], headers=H).json()
        self.assertEqual([i["request_id"] for i in second["items"]], ["r2", "r1"])
        third = self.client.get("/admin/logs?limit=2&cursor=" + second["next_cursor"], headers=H).json()
        self.assertEqual([i["request_id"] for i in third["items"]], ["r0"])
        self.assertIsNone(third["next_cursor"])
        self.assertEqual(self.client.get("/admin/logs?limit=1000", headers=H).status_code, 400)

    def test_invalid_cursor(self):
        self.assertEqual(self.client.get("/admin/logs?cursor=garbage", headers=H).status_code, 400)

    def test_logs_filter_by_prompt_results_and_cache(self):
        seed(request_id="a", prompt_version="nl2filter_v8", result_count=0, cache_hit=False)
        seed(request_id="b", prompt_version="nl2filter_v7", result_count=4, cache_hit=True)
        get = lambda qs: [i["request_id"] for i in self.client.get("/admin/logs?" + qs, headers=H).json()["items"]]
        self.assertEqual(get("prompt_version=nl2filter_v7"), ["b"])
        self.assertEqual(get("zero_results=true"), ["a"])
        self.assertEqual(get("zero_results=false"), ["b"])
        self.assertEqual(get("cache_hit=true"), ["b"])
        self.assertEqual(self.client.get("/admin/logs?prompt_version=$where", headers=H).status_code, 400)

    def test_portal_link_only_when_well_formed(self):
        self.assertIsNone(self.client.get("/admin/status", headers=H).json()["portal_search_url"])
        for bad in ("javascript:alert(1)//{q}", "https://portal.example/search"):
            self.use_settings(SI_PORTAL_SEARCH_URL=bad)
            self.assertIsNone(self.client.get("/admin/status", headers=H).json()["portal_search_url"], bad)
        self.use_settings(SI_PORTAL_SEARCH_URL="https://portal.example/sdp/#/search?q={q}&mode=si")
        self.assertEqual(self.client.get("/admin/status", headers=H).json()["portal_search_url"],
                         "https://portal.example/sdp/#/search?q={q}&mode=si")

    def test_logs_never_expose_raw_ip(self):
        seed()
        text = self.client.get("/admin/logs", headers=H).text
        self.assertNotIn("testclient", text.replace("user_agent", ""))


class TestTimeseriesAndAudit(AdminCase):
    def test_timeseries_buckets(self):
        seed()
        seed(fallback="rate_limited")
        seed(timestamp=store.utcnow() - timedelta(hours=3))
        data = self.client.get("/admin/timeseries?window=24h", headers=H).json()
        self.assertEqual((data["window"], data["step_seconds"], len(data["buckets"])), ("24h", 3600, 24))
        self.assertEqual(sum(b["requests"] for b in data["buckets"]), 3)
        self.assertEqual(sum(b["fallbacks"] for b in data["buckets"]), 1)
        self.assertEqual(data["buckets"][-1]["requests"] >= 2, True)

    def test_timeseries_shapes_and_validation(self):
        for window, n in (("1h", 12), ("7d", 7)):
            data = self.client.get("/admin/timeseries?window=" + window, headers=H).json()
            self.assertEqual(len(data["buckets"]), n)
        self.assertEqual(self.client.get("/admin/timeseries?window=1y", headers=H).status_code, 400)

    def test_old_entries_outside_window_ignored(self):
        seed(timestamp=store.utcnow() - timedelta(days=30))
        data = self.client.get("/admin/timeseries?window=7d", headers=H).json()
        self.assertEqual(sum(b["requests"] for b in data["buckets"]), 0)

    def test_audit_lists_newest_first(self):
        self.client.post("/admin/disable", headers=H, json={"reason": "first one"})
        self.client.post("/admin/enable", headers=H)
        items = self.client.get("/admin/audit", headers=H).json()["items"]
        self.assertEqual([i["action"] for i in items], ["enable", "disable"])
        self.assertEqual(items[0]["who"], "alice")
        self.assertNotIn("_id", items[0])
        self.assertEqual(self.client.get("/admin/audit?limit=1000", headers=H).status_code, 400)


class TestNoStore(AdminCase):
    def test_api_responses_are_not_cacheable(self):
        self.assertEqual(self.client.get("/admin/status", headers=H).headers["cache-control"], "no-store")
        self.assertEqual(self.client.get("/admin/status").headers["cache-control"], "no-store")


class TestRemovedRoutes(AdminCase):
    def test_metrics_endpoint_is_gone(self):
        self.assertEqual(self.client.get("/admin/metrics", headers=H).status_code, 404)

import logging
import unittest
from unittest.mock import patch

from app.config import settings
from app.si import blocklist, breaker, control, guards, query_log, ratelimit, store, usage
from pymongo.errors import ServerSelectionTimeoutError
from pydantic import ValidationError

from tests.si.helpers import SITestCase


class TestKillSwitch(SITestCase):
    def test_enabled_when_env_on_and_no_db_doc(self):
        self.assertTrue(control.is_enabled())

    def test_default_is_disabled_when_env_unset(self):
        self.use_settings(SI_ENABLED=False)
        self.assertFalse(control.is_enabled())
        self.assertEqual(control.disabled_reason(), "env_disabled")

    def test_db_flag_disables_and_reenables(self):
        control.set_enabled(False, "testing", "alice")
        self.assertFalse(control.is_enabled())
        control.set_enabled(True, None, "alice")
        self.assertTrue(control.is_enabled())

    def test_env_override_wins_over_db_enabled(self):
        control.set_enabled(True, None, "alice")
        self.use_settings(SI_ENABLED=False)
        self.assertFalse(control.is_enabled())

    def test_missing_salt_disables(self):
        from pydantic import SecretStr
        self.use_settings(IP_HASH_SALT=SecretStr(""))
        self.assertFalse(control.is_enabled())

    def test_fail_closed_when_mongo_errors(self):
        with patch.object(store, "col", side_effect=ServerSelectionTimeoutError("down")):
            control.invalidate()
            self.assertFalse(control.is_enabled())
            self.assertEqual(control.disabled_reason(), "control_state_unreadable")

    def test_state_is_cached_for_ttl(self):
        self.use_settings(SI_CONTROL_CACHE_TTL_S=60.0)
        control.invalidate()
        self.assertTrue(control.is_enabled())
        self.db[store.CONTROL].update_one({"_id": "state"}, {"$set": {"enabled": False}}, upsert=True)
        self.assertTrue(control.is_enabled())          # still cached
        control.invalidate()
        self.assertFalse(control.is_enabled())         # picked up after expiry

    def test_other_worker_change_visible_after_ttl(self):
        # Simulates a second worker flipping the shared document.
        self.db[store.CONTROL].update_one(
            {"_id": "state"}, {"$set": {"enabled": False, "reason": "x"}}, upsert=True)
        self.assertFalse(control.is_enabled())


class TestLimits(SITestCase):
    def test_defaults_from_settings(self):
        self.assertEqual(control.get_limits().max_query_length, settings.SI_MAX_QUERY_LENGTH)

    def test_patch_validated_and_persisted(self):
        res = control.update_limits(control.LimitsPatch(rate_limit_per_min=3), "alice")
        self.assertEqual(res["old"]["rate_limit_per_min"], settings.SI_RATE_LIMIT_PER_MIN)
        self.assertEqual(control.get_limits().rate_limit_per_min, 3)

    def test_bounds_enforced(self):
        for bad in ({"rate_limit_per_min": 0}, {"max_query_length": 99999}, {"breaker_error_rate_pct": 500},
                    {"unknown": 1}):
            with self.assertRaises(ValidationError):
                control.LimitsPatch(**bad)

    def test_corrupt_override_falls_back_to_defaults(self):
        self.db[store.CONTROL].update_one({"_id": "state"}, {"$set": {"limits.rate_limit_per_min": -5}}, upsert=True)
        self.assertEqual(control.get_limits().rate_limit_per_min, settings.SI_RATE_LIMIT_PER_MIN)


class TestRateLimit(SITestCase):
    def test_counts_per_key(self):
        self.assertEqual([ratelimit.hit("client", "a") for _ in range(3)], [1, 2, 3])
        self.assertEqual(ratelimit.hit("client", "b"), 1)
        self.assertEqual(ratelimit.count("client", "a"), 3)

    def test_client_limit_then_global(self):
        control.update_limits(control.LimitsPatch(rate_limit_per_min=2), "t")
        limits = control.get_limits()
        self.assertTrue(guards.check("c1", limits).allowed)
        self.assertTrue(guards.check("c1", limits).allowed)
        out = guards.check("c1", limits)
        self.assertEqual((out.fallback, out.blocked_reason), ("rate_limited", "rate_limit_client"))
        self.assertTrue(guards.check("c2", limits).allowed)  # other clients unaffected

    def test_global_ceiling(self):
        control.update_limits(control.LimitsPatch(global_rate_limit_per_min=2), "t")
        limits = control.get_limits()
        self.assertTrue(guards.check("a", limits).allowed)
        self.assertTrue(guards.check("b", limits).allowed)
        self.assertEqual(guards.check("c", limits).blocked_reason, "rate_limit_global")

    def test_rate_limit_backend_error_fails_safe(self):
        with patch.object(ratelimit, "hit", side_effect=RuntimeError("boom")):
            out = guards.check("a", control.get_limits())
        self.assertEqual(out.fallback, "disabled")
        self.assertEqual(out.blocked_reason, "rate_limit_unavailable")


class TestBlocklist(SITestCase):
    def test_blocked_client_gets_rate_limited_fallback(self):
        blocklist.add("badhash", "abuse", "alice")
        out = guards.check("badhash", control.get_limits())
        self.assertEqual((out.fallback, out.blocked_reason), ("rate_limited", "blocklist"))
        self.assertTrue(guards.check("goodhash", control.get_limits()).allowed)

    def test_expired_entry_ignored_and_remove(self):
        from datetime import timedelta
        blocklist.add("old", "x", "alice", store.utcnow() - timedelta(seconds=5))
        self.assertIsNone(blocklist.is_blocked("old"))
        blocklist.add("h", "x", "alice")
        self.assertIsNotNone(blocklist.remove("h"))
        self.assertIsNone(blocklist.is_blocked("h"))

    def test_blocklist_checked_before_rate_limit_counting(self):
        blocklist.add("bad", "x", "alice")
        guards.check("bad", control.get_limits())
        self.assertEqual(ratelimit.count("client", "bad"), 0)

    def test_disabled_short_circuits(self):
        control.set_enabled(False, "r", "a")
        self.assertEqual(guards.check("x", control.get_limits()).fallback, "disabled")


class TestBudget(SITestCase):
    def test_under_budget_ok_then_exceeded(self):
        control.update_limits(control.LimitsPatch(daily_token_budget=1000, breaker_trip_on_budget=False), "t")
        limits = control.get_limits()
        self.assertIsNone(usage.exceeded(limits))
        usage.record_usage(1000, 0.0001, limits)
        self.assertIn("daily_tokens", usage.exceeded(limits))
        out = guards.check("a", limits)
        self.assertEqual(out.fallback, "budget_exceeded")
        self.assertTrue(control.is_enabled())  # not tripped when configured off

    def test_cost_budget(self):
        control.update_limits(control.LimitsPatch(daily_cost_budget_usd=0.01), "t")
        usage.record_usage(10, 0.02, control.get_limits())
        self.assertIn("daily_cost", usage.exceeded(control.get_limits()))

    def test_monthly_budget(self):
        control.update_limits(control.LimitsPatch(monthly_token_budget=1000), "t")
        usage.record_usage(1500, 0, control.get_limits())
        self.assertIn("monthly_tokens", usage.exceeded(control.get_limits()))

    def test_budget_exhaustion_trips_breaker_by_default(self):
        control.update_limits(control.LimitsPatch(daily_token_budget=1000), "t")
        usage.record_usage(2000, 0, control.get_limits())
        self.assertEqual(guards.check("a", control.get_limits()).fallback, "budget_exceeded")
        state = control.get_state(force=True)
        self.assertFalse(state.db_enabled)
        self.assertEqual(state.tripped_by, "auto")

    def test_warning_logged_once_at_80_percent(self):
        control.update_limits(control.LimitsPatch(daily_token_budget=1000), "t")
        limits = control.get_limits()
        with self.assertLogs("app.si.usage", level="WARNING") as cm:
            usage.record_usage(850, 0, limits)
            usage.record_usage(10, 0, limits)
        self.assertEqual(len([m for m in cm.output if ">=80%" in m]), 1)

    def test_estimate_cost(self):
        self.use_settings(SI_PRICE_IN_PER_MTOK=1.0, SI_PRICE_OUT_PER_MTOK=2.0)
        self.assertAlmostEqual(usage.estimate_cost_usd(1_000_000, 500_000), 2.0)


class TestCircuitBreaker(SITestCase):
    def setUp(self):
        super().setUp()
        control.update_limits(control.LimitsPatch(
            breaker_min_samples=4, breaker_error_rate_pct=50, breaker_window_minutes=5), "t")

    def test_does_not_trip_below_min_samples(self):
        limits = control.get_limits()
        breaker.record_llm_call(False, limits)
        breaker.record_llm_call(False, limits)
        self.assertTrue(control.is_enabled())

    def test_trips_on_error_rate_with_auto_attribution(self):
        limits = control.get_limits()
        for ok in (True, True, False, False, False):
            breaker.record_llm_call(ok, limits)
        self.assertFalse(control.is_enabled())
        state = control.get_state(force=True)
        self.assertEqual(state.tripped_by, "auto")
        self.assertEqual(state.changed_by, "auto")
        self.assertIn("llm_error_rate", state.reason)

    def test_healthy_traffic_does_not_trip(self):
        limits = control.get_limits()
        for ok in [True] * 20 + [False]:
            breaker.record_llm_call(ok, limits)
        self.assertTrue(control.is_enabled())

    def test_request_rate_anomaly_trips(self):
        control.update_limits(control.LimitsPatch(breaker_rate_anomaly_rpm=10), "t")
        self.assertFalse(breaker.check_request_rate(10, control.get_limits()))
        self.assertTrue(breaker.check_request_rate(11, control.get_limits()))
        self.assertFalse(control.is_enabled())

    def test_trip_is_recorded_once(self):
        self.assertTrue(control.trip("first"))
        self.assertFalse(control.trip("second"))
        self.assertEqual(control.get_state(force=True).reason, "first")

    def test_manual_enable_clears_trip(self):
        control.trip("auto reason")
        control.set_enabled(True, None, "alice")
        self.assertTrue(control.is_enabled())
        self.assertIsNone(control.get_state(force=True).tripped_by)


class TestQueryLogDocument(SITestCase):
    def test_redaction_truncation_and_fields(self):
        doc = query_log.build_doc(
            20, query_text="mail me jane.doe@nist.gov or call (301) 555-1234 please",
            user_agent="u" * 500, raw_llm_output="x" * 5000,
            client_ip_hash="h", fallback=None,
        )
        self.assertEqual(set(doc), set(query_log.FIELDS))
        self.assertNotIn("@", doc["query_text"])
        self.assertLessEqual(len(doc["query_text"]), 20)
        self.assertEqual(len(doc["user_agent"]), query_log.USER_AGENT_MAX)
        self.assertEqual(len(doc["raw_llm_output"]), query_log.RAW_OUTPUT_MAX)

    def test_redacts_email_and_phone(self):
        txt = query_log.redact("a@b.com 301-555-1234 +1 (301) 555 1234")
        self.assertEqual(txt, "[email] [phone] [phone]")
        self.assertEqual(query_log.redact("papers from 2019 to 2023"), "papers from 2019 to 2023")

    def test_unknown_field_rejected(self):
        with self.assertRaises(ValueError):
            query_log.build_doc(10, client_ip="1.2.3.4")

    def test_write_and_indexes(self):
        self.use_settings(SI_LOG_RETENTION_DAYS=30)
        self.assertTrue(query_log.write(query_log.build_doc(300, request_id="r1", query_text="q")))
        self.assertEqual(self.db[store.QUERY_LOG].count_documents({"request_id": "r1"}), 1)
        info = self.db[store.QUERY_LOG].index_information()
        self.assertTrue(any(v.get("expireAfterSeconds") == 30 * 86400 for v in info.values()))
        keys = {tuple(k for k, _ in v["key"]) for v in info.values()}
        self.assertTrue({("timestamp",), ("client_ip_hash",), ("fallback",)} <= keys)

    def test_write_failure_is_swallowed(self):
        with patch.object(store, "col", side_effect=RuntimeError("down")):
            self.assertFalse(query_log.write(query_log.build_doc(300, request_id="r")))

    def test_json_log_line_has_request_id_and_no_secrets(self):
        with self.assertLogs("app.si", level="INFO") as cm:
            query_log.log_event("si_request", "rid-1", fallback="disabled")
        self.assertIn('"request_id": "rid-1"', cm.output[0])
        self.assertNotIn("test-salt", cm.output[0])


class TestClientHash(SITestCase):
    def test_hash_is_salted_and_not_the_ip(self):
        from app.si.clientip import hash_ip
        h = hash_ip("203.0.113.9")
        self.assertNotIn("203.0.113.9", h)
        self.assertNotEqual(h, hash_ip("203.0.113.9", salt="other"))
        self.assertEqual(h, hash_ip("203.0.113.9"))


if __name__ == "__main__":
    unittest.main()

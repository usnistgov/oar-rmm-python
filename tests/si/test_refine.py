"""Translation cache, refine (facets + sort) and server-computed Facets for POST /search/nl."""
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import app
from app.si import cache, control, store, usage
from tests.si.helpers import FULLTEXT_IDS, OFFICIAL, RecordsCase

ENTROPY = "about entropy"


class RefineCase(RecordsCase):
    def setUp(self):
        super().setUp()
        self.client = TestClient(app)

    def post(self, query=ENTROPY, refine=None, **extra):
        body = {"query": query, **extra}
        if refine is not None:
            body["refine"] = refine
        return self.client.post("/search/nl", json=body)

    def data(self, *args, **kwargs):
        res = self.post(*args, **kwargs)
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()

    def last_log(self):
        return self.db[store.QUERY_LOG].find_one(sort=[("timestamp", -1)])

    @staticmethod
    def titles(data):
        return [r["title"] for r in data["ResultData"]]

    @staticmethod
    def counts(data, field):
        return {f["value"]: f["count"] for f in data["Facets"][field]}


class TestTranslationCache(RefineCase):
    def test_repeat_request_skips_the_llm(self):
        first = self.data()
        self.assertEqual(len(self.provider.calls), 1)
        self.assertFalse(self.last_log()["cache_hit"])
        second = self.data(page=2, size=2)
        self.assertEqual(len(self.provider.calls), 1)
        log = self.last_log()
        self.assertTrue(log["cache_hit"])
        self.assertFalse(log.get("tokens_in"))
        self.assertFalse(log.get("est_cost_usd"))
        self.assertEqual(first["nl2filter"]["filterId"], second["nl2filter"]["filterId"])
        self.assertIsNotNone(second["nl2filter"]["filterId"])
        self.assertEqual(second["nl2filter"]["interpretation"], first["nl2filter"]["interpretation"])

    def test_key_ignores_case_and_whitespace(self):
        self.data()
        self.data("  About   ENTROPY ")
        self.assertEqual(len(self.provider.calls), 1)

    def test_prompt_version_is_part_of_the_key(self):
        self.data()
        self.use_settings(SI_PROMPT_VERSION="nl2filter_v2")
        self.data()
        self.assertEqual(len(self.provider.calls), 2)

    def test_expired_entry_is_ignored(self):
        self.data()
        self.db[store.CACHE].update_many({}, {"$set": {"expireAt": store.utcnow().replace(year=2000)}})
        self.data()
        self.assertEqual(len(self.provider.calls), 2)

    def test_damaged_entry_is_ignored(self):
        self.data()
        self.db[store.CACHE].update_many({}, {"$set": {"filter": {"collection": "records", "filters": [{"x": 1}]}}})
        self.assertIsNone(cache.get(ENTROPY, "nl2filter_v7"))
        self.data()
        self.assertEqual(len(self.provider.calls), 2)

    def test_cache_hits_never_touch_the_llm_guards_or_spend(self):
        self.data()
        with patch("app.si.service.guards.check_llm", side_effect=AssertionError("LLM guard consulted")), \
                patch("app.si.service.usage.record_usage", side_effect=AssertionError("spend recorded")):
            for page in (1, 2, 3):
                self.assertIsNone(self.data(page=page)["nl2filter"]["fallback"])
        self.assertEqual(len(self.provider.calls), 1)

    def test_a_new_sentence_still_meets_the_budget(self):
        control.update_limits(control.LimitsPatch(daily_token_budget=1000), "t")
        usage.record_usage(5000, 0, control.get_limits())
        self.assertEqual(self.data("about alloys")["nl2filter"]["fallback"], "budget_exceeded")

    def test_refine_requests_have_their_own_rate_limit(self):
        control.update_limits(control.LimitsPatch(refine_rate_limit_per_min=1), "t")
        self.data()
        self.assertIsNone(self.data()["nl2filter"]["fallback"])
        limited = self.data()
        self.assertEqual(limited["nl2filter"]["fallback"], "rate_limited")
        self.assertEqual(self.last_log()["blocked_reason"], "rate_limit_refine")
        self.assertEqual(len(self.provider.calls), 1)

    def test_disabled_ignores_the_cache(self):
        self.data()
        control.set_enabled(False, "maintenance", "alice")
        data = self.data()
        self.assertEqual(data["nl2filter"]["fallback"], "disabled")
        self.assertEqual(self.ids(data), FULLTEXT_IDS)

    def test_fallbacks_are_not_cached(self):
        self.data("FAKE_BADJSON")
        self.assertEqual(self.db[store.CACHE].count_documents({}), 0)


class TestRefineFacets(RefineCase):
    def test_values_in_one_field_are_ored(self):
        data = self.data(refine={"facets": {"contactPoint.fn": ["Jack Smith", "Levine"]}})
        self.assertEqual(self.ids(data), ["e1", "e5"])

    def test_different_fields_are_anded(self):
        data = self.data(refine={"facets": {"contactPoint.fn": ["Jane Doe"], "@type": ["DataPublication"]}})
        self.assertEqual(self.ids(data), ["e3"])
        self.assertEqual(data["ResultCount"], 1)

    def test_namespace_free_values_match_namespaced_data(self):
        self.assertEqual(self.ids(self.data(refine={"facets": {"@type": ["SoftwarePublication"]}})), ["e2"])
        self.assertEqual(self.ids(self.data(refine={"facets": {"components.@type": ["Subcollection"]}})), ["e1"])

    def test_topic_is_level_one(self):
        data = self.data(refine={"facets": {"topic.tag": ["Physics"]}})
        self.assertEqual(self.ids(data), ["e2", "e3"])

    def test_keywords_match_whole_keywords_ignoring_case(self):
        self.records.insert_one(
            {"ediid": "k1", "title": "Entropy notes", "keyword": ["Trojan Detection; Machine Learning ;AI"]}
        )
        for value in ("machine learning", "TROJAN DETECTION", "ai"):
            self.assertEqual(self.ids(self.data(refine={"facets": {"keyword": [value]}})), ["k1"], value)
        self.assertEqual(self.ids(self.data(refine={"facets": {"keyword": ["CODE"]}})), ["e2"])
        # part of a keyword is not that keyword
        self.assertEqual(self.data(refine={"facets": {"keyword": ["machine"]}})["ResultCount"], 0)

    def test_values_are_escaped_not_interpreted(self):
        data = self.data(refine={"facets": {"keyword": ["."], "topic.tag": [".*"]}})
        self.assertEqual(data["ResultCount"], 0)

    def test_empty_selection_is_ignored(self):
        self.assertEqual(self.data(refine={"facets": {"keyword": []}})["ResultCount"], 4)

    def test_unknown_fields_are_rejected_with_422(self):
        for facets in ({"title": ["x"]}, {"$where": ["1"]}, {"keyword": ["a"], "modified": ["b"]}):
            res = self.post(refine={"facets": facets})
            self.assertEqual(res.status_code, 422, facets)
        self.assertEqual(self.provider.calls, [])

    def test_unknown_sort_is_rejected_with_422(self):
        for value in ("modified", "-modified", "$natural", "Title"):
            self.assertEqual(self.post(refine={"sort": value}).status_code, 422, value)
        self.assertEqual(self.provider.calls, [])

    def test_log_keeps_a_sanitized_refine(self):
        self.data(refine={"facets": {"keyword": ["code"]}, "sort": "title"})
        log = self.last_log()
        self.assertEqual(log["refine"], {"facets": {"keyword": ["code"]}, "sort": "title"})
        self.assertIn("facet_latency_ms", log)


class TestIntersect(RefineCase):
    """Selections are always ANDed with the full interpretation; they can only narrow it."""

    QUERY = "datasets about entropy"  # e1, e3, e5

    def test_selection_narrows_and_deselection_restores(self):
        base = self.data(self.QUERY)
        self.assertEqual(self.ids(base), ["e1", "e3", "e5"])
        for field, value in (("contactPoint.fn", "Jane Doe"), ("@type", "DataPublication"),
                             ("@type", "PublicDataResource"), ("keyword", "alloys")):
            narrowed = self.data(self.QUERY, refine={"facets": {field: [value]}})
            self.assertTrue(1 <= narrowed["ResultCount"] <= base["ResultCount"], (field, value))
            self.assertTrue(set(self.ids(narrowed)) <= set(self.ids(base)), (field, value))
            restored = self.data(self.QUERY, refine={"facets": {field: []}})
            self.assertEqual(restored["ResultCount"], base["ResultCount"])
            self.assertEqual(self.ids(restored), self.ids(base))

    def test_a_facet_never_widens_the_interpreted_type(self):
        # Interpreted as Software only; "PublicDataResource" is on every record but cannot add Datasets back.
        data = self.data("software about entropy", refine={"facets": {"@type": ["PublicDataResource"]}})
        self.assertEqual(self.ids(data), ["e2"])
        data = self.data("software about entropy", refine={"facets": {"@type": ["DataPublication"]}})
        self.assertEqual(data["ResultCount"], 0)
        self.assertIsNone(data["nl2filter"]["fallback"])

    def test_values_within_one_field_are_still_ored(self):
        data = self.data(self.QUERY, refine={"facets": {"contactPoint.fn": ["Jane Doe", "Levine"]}})
        self.assertEqual(self.ids(data), ["e3", "e5"])

    def test_interpretation_is_never_flagged(self):
        data = self.data("about entropy by Jack Smith", refine={"facets": {"contactPoint.fn": ["Jack Smith", "Jane Doe"]}})
        self.assertEqual(self.ids(data), ["e1"])
        self.assertIn({"label": "Author", "value": "Jack Smith"}, data["nl2filter"]["interpretation"])
        self.assertFalse(any("overridden" in item for item in data["nl2filter"]["interpretation"]))

    def test_disjoint_selection_is_an_empty_result_not_a_fallback(self):
        data = self.data("about entropy by Jack Smith", refine={"facets": {"contactPoint.fn": ["Jane Doe"]}})
        self.assertEqual(data["ResultCount"], 0)
        self.assertIsNone(data["nl2filter"]["fallback"])

    def test_intersect_via_cache_hit(self):
        self.data(self.QUERY)
        data = self.data(self.QUERY, refine={"facets": {"contactPoint.fn": ["Levine"]}})
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual(self.ids(data), ["e5"])

    def test_refinement_that_empties_a_real_match_does_not_fall_back(self):
        data = self.data(self.QUERY, refine={"facets": {"keyword": ["code"]}})
        self.assertEqual(data["ResultCount"], 0)
        self.assertIsNone(data["nl2filter"]["fallback"])


class TestFallbackKeepsRefine(RefineCase):
    def test_disabled(self):
        control.set_enabled(False, "maintenance", "alice")
        data = self.data(refine={"facets": {"keyword": ["entropy"]}, "sort": "newest"})
        self.assertEqual(data["nl2filter"]["fallback"], "disabled")
        self.assertEqual(self.titles(data), ["Entropy toolkit", "Entropy of alloys"])
        self.assertEqual(self.counts(data, "keyword")["entropy"], 2)

    def test_llm_error(self):
        data = self.data("FAKE_ERROR x", refine={"facets": {"contactPoint.fn": ["Jack Smith"]}})
        self.assertEqual(data["nl2filter"]["fallback"], "llm_unavailable")
        self.assertEqual(self.ids(data), ["e1", "e4"])

    def test_no_results_fallback_keeps_the_selection(self):
        data = self.data("FAKE_EMPTY", refine={"facets": {"@type": ["DataPublication"]}})
        self.assertEqual(data["nl2filter"]["fallback"], "no_results")
        self.assertEqual(self.ids(data), ["e1", "e4"])

    def test_sentence_sort_survives_a_no_results_fallback(self):
        data = self.data("most recent datasets about zzzz")
        self.assertEqual(data["nl2filter"]["fallback"], "no_results")
        self.assertEqual(self.titles(data), ["Entropy toolkit", "Entropy of alloys", "Alloy hardness"])
        data = self.data("oldest datasets about zzzz")
        self.assertEqual(self.titles(data), ["Alloy hardness", "Entropy of alloys", "Entropy toolkit"])
        data = self.data("oldest datasets about zzzz", refine={"sort": "newest"})  # refine wins
        self.assertEqual(self.titles(data)[0], "Entropy toolkit")

    def test_fallback_has_facets(self):
        control.set_enabled(False, "maintenance", "alice")
        data = self.data()
        self.assertEqual(self.counts(data, "contactPoint.fn"), {"Jack Smith": 2, "Jane Doe": 1})
        self.assertFalse(data["facetsDegraded"])


class TestFacets(RefineCase):
    def test_counts_cover_the_full_set_not_the_page(self):
        data = self.data(size=1)
        self.assertEqual(len(data["ResultData"]), 1)
        self.assertEqual(data["ResultCount"], 4)
        self.assertEqual(self.counts(data, "keyword"), {"entropy": 4, "alloys": 1, "code": 1})
        self.assertEqual(self.counts(data, "contactPoint.fn"), {"Jane Doe": 2, "Jack Smith": 1, "Levine": 1})

    def test_shape_order_and_namespace_stripping(self):
        data = self.data()
        self.assertEqual(
            set(data["Facets"]),
            {"topic.tag", "@type", "components.@type", "contactPoint.fn", "keyword", "isPartOf.@id"},
        )
        self.assertEqual(
            data["Facets"]["@type"],
            [{"value": "PublicDataResource", "count": 4}, {"value": "DataPublication", "count": 3},
             {"value": "SoftwarePublication", "count": 1}],
        )
        counts = [f["count"] for f in data["Facets"]["keyword"]]
        self.assertEqual(counts, sorted(counts, reverse=True))
        for values in data["Facets"].values():
            self.assertFalse(any(":" in f["value"] and f["value"].startswith("nrdp") for f in values))
        self.assertEqual(self.counts(data, "components.@type"), {"DataFile": 3, "Hidden": 1, "Subcollection": 1})

    def test_topics_are_level_one_and_counted_once_per_record(self):
        # e3 has two Materials leaves but is one record
        self.assertEqual(self.counts(self.data(), "topic.tag"), {"Materials": 2, "Physics": 2, "Astronomy": 1})

    def test_only_official_taxonomy_topics_are_research_topics(self):
        chips = "https://data.nist.gov/od/dm/nist-themes-chipsmetrology/v1.0"
        self.records.update_one({"ediid": "e1"}, {"$push": {"topic": {"$each": [
            {"tag": "Advanced Packaging: Materials and Substrates", "scheme": chips},
            {"tag": "Forensic Science"},
        ]}}})
        self.records.update_one({"ediid": "e5"}, {"$set": {"topic": [
            {"tag": "Materials: Alloys", "scheme": chips},
            {"tag": "Astronomy", "scheme": "https://www.nist.gov/od/dm/nist-themes/v1.0"},
        ]}})
        counts = self.counts(self.data(), "topic.tag")
        self.assertEqual(counts, {"Materials": 2, "Physics": 2, "Astronomy": 1})
        picked = self.data(refine={"facets": {"topic.tag": ["Materials"]}})
        self.assertEqual(self.ids(picked), ["e1", "e3"])  # e5's Materials tag is a CHIPS one
        self.assertEqual(self.data(refine={"facets": {"topic.tag": ["Advanced Packaging"]}})["ResultCount"], 0)

    def test_every_value_is_returned(self):
        # The portal's keyword and author boxes suggest from this list, so it must be complete
        self.records.insert_many(
            {"ediid": "k%d" % i, "title": "Entropy %d" % i, "keyword": ["kw%03d" % i]} for i in range(130)
        )
        data = self.data()
        self.assertEqual(len(data["Facets"]["keyword"]), 130 + 3)

    def test_a_record_stored_twice_counts_once_and_as_its_selection_matches(self):
        # Two copies of one record; only the second carries a topic and an author
        self.records.insert_many([
            {"ediid": "d1", "title": "Entropy draft", "keyword": ["entropy"]},
            {"ediid": "d1", "title": "Entropy draft", "keyword": ["entropy"],
             "topic": [{"tag": "Astronomy: Stars", "scheme": OFFICIAL}], "contactPoint": {"fn": "Levine"}},
        ])
        data = self.data()
        self.assertEqual(data["ResultCount"], 5)
        self.assertEqual(self.counts(data, "keyword")["entropy"], 5)
        for field, value in (("topic.tag", "Astronomy"), ("contactPoint.fn", "Levine")):
            self.assertEqual(self.counts(data, field)[value], 2, field)
            self.assertEqual(self.data(refine={"facets": {field: [value]}})["ResultCount"], 2, field)

    def test_collections_are_counted_with_their_titles_and_can_be_selected(self):
        forensics = {"@id": "ark:/88434/pdr0-0001", "title": "Forensics Science Data"}
        self.records.update_many({"ediid": {"$in": ["e1", "e2"]}}, {"$set": {"isPartOf": [forensics]}})
        data = self.data()
        self.assertEqual(
            data["Facets"]["isPartOf.@id"],
            [{"value": "ark:/88434/pdr0-0001", "label": "Forensics Science Data", "count": 2}],
        )
        picked = self.data(refine={"facets": {"isPartOf.@id": ["ark:/88434/pdr0-0001"]}})
        self.assertEqual(self.ids(picked), ["e1", "e2"])

    def test_exclude_self(self):
        data = self.data(refine={"facets": {"keyword": ["code"]}})
        self.assertEqual(self.ids(data), ["e2"])
        # Its own selection is ignored so it can be widened ...
        self.assertEqual(self.counts(data, "keyword"), {"entropy": 4, "alloys": 1, "code": 1})
        # ... while every other facet reflects the selection.
        self.assertEqual(self.counts(data, "topic.tag"), {"Physics": 1})
        self.assertEqual(self.counts(data, "contactPoint.fn"), {"Jane Doe": 1})

    def test_exclude_self_with_two_selections(self):
        data = self.data(refine={"facets": {"keyword": ["code"], "contactPoint.fn": ["Jane Doe"]}})
        self.assertEqual(self.ids(data), ["e2"])
        self.assertEqual(self.counts(data, "contactPoint.fn"), {"Jane Doe": 1})  # only "code" applied
        self.assertEqual(self.counts(data, "keyword"), {"entropy": 2, "code": 1})  # only Jane Doe applied
        self.assertFalse(data["facetsDegraded"])

    def test_exclude_self_keeps_the_interpretation_applied(self):
        query = "datasets about entropy"  # e1, e3, e5
        base = self.data(query)
        for field in ("contactPoint.fn", "@type", "keyword", "topic.tag", "components.@type"):
            self.assertLessEqual(max(c for c in self.counts(base, field).values()), base["ResultCount"], field)
        data = self.data(query, refine={"facets": {"contactPoint.fn": ["Jane Doe"]}})
        self.assertEqual(self.ids(data), ["e3"])
        # Own selection ignored, interpretation kept: Jane Doe's e2 (software) must not appear.
        self.assertEqual(self.counts(data, "contactPoint.fn"), {"Jack Smith": 1, "Jane Doe": 1, "Levine": 1})
        self.assertNotIn("SoftwarePublication", self.counts(data, "@type"))
        self.assertEqual(self.counts(data, "keyword"), {"entropy": 1})

    def test_counts_match_what_selecting_a_value_returns(self):
        query = "datasets about entropy"
        data = self.data(query, refine={"facets": {"keyword": ["entropy"]}})
        for field in ("contactPoint.fn", "topic.tag", "components.@type"):
            for item in data["Facets"][field]:
                picked = self.data(query, refine={"facets": {"keyword": ["entropy"], field: [item["value"]]}})
                self.assertEqual(picked["ResultCount"], item["count"], (field, item))

    def test_degraded_past_the_time_budget(self):
        self.use_settings(SI_FACET_TIME_BUDGET_S=0.0)
        data = self.data(refine={"facets": {"keyword": ["code"]}})
        self.assertTrue(data["facetsDegraded"])
        self.assertEqual(self.ids(data), ["e2"])  # results are unaffected
        self.assertEqual(self.counts(data, "keyword"), {"entropy": 1, "code": 1})  # selection-applied counts
        self.assertFalse(self.data()["facetsDegraded"])

    def test_facet_failure_degrades_instead_of_failing(self):
        with patch("app.si.facets.PIPELINES", {}):
            data = self.data()
        self.assertTrue(data["facetsDegraded"])
        self.assertEqual(data["ResultCount"], 4)


class TestSort(RefineCase):
    def test_refine_sorts(self):
        for sort, expected in (
            ("newest", ["Entropy of galaxies", "Entropy in glass", "Entropy toolkit", "Entropy of alloys"]),
            ("oldest", ["Entropy of alloys", "Entropy toolkit", "Entropy in glass", "Entropy of galaxies"]),
            ("title", ["Entropy in glass", "Entropy of alloys", "Entropy of galaxies", "Entropy toolkit"]),
        ):
            self.assertEqual(self.titles(self.data(refine={"sort": sort})), expected, sort)

    def test_relevance_is_accepted(self):
        self.assertEqual(self.data(refine={"sort": "relevance"})["ResultCount"], 4)

    def test_sentence_sort_is_interpreted_and_applied(self):
        data = self.data("most recent datasets about entropy")
        self.assertEqual(self.titles(data), ["Entropy of galaxies", "Entropy in glass", "Entropy of alloys"])
        self.assertIn({"label": "Sorted by", "value": "Most recent"}, data["nl2filter"]["interpretation"])

    def test_refine_sort_wins_over_sentence_sort(self):
        data = self.data("most recent datasets about entropy", refine={"sort": "oldest"})
        self.assertEqual(self.titles(data), ["Entropy of alloys", "Entropy in glass", "Entropy of galaxies"])

    def test_sort_change_reuses_the_translation(self):
        self.data(refine={"sort": "newest"})
        self.data(refine={"sort": "title"})
        self.assertEqual(len(self.provider.calls), 1)


class TestPaging(RefineCase):
    def test_pages_follow_the_sort_and_keep_the_total(self):
        refine = {"sort": "title"}
        first = self.data(refine=refine, page=1, size=3)
        second = self.data(refine=refine, page=2, size=3)
        self.assertEqual(first["ResultCount"], second["ResultCount"], 4)
        self.assertEqual(self.titles(first) + self.titles(second), [
            "Entropy in glass", "Entropy of alloys", "Entropy of galaxies", "Entropy toolkit",
        ])

    def test_paging_with_facets(self):
        refine = {"facets": {"@type": ["DataPublication"]}, "sort": "oldest"}
        first = self.data(refine=refine, page=1, size=2)
        second = self.data(refine=refine, page=2, size=2)
        self.assertEqual((first["ResultCount"], len(first["ResultData"]), len(second["ResultData"])), (3, 2, 1))
        self.assertEqual(self.titles(first) + self.titles(second),
                         ["Entropy of alloys", "Entropy in glass", "Entropy of galaxies"])
        # Facets do not depend on the page
        self.assertEqual(first["Facets"], second["Facets"])
        self.assertEqual(len(self.provider.calls), 1)

    def test_page_past_the_end_is_empty_but_keeps_facets(self):
        data = self.data(page=9, size=10)
        self.assertEqual((data["ResultCount"], data["ResultData"]), (4, []))
        self.assertTrue(data["Facets"]["keyword"])

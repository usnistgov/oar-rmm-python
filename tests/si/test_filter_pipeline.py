import json
import unittest

from app.si.interpretation import render_interpretation
from app.si.query_builder import UnsafeQueryError, assert_safe_query, build_mongo_query
from app.si.validator import validate_llm_output

GOOD = {
    "collection": "records",
    "filters": [
        {"topic.tag": {"contains": "entropy"}},
        {"@type": {"in": ["DataPublication", "SoftwarePublication"]}},
        {"contactPoint.fn": {"in": ["Jack Smith", "Jane Doe"]}},
    ],
    "logic": "AND",
    "dateRange": {"start": "2019-01-01", "end": "2023-12-31"},
}


def _validate(obj):
    return validate_llm_output(json.dumps(obj))


def _walk_keys(node):
    if isinstance(node, dict):
        for k, v in node.items():
            yield k
            yield from _walk_keys(v)
    elif isinstance(node, list):
        for i in node:
            yield from _walk_keys(i)


class TestValidator(unittest.TestCase):
    def test_valid_example(self):
        out = _validate(GOOD)
        self.assertTrue(out.ok, out.errors)
        self.assertEqual(len(out.model.filters), 3)

    def test_rejects_non_json_and_non_object(self):
        self.assertEqual(validate_llm_output("hello").kind, "invalid_json")
        self.assertEqual(validate_llm_output("[1]").kind, "invalid_json")
        self.assertEqual(validate_llm_output("").kind, "invalid_json")

    def test_accepts_code_fenced_json(self):
        out = validate_llm_output("```json\n%s\n```" % json.dumps(GOOD))
        self.assertTrue(out.ok)

    def test_rejects_bad_operator(self):
        for op in ("$ne", "$where", "regex", "gt"):
            out = _validate({"filters": [{"title": {op: "x"}}]})
            self.assertFalse(out.ok, op)
            self.assertEqual(out.kind, "schema")

    def test_rejects_operator_not_allowed_on_field(self):
        self.assertFalse(_validate({"filters": [{"description": {"equals": "x"}}]}).ok)

    def test_rejects_unknown_field_and_collection(self):
        self.assertFalse(_validate({"filters": [{"$where": {"contains": "x"}}]}).ok)
        self.assertFalse(_validate({"filters": [{"password": {"contains": "x"}}]}).ok)
        self.assertFalse(_validate({"collection": "users", "filters": [{"title": {"contains": "x"}}]}).ok)

    def test_rejects_extra_keys(self):
        self.assertFalse(_validate({"filters": [{"title": {"contains": "x"}}], "limit": 5}).ok)

    def test_rejects_too_many_filters_and_values(self):
        many = [{"title": {"contains": "w%d" % i}} for i in range(9)]
        self.assertFalse(_validate({"filters": many}).ok)
        vals = ["a%d" % i for i in range(11)]
        self.assertFalse(_validate({"filters": [{"keyword": {"in": vals}}]}).ok)

    def test_rejects_unlisted_type_value(self):
        self.assertFalse(_validate({"filters": [{"@type": {"contains": "Evil"}}]}).ok)

    def test_rejects_dict_value_and_control_chars(self):
        self.assertFalse(_validate({"filters": [{"title": {"contains": {"$ne": 1}}}]}).ok)
        self.assertFalse(_validate({"filters": [{"title": {"contains": "a\x00b"}}]}).ok)

    def test_date_sanity(self):
        base = [{"title": {"contains": "x"}}]
        self.assertFalse(_validate({"filters": base, "dateRange": {"start": "2023-01-01", "end": "2019-01-01"}}).ok)
        self.assertFalse(_validate({"filters": base, "dateRange": {"start": "1200-01-01"}}).ok)
        self.assertFalse(_validate({"filters": base, "dateRange": {"start": "2999-01-01"}}).ok)
        self.assertFalse(_validate({"filters": base, "dateRange": {"start": "2019-13-45"}}).ok)
        self.assertFalse(_validate({"filters": base, "dateRange": {}}).ok)
        self.assertFalse(_validate({"filters": base, "dateRange": {"start": 2019}}).ok)

    def test_empty_filter_rejected(self):
        self.assertFalse(_validate({"filters": []}).ok)


class TestQueryBuilder(unittest.TestCase):
    def test_example_query_shape(self):
        q = build_mongo_query(_validate(GOOD).model)
        self.assertIn("$and", q)
        keys = set(_walk_keys(q))
        self.assertTrue({"$elemMatch", "$regex", "$in", "$gte", "$lte"} <= keys)

    def test_or_logic(self):
        flt = _validate(dict(GOOD, logic="OR")).model
        self.assertIn("$or", build_mongo_query(flt)["$and"][0])

    def test_regex_is_escaped(self):
        out = _validate({"filters": [{"title": {"contains": "a.*(b)+|$"}}]})
        q = build_mongo_query(out.model)
        self.assertEqual(q["$and"][0]["title"]["$regex"], r"a\.\*\(b\)\+\|\$")

    def test_closed_vocabulary_matches_whole_value_with_optional_namespace(self):
        out = _validate({"filters": [{"accessLevel": {"in": ["public"]}}]})
        pattern = build_mongo_query(out.model)["$and"][0]["accessLevel"]["$regex"]
        self.assertEqual(pattern, "^(?:[^:]*:)?(?:public)$")
        self.assertRegex("public", pattern)
        self.assertNotRegex("restricted public", pattern)
        self.assertRegex("nrdp:DataFile", "^(?:[^:]*:)?(?:DataFile)$")

    def test_only_allowed_operators_emitted(self):
        for obj in (GOOD, dict(GOOD, logic="OR")):
            for key in _walk_keys(build_mongo_query(_validate(obj).model)):
                if key.startswith("$"):
                    self.assertIn(key, {"$and", "$or", "$elemMatch", "$regex", "$options", "$in", "$gte", "$lte"})

    def test_assert_safe_query_blocks_unsafe(self):
        for bad in ({"$where": "1"}, {"a": {"$function": {}}}, {"$and": [{"x": {"$ne": 1}}]}):
            with self.assertRaises(UnsafeQueryError):
                assert_safe_query(bad)

    def test_end_date_inclusive_of_time_part(self):
        q = build_mongo_query(_validate(GOOD).model)
        self.assertEqual(q["$and"][-1]["modified"]["$lte"], "2023-12-31T23:59:59.999999")


class TestSubjectField(unittest.TestCase):
    def build(self, value):
        out = _validate({"filters": [{"subject": {"contains": value}}]})
        self.assertTrue(out.ok, out.errors)
        return build_mongo_query(out.model)

    def test_matches_any_of_title_description_keyword_and_topic(self):
        query = self.build("entropy")["$and"][0]
        branches = query["$or"]
        self.assertEqual({next(iter(b)) for b in branches}, {"title", "description", "keyword", "topic", "theme"})
        topic = [b for b in branches if "topic" in b][0]
        self.assertIn("$elemMatch", topic["topic"])

    def test_value_is_escaped_in_every_branch(self):
        query = self.build("a.*(b)+")["$and"][0]
        patterns = []
        for branch in query["$or"]:
            node = branch["topic"]["$elemMatch"]["tag"] if "topic" in branch else next(iter(branch.values()))
            patterns.append(node["$regex"])
        self.assertEqual(set(patterns), {r"\ba\.\*\(b\)\+"})

    def test_only_contains_is_allowed(self):
        self.assertFalse(_validate({"filters": [{"subject": {"equals": "x"}}]}).ok)
        self.assertFalse(_validate({"filters": [{"subject": {"in": ["x"]}}]}).ok)

    def test_stays_within_the_safe_operator_list(self):
        assert_safe_query(self.build("entropy"))

    def test_combines_with_type_and_dates_and_renders_as_topic(self):
        out = _validate({"filters": [{"subject": {"contains": "entropy"}}, {"@type": {"in": ["DataPublication"]}}],
                         "dateRange": {"start": "2019-01-01", "end": "2023-12-31"}})
        self.assertTrue(out.ok, out.errors)
        self.assertEqual(len(build_mongo_query(out.model)["$and"]), 2)
        self.assertIn({"label": "Topic", "value": "entropy"}, render_interpretation(out.model))


class TestInterpretation(unittest.TestCase):
    def test_example(self):
        rendered = render_interpretation(_validate(GOOD).model)
        self.assertIn({"label": "Topic", "value": "entropy"}, rendered)
        self.assertIn({"label": "Type", "value": "Datasets, Software"}, rendered)
        self.assertIn({"label": "Years", "value": "2019 \u2013 2023"}, rendered)

    def test_partial_year_range_labelled_dates(self):
        flt = _validate({"filters": [{"title": {"contains": "x"}}], "dateRange": {"start": "2019-03-01"}}).model
        self.assertEqual(render_interpretation(flt)[-1]["label"], "Dates")


if __name__ == "__main__":
    unittest.main()

import json

from fastapi.testclient import TestClient

from app.main import app
from app.si import translator, vocabulary
from app.si.models import NL2FilterRequest
from app.si.providers import set_provider
from app.si.providers.base import ProviderResult
from app.si.query_builder import build_mongo_query
from app.si.validator import validate_llm_output
from tests.si.helpers import RecordsCase, SITestCase

DOCS = [
    {"topic": [{"tag": "Physics:Atomic, molecular, and quantum"}], "theme": ["Materials: Alloys"],
     "keyword": ["AI; Machine Learning", "alloys"], "@type": ["nrdp:DataPublication"]},
    {"topic": [{"tag": "Physics: Atomic, molecular, and quantum"}, {"tag": "Information Technology: Cybersecurity: Cryptography"}],
     "keyword": ["explainable ai", "said {topics}", "nist tn 2020"], "@type": ["nrdp:DataPublication", "nrd:SRD"]},
]


class TestVocabulary(SITestCase):
    def setUp(self):
        super().setUp()
        self.vocab = vocabulary.build(DOCS)

    def test_build_normalizes_and_counts(self):
        self.assertEqual(self.vocab.topic_counts["physics: atomic, molecular, and quantum"], 2)
        self.assertIn("materials: alloys", self.vocab.topics)  # theme counts as a topic
        self.assertEqual(self.vocab.keywords["ai"], 1)
        self.assertIn("machine learning", self.vocab.keywords)  # ';'-joined values are split
        self.assertNotIn("said {topics}", self.vocab.keywords)  # template-like text is dropped
        self.assertEqual(self.vocab.types, {"DataPublication": 2, "SRD": 1})

    def test_keyword_candidates_match_words_not_substrings(self):
        self.assertEqual(set(vocabulary.keyword_candidates("AI datasets", self.vocab)), {"ai", "explainable ai"})
        self.assertEqual(vocabulary.keyword_candidates("alloy", self.vocab), ["alloys"])
        self.assertEqual(vocabulary.keyword_candidates("datasets about the", self.vocab), [])
        self.assertEqual(vocabulary.keyword_candidates("AI since 2020", self.vocab), ["ai", "explainable ai"])

    def test_ground_keeps_only_catalogue_values_in_canonical_form(self):
        topics, keywords = vocabulary.ground(
            ["physics : atomic, molecular, and quantum", "Invented: Topic", "Information Technology"],
            ["AI", "made up", "ai"], self.vocab,
        )
        self.assertEqual(topics, ["Physics: Atomic, molecular, and quantum", "Information Technology"])
        self.assertEqual(keywords, ["ai"])

    def test_prompt_carries_topics_types_and_query_keywords(self):
        vocabulary.set_vocabulary(self.vocab)
        prompt = translator.load_system_prompt("nl2filter_v6", "explainable AI")
        self.assertIn("Physics: Atomic, molecular, and quantum", prompt)
        self.assertIn("Information Technology: Cybersecurity: Cryptography", prompt)
        self.assertIn("DataPublication (2)", prompt)
        self.assertIn("explainable ai", prompt)
        self.assertNotIn("machine learning", prompt)  # not related to this query
        self.assertNotIn("{", prompt.split("CATALOGUE TOPICS")[1].split("Example")[0])

    def test_related_values_only_allowed_on_subject(self):
        bad = {"filters": [{"title": {"contains": "x", "topics": ["Astronomy"]}}]}
        self.assertFalse(validate_llm_output(json.dumps(bad)).ok)
        self.assertFalse(validate_llm_output(json.dumps({"filters": [{"theme": {"contains": "x"}}]})).ok)


class _Provider:
    name, model = "stub", "stub-1"

    def __init__(self, output):
        self.output = output

    def translate(self, query, context):
        return ProviderResult(text=json.dumps(self.output), tokens_in=1, tokens_out=1, latency_ms=0,
                              provider=self.name, model=self.model)


class TestSubjectMatching(RecordsCase):
    def matches(self, subject):
        flt = NL2FilterRequest.model_validate({"filters": [{"subject": subject}]})
        return sorted(r["ediid"] for r in self.records.find(build_mongo_query(flt)))

    def test_topics_and_keywords_widen_the_match(self):
        self.assertEqual(self.matches({"contains": "cosmos"}), [])
        self.assertEqual(self.matches({"contains": "cosmos", "topics": ["Astronomy"]}), ["e5"])
        self.assertEqual(self.matches({"contains": "cosmos", "keywords": ["code"]}), ["e2"])

    def test_topic_covers_subtopics_and_area(self):
        self.assertEqual(self.matches({"contains": "zzz", "topics": ["Materials"]}), ["e1", "e3", "e4"])
        self.assertEqual(self.matches({"contains": "zzz", "topics": ["Materials: Glass"]}), ["e3"])

    def test_words_match_at_word_start_only(self):
        self.records.insert_one({"ediid": "e9", "title": "Said the chain", "description": "", "keyword": []})
        self.assertNotIn("e9", self.matches({"contains": "ai"}))
        self.assertIn("e9", self.matches({"contains": "chai"}))

    def test_plural_words_also_match_the_singular(self):
        self.records.insert_many([
            {"ediid": "s1", "title": "Semiconductor wafer metrology", "description": "", "keyword": []},
            {"ediid": "s2", "title": "", "description": "A battery model", "keyword": []},
            {"ediid": "s3", "title": "Thermal analysis", "description": "", "keyword": []},
        ])
        self.assertIn("s1", self.matches({"contains": "semiconductors"}))
        self.assertIn("s1", self.matches({"contains": "wafer metrology"}))
        self.assertIn("s2", self.matches({"contains": "batteries"}))
        self.assertIn("s3", self.matches({"contains": "analysis"}))

    def test_model_values_are_grounded_before_use(self):
        set_provider(_Provider({"filters": [{"subject": {
            "contains": "cosmos", "topics": ["Astronomy", "Made: Up"], "keywords": ["no such keyword"]}}]}))
        data = self.client_post("cosmos")
        self.assertEqual(self.ids(data), ["e5"])
        rows = {r["label"]: r["value"] for r in data["nl2filter"]["interpretation"]}
        self.assertEqual(rows["Also matching topics"], "Astronomy")
        self.assertNotIn("Also matching keywords", rows)

    def client_post(self, query):
        res = TestClient(app).post("/search/nl", json={"query": query})
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()


CHIPS = {"@id": "ark:/88434/pdr0-0002", "title": "CHIPS METIS Data"}
FORENSICS = {"@id": "ark:/88434/pdr0-0001", "title": "Forensics Science Data"}


class TestCollectionFilter(RecordsCase):
    def setUp(self):
        super().setUp()
        self.records.update_many({"ediid": {"$in": ["e1", "e4"]}}, {"$set": {"isPartOf": [CHIPS]}})
        self.records.update_one({"ediid": "e2"}, {"$set": {"isPartOf": [FORENSICS]}})
        vocabulary.set_vocabulary(vocabulary.build(self.records.find({}, {"_id": 0})))

    def search(self, output, query="q"):
        set_provider(_Provider(output))
        res = TestClient(app).post("/search/nl", json={"query": query})
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()

    def test_collections_are_counted_and_listed_in_the_prompt(self):
        self.assertEqual(vocabulary.get().collections["ark:/88434/pdr0-0002"], {"title": "CHIPS METIS Data", "count": 2})
        prompt = translator.load_system_prompt("nl2filter_v6", "q")
        self.assertIn('"CHIPS METIS Data" (2 records)', prompt)
        self.assertIn('"Forensics Science Data" (1 records)', prompt)

    def test_collection_and_subject_combine(self):
        data = self.search({"filters": [{"partOf": {"in": ["chips metis data"]}},
                                        {"subject": {"contains": "alloys"}}]})
        self.assertEqual(self.ids(data), ["e1", "e4"])
        self.assertIsNone(data["nl2filter"]["fallback"])
        rows = {r["label"]: r["value"] for r in data["nl2filter"]["interpretation"]}
        self.assertEqual(rows["Collection"], "CHIPS METIS Data")

    def test_collection_only_and_by_id(self):
        self.assertEqual(self.ids(self.search({"filters": [{"partOf": {"in": ["ark:/88434/pdr0-0001"]}}]})), ["e2"])

    def test_unknown_collection_is_dropped(self):
        data = self.search({"filters": [{"partOf": {"in": ["No Such Collection"]}}, {"subject": {"contains": "alloys"}}]})
        self.assertEqual(self.ids(data), ["e1", "e4"])
        data = self.search({"filters": [{"partOf": {"in": ["No Such Collection"]}}]}, query="other")
        self.assertEqual(data["nl2filter"]["fallback"], "invalid_json")

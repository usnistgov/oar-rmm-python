import re
import unittest
from unittest.mock import patch, MagicMock
from app.middleware.request_processor import ProcessRequest
from app.middleware.exceptions import IllegalArgumentException, InternalServerException


class TestProcessRequest(unittest.TestCase):
    def setUp(self):
        self.processor = ProcessRequest()

    def test_validate_input_valid_params(self):
        """Test validation with valid parameters"""
        params = {
            "searchphrase": "test",
            "page": "1",
            "size": "10",
            "include": "title,description"
        }
        # Should not raise any exceptions
        self.processor.validate_input(params)

    def test_validate_input_null_bytes(self):
        """Test validation rejects null bytes"""
        params = {"searchphrase": "test\x00malicious"}
        with self.assertRaises(IllegalArgumentException):
            self.processor.validate_input(params)

    def test_validate_input_path_traversal(self):
        """Test validation rejects path traversal attempts"""
        params = {"include": "../../../etc/passwd"}
        with self.assertRaises(IllegalArgumentException):
            self.processor.validate_input(params)

    def test_topic_tag_single_value(self):
        """Test topic.tag handling with single value"""
        self.processor._update_map("topic.tag", "Chemistry")
        self.assertTrue(hasattr(self.processor, 'field_or_conditions'))
        condition = self.processor.field_or_conditions[0]
        self.assertIn("topic.tag", condition)

    def test_topic_tag_multiple_values(self):
        """Test topic.tag handling with comma-separated values"""
        self.processor._update_map("topic.tag", "Chemistry,Physics")
        self.assertTrue(hasattr(self.processor, 'field_or_conditions'))
        condition = self.processor.field_or_conditions[0]
        self.assertIn("$or", condition)

    def test_topic_level1_matches_the_first_level_and_always_narrows(self):
        """topic.level1 is ANDed with the query, even when logicalOp ORs the other fields"""
        result = self.processor.process_search_params({
            "searchphrase": "test",
            "@type": "SRD",
            "logicalOp": "OR",
            "keyword": "steel",
            "topic.level1": "Materials,Physics",
        })
        conditions = result["query"]["$and"]
        self.assertTrue(any("$or" in c for c in conditions))
        pattern = next(c for c in conditions if "topic" in c)["topic"]["$elemMatch"]["tag"]["$regex"]
        def matches(tag):
            return re.search(pattern, tag, re.IGNORECASE) is not None

        self.assertTrue(all(matches(t) for t in ("Materials", "materials: Ceramics", "Physics: Optical physics")))
        self.assertFalse(any(matches(t) for t in (
            "Standards: Reference materials", "Nanotechnology: Nanomaterials", "Materials science: Alloys",
        )))

    def test_keyword_matches_a_whole_keyword_of_a_joined_value(self):
        """keyword=x finds x on its own and as one keyword of a ';'-joined list"""
        self.processor._update_map("keyword", "machine learning")
        single = self.processor.adv_map["keyword"]["$regex"]
        self.processor.reset_state()
        self.processor._update_map("keyword", "machine learning,ai")
        listed = self.processor.field_or_conditions[0]["$or"][0]["keyword"]["$regex"]
        for pattern in (single, listed):
            for stored in ("Machine Learning", "Trojan Detection; Machine Learning ;AI", "machine learning;"):
                self.assertIsNotNone(re.search(pattern, stored, re.IGNORECASE), stored)
            for stored in ("Machine learning methods", "Adversarial Machine Learning; AI"):
                self.assertIsNone(re.search(pattern, stored, re.IGNORECASE), stored)

    def test_components_type_handling(self):
        """Test components.@type field handling"""
        self.processor._update_map("components.@type", "DataFile,AccessPage")
        self.assertTrue(hasattr(self.processor, 'array_conditions'))
        condition = self.processor.array_conditions[0]
        self.assertIn("$or", condition)

    def test_direct_type_field(self):
        """Test direct @type field handling"""
        self.processor._update_map("@type", "DataPublication,Dataset")
        self.assertTrue(hasattr(self.processor, 'field_or_conditions'))
        condition = self.processor.field_or_conditions[0]
        self.assertIn("$or", condition)

    def test_contactpoint_fn_handling(self):
        """Test contactPoint.fn field handling"""
        self.processor._update_map("contactPoint.fn", "John Doe,Jane Smith")
        
        # ContactPoint.fn goes into field_or_conditions, not array_conditions
        # because contactPoint is NOT an array in your implementation
        self.assertTrue(hasattr(self.processor, 'field_or_conditions'))
        condition = self.processor.field_or_conditions[0]
        self.assertIn("$or", condition)

    def test_build_query_with_text_search(self):
        """Test query building with text search"""
        params = {
            "searchphrase": "test query",
            "topic.tag": "Chemistry",
            "page": "1",
            "size": "10"
        }
        result = self.processor.process_search_params(params)
        
        self.assertIn("query", result)
        query = result["query"]
        self.assertIn("$and", query)
        self.assertTrue(any("$text" in condition for condition in query["$and"]))

    def test_pagination_handling(self):
        """Test pagination parameter processing"""
        params = {"page": "2", "size": "20"}
        result = self.processor.process_search_params(params)
        
        self.assertEqual(result["skip"], 20)  # (page-1) * size
        self.assertEqual(result["limit"], 20)

    def test_projection_handling(self):
        """Test field projection handling"""
        params = {
            "include": "title,description,@type",
            "exclude": "_id"
        }
        result = self.processor.process_search_params(params)
        
        projection = result["projection"]
        self.assertEqual(projection["title"], 1)
        self.assertEqual(projection["description"], 1)
        self.assertEqual(projection["@type"], 1)
        self.assertEqual(projection["_id"], 0)


if __name__ == '__main__':
    unittest.main()
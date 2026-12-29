"""Draft 2020-12, Pydantic and real FastAPI responses, using synthetic state only."""

import sys
from pathlib import Path
import unittest

from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_client_api import API, AUTH, DeviceFixture, SELECTION
from schema_subset import SchemaSubset
from v1_cases import (
    DOCUMENTS, SCHEMAS, Draft202012Validator, adapter, cases, schema_for, subset_for, verdict,
)
from quark_vod.api.client import contracts_v1 as v1


class ContractTests(unittest.TestCase):
    def test_offline_schemas_are_valid_and_covered(self):
        covered = {name for _, name, _, _ in cases()}
        for file, document in SCHEMAS.items():
            with self.subTest(schema=file):
                self.assertEqual(document["$schema"], "https://json-schema.org/draft/2020-12/schema")
                self.assertIs(subset_for(document["title"]).schema, document)
                if Draft202012Validator is not None:
                    Draft202012Validator.check_schema(document)
                self.assertIn(document["title"], covered)
                if document["title"] != "PlaybackIntent":
                    self.assertEqual(document["$id"], "https://quark-vod.invalid/schemas/v1/" + file)

    def test_subset_agrees_with_corpus_and_installed_draft_validator(self):
        seen = set()
        for key, name, value, group in cases():
            with self.subTest(case=key):
                self.assertNotIn(key, seen)
                seen.add(key)
                accepted = subset_for(name).is_valid(value)
                if Draft202012Validator is not None:
                    validator = schema_for(name)
                    self.assertIsInstance(validator, Draft202012Validator)
                    self.assertEqual(accepted, validator.is_valid(value))
                self.assertEqual(accepted, group != "invalid")
        self.assertEqual(len(seen), 189)

    def test_subset_json_equality_conditions_and_closed_references(self):
        base = subset_for("SavedEntry").base
        schema = {
            "type": "object",
            "dependentRequired": {"limit": ["values"]},
            "properties": {
                "limit": {"allOf": [{"type": "integer"}, {"exclusiveMinimum": 0}]},
                "values": {"type": "array", "uniqueItems": True},
            },
            "if": {"required": ["limit"]},
            "then": {"properties": {"limit": {"anyOf": [{"const": 1}, {"enum": [2]}]}}},
            "else": {"not": {"required": ["values"]}},
        }
        local = SchemaSubset(DOCUMENTS, base, schema)
        for value, valid in (
            ({}, True), ({"limit": 1}, False), ({"values": []}, False),
            ({"limit": 1.0, "values": [True, 1]}, True),
            ({"limit": 2, "values": [{"n": 1}, {"n": 1.0}]}, False),
            ({"limit": True, "values": []}, False), ({"limit": 0, "values": []}, False),
        ):
            with self.subTest(value=value):
                self.assertEqual(local.is_valid(value), valid)
        for schema in ({"enum": [1]}, {"const": 1}, {"type": "number"}):
            check = SchemaSubset(DOCUMENTS, base, schema)
            self.assertFalse(check.is_valid(True))
            self.assertTrue(check.is_valid(1.0))
        for ref in ("https://example.invalid/other", "file:///unknown", "unknown.json"):
            with self.assertRaisesRegex(ValueError, "unregistered"):
                SchemaSubset(DOCUMENTS, base, {"$ref": ref})
        with self.assertRaisesRegex(ValueError, "unsupported"):
            SchemaSubset(DOCUMENTS, base, {"$defs": {"Unused": {"unknown": True}}})
        self.assertEqual(len(DOCUMENTS), len(SCHEMAS))

    def test_shared_cases_in_both_directions(self):
        accepted, rejected, errors = set(), set(), set()
        for key, name, value, group in cases():
            with self.subTest(case=key):
                valid = group != "invalid"
                self.assertEqual(verdict(name, value), valid)
                (accepted if valid else rejected).add(name)
                if valid:
                    self.assertFalse(verdict(name, {**value, "unexpected": "private"}))
                    if name == "ContractError":
                        code = value["code"]
                        errors.add(code)
                        self.assertEqual(v1.ContractError.from_code(code).model_dump(), value)
        self.assertEqual(accepted, rejected)
        self.assertEqual(errors, set(v1.RECOVERY))
        self.assertEqual(v1.ContractError.from_code("private/path"), v1.ContractError.from_code("invalid_response"))

    def test_boundary_values_and_nested_labels(self):
        entry = next(value for _, name, value, group in cases() if name == "SavedEntry" and group == "valid")
        for title, valid in (
            ("🎬" * 256, True), ("🎬" * 257, False), (" " * 256, False),
            (" a ", True), ("x\n", False), ("\ufeff \u3000", False), ("x\u009fy", False),
        ):
            with self.subTest(length=len(title), valid=valid):
                self.assertEqual(verdict("SavedEntry", {**entry, "title": title}), valid)
        for key in entry:
            with self.subTest(missing=key):
                self.assertFalse(verdict("SavedEntry", {k: v for k, v in entry.items() if k != key}))
        for number, valid in ((1.0, True), (0.0, True), (True, False), ("1", False), (1.25, False)):
            with self.subTest(number=number):
                self.assertEqual(verdict("SavedEntry", {**entry, "season": number}), valid)

    def test_runtime_checks_cross_field_arithmetic_and_projections(self):
        # JSON Schema cannot add an offset to the row count or compare just one
        # projected property of otherwise different array elements.
        legacy = next(value for _, name, value, group in cases()
                      if name == "LibraryPage" and group == "legacy-compat" and value["items"])
        row = legacy["items"][0]
        page = SELECTION["page"]
        a, b = page["choices"]
        for name, data in (
            ("LibraryPage", {**legacy, "next_offset": 2}),
            ("LibraryPage", {**legacy, "next_offset": None, "items": [row, {**row, "episode": 4}]}),
            ("ChoicePage", {**page, "choices": [a, {**b, "choice_ref": a["choice_ref"]}]}),
        ):
            with self.subTest(model=name), self.assertRaises(ValidationError):
                adapter(name).validate_python(data)


class ResponseTests(DeviceFixture):
    def test_actual_pages_including_full_cursor_page_and_explicit_end(self):
        for size in range(1, 102):
            self.insert(size=size)

        def fetch(query):
            response = self.client.get(API + query, headers=AUTH)
            self.assertEqual(response.status_code, 200)
            body = response.json()
            if query == "capabilities":
                self.assertTrue(verdict("DeviceCapabilities", body))
            else:
                self.assertTrue(verdict("LibraryPage", body))
                self.assertTrue(verdict("SavedPage" if body["offset"] is not None else "CursorSavedPage", body))
                self.assertIn("next_cursor", body)
            return body

        caps = fetch("capabilities")
        first = fetch("library")
        second = fetch("library?cursor=" + first["next_cursor"])
        last = fetch("library?cursor=" + second["next_cursor"])
        self.assertEqual(first["scope"], caps["scope"])
        self.assertEqual(second["items"], fetch("library?offset=50")["items"])
        self.assertIsNone(last["next_cursor"])
        self.assertEqual([len(page["items"]) for page in (first, second, last)], [50, 50, 1])
        for cursor in ("", "a" * 75, "a" * 77, "a" * 75 + "/", "a" * 76 + "\n"):
            self.assertFalse(verdict("LibraryPage", {**second, "next_cursor": cursor}))
        self.assertFalse(verdict("LibraryPage", {**first, "items": first["items"] + last["items"]}))

    def test_invalid_database_labels_produce_only_a_closed_error(self):
        self.insert()
        for title in ("  ", "\ufeff", "a/b", "a\\b", "x\n", "x" * 257):
            with self.con:
                self.con.execute("UPDATE transfers SET title=?", (title,))
            result = self.client.get(API + "library", headers=AUTH)
            self.assertEqual(result.status_code, 503)
            self.assertTrue(verdict("DeviceErrorResponse", result.json()))
            self.assertEqual(result.json(), {"detail": "library_unavailable"})


if __name__ == "__main__":
    unittest.main()

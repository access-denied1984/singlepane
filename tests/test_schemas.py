#!/usr/bin/env python3
"""The turn-result schemas: strict enough for Codex's --output-schema, and the fields the harness reads."""
import json
import unittest
from pathlib import Path

SCHEMAS = Path(__file__).resolve().parent.parent / "schemas"


def objects(schema, path=""):
    if isinstance(schema, dict):
        if schema.get("type") == "object" or "properties" in schema:
            yield path, schema
        for key, value in schema.items():
            yield from objects(value, f"{path}/{key}")
    elif isinstance(schema, list):
        for index, value in enumerate(schema):
            yield from objects(value, f"{path}[{index}]")


class Schemas(unittest.TestCase):
    def test_every_object_is_closed_and_requires_all_its_properties(self):
        # OpenAI structured outputs (Codex) refuse a schema otherwise
        for file in sorted(SCHEMAS.rglob("*.json")):
            for path, obj in objects(json.loads(file.read_text())):
                with self.subTest(schema=file.name, path=path or "/"):
                    self.assertIs(obj.get("additionalProperties"), False)
                    self.assertEqual(set(obj.get("required", [])), set(obj.get("properties", {})))

    def test_a_worker_can_name_its_commit_for_the_harness(self):
        commit = json.loads((SCHEMAS / "worker.json").read_text())["properties"]["commit"]
        variants = commit["anyOf"]
        self.assertIn({"type": "null"}, variants)
        named = next(v for v in variants if v.get("type") == "object")
        self.assertEqual(named["properties"]["message"], {"type": "string"})
        self.assertEqual(named["properties"]["paths"], {"type": "array", "items": {"type": "string"}})


if __name__ == "__main__":
    unittest.main()

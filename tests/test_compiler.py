from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import yaml

from openapi_mcp_transpiler.compiler import GenerateError, compile_openapi


class CompilerTests(unittest.TestCase):
    def test_refs_allof_and_anyof_are_normalized(self) -> None:
        spec = {
            "openapi": "3.1.0",
            "info": {"title": "Example", "version": "1.0.0"},
            "servers": [{"url": "https://api.example.test"}],
            "paths": {
                "/pets/{id}": {
                    "get": {
                        "operationId": "pets/get",
                        "summary": "Get pet",
                        "parameters": [
                            {
                                "name": "id",
                                "in": "path",
                                "required": True,
                                "schema": {"$ref": "#/components/schemas/PetId"},
                            },
                            {
                                "name": "filter",
                                "in": "query",
                                "schema": {
                                    "anyOf": [
                                        {"type": "string"},
                                        {"type": "integer"},
                                    ]
                                },
                            },
                        ],
                    }
                }
            },
            "components": {
                "schemas": {
                    "PetId": {
                        "allOf": [
                            {"type": "string"},
                            {"pattern": "^[a-z0-9-]+$"},
                        ]
                    }
                }
            },
        }

        compiled = compile_openapi(_write_spec(spec))
        tool = compiled.operations[0]
        schema = tool["input_schema"]
        self.assertEqual(tool["name"], "pets/get")
        self.assertEqual(schema["properties"]["id"]["type"], "string")
        self.assertEqual(schema["properties"]["id"]["pattern"], "^[a-z0-9-]+$")
        self.assertIn("oneOf", schema["properties"]["filter"])
        self.assertNotIn("$ref", repr(schema))

    def test_multipart_only_request_body_is_rejected_at_generate_time(self) -> None:
        spec = {
            "openapi": "3.0.3",
            "info": {"title": "Upload API", "version": "1.0.0"},
            "servers": [{"url": "https://api.example.test"}],
            "paths": {
                "/upload": {
                    "post": {
                        "operationId": "upload/create",
                        "requestBody": {
                            "required": True,
                            "content": {
                                "multipart/form-data": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {"file": {"type": "string", "format": "binary"}},
                                    }
                                }
                            },
                        },
                    }
                }
            },
        }

        with self.assertRaisesRegex(GenerateError, "multipart/form-data"):
            compile_openapi(_write_spec(spec))


def _write_spec(spec: dict) -> str:
    handle = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False, encoding="utf-8")
    with handle:
        yaml.safe_dump(spec, handle)
    return str(Path(handle.name))


if __name__ == "__main__":
    unittest.main()

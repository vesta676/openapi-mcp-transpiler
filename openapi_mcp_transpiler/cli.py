from __future__ import annotations

import argparse
import sys

import httpx

from .compiler import GenerateError, compile_openapi, write_server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="openapi-mcp-transpile",
        description="Transpile an OpenAPI 3.0/3.1 YAML or JSON spec into a stdio MCP server.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    generate = subparsers.add_parser("generate", help="generate a standalone MCP server")
    generate.add_argument("spec", help="OpenAPI spec path or URL")
    generate.add_argument("--output", "-o", required=True, help="output Python server path")
    generate.add_argument("--name", help="MCP server name")

    args = parser.parse_args(argv)
    if args.command == "generate":
        try:
            compiled = compile_openapi(args.spec, name=args.name)
            output = write_server(compiled, args.output)
        except httpx.HTTPError as exc:
            print(f"error: failed to fetch spec: {exc}", file=sys.stderr)
            return 2
        except GenerateError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(f"wrote {output} with {len(compiled.operations)} tools")
        return 0
    return 2

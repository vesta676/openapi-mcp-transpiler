from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


GITHUB_SPEC_URL = (
    "https://raw.githubusercontent.com/github/rest-api-description/main/"
    "descriptions/api.github.com/api.github.com.json"
)


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    output = root / ".tmp" / "github_server.py"
    output.parent.mkdir(parents=True, exist_ok=True)

    generate = subprocess.run(
        [
            sys.executable,
            "-m",
            "openapi_mcp_transpiler",
            "generate",
            GITHUB_SPEC_URL,
            "--output",
            str(output),
            "--name",
            "github-rest-api",
        ],
        cwd=root,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if generate.returncode != 0:
        sys.stderr.write(generate.stdout)
        sys.stderr.write(generate.stderr)
        return generate.returncode
    print(generate.stdout.strip())

    asyncio.run(_exercise_server(root, output))
    print("PASS github e2e: generated server booted, listed tools, and repos/get returned 200")
    return 0


async def _exercise_server(root: Path, server_path: Path) -> None:
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(server_path)],
        cwd=root,
        encoding="utf-8",
        encoding_error_handler="replace",
    )
    with open(os.devnull, "w", encoding="utf-8") as errlog:
        async with stdio_client(params, errlog=errlog) as (read_stream, write_stream):
            await _exercise_session(read_stream, write_stream)


async def _exercise_session(read_stream: Any, write_stream: Any) -> None:
    async with ClientSession(read_stream, write_stream, read_timeout_seconds=timedelta(seconds=90)) as session:
        await session.initialize()
        listed = await session.list_tools()
        tools = listed.tools
        if len(tools) < 100:
            raise AssertionError(f"expected at least 100 tools, got {len(tools)}")
        for tool in tools:
            Draft202012Validator.check_schema(tool.inputSchema)

        names = {tool.name for tool in tools}
        if "repos/get" not in names:
            raise AssertionError("generated tools did not include repos/get")

        result = await session.call_tool(
            "repos/get",
            {"owner": "anthropics", "repo": "anthropic-sdk-python"},
            read_timeout_seconds=timedelta(seconds=60),
        )
        if result.isError:
            text = result.content[0].text if result.content else "<no error text>"
            raise AssertionError(f"repos/get returned MCP error: {text}")
        payload = _payload(result.structuredContent, result.content[0].text if result.content else "{}")
        status = payload.get("status")
        if status != 200:
            raise AssertionError(f"repos/get expected HTTP 200, got {status}: {payload}")
        body = payload.get("body")
        if not isinstance(body, dict):
            raise AssertionError(f"repos/get body was not JSON object: {body!r}")
        if body.get("full_name") != "anthropics/anthropic-sdk-python":
            raise AssertionError(f"unexpected repo full_name: {body.get('full_name')!r}")


def _payload(structured: Any, text: str) -> dict[str, Any]:
    if isinstance(structured, dict):
        return structured
    loaded = json.loads(text)
    if not isinstance(loaded, dict):
        raise AssertionError("tool result was not an object envelope")
    return loaded


if __name__ == "__main__":
    raise SystemExit(main())

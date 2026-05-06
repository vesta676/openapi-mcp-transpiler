from __future__ import annotations

import copy
import json
import pprint
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import httpx
import yaml


JsonMap = dict[str, Any]

HTTP_METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}
PARAMETER_LOCATIONS = {"path", "query", "header"}
JSON_MEDIA_TYPE_RE = re.compile(r"(^application/json$|\+json$)", re.IGNORECASE)


class GenerateError(Exception):
    """Raised when a spec cannot be safely transpiled."""


@dataclass(frozen=True)
class CompiledServer:
    name: str
    source: str
    base_url: str
    operations: list[JsonMap]


class RefResolver:
    def __init__(self, document: JsonMap) -> None:
        self.document = document

    def resolve(self, ref: str) -> Any:
        parsed = urlparse(ref)
        if parsed.scheme or parsed.netloc or parsed.path:
            raise GenerateError(f"external $ref is not supported: {ref}")
        fragment = parsed.fragment
        if not fragment.startswith("/"):
            raise GenerateError(f"unsupported $ref fragment: {ref}")
        node: Any = self.document
        for raw_part in fragment.lstrip("/").split("/"):
            part = unquote(raw_part).replace("~1", "/").replace("~0", "~")
            if not isinstance(node, dict) or part not in node:
                raise GenerateError(f"unresolvable $ref: {ref}")
            node = node[part]
        return copy.deepcopy(node)


def load_openapi(source: str) -> JsonMap:
    if _is_url(source):
        response = httpx.get(source, follow_redirects=True, timeout=60)
        response.raise_for_status()
        raw = response.text
    else:
        raw = Path(source).read_text(encoding="utf-8")

    loaded = yaml.safe_load(raw)
    if not isinstance(loaded, dict):
        raise GenerateError("OpenAPI source must load to an object")

    version = str(loaded.get("openapi", ""))
    if not (version.startswith("3.0.") or version.startswith("3.1.")):
        raise GenerateError(f"expected OpenAPI 3.0 or 3.1, got {version or 'missing version'}")

    return loaded


def compile_openapi(source: str, name: str | None = None) -> CompiledServer:
    spec = load_openapi(source)
    resolver = RefResolver(spec)
    title = str(spec.get("info", {}).get("title") or "openapi-mcp-server")
    server_name = name or _slug(title, default="openapi-mcp-server")
    global_security = spec.get("security")
    security_schemes = _security_schemes(spec)
    global_servers = spec.get("servers") if isinstance(spec.get("servers"), list) else []
    base_url = _server_url(global_servers[0]) if global_servers else ""

    operations: list[JsonMap] = []
    seen_names: dict[str, int] = {}

    paths = spec.get("paths")
    if not isinstance(paths, dict):
        raise GenerateError("OpenAPI spec is missing a paths object")

    for path, raw_path_item in paths.items():
        path_item = _resolve_object(raw_path_item, resolver)
        if not isinstance(path_item, dict):
            continue
        inherited_parameters = _as_list(path_item.get("parameters"))
        path_servers = path_item.get("servers") if isinstance(path_item.get("servers"), list) else global_servers

        for method, raw_operation in path_item.items():
            method_lower = method.lower()
            if method_lower not in HTTP_METHODS:
                continue
            operation = _resolve_object(raw_operation, resolver)
            if not isinstance(operation, dict):
                continue

            operation_servers = (
                operation.get("servers") if isinstance(operation.get("servers"), list) else path_servers
            )
            operation_name = str(operation.get("operationId") or _fallback_operation_id(method_lower, path))
            tool_name = _unique_name(operation_name, seen_names)
            security = operation.get("security", global_security)
            security_alternatives = _compile_security(security, security_schemes)
            parameters = _compile_parameters(
                inherited_parameters + _as_list(operation.get("parameters")),
                resolver,
            )
            body = _compile_request_body(
                operation.get("requestBody"),
                resolver,
                operation_name=operation_name,
                method=method_lower,
                path=path,
            )
            input_schema, runtime_parameters, runtime_body = _input_schema(parameters, body)
            operations.append(
                {
                    "name": tool_name,
                    "method": method_lower.upper(),
                    "path": path,
                    "server_url": _server_url(operation_servers[0]) if operation_servers else "",
                    "description": _tool_description(operation, security_alternatives),
                    "input_schema": input_schema,
                    "parameters": runtime_parameters,
                    "request_body": runtime_body,
                    "security": security_alternatives,
                }
            )

    if not operations:
        raise GenerateError("OpenAPI spec does not contain any operations")

    return CompiledServer(
        name=server_name,
        source=source,
        base_url=base_url,
        operations=operations,
    )


def render_server(compiled: CompiledServer) -> str:
    operations_literal = pprint.pformat(compiled.operations, sort_dicts=True, width=120)
    name_json = json.dumps(compiled.name)
    source_json = json.dumps(compiled.source)
    base_url_json = json.dumps(compiled.base_url)
    return f'''# Generated by openapi-mcp-transpiler. Do not edit by hand.
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import yaml
from mcp.server import Server
from mcp.server.stdio import stdio_server
import mcp.types as types


SERVER_NAME = {name_json}
OPENAPI_SOURCE = {source_json}
DEFAULT_BASE_URL = {base_url_json}
OPERATIONS = {operations_literal}
OPERATION_BY_NAME = {{operation["name"]: operation for operation in OPERATIONS}}
USER_AGENT = "openapi-mcp-transpiler/0.1"

SERVER = Server(SERVER_NAME)
logging.getLogger("mcp.shared.tool_name_validation").setLevel(logging.ERROR)
RUNTIME: dict[str, Any] = {{
    "auth_config": {{}},
    "base_url": None,
    "timeout": 60.0,
    "user_agent": USER_AGENT,
}}


@SERVER.list_tools()
async def list_tools() -> list[types.Tool]:
    return [
        types.Tool(
            name=operation["name"],
            description=operation.get("description") or "",
            inputSchema=operation["input_schema"],
        )
        for operation in OPERATIONS
    ]


@SERVER.call_tool(validate_input=True)
async def call_tool(name: str, arguments: dict[str, Any]) -> types.CallToolResult:
    operation = OPERATION_BY_NAME.get(name)
    if operation is None:
        return _error_result(f"unknown tool: {{name}}")
    try:
        return await _call_operation(operation, arguments or {{}})
    except Exception as exc:
        return _error_result(str(exc))


async def _call_operation(operation: dict[str, Any], arguments: dict[str, Any]) -> types.CallToolResult:
    headers = {{"User-Agent": str(RUNTIME["user_agent"])}}
    query: list[tuple[str, str]] = []
    path_values: dict[str, Any] = {{}}

    for parameter in operation.get("parameters", []):
        arg_name = parameter["arg_name"]
        if arg_name not in arguments or arguments[arg_name] is None:
            continue
        value = arguments[arg_name]
        location = parameter["in"]
        if location == "path":
            path_values[parameter["name"]] = value
        elif location == "query":
            _append_query(query, parameter["name"], value)
        elif location == "header":
            headers[parameter["name"]] = _stringify_header(value)

    auth = _apply_auth(operation.get("security", []), headers, query)
    base_url = RUNTIME.get("base_url") or operation.get("server_url") or DEFAULT_BASE_URL
    if not base_url:
        return _error_result("OpenAPI spec has no server URL; rerun with --base-url at runtime")
    url = _join_url(str(base_url), operation["path"], path_values)

    request_kwargs: dict[str, Any] = {{
        "method": operation["method"],
        "url": url,
        "headers": headers,
        "params": query,
        "timeout": float(RUNTIME["timeout"]),
    }}
    if auth is not None:
        request_kwargs["auth"] = auth

    body_spec = operation.get("request_body")
    if body_spec:
        body_arg = body_spec["arg_name"]
        if body_arg in arguments and arguments[body_arg] is not None:
            _attach_body(request_kwargs, body_spec["content_type"], arguments[body_arg])

    async with httpx.AsyncClient(follow_redirects=True) as client:
        response = await client.request(**request_kwargs)

    parsed_body = _parse_response_body(response)
    envelope = {{
        "status": response.status_code,
        "body": parsed_body,
        "pagination": _pagination_headers(response),
    }}
    if 200 <= response.status_code < 300:
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(envelope, indent=2, ensure_ascii=False))],
            structuredContent=envelope,
            isError=False,
        )

    return types.CallToolResult(
        content=[
            types.TextContent(
                type="text",
                text=f"HTTP {{response.status_code}}\\n{{_response_text_for_error(response, parsed_body)}}",
            )
        ],
        structuredContent=envelope,
        isError=True,
    )


def _attach_body(request_kwargs: dict[str, Any], content_type: str, body: Any) -> None:
    lowered = content_type.lower()
    request_kwargs.setdefault("headers", {{}})["Content-Type"] = content_type
    if _is_json_media_type(lowered):
        request_kwargs["json"] = body
    elif lowered == "application/x-www-form-urlencoded":
        request_kwargs["data"] = body
    elif isinstance(body, str):
        request_kwargs["content"] = body
    else:
        request_kwargs["content"] = json.dumps(body, ensure_ascii=False)


def _append_query(query: list[tuple[str, str]], name: str, value: Any) -> None:
    if isinstance(value, list):
        for item in value:
            query.append((name, _stringify_query(item)))
    elif isinstance(value, dict):
        query.append((name, json.dumps(value, separators=(",", ":"))))
    else:
        query.append((name, _stringify_query(value)))


def _stringify_query(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _stringify_header(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, separators=(",", ":"))
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _join_url(base_url: str, path_template: str, path_values: dict[str, Any]) -> str:
    path = path_template
    for name, value in path_values.items():
        path = path.replace("{{" + name + "}}", quote(str(value), safe=""))
    return base_url.rstrip("/") + "/" + path.lstrip("/")


def _apply_auth(
    security_alternatives: list[list[dict[str, Any]]],
    headers: dict[str, str],
    query: list[tuple[str, str]],
) -> httpx.Auth | None:
    config = RUNTIME.get("auth_config") or {{}}
    for alternative in security_alternatives:
        if not alternative:
            return None
        staged_headers: dict[str, str] = {{}}
        staged_query: list[tuple[str, str]] = []
        staged_basic: httpx.BasicAuth | None = None
        complete = True
        for scheme in alternative:
            scheme_config = _scheme_config(config, scheme["name"])
            if scheme_config is None:
                complete = False
                break
            kind = scheme.get("kind")
            if kind == "bearer":
                token = _secret(scheme_config.get("token") or scheme_config.get("value"))
                if not token:
                    complete = False
                    break
                staged_headers["Authorization"] = f"Bearer {{token}}"
            elif kind == "apiKey":
                value = _secret(scheme_config.get("value") or scheme_config.get("token") or scheme_config.get("api_key"))
                if not value:
                    complete = False
                    break
                if scheme.get("in") == "query":
                    staged_query.append((scheme["param_name"], value))
                else:
                    staged_headers[scheme["param_name"]] = value
            elif kind == "basic":
                username = _secret(scheme_config.get("username"))
                password = _secret(scheme_config.get("password"))
                if username is None or password is None:
                    complete = False
                    break
                staged_basic = httpx.BasicAuth(username, password)
            else:
                complete = False
                break
        if complete:
            headers.update(staged_headers)
            query.extend(staged_query)
            return staged_basic
    return None


def _scheme_config(config: dict[str, Any], name: str) -> dict[str, Any] | None:
    value = config.get(name)
    if isinstance(value, dict):
        return value
    return None


def _secret(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        return str(value)
    match = re.fullmatch(r"\\$\\{{?([A-Za-z_][A-Za-z0-9_]*)\\}}?", value)
    if match:
        return os.environ.get(match.group(1))
    return value


def _parse_response_body(response: httpx.Response) -> Any:
    if not response.content:
        return None
    content_type = response.headers.get("content-type", "").lower()
    if "json" in content_type:
        try:
            return response.json()
        except ValueError:
            return response.text
    try:
        return response.json()
    except ValueError:
        return response.text


def _pagination_headers(response: httpx.Response) -> dict[str, str]:
    pagination: dict[str, str] = {{}}
    link = response.headers.get("Link")
    if link:
        pagination["Link"] = link
    cursor = response.headers.get("X-Next-Cursor")
    if cursor:
        pagination["X-Next-Cursor"] = cursor
    return pagination


def _response_text_for_error(response: httpx.Response, parsed_body: Any) -> str:
    if isinstance(parsed_body, (dict, list)):
        return json.dumps(parsed_body, indent=2, ensure_ascii=False)
    if parsed_body is None:
        return response.text
    return str(parsed_body)


def _error_result(message: str) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=message)],
        structuredContent={{"error": message}},
        isError=True,
    )


def _is_json_media_type(media_type: str) -> bool:
    return media_type == "application/json" or media_type.endswith("+json")


def _load_auth_config(path: str | None) -> dict[str, Any]:
    if not path:
        return {{}}
    raw = Path(path).read_text(encoding="utf-8")
    loaded = yaml.safe_load(raw) or {{}}
    if not isinstance(loaded, dict):
        raise ValueError("auth config must be an object")
    auth = loaded.get("auth", loaded)
    if not isinstance(auth, dict):
        raise ValueError("auth config 'auth' must be an object")
    return auth


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=f"Run {{SERVER_NAME}} over MCP stdio")
    parser.add_argument("--auth-config", default=os.environ.get("OPENAPI_MCP_AUTH_CONFIG"))
    parser.add_argument("--base-url", default=os.environ.get("OPENAPI_MCP_BASE_URL"))
    parser.add_argument("--timeout", type=float, default=float(os.environ.get("OPENAPI_MCP_TIMEOUT", "60")))
    parser.add_argument("--user-agent", default=os.environ.get("OPENAPI_MCP_USER_AGENT", USER_AGENT))
    return parser.parse_args()


async def _main() -> None:
    args = _parse_args()
    RUNTIME["auth_config"] = _load_auth_config(args.auth_config)
    RUNTIME["base_url"] = args.base_url
    RUNTIME["timeout"] = args.timeout
    RUNTIME["user_agent"] = args.user_agent
    async with stdio_server() as (read_stream, write_stream):
        await SERVER.run(read_stream, write_stream, SERVER.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(_main())
'''


def write_server(compiled: CompiledServer, output: str) -> Path:
    output_path = Path(output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(render_server(compiled), encoding="utf-8", newline="\n")
    return output_path


def _compile_parameters(raw_parameters: list[Any], resolver: RefResolver) -> list[JsonMap]:
    by_key: dict[tuple[str, str], JsonMap] = {}
    for raw_parameter in raw_parameters:
        parameter = _resolve_object(raw_parameter, resolver)
        if not isinstance(parameter, dict):
            continue
        location = str(parameter.get("in", ""))
        name = str(parameter.get("name", ""))
        if location not in PARAMETER_LOCATIONS or not name:
            continue
        compiled = copy.deepcopy(parameter)
        compiled["_compiled_schema"] = parameter_schema(parameter, resolver)
        by_key[(location, name)] = compiled
    return list(by_key.values())


def _compile_request_body(
    raw_request_body: Any,
    resolver: RefResolver,
    *,
    operation_name: str,
    method: str,
    path: str,
) -> JsonMap | None:
    if raw_request_body is None:
        return None
    request_body = _resolve_object(raw_request_body, resolver)
    if not isinstance(request_body, dict):
        return None
    content = request_body.get("content")
    if not isinstance(content, dict) or not content:
        return None
    content_type, media_type = _select_media_type(
        content,
        operation_name=operation_name,
        method=method,
        path=path,
    )
    schema = {}
    if isinstance(media_type, dict) and isinstance(media_type.get("schema"), dict):
        schema = normalize_schema(media_type["schema"], resolver)
    return {
        "required": bool(request_body.get("required")),
        "description": str(request_body.get("description") or ""),
        "content_type": content_type,
        "schema": schema or {"type": "object"},
    }


def _select_media_type(
    content: dict[str, Any],
    *,
    operation_name: str,
    method: str,
    path: str,
) -> tuple[str, JsonMap]:
    normalized = {key.lower(): key for key in content}
    multipart = normalized.get("multipart/form-data")
    preferred = _preferred_media_type(content)
    if multipart and preferred is None:
        raise GenerateError(
            f"{operation_name} ({method.upper()} {path}) requires multipart/form-data, which is out of scope"
        )
    if preferred is None:
        first_key = next(iter(content))
        media_type = content[first_key]
        return first_key, media_type if isinstance(media_type, dict) else {}
    media_type = content[preferred]
    return preferred, media_type if isinstance(media_type, dict) else {}


def _preferred_media_type(content: dict[str, Any]) -> str | None:
    for key in content:
        if JSON_MEDIA_TYPE_RE.search(key.lower()):
            return key
    for candidate in ("application/x-www-form-urlencoded", "text/plain", "application/octet-stream"):
        for key in content:
            if key.lower() == candidate:
                return key
    return None


def normalize_schema(raw_schema: Any, resolver: RefResolver, stack: tuple[str, ...] = ()) -> JsonMap:
    if not isinstance(raw_schema, dict):
        return {}

    schema = copy.deepcopy(raw_schema)
    if "$ref" in schema:
        ref = str(schema["$ref"])
        if ref in stack:
            return {}
        resolved = normalize_schema(resolver.resolve(ref), resolver, stack + (ref,))
        siblings = {key: value for key, value in schema.items() if key != "$ref"}
        if siblings:
            return _merge_schema_dicts(resolved, normalize_schema(siblings, resolver, stack))
        return resolved

    nullable = bool(schema.pop("nullable", False))

    if "allOf" in schema:
        all_of = schema.pop("allOf")
        flattened: JsonMap = {}
        if isinstance(all_of, list):
            for item in all_of:
                flattened = _merge_schema_dicts(flattened, normalize_schema(item, resolver, stack))
        schema = _merge_schema_dicts(flattened, schema)

    output: JsonMap = {}
    for key, value in schema.items():
        if key == "anyOf":
            output["oneOf"] = [normalize_schema(item, resolver, stack) for item in _as_list(value)]
        elif key == "oneOf":
            output["oneOf"] = [normalize_schema(item, resolver, stack) for item in _as_list(value)]
        elif key in {"items", "additionalProperties", "propertyNames", "contains", "not", "if", "then", "else"}:
            output[key] = normalize_schema(value, resolver, stack) if isinstance(value, dict) else value
        elif key in {"properties", "patternProperties", "dependentSchemas", "$defs", "definitions"}:
            if isinstance(value, dict):
                output[key] = {
                    str(prop_name): normalize_schema(prop_schema, resolver, stack)
                    for prop_name, prop_schema in value.items()
                }
            else:
                output[key] = value
        elif key in {"prefixItems", "unevaluatedItems"} and isinstance(value, list):
            output[key] = [normalize_schema(item, resolver, stack) for item in value]
        else:
            output[key] = _normalize_nested(value, resolver, stack)

    if nullable:
        output = _make_nullable(output)
    return output


def _normalize_nested(value: Any, resolver: RefResolver, stack: tuple[str, ...]) -> Any:
    if isinstance(value, dict):
        if "$ref" in value or "allOf" in value or "oneOf" in value or "anyOf" in value:
            return normalize_schema(value, resolver, stack)
        return {str(key): _normalize_nested(item, resolver, stack) for key, item in value.items()}
    if isinstance(value, list):
        return [_normalize_nested(item, resolver, stack) for item in value]
    return value


def _make_nullable(schema: JsonMap) -> JsonMap:
    if "type" in schema:
        existing = schema["type"]
        if isinstance(existing, list):
            if "null" not in existing:
                schema["type"] = existing + ["null"]
        elif existing != "null":
            schema["type"] = [existing, "null"]
    elif "oneOf" in schema and isinstance(schema["oneOf"], list):
        schema["oneOf"].append({"type": "null"})
    else:
        schema["oneOf"] = [copy.deepcopy(schema), {"type": "null"}]
        for key in list(schema.keys()):
            if key != "oneOf":
                schema.pop(key)
    return schema


def _merge_schema_dicts(left: JsonMap, right: JsonMap) -> JsonMap:
    merged = copy.deepcopy(left)
    normalized_right = copy.deepcopy(right)
    for key, value in normalized_right.items():
        if key == "properties" and isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = {**merged[key], **value}
        elif key == "required" and isinstance(value, list):
            existing = [item for item in merged.get("required", []) if isinstance(item, str)]
            additions = [item for item in value if isinstance(item, str)]
            merged["required"] = sorted(set(existing + additions))
        elif key == "oneOf" and "oneOf" in merged and isinstance(value, list) and isinstance(merged["oneOf"], list):
            merged["oneOf"] = merged["oneOf"] + value
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _input_schema(parameters: list[JsonMap], body: JsonMap | None) -> tuple[JsonMap, list[JsonMap], JsonMap | None]:
    properties: JsonMap = {}
    required: list[str] = []
    runtime_parameters: list[JsonMap] = []
    used_names: set[str] = set()

    for parameter in parameters:
        actual_name = str(parameter["name"])
        location = str(parameter["in"])
        arg_name = _unique_arg_name(actual_name, location, used_names)
        used_names.add(arg_name)
        schema = copy.deepcopy(parameter.get("_compiled_schema") or {})
        description = str(parameter.get("description") or "")
        if description and "description" not in schema:
            schema["description"] = description
        if "title" not in schema:
            schema["title"] = actual_name
        properties[arg_name] = schema
        is_required = location == "path" or bool(parameter.get("required"))
        if is_required:
            required.append(arg_name)
        runtime_parameters.append(
            {
                "arg_name": arg_name,
                "name": actual_name,
                "in": location,
                "required": is_required,
            }
        )

    runtime_body = None
    if body is not None:
        body_arg = _unique_arg_name("body", "body", used_names)
        body_schema = copy.deepcopy(body["schema"])
        if body.get("description") and "description" not in body_schema:
            body_schema["description"] = body["description"]
        if "title" not in body_schema:
            body_schema["title"] = "Request body"
        properties[body_arg] = body_schema
        if body.get("required"):
            required.append(body_arg)
        runtime_body = {
            "arg_name": body_arg,
            "content_type": body["content_type"],
            "required": bool(body.get("required")),
        }

    schema: JsonMap = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = sorted(required)
    return schema, runtime_parameters, runtime_body


def parameter_schema(parameter: JsonMap, resolver: RefResolver) -> JsonMap:
    schema = parameter.get("schema")
    if isinstance(schema, dict):
        return normalize_schema(schema, resolver)
    content = parameter.get("content")
    if isinstance(content, dict):
        preferred = _preferred_media_type(content) or next(iter(content))
        media = content.get(preferred)
        if isinstance(media, dict) and isinstance(media.get("schema"), dict):
            return normalize_schema(media["schema"], resolver)
    return {}


def _compile_security(raw_security: Any, security_schemes: dict[str, JsonMap]) -> list[list[JsonMap]]:
    if raw_security is None:
        return []
    if not isinstance(raw_security, list):
        return []
    alternatives: list[list[JsonMap]] = []
    for requirement in raw_security:
        if not isinstance(requirement, dict):
            continue
        alternative: list[JsonMap] = []
        for scheme_name in requirement:
            scheme = security_schemes.get(str(scheme_name), {})
            alternative.append(_compile_security_scheme(str(scheme_name), scheme))
        alternatives.append(alternative)
    return alternatives


def _compile_security_scheme(name: str, scheme: JsonMap) -> JsonMap:
    scheme_type = str(scheme.get("type", "")).lower()
    if scheme_type == "http" and str(scheme.get("scheme", "")).lower() == "bearer":
        return {"name": name, "kind": "bearer"}
    if scheme_type == "http" and str(scheme.get("scheme", "")).lower() == "basic":
        return {"name": name, "kind": "basic"}
    if scheme_type == "apikey":
        location = str(scheme.get("in") or "header")
        param_name = str(scheme.get("name") or name)
        return {"name": name, "kind": "apiKey", "in": location, "param_name": param_name}
    return {"name": name, "kind": "unsupported"}


def _security_schemes(spec: JsonMap) -> dict[str, JsonMap]:
    components = spec.get("components")
    if not isinstance(components, dict):
        return {}
    schemes = components.get("securitySchemes")
    if not isinstance(schemes, dict):
        return {}
    return {str(name): scheme for name, scheme in schemes.items() if isinstance(scheme, dict)}


def _tool_description(operation: JsonMap, security_alternatives: list[list[JsonMap]]) -> str:
    parts = []
    summary = str(operation.get("summary") or "").strip()
    description = str(operation.get("description") or "").strip()
    if summary:
        parts.append(summary)
    if description and description != summary:
        parts.append(description)
    parts.append(_auth_description(security_alternatives))
    return "\n\n".join(part for part in parts if part)


def _auth_description(security_alternatives: list[list[JsonMap]]) -> str:
    if not security_alternatives or any(not alternative for alternative in security_alternatives):
        return "Auth: none required by spec. If the API allows optional auth, configure it with --auth-config."
    alternatives = []
    for alternative in security_alternatives:
        labels = []
        for scheme in alternative:
            kind = scheme.get("kind")
            if kind == "bearer":
                labels.append(f"{scheme['name']} (Bearer)")
            elif kind == "apiKey":
                labels.append(f"{scheme['name']} (ApiKey {scheme.get('in')} {scheme.get('param_name')})")
            elif kind == "basic":
                labels.append(f"{scheme['name']} (Basic)")
            else:
                labels.append(f"{scheme['name']} (unsupported)")
        alternatives.append(" + ".join(labels))
    return "Auth: one of " + "; ".join(alternatives) + ". Configure credentials with --auth-config."


def _server_url(server: Any) -> str:
    if not isinstance(server, dict):
        return ""
    url = str(server.get("url") or "")
    variables = server.get("variables")
    if isinstance(variables, dict):
        for name, variable in variables.items():
            replacement = ""
            if isinstance(variable, dict):
                replacement = str(variable.get("default") or "")
                if not replacement and isinstance(variable.get("enum"), list) and variable["enum"]:
                    replacement = str(variable["enum"][0])
            url = url.replace("{" + str(name) + "}", replacement)
    return url


def _resolve_object(value: Any, resolver: RefResolver) -> Any:
    if isinstance(value, dict) and "$ref" in value:
        return resolver.resolve(str(value["$ref"]))
    return value


def _fallback_operation_id(method: str, path: str) -> str:
    return f"{method}_{_slug(path, default='root')}"


def _unique_name(name: str, seen: dict[str, int]) -> str:
    count = seen.get(name, 0) + 1
    seen[name] = count
    if count == 1:
        return name
    return f"{name}_{count}"


def _unique_arg_name(name: str, location: str, used_names: set[str]) -> str:
    if name not in used_names:
        return name
    candidate = f"{location}_{name}"
    if candidate not in used_names:
        return candidate
    index = 2
    while f"{candidate}_{index}" in used_names:
        index += 1
    return f"{candidate}_{index}"


def _slug(value: str, default: str) -> str:
    stripped = re.sub(r"[{}]", "", value.strip("/"))
    slug = re.sub(r"[^A-Za-z0-9]+", "_", stripped).strip("_").lower()
    return slug or default


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _is_url(source: str) -> bool:
    parsed = urlparse(source)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)

# OpenAPI MCP Transpiler

Transpile an OpenAPI 3.0 or 3.1 YAML/JSON spec into a standalone Python stdio MCP server with one tool per operation.

Install: `python -m pip install -e .`

Generate: `openapi-mcp-transpile generate https://example.com/openapi.json --output server.py`

Run generated server: `python server.py --auth-config auth.yaml`

Auth config keys match OpenAPI `securitySchemes` names:

```yaml
auth:
  bearerAuth:
    token: ${GITHUB_TOKEN}
  apiKeyAuth:
    value: ${API_KEY}
  basicAuth:
    username: ${BASIC_USER}
    password: ${BASIC_PASS}
```

End-to-end validation against GitHub's public OpenAPI spec:

```powershell
python scripts/e2e_github.py
```

The generated tool result is an envelope with `status`, `body`, and `pagination`. `Link` and `X-Next-Cursor` response headers are surfaced under `pagination`; pagination is never followed automatically. Non-2xx responses return an MCP tool error result containing the HTTP status and response body.

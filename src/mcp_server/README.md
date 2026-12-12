# TAG MCP Server (FastMCP)

Python **FastMCP** server for **Themed Alias Game (TAG)**, following the same bearer-token proxy pattern as `blueflyingpanda/flytwo`.

It lets an AI assistant act on behalf of a TAG user to:
1. **Check existing themes** (`list_themes`, `find_similar_themes`, `get_theme`) and return direct web links (`https://blueflyingpanda.github.io/TAG/theme/<id>/`) so the user can try an existing theme first.
2. **Validate, create, import, and edit themes** (`validate_theme`, `create_theme`, `import_theme_json`, `update_theme`, `patch_theme_visibility`, `set_theme_cover`) on the TAG backend (`https://tag-api.servegame.com`) using the user's JWT bearer token, returning a direct link to view or edit the created theme.

## Quick Start

Dependencies live in the `mcp` group of the root `pyproject.toml`. Run everything from the repository root.

Run over `stdio` (default):

```bash
uv run --python 3.14 --only-group mcp_server python mcp_server/server.py
```

Or run over Streamable HTTP (same pattern as `flytwo`):

```bash
MCP_TRANSPORT=streamable-http MCP_HOST=127.0.0.1 MCP_PORT=8001 uv run --python 3.14 --only-group mcp_server python mcp_server/server.py
```

## Authentication (Acting on Behalf of the User)

Public tools (`list_themes`, `find_similar_themes`, `get_theme`, `validate_theme`) work without authentication.

User-scoped tools (`create_theme`, `import_theme_json`, `update_theme`, `patch_theme_visibility`, `set_theme_cover`, and `list_themes(mine=True)` / `favourites=True`) resolve the user's JWT bearer token in this order:
1. Explicit `token` tool argument.
2. Incoming HTTP `Authorization: Bearer <jwt>` header (when running over HTTP).
3. `TAG_AUTH_TOKEN` environment variable (convenient for `stdio` clients).

**Where to get the token:** log in at https://blueflyingpanda.github.io/TAG/, open DevTools → Application → Local Storage and copy the `auth_token` value. Tokens expire: if a user-scoped tool returns `401`, log in again and copy a fresh one. Public tools keep working with an expired token (the request is retried anonymously).

## Connect to an MCP Client

Add to Claude Desktop (`claude_desktop_config.json`), Cursor (`.cursor/mcp.json`), or Antigravity (`~/.gemini/config/mcp_config.json`), replacing `/ABS/PATH/TO/TAG_API` with your local path (if the client cannot find `uv`, use its full path from `which uv`):

```json
{
  "mcpServers": {
    "tag-alias": {
      "command": "uv",
      "args": ["run", "--python", "3.14", "--directory", "/ABS/PATH/TO/TAG_API", "--only-group", "mcp_server", "python", "mcp_server/server.py"],
      "env": {
        "TAG_API_BASE": "https://tag-api.servegame.com",
        "TAG_WEB_BASE": "https://blueflyingpanda.github.io/TAG",
        "TAG_AUTH_TOKEN": "<optional-jwt-token>"
      }
    }
  }
}
```

## Available Capabilities

### Tools
- `list_themes` — List/filter existing themes (`language`, `name`, `mine`, `favourites`, `include_unverified`, `order`) with direct `url`s. Like the web app, the TAG API returns only verified themes unless asked otherwise; `mine`/`favourites` always include unverified ones.
- `find_similar_themes` — Check all existing themes against a proposed topic before creating a duplicate. Returns lexical `matches` plus a compact `catalog` of all themes so the AI can judge similarity by meaning (e.g. "racing cars" → existing "Cars" / "Автомобили").
- `get_theme` — Fetch theme details, words, teams, and direct `url` by `theme_id`.
- `validate_theme` — Validate a `ThemePayload` JSON against TAG's rules (`>= 30` words with difficulty `1`, `10` unique teams, difficulty `1..5`).
- `create_theme` — Create a new theme on the TAG backend on behalf of the user and return its direct `url`.
- `import_theme_json` — Import a theme from a JSON string/object or `.json` file to the user's account and return its `url`. `file_path` is only allowed over `stdio` (an HTTP server never reads its own files on a client's request).
- `update_theme` — Update an existing theme's words, teams, or summary (`PUT /themes/{id}`). Pass only what changes: omitted words/teams are kept. The TAG API does not support renaming.
- `patch_theme_visibility` — Toggle public/private visibility (`PATCH /themes/{id}`).
- `set_theme_cover` — Upload a `.jpg`/`.png`/`.webp` file (up to 5 MB) as the theme's cover (`PUT /themes/{id}/cover-image`). Takes a `file_path` on the user's computer, so it works over `stdio` only; an image merely attached to the chat is not passed to MCP tools.

### Resources & Prompts
- Resource `tag://rules` — Theme schema, validation rules, and URL template.
- Prompt `delegate_theme_creation` — Guided workflow: check for similar themes first, then create and return the link.

## Local Testing

```bash
uv run --python 3.14 pytest tests/test_server.py
```

Or inspect interactively with MCP Inspector:

```bash
npx @modelcontextprotocol/inspector uv run --python 3.14 --only-group mcp_server python mcp_server/server.py
```

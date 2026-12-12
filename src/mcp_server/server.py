"""FastMCP server for Themed Alias Game (TAG).

Delegates theme discovery, validation, creation, JSON import, and editing
to an AI assistant acting on behalf of the authenticated TAG user.
Mirrors the FastMCP + bearer-token proxy pattern used in blueflyingpanda/flytwo.
"""

import difflib
import json
import os
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from pydantic import Field

TAG_API_BASE = os.environ.get('TAG_API_BASE', 'https://tag-api.servegame.com').rstrip('/')
TAG_WEB_BASE = os.environ.get('TAG_WEB_BASE', 'https://blueflyingpanda.github.io/TAG').rstrip('/')
DEFAULT_TIMEOUT = 30.0
MAX_PAGES = 50  # safety cap for _fetch_all_themes (50 * 100 themes)
MIN_EASY_WORDS = 30  # the TAG API requires this many words with difficulty 1
COVER_MAX_BYTES = 5 * 1024 * 1024  # same upload limit as the TAG API
COVER_MIME_TYPES: dict[str, str] = {
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.png': 'image/png',
    '.webp': 'image/webp',
}

DIFFICULTY_LABELS: dict[int, str] = {
    1: 'Very Easy',
    2: 'Easy',
    3: 'Medium',
    4: 'Hard',
    5: 'Very Hard',
}

INSTRUCTIONS = """\
Tools for Themed Alias Game (TAG), mirroring its HTTP API for theme management.

Recommended workflow when a user asks to create a new theme:
1. Always check existing themes first with `find_similar_themes` (or `list_themes`).
   Judge similarity by meaning using the returned `catalog`, not only the lexical `matches`
   (e.g. "racing cars" is covered by an existing "Cars" / "Автомобили" theme).
2. If a similar theme already exists, share its `url` and ask whether they want to try it first.
3. Otherwise, generate unique words (difficulty 1..5, at least 30 of them with difficulty 1) and 10 unique team names,
   then call `create_theme` or `import_theme_json` on behalf of the user.
4. Always return the direct theme `url` so the user can play or edit it in the TAG web app.
5. To put a picture on a theme's cover, call `set_theme_cover` with the path of the image file on the
   user's computer. An image only attached to the chat has no path: ask the user for its file path.

Public tools (`list_themes`, `find_similar_themes`, `get_theme`, `validate_theme`) need no auth.
User-scoped tools (`create_theme`, `import_theme_json`, `update_theme`, `patch_theme_visibility`,
`set_theme_cover`, and `list_themes(mine=True)` / `favourites=True`) require a JWT bearer token passed via `token`,
an `Authorization: Bearer <jwt>` HTTP header, or the `TAG_AUTH_TOKEN` environment variable.
"""

mcp = FastMCP(name='tag', instructions=INSTRUCTIONS)


def _theme_url(theme_id: int | None) -> str | None:
    """Build the direct TAG web app URL for a theme."""
    if theme_id is None:
        return None
    return f'{TAG_WEB_BASE}/theme/{theme_id}/'


def _bearer(token: str | None) -> str:
    """Resolve the bearer token from explicit arg, HTTP Authorization header, or TAG_AUTH_TOKEN env."""
    if not token:
        try:
            header = get_http_headers().get('authorization', '')
        except Exception:
            header = ''
        token = header[7:] if header.lower().startswith('bearer ') else header
    if not token:
        token = os.environ.get('TAG_AUTH_TOKEN', '').strip()
    if not token:
        raise ToolError(
            'Authentication required: pass `token`, send an Authorization: Bearer <jwt> header, or set TAG_AUTH_TOKEN.'
        )
    return token


async def _call(
    method: str,
    path: str,
    *,
    token: str | None = None,
    auth: bool = False,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    files: dict[str, Any] | None = None,
) -> Any:
    """Proxy a request to the TAG API and return its JSON body (or None for empty responses)."""
    headers: dict[str, str] = {}
    if auth:
        headers['Authorization'] = f'Bearer {_bearer(token)}'
    elif token:
        headers['Authorization'] = f'Bearer {token}'
    else:
        # Opportunistically attach header/env token if present for user-aware public endpoints
        try:
            header = get_http_headers().get('authorization', '')
        except Exception:
            header = ''
        resolved = (header[7:] if header.lower().startswith('bearer ') else header) or os.environ.get(
            'TAG_AUTH_TOKEN', ''
        ).strip()
        if resolved:
            headers['Authorization'] = f'Bearer {resolved}'

    clean_params = {k: v for k, v in (params or {}).items() if v is not None}

    try:
        async with httpx.AsyncClient(base_url=TAG_API_BASE, timeout=DEFAULT_TIMEOUT) as client:
            resp = await client.request(method, path, headers=headers, params=clean_params, json=json_body, files=files)
            # The API rejects *any* request carrying an expired/invalid token with 401, even on
            # public endpoints. For public calls the token is optional, so retry anonymously.
            if resp.status_code == 401 and not auth and 'Authorization' in headers:
                resp = await client.request(method, path, params=clean_params, json=json_body)
    except httpx.RequestError as exc:
        raise ToolError(f'Could not reach the TAG API ({TAG_API_BASE}): {exc}') from exc

    if resp.is_success:
        return resp.json() if resp.content else None

    try:
        detail = resp.json().get('detail', resp.text)
    except ValueError:
        detail = resp.text
    if resp.status_code == 401:
        raise ToolError(
            f'API error 401: {detail}. The TAG token is missing, invalid or expired: log in at '
            f"{TAG_WEB_BASE}/ again and copy the new `auth_token` from the browser's localStorage."
        )
    if resp.status_code == 403:
        raise ToolError(f"API error 403: {detail}. Only the theme's creator can modify it.")
    if resp.status_code == 409:
        raise ToolError(f'API error 409: {detail}. A theme with this name already exists: choose another name.')
    raise ToolError(f'API error {resp.status_code}: {detail}')


def _normalize_words(words: list[str] | dict[str, Any]) -> tuple[dict[str, dict[str, int]], list[str]]:
    """Normalize word list or mapping into TAG's `words` dict and collect warnings."""
    warnings: list[str] = []
    normalized: dict[str, dict[str, int]] = {}
    seen_lower: set[str] = set()

    if isinstance(words, list):
        for raw in words:
            word = str(raw).strip()
            if not word:
                warnings.append('Skipped empty word entry.')
                continue
            if word.lower() in seen_lower:
                warnings.append(f"Duplicate word ignored: '{word}'.")
                continue
            seen_lower.add(word.lower())
            normalized[word] = {'difficulty': 1}
        return normalized, warnings

    if isinstance(words, dict):
        for raw_word, meta in words.items():
            word = str(raw_word).strip()
            if not word:
                warnings.append('Skipped empty word key.')
                continue
            if word.lower() in seen_lower:
                warnings.append(f"Duplicate word ignored: '{word}'.")
                continue
            seen_lower.add(word.lower())
            diff = meta.get('difficulty', 1) if isinstance(meta, dict) else meta
            try:
                diff_int = int(diff)
            except (TypeError, ValueError):
                diff_int = 1
                warnings.append(f"Invalid difficulty for '{word}', defaulted to 1.")
            if diff_int < 1 or diff_int > 5:
                diff_int = max(1, min(5, diff_int))
                warnings.append(f"Clamped difficulty for '{word}' to {diff_int} (must be 1..5).")
            normalized[word] = {'difficulty': diff_int}
        return normalized, warnings

    raise ToolError('`words` must be a list of strings or a dict mapping word -> difficulty (1..5).')


def _validate_theme_dict(
    data: dict[str, Any],
    strict_min_words: bool = False,
    strict_import: bool = True,
) -> dict[str, Any]:
    """Validate a dict against TAG's ThemePayload schema and ThemeSelection rules."""
    errors: list[str] = []
    warnings: list[str] = []

    name = data.get('name')
    if not isinstance(name, str) or not name.strip():
        errors.append("'name' must be a non-empty string.")

    language = data.get('language')
    if strict_import and (not isinstance(language, str) or not language.strip()):
        errors.append("'language' is required (2-letter ISO 639-1 code, e.g. 'en', 'ru').")
    elif language is not None and (not isinstance(language, str) or len(language.strip()) != 2):
        warnings.append("'language' should be a 2-letter ISO 639-1 code (e.g. 'en', 'ru').")

    description = data.get('description')
    if not isinstance(description, dict):
        errors.append("'description' must be an object containing 'words' and 'teams'.")
        return {'valid': False, 'errors': errors, 'warnings': warnings, 'stats': {}}

    raw_words = description.get('words')
    difficulty_counts = dict.fromkeys(range(1, 6), 0)
    word_count = 0

    if isinstance(raw_words, list):
        if len(raw_words) == 0:
            errors.append("'description.words' must not be empty.")
        else:
            seen_lower: set[str] = set()
            for item in raw_words:
                w = str(item).strip()
                if not w:
                    errors.append("Found empty word in 'description.words'.")
                    continue
                lower = w.lower()
                if lower in seen_lower:
                    (errors if strict_import else warnings).append(f"Duplicate word: '{w}'.")
                seen_lower.add(lower)
                difficulty_counts[1] += 1
                word_count += 1
    elif isinstance(raw_words, dict) and len(raw_words) > 0:
        seen_lower = set()
        for word, meta in raw_words.items():
            if not isinstance(word, str) or not word.strip():
                errors.append("Found empty word key in 'description.words'.")
                continue
            lower = word.strip().lower()
            if lower in seen_lower:
                (errors if strict_import else warnings).append(f"Case-insensitive duplicate word: '{word}'.")
            seen_lower.add(lower)

            if not isinstance(meta, dict) or 'difficulty' not in meta:
                errors.append(f"Word '{word}' must map to an object with 'difficulty'.")
                continue
            diff = meta['difficulty']
            if not isinstance(diff, int) or isinstance(diff, bool) or diff < 1 or diff > 5:
                errors.append(f"Word '{word}' has invalid difficulty {diff!r} (expected integer 1..5).")
                continue
            difficulty_counts[diff] += 1
            word_count += 1
    else:
        errors.append("'description.words' must be a non-empty object or array of words.")

    if word_count > 0:
        if strict_import and difficulty_counts[1] < MIN_EASY_WORDS:
            errors.append(
                f'Theme has {difficulty_counts[1]} words with difficulty 1; TAG requires at least {MIN_EASY_WORDS}.'
            )
        elif word_count < 100:
            msg = f'Theme has {word_count} words; TAG recommends at least 100 words per theme.'
            (errors if strict_min_words else warnings).append(msg)

    teams = description.get('teams')
    if not isinstance(teams, list) or not all(isinstance(t, str) and t.strip() for t in teams):
        errors.append("'description.teams' must be a list of non-empty team name strings.")
    else:
        seen_teams: set[str] = set()
        for t in teams:
            t_low = t.strip().lower()
            if t_low in seen_teams:
                errors.append(f"Team names must be unique; duplicate found: '{t}'.")
            seen_teams.add(t_low)
        if strict_import and len(teams) != 10:
            errors.append(f'TAG requires exactly 10 unique teams (got {len(teams)}).')
        elif len(teams) < 2:
            warnings.append("At least 2 default team names are recommended in 'description.teams'.")

    return {
        'valid': len(errors) == 0,
        'errors': errors,
        'warnings': warnings,
        'stats': {
            'word_count': word_count,
            'team_count': len(teams) if isinstance(teams, list) else 0,
            'difficulty_distribution': {DIFFICULTY_LABELS[k]: v for k, v in difficulty_counts.items()},
        },
    }


def _format_theme_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Normalize a theme list item with a direct TAG web link."""
    theme_id = item.get('id')
    summary = {
        'id': theme_id,
        'name': item.get('name'),
        'language': item.get('language'),
        'summary': item.get('summary'),
        'public': item.get('public'),
        'verified': item.get('verified', False),
        'likes': item.get('likes', 0),
        'creator': (item.get('creator') or {}).get('username'),
        'url': _theme_url(theme_id),
    }
    # The list endpoint omits some fields (e.g. public, creator): don't report them as null.
    return {k: v for k, v in summary.items() if v is not None}


async def _fetch_all_themes(language: str | None = None, token: str | None = None) -> list[dict[str, Any]]:
    """Fetch all pages of visible themes from TAG_API_BASE."""
    all_items: list[dict[str, Any]] = []
    page = 1
    size = 100
    while page <= MAX_PAGES:
        params: dict[str, Any] = {
            'page': page,
            'size': size,
            'order': 'likes',
            'descending': 'true',
            'verified': 'false',  # check all themes, not only admin-verified ones
            'language': language.strip().lower() if language else None,
        }
        data = await _call('GET', '/themes/', token=token, params=params)
        items = data.get('items', [])
        all_items.extend(items)
        total = data.get('total', len(all_items))
        if not items or len(all_items) >= total:
            break
        page += 1
    return all_items


@mcp.resource('tag://rules')
def get_tag_rules() -> str:
    """TAG theme format rules, difficulty levels, and URL structure."""
    return json.dumps(
        {
            'game': 'Themed Alias Game (TAG)',
            'web_base': TAG_WEB_BASE,
            'api_base': TAG_API_BASE,
            'theme_url_template': f'{TAG_WEB_BASE}/theme/{{theme_id}}/',
            'theme_requirements': {
                'min_words_with_difficulty_1': MIN_EASY_WORDS,
                'recommended_words': 100,
                'exact_teams_count': 10,
                'difficulty_levels': DIFFICULTY_LABELS,
            },
            'theme_payload_schema': {
                'name': 'string (required)',
                'summary': 'string (optional)',
                'language': "string ISO 639-1 2-letter code, e.g. 'en', 'ru'",
                'public': 'boolean (optional, default false)',
                'description': {
                    'words': {'example_word': {'difficulty': 1}},
                    'teams': [f'Team {i}' for i in range(1, 11)],
                },
            },
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.prompt()
def delegate_theme_creation(topic: str, language: str = 'ru', word_count: int = 100) -> str:
    """Prompt template for delegating TAG theme creation with duplicate checking."""
    return (
        f"The user wants a TAG theme on the topic: '{topic}' (language: '{language}').\n"
        '1. First call `find_similar_themes` and review its `catalog` to judge by meaning whether a similar theme already exists.\n'
        '2. If a strong match exists, share its `url` and ask if the user wants to try it first.\n'
        f'3. If the user confirms creating a new theme, generate {word_count} unique words with '
        f'difficulties 1..5 (at least {MIN_EASY_WORDS} with difficulty 1) and 10 unique topic-themed team names.\n'
        '4. Call `create_theme` on behalf of the user and return the direct `url` so they can play or edit it.'
    )


# --- Public tools (no auth required unless mine/favourites) ----------------


@mcp.tool
async def list_themes(
    page: Annotated[int, Field(description='1-based page number', ge=1)] = 1,
    size: Annotated[int, Field(description='Number of themes per page (1..100)', ge=1, le=100)] = 20,
    language: Annotated[str | None, Field(description="Optional 2-letter ISO language filter, e.g. 'en', 'ru'")] = None,
    name: Annotated[str | None, Field(description='Optional substring filter for theme name')] = None,
    mine: Annotated[bool | None, Field(description='Filter to themes created by the authenticated user')] = None,
    include_unverified: Annotated[
        bool,
        Field(description='Also include themes not yet verified by admins (always on for mine/favourites)'),
    ] = False,
    favourites: Annotated[bool | None, Field(description="Filter to the authenticated user's favourites")] = None,
    order: Annotated[Literal['id', 'name', 'likes'], Field(description='Sort field')] = 'likes',
    descending: Annotated[bool, Field(description='Sort descending if True')] = True,
    token: Annotated[str | None, Field(description='Optional JWT bearer token (needed for mine/favourites)')] = None,
) -> dict[str, Any]:
    """List existing TAG themes with direct links to open them in the web app."""
    needs_auth = bool(mine or favourites)
    params = {
        'page': page,
        'size': size,
        'language': language.strip().lower() if language else None,
        'name': name.strip() if name else None,
        'mine': str(mine).lower() if mine is not None else None,
        # TAG API: omitted `verified` = verified themes only; `verified=false` = all themes
        # (same as the "show unverified" checkbox in the web app). User's own themes are unverified,
        # so mine/favourites must include them.
        'verified': 'false' if (include_unverified or needs_auth) else None,
        'favourites': str(favourites).lower() if favourites is not None else None,
        'order': order,
        'descending': str(descending).lower(),
    }
    data = await _call('GET', '/themes/', token=token, auth=needs_auth, params=params)
    items = [_format_theme_summary(item) for item in data.get('items', [])]
    return {
        'total': data.get('total', len(items)),
        'page': data.get('page', page),
        'size': data.get('size', size),
        'items': items,
    }


@mcp.tool
async def find_similar_themes(
    topic: Annotated[str, Field(description='Proposed theme name or topic keywords')],
    language: Annotated[str | None, Field(description='Optional 2-letter ISO language filter')] = None,
    limit: Annotated[int, Field(description='Maximum matches to return (1..20)', ge=1, le=20)] = 5,
    token: Annotated[str | None, Field(description='Optional JWT bearer token to include private themes')] = None,
) -> dict[str, Any]:
    """Check existing TAG themes to see if a similar theme already exists before creating a new one.

    `matches` are only lexical hints (shared words / similar spelling). Always also review
    `catalog` (every existing theme: id, name, summary, url) and judge semantic similarity
    yourself: e.g. "racing cars" / "гоночные машины" is covered by "Cars" / "Автомобили",
    even though the words differ. If something similar exists, offer its `url` to the user first.
    """
    query = topic.strip().lower()
    if not query:
        raise ToolError('`topic` must not be empty.')

    all_items = await _fetch_all_themes(language=language, token=token)
    query_tokens = set(query.split())
    scored: list[tuple[float, dict[str, Any]]] = []

    for item in all_items:
        name = str(item.get('name') or '')
        summary = str(item.get('summary') or '')
        haystack = f'{name} {summary}'.lower()
        name_low = name.lower()

        ratio = difflib.SequenceMatcher(None, query, name_low).ratio()
        substring_bonus = 0.5 if (query in haystack or name_low in query) else 0.0
        overlap = len(query_tokens & set(haystack.split())) / max(1, len(query_tokens))
        score = min(1.0, max(ratio, overlap) + substring_bonus)

        if score >= 0.5 or query in haystack:
            entry = _format_theme_summary(item)
            entry['similarity'] = round(score, 3)
            scored.append((score, entry))

    scored.sort(key=lambda pair: (pair[0], pair[1]['likes']), reverse=True)
    matches = [entry for _, entry in scored[:limit]]

    return {
        'query': topic,
        'total_checked': len(all_items),
        'has_similar': len(matches) > 0,
        'matches': matches,
        'catalog': [
            {
                'id': item.get('id'),
                'name': item.get('name'),
                'language': item.get('language'),
                'summary': item.get('summary'),
                'verified': item.get('verified', False),
                'url': _theme_url(item.get('id')),
            }
            for item in all_items
        ],
    }


@mcp.tool
async def get_theme(
    theme_id: Annotated[int, Field(description='Numeric theme ID', ge=1)],
    include_all_words: Annotated[bool, Field(description='Return all words instead of first 30')] = False,
    token: Annotated[str | None, Field(description='Optional JWT bearer token for private themes')] = None,
) -> dict[str, Any]:
    """Fetch full details and direct URL of a TAG theme by ID."""
    data = await _call('GET', f'/themes/{theme_id}', token=token)
    description = data.get('description') or {}
    words = description.get('words') or {}
    word_items = list(words.items())

    return {
        'id': data.get('id'),
        'name': data.get('name'),
        'language': data.get('language'),
        'summary': data.get('summary'),
        'public': data.get('public'),
        'verified': data.get('verified', False),
        'likes': data.get('likes', 0),
        'url': _theme_url(data.get('id')),
        'teams': description.get('teams', []),
        'word_count': len(word_items),
        'words': dict(word_items if include_all_words else word_items[:30]),
        'words_truncated': not include_all_words and len(word_items) > 30,
    }


@mcp.tool
def validate_theme(
    theme_json: Annotated[str | dict[str, Any], Field(description='ThemePayload JSON string or dict')],
    strict_min_words: Annotated[bool, Field(description='Fail if word_count < 100')] = False,
    strict_import: Annotated[
        bool, Field(description='Enforce TAG import rules (>= 30 words with difficulty 1, 10 teams)')
    ] = True,
) -> dict[str, Any]:
    """Validate a TAG theme JSON against TAG's schema and import rules."""
    if isinstance(theme_json, str):
        try:
            parsed = json.loads(theme_json)
        except json.JSONDecodeError as exc:
            return {'valid': False, 'errors': [f'Invalid JSON: {exc}'], 'warnings': [], 'stats': {}}
    elif isinstance(theme_json, dict):
        parsed = theme_json
    else:
        return {'valid': False, 'errors': ['theme_json must be a JSON string or dict.'], 'warnings': [], 'stats': {}}

    return _validate_theme_dict(parsed, strict_min_words=strict_min_words, strict_import=strict_import)


# --- User-scoped tools (require bearer token) ----------------------------


@mcp.tool
async def create_theme(
    name: Annotated[str, Field(description='Theme title')],
    words: Annotated[
        list[str] | dict[str, Any],
        Field(
            description='Unique words, at least 30 of them with difficulty 1: a list (all get difficulty 1), '
            '{word: difficulty 1..5} or {word: {"difficulty": n}}'
        ),
    ],
    teams: Annotated[list[str], Field(description='Exactly 10 unique team names')],
    language: Annotated[str, Field(description="2-letter ISO 639-1 code, e.g. 'ru', 'en'")] = 'ru',
    summary: Annotated[str, Field(description='Short description of the theme')] = '',
    public: Annotated[bool, Field(description='Publish as public theme (default False)')] = False,
    token: Annotated[
        str | None, Field(description='JWT bearer token (optional if sent in header or TAG_AUTH_TOKEN)')
    ] = None,
) -> dict[str, Any]:
    """Create a new theme on the TAG backend on behalf of the authenticated user and return its URL."""
    normalized_words, norm_warnings = _normalize_words(words)
    clean_teams = [t.strip() for t in teams if t.strip()]

    payload: dict[str, Any] = {
        'name': name.strip(),
        'summary': summary.strip(),
        'language': language.strip().lower(),
        'public': public,
        'description': {
            'words': normalized_words,
            'teams': clean_teams,
        },
    }

    validation = _validate_theme_dict(payload, strict_import=True)
    if not validation['valid']:
        raise ToolError(f'Invalid theme payload: {"; ".join(validation["errors"])}')

    created = await _call('POST', '/themes/', token=token, auth=True, json_body=payload)
    theme_id = created.get('id')
    return {
        'created': True,
        'id': theme_id,
        'name': created.get('name'),
        'public': created.get('public'),
        'url': _theme_url(theme_id),
        'warnings': norm_warnings + validation['warnings'],
        'stats': validation['stats'],
    }


@mcp.tool
async def import_theme_json(
    theme_json: Annotated[str | dict[str, Any] | None, Field(description='ThemePayload JSON string or object')] = None,
    file_path: Annotated[str | None, Field(description='Path to a .json theme file')] = None,
    public: Annotated[bool, Field(description='Make imported theme public')] = False,
    token: Annotated[
        str | None, Field(description='JWT bearer token (optional if sent in header or TAG_AUTH_TOKEN)')
    ] = None,
) -> dict[str, Any]:
    """Import a theme in TAG JSON format directly to the authenticated user's account and return its URL."""
    if theme_json is None and not file_path:
        raise ToolError('Provide either `theme_json` or `file_path`.')

    if file_path:
        if os.environ.get('MCP_TRANSPORT', 'stdio') != 'stdio':
            # Over HTTP the server may be remote/shared: never read its filesystem on a client's request.
            raise ToolError('`file_path` is only supported with the stdio transport; pass `theme_json` instead.')
        path_obj = Path(file_path).expanduser().resolve()
        if path_obj.suffix.lower() != '.json':
            raise ToolError(f'Only .json files can be imported (got: {path_obj.name}).')
        if not path_obj.is_file():
            raise ToolError(f'File not found: {path_obj}')
        try:
            raw_data = json.loads(path_obj.read_text(encoding='utf-8'))
        except json.JSONDecodeError as exc:
            raise ToolError(f'Invalid JSON in file: {exc}') from exc
    elif isinstance(theme_json, str):
        try:
            raw_data = json.loads(theme_json)
        except json.JSONDecodeError as exc:
            raise ToolError(f'Invalid JSON string: {exc}') from exc
    elif isinstance(theme_json, dict):
        raw_data = theme_json
    else:
        raise ToolError('`theme_json` must be a JSON string or dict.')

    validation = _validate_theme_dict(raw_data, strict_import=True)
    if not validation['valid']:
        raise ToolError(f'Invalid theme JSON: {"; ".join(validation["errors"])}')

    description = raw_data['description']
    normalized_words, norm_warnings = _normalize_words(description['words'])
    payload: dict[str, Any] = {
        'name': str(raw_data['name']).strip(),
        'summary': str(raw_data.get('summary') or '').strip(),
        'language': str(raw_data['language']).strip().lower(),
        'public': public,
        'description': {
            'words': normalized_words,
            'teams': [str(t).strip() for t in description['teams']],
        },
    }

    created = await _call('POST', '/themes/', token=token, auth=True, json_body=payload)
    theme_id = created.get('id')
    return {
        'imported': True,
        'id': theme_id,
        'name': created.get('name'),
        'public': created.get('public'),
        'url': _theme_url(theme_id),
        'warnings': norm_warnings + validation['warnings'],
        'stats': validation['stats'],
    }


@mcp.tool
async def update_theme(
    theme_id: Annotated[int, Field(description='Numeric theme ID to update', ge=1)],
    words: Annotated[
        list[str] | dict[str, Any] | None,
        Field(description='New full word set (>= 30 with difficulty 1). Omit to keep the current words.'),
    ] = None,
    teams: Annotated[
        list[str] | None,
        Field(description='New 10 unique team names. Omit to keep the current teams.'),
    ] = None,
    summary: Annotated[str | None, Field(description='Optional updated summary')] = None,
    token: Annotated[
        str | None, Field(description='JWT bearer token (optional if sent in header or TAG_AUTH_TOKEN)')
    ] = None,
) -> dict[str, Any]:
    """Update an existing theme's words, teams, or summary on behalf of its owner.

    Only pass what changes: omitted `words` / `teams` are kept from the current theme.
    The TAG API does not support renaming a theme.
    """
    if words is None and teams is None and summary is None:
        raise ToolError('Nothing to update: pass at least one of `words`, `teams`, `summary`.')

    norm_warnings: list[str] = []
    current: dict[str, Any] = {}
    if words is None or teams is None:
        current = (await _call('GET', f'/themes/{theme_id}', token=token, auth=True)).get('description') or {}

    if words is None:
        normalized_words = current.get('words') or {}
    else:
        normalized_words, norm_warnings = _normalize_words(words)
    clean_teams = [t.strip() for t in (teams if teams is not None else current.get('teams') or []) if t.strip()]

    check_payload = {
        'name': 'placeholder',
        'language': 'en',
        'description': {'words': normalized_words, 'teams': clean_teams},
    }
    validation = _validate_theme_dict(check_payload, strict_import=True)
    if not validation['valid']:
        raise ToolError(f'Invalid theme update: {"; ".join(validation["errors"])}')

    body: dict[str, Any] = {
        'description': {
            'words': normalized_words,
            'teams': clean_teams,
        }
    }
    if summary is not None:
        body['summary'] = summary.strip()

    updated = await _call('PUT', f'/themes/{theme_id}', token=token, auth=True, json_body=body)
    return {
        'updated': True,
        'id': updated.get('id', theme_id),
        'name': updated.get('name'),
        'url': _theme_url(updated.get('id', theme_id)),
        'warnings': norm_warnings + validation['warnings'],
        'stats': validation['stats'],
    }


@mcp.tool
async def patch_theme_visibility(
    theme_id: Annotated[int, Field(description='Numeric theme ID', ge=1)],
    public: Annotated[bool, Field(description='True to make public, False to make private')],
    token: Annotated[
        str | None, Field(description='JWT bearer token (optional if sent in header or TAG_AUTH_TOKEN)')
    ] = None,
) -> dict[str, Any]:
    """Toggle a theme's public/private visibility on behalf of its owner."""
    updated = await _call('PATCH', f'/themes/{theme_id}', token=token, auth=True, json_body={'public': public})
    return {
        'id': updated.get('id', theme_id),
        'name': updated.get('name'),
        'public': updated.get('public'),
        'url': _theme_url(updated.get('id', theme_id)),
    }


@mcp.tool
async def set_theme_cover(
    theme_id: Annotated[int, Field(description='Numeric theme ID', ge=1)],
    file_path: Annotated[
        str, Field(description="Path to a .jpg, .png or .webp image on the user's computer (up to 5 MB)")
    ],
    token: Annotated[
        str | None, Field(description='JWT bearer token (optional if sent in header or TAG_AUTH_TOKEN)')
    ] = None,
) -> dict[str, Any]:
    """Upload an image file as a theme's cover on behalf of its owner, replacing the current cover.

    The TAG API center-crops the image to 16:9 and resizes it to 640x360. An image attached to the chat
    is not available to this tool: ask the user for the path of the image file.
    """
    if os.environ.get('MCP_TRANSPORT', 'stdio') != 'stdio':
        # Over HTTP the server may be remote/shared: never read its filesystem on a client's request.
        raise ToolError('`set_theme_cover` is only supported with the stdio transport.')

    path_obj = Path(file_path).expanduser().resolve()
    mime_type = COVER_MIME_TYPES.get(path_obj.suffix.lower())
    if mime_type is None:
        raise ToolError(f'Unsupported image type: {path_obj.name}. Use one of: {", ".join(COVER_MIME_TYPES)}.')
    if not path_obj.is_file():
        raise ToolError(f'File not found: {path_obj}')
    try:
        if path_obj.stat().st_size > COVER_MAX_BYTES:
            raise ToolError('Image is too large: the TAG API accepts up to 5 MB.')
        content = path_obj.read_bytes()
    except OSError as exc:
        raise ToolError(f'Could not read {path_obj}: {exc}') from exc

    updated = await _call(
        'PUT',
        f'/themes/{theme_id}/cover-image',
        token=token,
        auth=True,
        files={'file': (f'cover{path_obj.suffix.lower()}', content, mime_type)},
    )
    return {
        'updated': True,
        'id': updated.get('id', theme_id),
        'name': updated.get('name'),
        'cover_image_url': updated.get('cover_image_url'),
        'url': _theme_url(updated.get('id', theme_id)),
    }


def main() -> None:
    """Entry point supporting stdio (default) and streamable-http transports."""
    transport = os.environ.get('MCP_TRANSPORT', 'stdio')
    if transport == 'stdio':
        mcp.run(transport='stdio')
    else:
        host = os.environ.get('MCP_HOST', '127.0.0.1')
        port = int(os.environ.get('MCP_PORT', '8001'))
        path = os.environ.get('MCP_PATH', '/mcp_server')
        mcp.run(transport=transport, host=host, port=port, path=path)


if __name__ == '__main__':
    main()

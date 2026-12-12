"""Local unit and stdio MCP protocol tests for the TAG FastMCP server."""

import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastmcp.exceptions import ToolError
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from src.mcp_server import server

TEAMS = [f'Team {i}' for i in range(1, 11)]
WORDS = {f'word_{i}': {'difficulty': 1 if i <= 30 else 3} for i in range(1, 35)}  # 30 easy + 4 medium


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Keep tests independent of the developer's real token and transport."""
    monkeypatch.delenv('TAG_AUTH_TOKEN', raising=False)
    monkeypatch.delenv('MCP_TRANSPORT', raising=False)


@pytest.fixture
def mock_call(monkeypatch):
    mock = AsyncMock()
    monkeypatch.setattr(server, '_call', mock)
    return mock


@pytest.fixture
def mock_api(monkeypatch):
    """Route the server's HTTP requests to a handler function instead of the network."""
    real_client = httpx.AsyncClient

    def install(handler):
        monkeypatch.setattr(
            server.httpx,
            'AsyncClient',
            lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
        )

    return install


def test_validate_theme_rejects_small_theme():
    res = server.validate_theme(
        {
            'name': 'Small',
            'language': 'en',
            'description': {'words': ['one', 'two'], 'teams': ['A', 'B']},
        }
    )

    assert not res['valid']
    assert len(res['errors']) >= 2


def test_validate_theme_accepts_valid_theme():
    res = server.validate_theme(
        {
            'name': 'Firearms',
            'language': 'ru',
            'description': {
                'words': WORDS,
                'teams': TEAMS,
            },
        }
    )

    assert res['valid']
    assert res['stats']['word_count'] == 34
    assert res['stats']['team_count'] == 10


def test_validate_theme_requires_30_easy_words():
    words = {f'word_{i}': {'difficulty': 1 if i < 30 else 2} for i in range(1, 101)}  # 100 words, only 29 easy

    res = server.validate_theme({'name': 'Hard', 'language': 'en', 'description': {'words': words, 'teams': TEAMS}})

    assert res['errors'] == ['Theme has 29 words with difficulty 1; TAG requires at least 30.']


def test_bearer_requires_token():
    with pytest.raises(ToolError, match='Authentication required'):
        server._bearer(None)


def test_bearer_resolution_order(monkeypatch):
    monkeypatch.setenv('TAG_AUTH_TOKEN', 'env-jwt-token')

    assert server._bearer(None) == 'env-jwt-token'
    assert server._bearer('explicit-jwt') == 'explicit-jwt'


@pytest.mark.asyncio
async def test_create_theme(mock_call):
    mock_call.return_value = {'id': 101, 'name': 'Firearms', 'public': False}

    res = await server.create_theme(
        name='Firearms',
        words={word: info['difficulty'] for word, info in WORDS.items()},
        teams=TEAMS,
        language='ru',
        token='user-jwt',
    )

    assert res['created']
    assert res['id'] == 101
    assert res['url'] == 'https://blueflyingpanda.github.io/TAG/theme/101/'
    mock_call.assert_awaited_once()


@pytest.mark.asyncio
async def test_import_theme_json(mock_call):
    mock_call.return_value = {'id': 101, 'name': 'Firearms Imported', 'public': False}

    res = await server.import_theme_json(
        theme_json={
            'name': 'Firearms Imported',
            'language': 'ru',
            'description': {
                'words': WORDS,
                'teams': TEAMS,
            },
        },
        token='user-jwt',
    )

    assert res['imported']
    assert res['url'] == 'https://blueflyingpanda.github.io/TAG/theme/101/'
    mock_call.assert_awaited_once()


@pytest.mark.asyncio
async def test_import_file_path_must_be_json():
    with pytest.raises(ToolError, match=r'\.json'):
        await server.import_theme_json(file_path=__file__, token='jwt')


@pytest.mark.asyncio
async def test_import_file_path_is_stdio_only(monkeypatch):
    monkeypatch.setenv('MCP_TRANSPORT', 'streamable-http')

    with pytest.raises(ToolError, match='stdio'):
        await server.import_theme_json(file_path='/tmp/theme.json', token='jwt')


@pytest.mark.asyncio
async def test_find_similar_returns_catalog_for_semantic_check(monkeypatch):
    themes = [
        {'id': 6, 'name': 'Автомобили', 'language': 'ru', 'summary': 'Марки, модели, автоспорт', 'likes': 1},
        {'id': 8, 'name': 'Путешествия', 'language': 'ru', 'summary': 'Страны, города', 'likes': 1},
    ]
    monkeypatch.setattr(server, '_fetch_all_themes', AsyncMock(return_value=themes))

    res = await server.find_similar_themes(topic='гоночные машины')

    assert res['total_checked'] == 2
    catalog = {item['name']: item for item in res['catalog']}
    assert catalog['Автомобили']['url'] == 'https://blueflyingpanda.github.io/TAG/theme/6/'


@pytest.mark.asyncio
async def test_expired_token_is_dropped_only_for_public_calls(monkeypatch, mock_api):
    seen_auth: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get('authorization')
        seen_auth.append(auth)
        if auth:
            return httpx.Response(401, json={'detail': 'AUTH_ERROR: Invalid or expired token'})
        return httpx.Response(200, json={'items': [], 'total': 0, 'page': 1, 'size': 20})

    mock_api(handler)
    monkeypatch.setenv('TAG_AUTH_TOKEN', 'expired-jwt')

    res = await server.list_themes()
    assert res['total'] == 0
    assert seen_auth == ['Bearer expired-jwt', None]

    # Auth-required calls must not silently drop the token: they fail with a clear hint.
    with pytest.raises(ToolError, match='expired'):
        await server.list_themes(mine=True)


def test_normalize_words_dedupes_case_insensitively():
    words, warnings = server._normalize_words({'Ferrari': 2, 'ferrari': {'difficulty': 3}, 'Pit stop': 4})

    assert words == {'Ferrari': {'difficulty': 2}, 'Pit stop': {'difficulty': 4}}
    assert len(warnings) == 1


@pytest.mark.asyncio
async def test_update_theme_keeps_current_words_and_teams(mock_call):
    current = {'words': WORDS, 'teams': TEAMS}
    mock_call.side_effect = [{'id': 7, 'description': current}, {'id': 7, 'name': 'Гонки'}]

    res = await server.update_theme(theme_id=7, summary='Автоспорт', token='jwt')

    assert res['updated']
    body = mock_call.await_args.kwargs['json_body']
    assert body == {'description': current, 'summary': 'Автоспорт'}


@pytest.mark.asyncio
async def test_update_theme_requires_changes():
    with pytest.raises(ToolError, match='Nothing to update'):
        await server.update_theme(theme_id=7, token='jwt')


@pytest.mark.asyncio
async def test_set_theme_cover_uploads_image(mock_api, tmp_path):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={'id': 7, 'name': 'Гонки', 'cover_image_url': '/media/covers/x.webp'})

    mock_api(handler)
    image = tmp_path / 'Обложка.PNG'
    image.write_bytes(b'image-bytes')

    res = await server.set_theme_cover(theme_id=7, file_path=str(image), token='jwt')

    assert res['cover_image_url'] == '/media/covers/x.webp'
    assert res['url'] == 'https://blueflyingpanda.github.io/TAG/theme/7/'
    request = requests[0]
    assert (request.method, request.url.path) == ('PUT', '/themes/7/cover-image')
    assert request.headers['authorization'] == 'Bearer jwt'
    assert request.headers['content-type'].startswith('multipart/form-data')
    assert b'name="file"; filename="cover.png"' in request.content
    assert b'image-bytes' in request.content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('file_name', 'size', 'message'),
    [
        ('notes.txt', 1, 'Unsupported image type'),
        ('missing.png', None, 'File not found'),
        ('big.jpg', server.COVER_MAX_BYTES + 1, 'too large'),
    ],
)
async def test_set_theme_cover_rejects_bad_files(mock_call, tmp_path, file_name, size, message):
    path = tmp_path / file_name
    if size is not None:
        path.write_bytes(b'0' * size)

    with pytest.raises(ToolError, match=message):
        await server.set_theme_cover(theme_id=7, file_path=str(path), token='jwt')

    mock_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_set_theme_cover_is_stdio_only(monkeypatch, mock_call):
    monkeypatch.setenv('MCP_TRANSPORT', 'streamable-http')

    with pytest.raises(ToolError, match='stdio'):
        await server.set_theme_cover(theme_id=7, file_path='/tmp/cover.png', token='jwt')

    mock_call.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('kwargs', 'expected_verified'),
    [
        ({}, None),
        ({'mine': True, 'token': 'jwt'}, 'false'),
        ({'include_unverified': True}, 'false'),
    ],
)
async def test_list_themes_verified_filter(mock_call, kwargs, expected_verified):
    mock_call.return_value = {'items': [], 'total': 0, 'page': 1, 'size': 20}

    await server.list_themes(**kwargs)

    assert mock_call.await_args.kwargs['params']['verified'] == expected_verified


@pytest.mark.asyncio
async def test_stdio_mcp_protocol():
    params = StdioServerParameters(command=sys.executable, args=[str(Path(server.__file__))])

    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()

        tools = await session.list_tools()
        assert {tool.name for tool in tools.tools} == {
            'list_themes',
            'find_similar_themes',
            'get_theme',
            'validate_theme',
            'create_theme',
            'import_theme_json',
            'update_theme',
            'patch_theme_visibility',
            'set_theme_cover',
        }

        resources = await session.list_resources()
        assert 'tag://rules' in {str(resource.uri) for resource in resources.resources}

        prompts = await session.list_prompts()
        assert 'delegate_theme_creation' in {prompt.name for prompt in prompts.prompts}

        res = await session.call_tool(
            'validate_theme',
            {
                'theme_json': {
                    'name': 'Test',
                    'language': 'en',
                    'description': {'words': [f'w{i}' for i in range(30)], 'teams': TEAMS},
                }
            },
        )
        assert json.loads(res.content[0].text)['valid']

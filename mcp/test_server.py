"""Local unit and stdio MCP protocol tests for the TAG FastMCP server."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastmcp.exceptions import ToolError
from mcp.client.stdio import stdio_client

from mcp import ClientSession, StdioServerParameters

MCP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MCP_DIR))

import server


class TagFastMcpTests(unittest.TestCase):
    """Unit and protocol tests for theme discovery, validation, and user-delegated creation."""

    def test_validate_theme_rules(self) -> None:
        too_small = {
            'name': 'Small',
            'language': 'en',
            'description': {'words': ['one', 'two'], 'teams': ['A', 'B']},
        }
        res_bad = server.validate_theme(too_small, strict_import=True)
        self.assertFalse(res_bad['valid'])
        self.assertGreaterEqual(len(res_bad['errors']), 2)

        valid_theme = {
            'name': 'Firearms',
            'language': 'ru',
            'description': {
                'words': {f'word_{i}': {'difficulty': (i % 5) + 1} for i in range(1, 35)},
                'teams': [f'Team {i}' for i in range(1, 11)],
            },
        }
        res_ok = server.validate_theme(valid_theme, strict_import=True)
        self.assertTrue(res_ok['valid'])
        self.assertEqual(res_ok['stats']['word_count'], 34)
        self.assertEqual(res_ok['stats']['team_count'], 10)

    def test_bearer_resolution_and_auth_required(self) -> None:
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(ToolError):
            server._bearer(None)

        with patch.dict(os.environ, {'TAG_AUTH_TOKEN': 'env-jwt-token'}, clear=False):
            self.assertEqual(server._bearer(None), 'env-jwt-token')
            self.assertEqual(server._bearer('explicit-jwt'), 'explicit-jwt')

    def test_create_and_import_theme_with_mocked_api(self) -> None:
        async def run_flow() -> None:
            words = {f'term_{i}': (i % 5) + 1 for i in range(1, 32)}
            teams = [f'Squad {i}' for i in range(1, 11)]

            with patch.object(
                server,
                '_call',
                new=AsyncMock(return_value={'id': 101, 'name': 'Firearms', 'public': False}),
            ) as mock_call:
                res = await server.create_theme(
                    name='Firearms',
                    words=words,
                    teams=teams,
                    language='ru',
                    token='user-jwt',
                )
                self.assertTrue(res['created'])
                self.assertEqual(res['id'], 101)
                self.assertEqual(res['url'], 'https://blueflyingpanda.github.io/TAG/theme/101/')
                mock_call.assert_awaited_once()

                res_import = await server.import_theme_json(
                    theme_json={
                        'name': 'Firearms Imported',
                        'language': 'ru',
                        'description': {
                            'words': {k: {'difficulty': v} for k, v in words.items()},
                            'teams': teams,
                        },
                    },
                    token='user-jwt',
                )
                self.assertTrue(res_import['imported'])
                self.assertEqual(res_import['url'], 'https://blueflyingpanda.github.io/TAG/theme/101/')

        asyncio.run(run_flow())

    def test_find_similar_returns_catalog_for_semantic_check(self) -> None:
        themes = [
            {'id': 6, 'name': 'Автомобили', 'language': 'ru', 'summary': 'Марки, модели, автоспорт', 'likes': 1},
            {'id': 8, 'name': 'Путешествия', 'language': 'ru', 'summary': 'Страны, города', 'likes': 1},
        ]
        with patch.object(server, '_fetch_all_themes', new=AsyncMock(return_value=themes)):
            res = asyncio.run(server.find_similar_themes(topic='гоночные машины'))
        self.assertEqual(res['total_checked'], 2)
        catalog = {c['name']: c for c in res['catalog']}
        self.assertIn('Автомобили', catalog)
        self.assertEqual(catalog['Автомобили']['url'], 'https://blueflyingpanda.github.io/TAG/theme/6/')

    def test_public_call_retries_without_expired_token(self) -> None:
        seen_auth: list[str | None] = []

        def handler(request: httpx.Request) -> httpx.Response:
            auth = request.headers.get('authorization')
            seen_auth.append(auth)
            if auth:
                return httpx.Response(401, json={'detail': 'AUTH_ERROR: Invalid or expired token'})
            return httpx.Response(200, json={'items': [], 'total': 0, 'page': 1, 'size': 20})

        real_client = httpx.AsyncClient

        def fake_client(**kwargs):
            return real_client(transport=httpx.MockTransport(handler), **kwargs)

        with (
            patch.dict(os.environ, {'TAG_AUTH_TOKEN': 'expired-jwt'}),
            patch.object(server.httpx, 'AsyncClient', side_effect=fake_client),
        ):
            res = asyncio.run(server.list_themes())
            self.assertEqual(res['total'], 0)
            self.assertEqual(seen_auth, ['Bearer expired-jwt', None])

            # Auth-required calls must not silently drop the token: they fail with a clear hint.
            with self.assertRaises(ToolError) as ctx:
                asyncio.run(server.list_themes(mine=True))
            self.assertIn('expired', str(ctx.exception))

    def test_normalize_words_dedupes_case_insensitively(self) -> None:
        words, warnings = server._normalize_words({'Ferrari': 2, 'ferrari': {'difficulty': 3}, 'Pit stop': 4})
        self.assertEqual(words, {'Ferrari': {'difficulty': 2}, 'Pit stop': {'difficulty': 4}})
        self.assertEqual(len(warnings), 1)

    def test_update_theme_keeps_current_words_and_teams(self) -> None:
        current_words = {f'w{i}': {'difficulty': (i % 5) + 1} for i in range(40)}
        current_teams = [f'T{i}' for i in range(10)]

        async def fake_call(method, path, **kwargs):
            if method == 'GET':
                return {'id': 7, 'description': {'words': current_words, 'teams': current_teams}}
            return {'id': 7, 'name': kwargs['json_body'].get('name')}

        with patch.object(server, '_call', new=AsyncMock(side_effect=fake_call)) as mock_call:
            res = asyncio.run(server.update_theme(theme_id=7, name='Гонки', token='jwt'))
        self.assertTrue(res['updated'])
        put_body = mock_call.await_args_list[-1].kwargs['json_body']
        self.assertEqual(put_body['name'], 'Гонки')
        self.assertEqual(put_body['description']['words'], current_words)
        self.assertEqual(put_body['description']['teams'], current_teams)

        with self.assertRaises(ToolError):
            asyncio.run(server.update_theme(theme_id=7, token='jwt'))

    def test_import_file_path_restrictions(self) -> None:
        with self.assertRaises(ToolError) as ctx:
            asyncio.run(server.import_theme_json(file_path=__file__, token='jwt'))
        self.assertIn('.json', str(ctx.exception))

        with patch.dict(os.environ, {'MCP_TRANSPORT': 'streamable-http'}):
            with self.assertRaises(ToolError) as ctx:
                asyncio.run(server.import_theme_json(file_path='/tmp/theme.json', token='jwt'))
            self.assertIn('stdio', str(ctx.exception))

    def test_list_themes_includes_unverified_for_own_themes(self) -> None:
        page = {'items': [], 'total': 0, 'page': 1, 'size': 20}
        with patch.object(server, '_call', new=AsyncMock(return_value=page)) as mock_call:
            asyncio.run(server.list_themes())
            self.assertIsNone(mock_call.await_args.kwargs['params']['verified'])
            asyncio.run(server.list_themes(mine=True, token='jwt'))
            self.assertEqual(mock_call.await_args.kwargs['params']['verified'], 'false')
            asyncio.run(server.list_themes(include_unverified=True))
            self.assertEqual(mock_call.await_args.kwargs['params']['verified'], 'false')

    def test_stdio_mcp_protocol_handshake(self) -> None:
        async def run_client() -> None:
            params = StdioServerParameters(
                command=sys.executable,
                args=[str(MCP_DIR / 'server.py')],
            )
            async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
                await session.initialize()
                tools_resp = await session.list_tools()
                tool_names = {t.name for t in tools_resp.tools}
                expected = {
                    'list_themes',
                    'find_similar_themes',
                    'get_theme',
                    'validate_theme',
                    'create_theme',
                    'import_theme_json',
                    'update_theme',
                    'patch_theme_visibility',
                }
                self.assertEqual(tool_names, expected)

                resources_resp = await session.list_resources()
                uris = {str(r.uri) for r in resources_resp.resources}
                self.assertIn('tag://rules', uris)

                prompts_resp = await session.list_prompts()
                prompt_names = {p.name for p in prompts_resp.prompts}
                self.assertIn('delegate_theme_creation', prompt_names)

                res = await session.call_tool(
                    'validate_theme',
                    {
                        'theme_json': {
                            'name': 'Test',
                            'language': 'en',
                            'description': {
                                'words': [f'w{i}' for i in range(30)],
                                'teams': [f'T{i}' for i in range(10)],
                            },
                        }
                    },
                )
                payload = json.loads(res.content[0].text)
                self.assertTrue(payload['valid'])

        asyncio.run(run_client())


if __name__ == '__main__':
    unittest.main(verbosity=2)

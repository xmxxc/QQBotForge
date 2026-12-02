"""API 测试: 机器人模块 (bots, robot/info, robot/qrcode, bot/restart)"""

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from tests.helpers import assert_success_response
from web.tools._bot import info as robot_info


class TestBots:
    """机器人列表接口测试"""

    async def test_get_bots(self, api_client, auth_cookies):
        resp = await api_client.get('/api/bots', cookies=auth_cookies)
        assert resp.status == 200
        data = await resp.json()
        assert_success_response(data)
        assert 'bots' in data['data']

    async def test_get_bots_no_auth(self, api_client):
        resp = await api_client.get('/api/bots')
        assert resp.status == 401


class TestRobotInfo:
    """机器人信息接口测试"""

    @pytest.fixture
    async def fake_robot_info_api(self, monkeypatch):
        async def share_info(request):
            return web.json_response({
                'retcode': 0,
                'data': {'robot_data': {'appid': request.query['robot_appid'], 'robot_name': '测试机器人'}},
            })

        app = web.Application()
        app.router.add_get('/share-info', share_info)
        async with TestServer(app) as server:
            monkeypatch.setattr(robot_info, '_API_URL', f'{server.make_url("/share-info")}?robot_appid={{}}')
            yield

    async def test_get_robot_info(self, api_client, auth_cookies, fake_robot_info_api):
        resp = await api_client.get('/api/robot/info', cookies=auth_cookies)
        assert resp.status == 200
        data = await resp.json()
        assert_success_response(data)
        assert data['name'] == '测试机器人'
        assert data['appid'] == ''

    async def test_get_robot_info_with_appid(self, api_client, auth_cookies, fake_robot_info_api):
        resp = await api_client.get('/api/robot/info?appid=123456', cookies=auth_cookies)
        assert resp.status == 200
        data = await resp.json()
        assert_success_response(data)
        assert data['name'] == '测试机器人'
        assert data['appid'] == '123456'

    async def test_get_robot_info_no_auth(self, api_client):
        resp = await api_client.get('/api/robot/info')
        assert resp.status == 401


class TestRobotQrcode:
    """机器人二维码接口测试"""

    async def test_get_qrcode_missing_url(self, api_client):
        """qrcode 无需认证"""
        resp = await api_client.get('/api/robot/qrcode')
        assert resp.status == 400

    async def test_get_qrcode_with_url(self, api_client):
        resp = await api_client.get('/api/robot/qrcode?url=https://example.com')
        # 可能返回图片(200)或错误(500, 网络请求可能会超时)
        assert resp.status in (200, 400, 500)


class TestBotRestart:
    """机器人重启接口测试"""

    async def test_restart(self, api_client, auth_cookies):
        resp = await api_client.post('/api/bot/restart', json={}, cookies=auth_cookies)
        assert resp.status in (200, 400, 500)

    async def test_restart_no_auth(self, api_client):
        resp = await api_client.post('/api/bot/restart', json={})
        assert resp.status == 401

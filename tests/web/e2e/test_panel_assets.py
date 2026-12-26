"""通过实际面板路由核对原始 JS、CSS 和协商缓存。"""

from pathlib import Path

import pytest


async def test_panel_asset_urls(e2e_client, dist_dir):
    from web.setup import _missing_dist_assets

    assert not _missing_dist_assets(dist_dir)
    assert not list(Path(dist_dir).rglob('*.gz'))
    response = await e2e_client.get('/web/messages')
    assert response.headers['Cache-Control'] == 'no-store'
    html = await response.read()
    script = b'<script defer src="/web/connection-status.js"></script>\n'
    assert html.count(script) == 1
    assert html.replace(script, b'') == (Path(dist_dir) / 'index.html').read_bytes()
    response = await e2e_client.get('/web/connection-status.js')
    assert response.content_type == 'text/javascript'
    assert await response.read() == (Path(dist_dir).parent / 'connection-status.js').read_bytes()
    for asset in ('Update.js', 'Update.css'):
        response = await e2e_client.get('/web/assets/' + asset)
        assert await response.read() == (Path(dist_dir).parent / 'forge' / asset).read_bytes()
    missing = await e2e_client.get('/web/assets/missing.js')
    assert missing.status == 404


@pytest.mark.parametrize('asset', [
    'vendor.js', 'naive-ui.js', 'charts.js', 'OpenAPI.js', 'OpenAPI.css', 'messageLatex.js', 'messageTikz.worker.js',
    'database-ui.js', 'markdown.js', 'openapi-tools.js', 'Messages.js', 'Plugins.js', 'Plugins.css', 'index.js',
])
async def test_panel_assets_served_directly(e2e_client, dist_dir, asset):
    original = (Path(dist_dir) / 'assets' / asset).read_bytes()
    url = '/web/assets/' + asset
    headers = {'Accept-Encoding': 'br, GZip, deflate'}
    response = await e2e_client.get(url, headers=headers, auto_decompress=False)
    assert response.status == 200
    assert response.content_type == ('text/css' if asset.endswith('.css') else 'application/javascript')
    assert 'Content-Encoding' not in response.headers
    assert 'no-cache' in response.headers['Cache-Control']
    assert await response.read() == original

    headers['If-None-Match'] = response.headers['ETag']
    cached = await e2e_client.get(url, headers=headers)
    assert cached.status == 304

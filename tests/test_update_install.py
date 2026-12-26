import io
import json
import os
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core.module.manager import ModuleManager
from core.plugin.manager import PluginManager
from web.tools._market import install
from web.tools._plugin_mgr import module
from web.tools._zipsafe import extension_install_lock


def archive(entries):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as zip_file:
        for name, data in entries.items():
            zip_file.writestr(name, data)
    return stream.getvalue()


async def test_module_upload_with_only_python_uses_runtime_discovery(tmp_path, monkeypatch):
    monkeypatch.setattr(module, 'modules_dir', lambda: str(tmp_path))
    monkeypatch.setattr(module, 'get_mm', lambda: None)
    content = archive({'wrapper/main.py': '__module_meta__ = {"version": "2.3.0"}\ndef setup(ctx): pass\n'})
    field = SimpleNamespace(name='file', filename='addon.zip', read_chunk=AsyncMock(side_effect=[content, b'']))
    request = SimpleNamespace(multipart=AsyncMock(return_value=SimpleNamespace(next=AsyncMock(return_value=field))))
    response = await module.handle_module_upload(request)
    assert response.status == 200 and json.loads(response.text)['success']
    manager = ModuleManager(str(tmp_path))
    assert manager.discover_module('addon').version == '2.3.0'


async def test_market_restores_running_module_after_failed_activation(tmp_path, monkeypatch):
    root = tmp_path / 'modules'
    old = root / 'addon'
    old.mkdir(parents=True)
    (old / 'main.py').write_text('from .helper import value\ndef setup(ctx): return value\n')
    (old / 'helper.py').write_text('value = "original"')
    manager = ModuleManager(str(root))
    monkeypatch.setattr('core.module.manager._install_deps', AsyncMock(return_value=True))
    assert manager.discover_module('addon')
    assert await manager.enable('addon')
    try:
        content = archive({
            'repo-main/modules/addon/main.py': 'from .helper import value\ndef setup(ctx): raise RuntimeError(value)\n',
            'repo-main/modules/addon/helper.py': 'value = "failed replacement"',
        })
        async def download(*args):
            assert manager.get('addon') == 'original'
            return content

        monkeypatch.setattr(install, '_download_repo_zip', download)
        monkeypatch.setattr(install, 'get_app', lambda: SimpleNamespace(module_manager=manager))
        monkeypatch.setattr(install, '_modules_dir', lambda: str(root))
        result = await install._install_module('https://github.com/example/test', 'addon')
        assert not result['success']
        assert manager.get('addon') == 'original'
        assert manager.is_module_enabled_persist('addon')
        assert (old / 'helper.py').read_text() == 'value = "original"'
        assert not list(root.glob('__update-*'))
    finally:
        await manager.shutdown()


async def test_single_plugin_load_hook_failure_restores_code_and_dependencies(tmp_path, monkeypatch):
    target = tmp_path / 'plugins' / 'alone'
    target.mkdir(parents=True)
    original = 'value = "original"\n'
    (target / 'sample.py').write_text(original)
    (target / 'sample_requirements.txt').write_text('old')
    (target / 'other.py').write_text('other = True')
    pm = PluginManager(str(target.parent))
    monkeypatch.setattr('core.plugin._loader._install_deps', AsyncMock(return_value=True))
    monkeypatch.setattr(install, 'get_app', lambda: SimpleNamespace(plugin_manager=pm))
    await pm.reload('alone')
    try:
        payload = {
            'sample.py': b'from core.plugin.decorators import on_load\n@on_load\ndef start(): raise RuntimeError("setup failed")\n',
            'sample_requirements.txt': b'new',
        }
        with pytest.raises(RuntimeError, match='setup failed'):
            await install._install_single_files(target, payload)
        assert (target / 'sample.py').read_text() == original
        assert (target / 'sample_requirements.txt').read_text() == 'old'
        assert (target / 'other.py').is_file() and pm.plugins['alone'].enabled
    finally:
        await pm.unload('alone')


async def test_failed_market_replacement_preserves_plugin_disable_state(tmp_path, monkeypatch):
    target = tmp_path / 'plugins' / 'addon'
    target.mkdir(parents=True)
    (target / 'main.py').write_text('old = True')
    pm = PluginManager(str(target.parent))
    monkeypatch.setattr('core.plugin._loader._install_deps', AsyncMock(return_value=True))
    monkeypatch.setattr(install, 'get_app', lambda: SimpleNamespace(plugin_manager=pm))
    await pm.reload('addon')
    pm.disable_plugin('addon')
    rename = os.rename

    def deny_new(source, dest):
        if str(dest) == str(target / 'main.py') and '__update-old-' not in str(source):
            raise PermissionError('write denied')
        return rename(source, dest)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(os, 'rename', deny_new)
            with pytest.raises(PermissionError, match='write denied'):
                await install._install_single_files(target, {'main.py': b'new = True'})
        assert not pm.plugins['addon'].enabled
        assert pm.is_plugin_disabled('addon') and (target / 'main.py').read_text() == 'old = True'
    finally:
        await pm.unload('addon')


async def test_module_enable_file_failure_reverts_new_install(tmp_path, monkeypatch):
    root = tmp_path / 'modules'
    target = root / 'addon'
    manager = ModuleManager(str(root))
    assert manager.set_module_enabled_persist('other', True)
    monkeypatch.setattr('core.module.manager._install_deps', AsyncMock(return_value=True))
    monkeypatch.setattr(install, 'get_app', lambda: SimpleNamespace(module_manager=manager))
    monkeypatch.setattr(install, '_modules_dir', lambda: str(root))
    monkeypatch.setattr(install, '_download_repo_zip', AsyncMock(return_value=archive({'repo-main/modules/addon/main.py': 'version = 2'})))
    replace = os.replace

    def fail_persist(source, dest):
        if str(dest).endswith('modules_enabled.json'):
            raise PermissionError('state file locked')
        return replace(source, dest)

    monkeypatch.setattr(os, 'replace', fail_persist)
    result = await install._install_module('https://github.com/example/test', 'addon')
    assert not result['success']
    assert not target.exists()
    assert not manager.is_enabled('addon') and not manager.is_module_enabled_persist('addon')
    assert json.loads((root / 'modules_enabled.json').read_text()) == {'other': True}


async def test_market_upgrade_keeps_stopped_module_stopped(tmp_path, monkeypatch):
    root = tmp_path / 'modules'
    target = root / 'addon'
    target.mkdir(parents=True)
    (target / 'main.py').write_text('version = 1')
    manager = ModuleManager(str(root))
    assert manager.set_module_enabled_persist('addon', False)
    monkeypatch.setattr(install, 'get_app', lambda: SimpleNamespace(module_manager=manager))
    monkeypatch.setattr(install, '_modules_dir', lambda: str(root))
    monkeypatch.setattr(install, '_download_repo_zip', AsyncMock(return_value=archive({'repo-main/modules/addon/main.py': 'version = 2'})))
    result = await install._install_module('https://github.com/example/test', 'addon')
    assert result['success'] and (target / 'main.py').read_text() == 'version = 2'
    assert not manager.is_enabled('addon') and not manager.is_module_enabled_persist('addon')


async def test_shared_single_plugin_ignores_unrelated_existing_failure(tmp_path, monkeypatch):
    target = tmp_path / 'plugins' / 'alone'
    target.mkdir(parents=True)
    (target / 'already_broken.py').write_text('raise RuntimeError("existing failure")')
    (target / 'broken_hook.py').write_text('from core.plugin.decorators import on_load\n@on_load\ndef bad(): raise RuntimeError("existing hook failure")')
    pm = PluginManager(str(target.parent))
    monkeypatch.setattr('core.plugin._loader._install_deps', AsyncMock(return_value=True))
    monkeypatch.setattr(install, 'get_app', lambda: SimpleNamespace(plugin_manager=pm))
    try:
        await install._install_single_files(target, {'good.py': b'value = True'})
        assert (target / 'good.py').is_file() and 'alone' in pm.plugins
        assert (target / 'already_broken.py').is_file()
    finally:
        await pm.unload('alone')


async def test_install_lock_only_blocks_the_same_target(tmp_path):
    async with extension_install_lock(tmp_path / 'first'):
        assert extension_install_lock(tmp_path / 'first').locked()
        assert not extension_install_lock(tmp_path / 'second').locked()

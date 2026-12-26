"""Register the managed operations page with the system plugin."""

import os
from pathlib import Path

from core.plugin.decorators import on_load, on_unload
from core.plugin.web_pages import register_page, unregister_page
from core.services.supervision import SUPERVISED_ENV


@on_load
def _register_operations_page():
    if os.environ.get(SUPERVISED_ENV) == '1':
        register_page(
            'managed-operations',
            '受管运维',
            source_name='system',
            html_file=str(Path(__file__).with_name('operations.html')),
        )


@on_unload
def _unregister_operations_page():
    unregister_page('managed-operations')

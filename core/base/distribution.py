"""Release defaults travel with the source, including detached Git checkouts."""

import tomllib
from pathlib import Path

PERSONAL_FILE = 'personal.toml'
_path = Path(__file__).resolve().parents[2] / PERSONAL_FILE
try:
    with _path.open('rb') as _file:
        _defaults = tomllib.load(_file)
except FileNotFoundError:
    _defaults = {}
    UPDATE_BRANCH = 'main'
else:
    UPDATE_BRANCH = 'personal'

RECOVERY_REMINDER = _defaults.get('recovery_reminder', '重启后请确认机器人连接状态。')
SENSITIVE_INPUTS: dict[str, str] = _defaults.get('sensitive_inputs', {})

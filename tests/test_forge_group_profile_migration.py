import sqlite3
from contextlib import closing

from core.storage._schema import _migrate_data_tables


def test_migrate_legacy_profile_once():
    with closing(sqlite3.connect(':memory:')) as db:
        db.executescript("""
            CREATE TABLE users (user_id TEXT PRIMARY KEY);
            CREATE TABLE groups_users (group_id TEXT PRIMARY KEY, group_name TEXT);
            INSERT INTO groups_users VALUES ('g', 'Test');
            CREATE TABLE group_profiles (group_id TEXT PRIMARY KEY, group_finger_memo TEXT,
                                         group_class_text TEXT, group_tags TEXT);
            INSERT INTO group_profiles VALUES ('g', 'memo', 'category', '["tag"]');
        """)
        _migrate_data_tables(db)
        assert db.execute('SELECT group_finger_memo, group_class_text, group_tags FROM groups_users').fetchone() == (
            'memo', 'category', '["tag"]',
        )
        db.execute("UPDATE groups_users SET group_finger_memo='updated'")
        db.commit()
        _migrate_data_tables(db)
        assert db.execute('SELECT group_finger_memo FROM groups_users').fetchone() == ('updated',)

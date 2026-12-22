"""The inbox schema is migrated once per database, not on every connection."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import attention as a

# Pre-versioning installs: the panes table as first shipped, before any ALTER TABLE column.
LEGACY_PANES = '''CREATE TABLE panes (
    socket TEXT, pane TEXT, pid TEXT, agent TEXT, state TEXT, reason TEXT,
    updated REAL, revision INTEGER, acknowledged INTEGER DEFAULT 0,
    snoozed_revision INTEGER DEFAULT 0, snoozed_until REAL DEFAULT 0,
    PRIMARY KEY(socket,pane,pid))'''


class DbSchemaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / 'state'
        patcher = patch.object(a, 'STATE', self.state)
        patcher.start()
        self.addCleanup(patcher.stop)

    @property
    def path(self):
        return self.state / 'inbox.sqlite3'

    @staticmethod
    def version(con):
        return con.execute('PRAGMA user_version').fetchone()[0]

    @staticmethod
    def columns(con, table='panes'):
        return {row[1] for row in con.execute(f'PRAGMA table_info({table})')}

    def test_fresh_database_is_stamped_with_the_current_schema_version(self):
        with closing(a.db()) as con:
            self.assertEqual(self.version(con), a.SCHEMA_VERSION)
            self.assertGreater(a.SCHEMA_VERSION, 0)
            self.assertIn('hint_effort', self.columns(con))
            self.assertIn('hint_model_at', self.columns(con))
            tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({'panes', 'codex_sessions', 'cycle_cursors', 'agent_retries',
                             'agent_retry_hooks', 'session_meta', 'session_meta_panes'} <= tables)

    def test_v1_database_without_hint_model_at_upgrades_and_supports_agent_switch(self):
        # Databases stamped at user_version=1 before hint_model_at existed must migrate
        # so reusing a pane for a different agent (e.g. claude -> codex) does not fail.
        self.state.mkdir(parents=True)
        with closing(sqlite3.connect(self.path)) as v1:
            v1.execute('''CREATE TABLE panes (
                socket TEXT, pane TEXT, pid TEXT, agent TEXT, state TEXT, reason TEXT,
                updated REAL, revision INTEGER, acknowledged INTEGER DEFAULT 0,
                snoozed_revision INTEGER DEFAULT 0, snoozed_until REAL DEFAULT 0,
                needs_review INTEGER DEFAULT 0, event_key TEXT DEFAULT '',
                last_event_time REAL DEFAULT 0, source TEXT DEFAULT 'hook',
                transcript_path TEXT DEFAULT '', preview_agent TEXT DEFAULT '',
                preview_users TEXT DEFAULT '[]', preview_mtime REAL DEFAULT 0,
                preview_revision INTEGER DEFAULT 0, handoff_response TEXT DEFAULT '',
                handoff_revision INTEGER DEFAULT 0, hint_title TEXT DEFAULT '',
                hint_model TEXT DEFAULT '', hint_effort TEXT DEFAULT '',
                reset_path TEXT DEFAULT '',
                PRIMARY KEY(socket,pane,pid))''')
            v1.execute(
                "INSERT INTO panes (socket,pane,pid,agent,state,reason,updated,revision) "
                "VALUES ('s','%9','95409','claude','IDLE','Agent exited',100.0,1)"
            )
            v1.execute('PRAGMA user_version = 1')
            v1.commit()
        with closing(a.db()) as con:
            self.assertEqual(self.version(con), a.SCHEMA_VERSION)
            self.assertIn('hint_model_at', self.columns(con))
            a.record(con, 's', '%9', '95409', 'codex', 'RUNNING', 'Working', source='hook')
            row = con.execute(
                "SELECT agent, state, hint_model_at FROM panes WHERE socket='s' AND pane='%9' AND pid='95409'"
            ).fetchone()
            self.assertEqual((row['agent'], row['state'], row['hint_model_at']), ('codex', 'RUNNING', 0.0))

    def test_schema_manifest_requires_bumping_schema_version_on_new_columns(self):
        # Guard against adding columns/tables to migrate_schema() without bumping SCHEMA_VERSION.
        expected_version = 4
        expected_panes_columns = {
            'socket', 'pane', 'pid', 'agent', 'state', 'reason', 'updated', 'revision',
            'acknowledged', 'snoozed_revision', 'snoozed_until', 'needs_review',
            'event_key', 'last_event_time', 'source', 'transcript_path',
            'preview_agent', 'preview_users', 'preview_mtime', 'preview_revision',
            'handoff_response', 'handoff_revision', 'reset_path',
            'hint_title', 'hint_model', 'hint_effort', 'hint_model_at', 'session_id',
        }
        expected_tables = {
            'panes', 'codex_sessions', 'cycle_cursors', 'agent_retries', 'agent_retry_hooks',
            'session_meta', 'session_meta_panes', 'pane_suggestions',
        }
        with closing(a.db()) as con:
            self.assertEqual(
                self.columns(con, 'panes'),
                expected_panes_columns,
                'panes columns changed: bump SCHEMA_VERSION in attention.py and update this manifest',
            )
            tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertEqual(
                tables,
                expected_tables,
                'inbox tables changed: bump SCHEMA_VERSION in attention.py and update this manifest',
            )
            self.assertEqual(a.SCHEMA_VERSION, expected_version)

    def test_connecting_to_a_current_database_does_not_migrate_again(self):
        a.db().close()
        with patch.object(a, 'migrate_schema') as migrate:
            for _ in range(3):
                a.db().close()
        migrate.assert_not_called()

    def test_unversioned_database_is_upgraded_once_and_keeps_its_rows(self):
        self.state.mkdir(parents=True)
        with closing(sqlite3.connect(self.path)) as legacy:
            legacy.execute(LEGACY_PANES)
            legacy.execute("INSERT INTO panes (socket,pane,pid,agent,state,revision) VALUES ('s','%1','9','codex','IDLE',4)")
            legacy.commit()
            self.assertEqual(self.version(legacy), 0)
        with closing(a.db()) as con:
            self.assertEqual(self.version(con), a.SCHEMA_VERSION)
            self.assertTrue({'needs_review', 'event_key', 'last_event_time', 'source',
                             'transcript_path', 'hint_effort'} <= self.columns(con))
            row = con.execute('SELECT agent, revision, source FROM panes').fetchone()
            self.assertEqual((row['agent'], row['revision'], row['source']), ('codex', 4, 'hook'))

    def test_migration_is_safe_to_run_twice(self):
        # Concurrent first connections (hooks are separate processes) may both migrate.
        with closing(a.db()) as con:
            a.migrate_schema(con)
            a.migrate_schema(con)
            self.assertIn('hint_effort', self.columns(con))

    def test_database_from_a_newer_release_is_left_alone(self):
        a.db().close()
        newer = a.SCHEMA_VERSION + 5
        with closing(sqlite3.connect(self.path)) as raw:
            raw.execute(f'PRAGMA user_version = {newer}')
        with patch.object(a, 'migrate_schema') as migrate:
            with closing(a.db()) as con:
                self.assertEqual(self.version(con), newer)
        migrate.assert_not_called()


if __name__ == '__main__':
    unittest.main()

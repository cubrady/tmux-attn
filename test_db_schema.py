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
            tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({'panes', 'codex_sessions', 'cycle_cursors', 'agent_retries',
                             'agent_retry_hooks'} <= tables)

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

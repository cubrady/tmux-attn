"""Local state stays bounded: capped diagnostic logs, a limited number of backups, and quiet access logs."""
import importlib.util
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


a = load('attention_storage_tests', 'attention.py')
update = load('update_storage_tests', 'update.py')


class CappedLogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'hook-errors.log'

    def test_log_stays_under_its_cap_and_keeps_the_newest_whole_lines(self):
        for index in range(400):
            a.append_capped_log(self.path, f'line {index:04d} ' + 'x' * 40, max_bytes=4096)
        data = self.path.read_bytes()
        self.assertLessEqual(len(data), 4096)
        lines = data.decode().splitlines()
        self.assertEqual(lines[-1].split()[1], '0399', 'the newest line is kept')
        self.assertTrue(all(line.startswith('line ') and line.endswith('x' * 40) for line in lines),
                        'trimming never leaves a partial line at the top')

    def test_small_log_is_not_trimmed(self):
        a.append_capped_log(self.path, 'one', max_bytes=4096)
        a.append_capped_log(self.path, 'two', max_bytes=4096)
        self.assertEqual(self.path.read_text(), 'one\ntwo\n')

    def test_observer_errors_are_deduplicated_and_capped(self):
        with patch.object(a, 'STATE', Path(self.temp.name)), patch.object(a, 'LOG_MAX_BYTES', 2048):
            for index in range(200):
                a.log_observer_error(RuntimeError(f'failure {index}'))
        log = Path(self.temp.name) / 'observer-errors.log'
        self.assertLessEqual(log.stat().st_size, 2048)
        self.assertIn('failure 199', log.read_text())


class BackupRetentionTests(unittest.TestCase):
    def make(self, directory, names):
        for name in names:
            (directory / name).mkdir(parents=True)
            (directory / name / 'meta.json').write_text('{}')

    def test_attention_keeps_only_the_newest_matching_backups(self):
        with tempfile.TemporaryDirectory() as root:
            base = Path(root)
            self.make(base, [f'view-hooks-{i:03d}' for i in range(13)] + ['update-keep-me'])
            a.prune_backups(base, 'view-hooks-*', keep=10)
            left = sorted(p.name for p in base.glob('view-hooks-*'))
            self.assertEqual(left, [f'view-hooks-{i:03d}' for i in range(3, 13)])
            self.assertTrue((base / 'update-keep-me').is_dir(), 'other backup kinds are untouched')

    def test_update_keeps_the_newest_backup_for_rollback(self):
        with tempfile.TemporaryDirectory() as root:
            base = Path(root)
            self.make(base, [f'update-2026120{i}-000000-000000' for i in range(1, 8)])
            update.prune_old_backups(base, keep=3)
            self.assertEqual(sorted(p.name for p in base.glob('update-*')),
                             ['update-20261205-000000-000000', 'update-20261206-000000-000000',
                              'update-20261207-000000-000000'])

    def test_missing_backup_folder_is_not_an_error(self):
        a.prune_backups(Path('/nonexistent-tmux-attn-backups'), 'view-hooks-*')
        update.prune_old_backups(Path('/nonexistent-tmux-attn-backups'))


class AccessLogTests(unittest.TestCase):
    def handler(self):
        return a.make_web_handler()

    def test_successful_requests_are_not_logged(self):
        Handler = self.handler()
        instance = Handler.__new__(Handler)
        with patch('http.server.BaseHTTPRequestHandler.log_request') as base:
            instance.log_request(200, 123)
            instance.log_request(304)
        base.assert_not_called()

    def test_failed_requests_are_still_logged(self):
        Handler = self.handler()
        instance = Handler.__new__(Handler)
        with patch('http.server.BaseHTTPRequestHandler.log_request') as base:
            instance.log_request(500, 0)
            instance.log_request(404)
        self.assertEqual(base.call_count, 2)


class StderrStreamTests(unittest.TestCase):
    def test_whole_lines_are_written_and_partial_lines_wait_for_their_newline(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'web.err.log'
            stream = a.CappedLogStream(path)
            stream.write('a\nb')
            self.assertEqual(path.read_text(), 'a\n')
            stream.write('c\n')
            self.assertEqual(path.read_text(), 'a\nbc\n')

    def test_traceback_style_writes_are_capped(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'web.err.log'
            stream = a.CappedLogStream(path, max_bytes=4096)
            for index in range(300):
                stream.write(f'Traceback line {index:04d}\n' + 'frame ' * 20 + '\n')
            self.assertLessEqual(path.stat().st_size, 4096)
            self.assertIn('Traceback line 0299', path.read_text())


class WorkDatabaseTests(unittest.TestCase):
    def test_requests_keep_only_the_newest_records(self):
        with tempfile.TemporaryDirectory() as root, patch.object(a, 'STATE', Path(root)):
            with a.closing(a.work_db()) as con, con:
                con.executemany('INSERT INTO requests VALUES(?,?,NULL)',
                                [(f'req-{i:04d}', 'sig') for i in range(a.WORK_REQUESTS_KEEP + 50)])
            a.prune_work_db()
            with a.closing(a.work_db()) as con:
                ids = [row[0] for row in con.execute('SELECT request_id FROM requests ORDER BY rowid')]
            self.assertEqual(len(ids), a.WORK_REQUESTS_KEEP)
            self.assertEqual(ids[0], 'req-0050')
            self.assertEqual(ids[-1], f'req-{a.WORK_REQUESTS_KEEP + 49:04d}')

    def test_projects_keep_pinned_and_the_most_recent_unpinned(self):
        with tempfile.TemporaryDirectory() as root, patch.object(a, 'STATE', Path(root)):
            with a.closing(a.work_db()) as con, con:
                con.execute("INSERT INTO projects VALUES('/pinned','',0,1)")
                con.executemany("INSERT INTO projects VALUES(?,'',?,0)",
                                [(f'/p/{i:04d}', float(i)) for i in range(a.WORK_PROJECTS_KEEP + 30)])
            a.prune_work_db()
            with a.closing(a.work_db()) as con:
                paths = {row[0] for row in con.execute('SELECT path FROM projects')}
            self.assertIn('/pinned', paths)
            self.assertEqual(len(paths), a.WORK_PROJECTS_KEEP + 1)
            self.assertNotIn('/p/0000', paths)
            self.assertIn(f'/p/{a.WORK_PROJECTS_KEEP + 29:04d}', paths)


class HandledActionTests(unittest.TestCase):
    NOW = 1_800_000_000

    def test_online_host_rows_are_left_to_the_fleet_logic(self):
        self.assertFalse(a.handled_action_expired('mac', {'mac'}, 0, now=self.NOW))

    def test_offline_host_rows_expire_after_thirty_days(self):
        recent = self.NOW - a.HANDLED_OFFLINE_TTL_SECONDS + 60
        old = self.NOW - a.HANDLED_OFFLINE_TTL_SECONDS - 60
        self.assertFalse(a.handled_action_expired('laptop', {'mac'}, recent, now=self.NOW))
        self.assertTrue(a.handled_action_expired('laptop', {'mac'}, old, now=self.NOW))

    def test_existing_database_gains_the_column_with_a_fresh_window(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            con = sqlite3.connect(root / 'web-later.sqlite3')
            con.execute('CREATE TABLE handled_actions (host TEXT, pane TEXT, pid TEXT, revision INTEGER, '
                        'item_id TEXT, PRIMARY KEY(host,pane,pid,revision,item_id))')
            con.execute("INSERT INTO handled_actions VALUES('laptop','%1','1',1,'abc')")
            con.commit()
            con.close()
            with patch.object(a, 'STATE', root):
                with a.closing(a.web_later_db()) as migrated, migrated:
                    columns = {row[1] for row in migrated.execute('PRAGMA table_info(handled_actions)')}
                    stamp = migrated.execute('SELECT handled_at FROM handled_actions').fetchone()[0]
            self.assertIn('handled_at', columns)
            self.assertGreater(stamp, 0)


class CompactionTests(unittest.TestCase):
    def test_vacuum_shrinks_a_database_full_of_free_pages(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            path = root / 'inbox.sqlite3'
            con = sqlite3.connect(path)
            con.execute('CREATE TABLE blobs (body BLOB)')
            con.executemany('INSERT INTO blobs VALUES(?)', [(b'x' * 1024,) for _ in range(4000)])
            con.commit()
            con.execute('DELETE FROM blobs')
            con.commit()
            con.close()
            before = path.stat().st_size
            with patch.object(a, 'STATE', root):
                a.compact_databases(min_free_bytes=1)
            self.assertLess(path.stat().st_size, before)

    def test_small_free_space_is_left_alone(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            path = root / 'inbox.sqlite3'
            con = sqlite3.connect(path)
            con.execute('CREATE TABLE t (x INTEGER)')
            con.commit()
            con.close()
            before = path.stat().st_size
            with patch.object(a, 'STATE', root):
                a.compact_databases(min_free_bytes=10 ** 9)
            self.assertEqual(path.stat().st_size, before)


class RemoteUpdateLogTests(unittest.TestCase):
    def test_oversized_update_log_keeps_its_newest_lines(self):
        with tempfile.TemporaryDirectory() as root, patch.object(a, 'STATE', Path(root)):
            path = Path(root) / 'remote-update.log'
            with open(path, 'wb') as log:
                for index in range(60000):
                    log.write(f'step {index:06d}\n'.encode())
            a.cap_remote_update_log()
            self.assertLessEqual(path.stat().st_size, a.LOG_MAX_BYTES)
            self.assertIn('step 059999', path.read_text())

    def test_missing_update_log_is_fine(self):
        with tempfile.TemporaryDirectory() as root, patch.object(a, 'STATE', Path(root)):
            a.cap_remote_update_log()


class MaintenanceTests(unittest.TestCase):
    def test_a_failing_step_does_not_skip_the_others(self):
        with tempfile.TemporaryDirectory() as root, \
                patch.object(a, 'STATE', Path(root)), \
                patch.object(a, 'prune_uploads', side_effect=RuntimeError('disk on fire')), \
                patch.object(a, 'prune_extracted') as extracted, \
                patch.object(a, 'prune_sent_attachments'), \
                patch.object(a, 'prune_work_db') as work, \
                patch.object(a, 'compact_databases') as compact:
            a.run_storage_maintenance()
            extracted.assert_called_once()
            work.assert_called_once()
            compact.assert_called_once()
            logged = (Path(root) / 'maintenance-errors.log').read_text()
            self.assertIn('RuntimeError: disk on fire', logged)


if __name__ == '__main__':
    unittest.main()

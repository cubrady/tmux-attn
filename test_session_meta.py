"""Independent session custom titles and tags: validation, resume recovery, isolation, peer relay, and popup."""
import io
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import attention as a
import codex_observer as obs


class SessionMetaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / 'state'
        self.sock = '/tmp/tmux-test-session-meta'
        patcher = patch.object(a, 'STATE', self.state)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.con = a.db()
        self.addCleanup(self.con.close)

    def live_entry(self, pane='%1', pid='100', *, path='/proj/demo', window='work', command='claude',
                   window_index=1, pane_index=0, pane_title=''):
        return {
            'pane': pane, 'pid': pid, 'session': 'main', 'window': window,
            'window_id': f'@{window_index}', 'window_index': window_index,
            'pane_index': pane_index, 'path': path, 'command': command,
            'view_revision': '', 'pane_title': pane_title,
        }

    def fire_hook(self, agent, event, payload, target=None):
        target = target or (self.sock, '%1', '100')
        with patch.object(a.sys, 'stdin', io.StringIO(json.dumps(payload))), \
             patch.object(a, 'hook_target', return_value=target), \
             patch('builtins.print'):
            a.event_command(agent, event)

    def save_meta(self, *, pane='%1', pid='100', custom_title='', tags=None, live=None, host=''):
        live_map = live if live is not None else {(pane, pid): self.live_entry(pane, pid)}
        with patch.object(a, 'resolve_socket', return_value=self.sock), \
             patch.object(a, 'live_panes', return_value=live_map):
            return a.dispatch_session_meta({
                'host': host, 'pane': pane, 'pid': pid,
                'custom_title': custom_title, 'tags': [] if tags is None else tags,
            })

    def test_validation_and_normalization(self):
        title, tags, err = a.validate_session_meta_input({
            'custom_title': '  Fix\x00 OAuth 401  ',
            'tags': ['#hotfix', 'Hotfix', '  PR#412 ', '   ', 'a   b'],
        })
        self.assertEqual(err, '')
        self.assertEqual(title, 'Fix OAuth 401')
        self.assertEqual(tags, ['hotfix', 'PR#412', 'a b'])

        for bad in (
            {'custom_title': 'x' * 81},
            {'custom_title': 123},
            {'tags': 'hotfix'},
            {'tags': [123]},
            {'tags': ['x' * 25]},
            {'tags': ['a', 'b', 'c', 'd', 'e', 'f']},
        ):
            with self.subTest(bad=bad):
                _, _, err = a.validate_session_meta_input(bad)
                self.assertNotEqual(err, '')

    def test_claude_resume_across_closed_pane_and_observer_path_restores_meta(self):
        sid = '11111111-2222-3333-4444-555555555555'
        transcript = str(Path(self.tmp.name) / f'{sid}.jsonl')
        Path(transcript).write_text('')
        self.fire_hook('claude', 'SessionStart', {'session_id': sid, 'transcript_path': transcript})
        code, body = self.save_meta(custom_title='登入 401 修復', tags=['#hotfix', 'PR#412'])
        self.assertEqual(code, 200)
        self.assertTrue(body['ok'])
        self.assertEqual(body['custom_title'], '登入 401 修復')
        self.assertEqual(body['tags'], ['hotfix', 'PR#412'])
        self.assertTrue(body['session_key'].startswith('claude:'))

        # Close old pane and prune it; session_meta must survive while panes row is removed.
        other_live = {('%2', '200'): self.live_entry('%2', '200')}
        a.prune_stale_panes(self.con, self.sock, other_live)
        self.assertIsNone(self.con.execute("SELECT 1 FROM panes WHERE pane='%1'").fetchone())

        # Next day: resume the same Claude session in a totally different pane/pid, bound via transcript_path only.
        a.record(self.con, self.sock, '%9', '999', 'claude', 'IDLE', 'Resumed', source='observer')
        with self.con:
            self.con.execute(
                "UPDATE panes SET transcript_path=? WHERE socket=? AND pane='%9' AND pid='999'",
                (transcript, self.sock),
            )
        resumed_live = {('%9', '999'): self.live_entry('%9', '999', window='resumed')}
        rows, _ = a.items(self.con, self.sock, resumed_live, all_states=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['custom_title'], '登入 401 修復')
        self.assertEqual(rows[0]['tags'], ['hotfix', 'PR#412'])
        self.assertEqual(rows[0]['session_key'], body['session_key'])

    def test_codex_agy_opencode_pi_grok_cursor_all_restore_on_resume(self):
        cases = [
            ('codex', 'codex-thread-uuid-1234'),
            ('agy', 'agy-conv-4783d6a3-2be1-4027-b618-6fc4e2aa3934'),
            ('opencode', 'ses_opencode_abc123'),
            ('pi', str(Path(self.tmp.name) / 'pi-session-01.jsonl')),
            ('grok', 'grok-session-xyz789'),
            ('cursor', 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'),
        ]
        for idx, (agent_name, ident) in enumerate(cases, start=1):
            with self.subTest(agent=agent_name):
                old_pane, old_pid = f'%{idx}', str(1000 + idx)
                new_pane, new_pid = f'%{idx + 50}', str(2000 + idx)
                if agent_name == 'codex':
                    a.record(self.con, self.sock, old_pane, old_pid, 'codex', 'IDLE', 'Ready')
                    with self.con:
                        self.con.execute(
                            'INSERT INTO codex_sessions VALUES(?,?,?,?,?,?,?)',
                            (self.sock, old_pane, old_pid, 5000 + idx, ident, '', 'native'),
                        )
                elif agent_name == 'agy':
                    agy_path = Path(self.tmp.name) / 'brain' / ident / '.system_generated' / 'logs' / 'transcript.jsonl'
                    agy_path.parent.mkdir(parents=True, exist_ok=True)
                    agy_path.write_text('')
                    self.fire_hook('agy', 'PreInvocation', {
                        'conversationId': ident, 'executionNum': 1, 'transcriptPath': str(agy_path),
                    }, target=(self.sock, old_pane, old_pid))
                elif agent_name == 'opencode':
                    self.fire_hook('opencode', 'opencode_meta', {
                        'session_id': ident, 'title': 'OpenCode Auto', 'model': 'gpt-6',
                    }, target=(self.sock, old_pane, old_pid))
                elif agent_name == 'pi':
                    Path(ident).write_text('')
                    self.fire_hook('pi', 'session_start', {'transcript_path': ident},
                                   target=(self.sock, old_pane, old_pid))
                elif agent_name == 'grok':
                    with patch.object(a, 'grok_hook_target', return_value=(self.sock, old_pane, old_pid)):
                        a.grok_event('SessionStart', {'sessionId': ident})
                elif agent_name == 'cursor':
                    cur_path = Path(self.tmp.name) / f'{ident}.jsonl'
                    cur_path.write_text('')
                    self.fire_hook('cursor', 'beforeSubmitPrompt', {
                        'prompt': 'hi', 'transcript_path': str(cur_path),
                    }, target=(self.sock, old_pane, old_pid))

                title = f'Title for {agent_name}'
                tags = [agent_name, 'resume-check']
                code, saved = self.save_meta(
                    pane=old_pane, pid=old_pid, custom_title=title, tags=tags,
                    live={(old_pane, old_pid): self.live_entry(old_pane, old_pid, command=agent_name)},
                )
                self.assertEqual(code, 200, saved)
                self.assertTrue(saved['session_key'].startswith(f'{agent_name}:'))

                # Close old pane and open resumed conversation in a new pane/pid.
                a.prune_stale_panes(self.con, self.sock, {('%99', '9999'): self.live_entry('%99', '9999')})

                if agent_name == 'codex':
                    a.record(self.con, self.sock, new_pane, new_pid, 'codex', 'IDLE', 'Resumed', source='observer')
                    with self.con:
                        self.con.execute(
                            'INSERT INTO codex_sessions VALUES(?,?,?,?,?,?,?)',
                            (self.sock, new_pane, new_pid, 6000 + idx, ident, '', 'resume'),
                        )
                elif agent_name == 'agy':
                    agy_path = Path(self.tmp.name) / 'brain' / ident / '.system_generated' / 'logs' / 'transcript.jsonl'
                    a.record(self.con, self.sock, new_pane, new_pid, 'agy', 'IDLE', 'Resumed', source='observer')
                    with self.con:
                        self.con.execute(
                            'UPDATE panes SET transcript_path=? WHERE socket=? AND pane=? AND pid=?',
                            (str(agy_path), self.sock, new_pane, new_pid),
                        )
                elif agent_name == 'opencode':
                    self.fire_hook('opencode', 'opencode_meta', {
                        'session_id': ident, 'title': 'OpenCode Resumed',
                    }, target=(self.sock, new_pane, new_pid))
                elif agent_name == 'pi':
                    self.fire_hook('pi', 'session_start', {'transcript_path': ident},
                                   target=(self.sock, new_pane, new_pid))
                elif agent_name == 'grok':
                    with patch.object(a, 'grok_hook_target', return_value=(self.sock, new_pane, new_pid)):
                        a.grok_event('SessionStart', {'sessionId': ident})
                elif agent_name == 'cursor':
                    cur_path = Path(self.tmp.name) / f'{ident}.jsonl'
                    self.fire_hook('cursor', 'beforeSubmitPrompt', {
                        'prompt': 'resume', 'transcript_path': str(cur_path),
                    }, target=(self.sock, new_pane, new_pid))

                rows, _ = a.items(
                    self.con, self.sock,
                    {(new_pane, new_pid): self.live_entry(new_pane, new_pid, command=agent_name)},
                    all_states=True,
                )
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]['custom_title'], title)
                self.assertEqual(rows[0]['tags'], tags)
                self.assertEqual(rows[0]['session_key'], saved['session_key'])

    def test_cold_start_pending_meta_promotes_once_conversation_binds_and_survives_resume(self):
        # Known CLI running before any hook lands (source='command').
        cold_live = {('%5', '500'): self.live_entry('%5', '500', command='claude')}
        code, body = self.save_meta(
            pane='%5', pid='500', custom_title='冷啟動任務', tags=['early'], live=cold_live,
        )
        self.assertEqual(code, 200)
        self.assertEqual(body['session_key'], '')
        payload = a.agents_payload(self.con, self.sock, cold_live)
        self.assertEqual(payload['agents'][0]['custom_title'], '冷啟動任務')
        self.assertEqual(payload['agents'][0]['tags'], ['early'])
        self.assertIn('early', payload['known_tags'])

        # First hook lands and binds a real Claude session_id.
        sid = '99999999-8888-7777-6666-555555555555'
        self.fire_hook('claude', 'UserPromptSubmit', {'session_id': sid, 'prompt': 'start'},
                       target=(self.sock, '%5', '500'))
        rows, _ = a.items(self.con, self.sock, cold_live, all_states=True)
        self.assertTrue(rows[0]['session_key'].startswith('claude:'))
        self.assertEqual(rows[0]['custom_title'], '冷啟動任務')
        self.assertEqual(rows[0]['tags'], ['early'])
        # Pending pane row was promoted and cleaned up.
        self.assertIsNone(self.con.execute('SELECT 1 FROM session_meta_panes').fetchone())

        # Close and resume in new pane -> still recovers!
        a.prune_stale_panes(self.con, self.sock, {('%8', '800'): self.live_entry('%8', '800')})
        self.fire_hook('claude', 'SessionStart', {'session_id': sid}, target=(self.sock, '%12', '1200'))
        resumed, _ = a.items(self.con, self.sock, {('%12', '1200'): self.live_entry('%12', '1200')}, all_states=True)
        self.assertEqual(resumed[0]['custom_title'], '冷啟動任務')
        self.assertEqual(resumed[0]['tags'], ['early'])

    def test_new_and_clear_isolate_new_conversation_while_preserving_old_for_resume(self):
        sid_old = '10101010-2020-3030-4040-505050505050'
        sid_new = '60606060-7070-8080-9090-a0a0a0a0a0a0'
        old_path = str(Path(self.tmp.name) / f'{sid_old}.jsonl')
        new_path = str(Path(self.tmp.name) / f'{sid_new}.jsonl')
        Path(old_path).write_text('')
        Path(new_path).write_text('')
        live = {('%1', '100'): self.live_entry('%1', '100')}

        self.fire_hook('claude', 'SessionStart', {'session_id': sid_old, 'transcript_path': old_path})
        self.assertEqual(self.save_meta(custom_title='舊任務 A', tags=['bug'], live=live)[0], 200)

        # /new via Web resets the pane conversation: card becomes clean immediately.
        with patch.object(a, 'live_panes', return_value=live):
            self.assertTrue(a.reset_pane_conversation(self.sock, '%1', '100'))
        rows, _ = a.items(self.con, self.sock, live, all_states=True)
        self.assertEqual(rows[0]['custom_title'], '')
        self.assertEqual(rows[0]['tags'], [])

        # Claude starts new conversation after /clear: still clean.
        self.fire_hook('claude', 'SessionStart', {
            'source': 'clear', 'session_id': sid_new, 'transcript_path': new_path,
        })
        rows, _ = a.items(self.con, self.sock, live, all_states=True)
        self.assertEqual(rows[0]['custom_title'], '')
        self.assertEqual(rows[0]['tags'], [])

        # Later resuming old conversation brings back '舊任務 A' + ['bug']!
        self.fire_hook('claude', 'SessionStart', {'session_id': sid_old, 'transcript_path': old_path},
                       target=(self.sock, '%7', '700'))
        rows, _ = a.items(self.con, self.sock, {('%7', '700'): self.live_entry('%7', '700')}, all_states=True)
        self.assertEqual(rows[0]['custom_title'], '舊任務 A')
        self.assertEqual(rows[0]['tags'], ['bug'])

    def test_fresh_session_in_same_cwd_never_inherits_closed_session_meta(self):
        sid_old = 'aaaaaaaa-1111-2222-3333-bbbbbbbbbbbb'
        old_path = str(Path(self.tmp.name) / f'{sid_old}.jsonl')
        Path(old_path).write_text('')
        self.fire_hook('claude', 'SessionStart', {'session_id': sid_old, 'transcript_path': old_path})
        self.assertEqual(self.save_meta(custom_title='昨天任務', tags=['yesterday'])[0], 200)
        a.prune_stale_panes(self.con, self.sock, {('%2', '200'): self.live_entry('%2', '200')})

        # Fresh Claude pane in the exact same cwd without bound session_id or transcript_path.
        a.record(self.con, self.sock, '%3', '300', 'claude', 'IDLE', 'Registered')
        fresh_live = {('%3', '300'): self.live_entry('%3', '300', path='/proj/demo')}
        with patch.object(a, 'latest_claude_transcript', return_value=old_path):
            rows, _ = a.items(self.con, self.sock, fresh_live, all_states=True)
        self.assertEqual(rows[0]['session_key'], '')
        self.assertEqual(rows[0]['custom_title'], '')
        self.assertEqual(rows[0]['tags'], [])

    def test_clearing_title_and_tags_removes_row_cleanly(self):
        sid = '12345678-1234-1234-1234-1234567890ab'
        self.fire_hook('claude', 'SessionStart', {'session_id': sid})
        self.assertEqual(self.save_meta(custom_title='Temp', tags=['wip'])[0], 200)
        self.assertEqual(self.con.execute('SELECT COUNT(*) FROM session_meta').fetchone()[0], 1)

        code, body = self.save_meta(custom_title='   ', tags=[])
        self.assertEqual(code, 200)
        self.assertEqual(body['custom_title'], '')
        self.assertEqual(body['tags'], [])
        self.assertEqual(self.con.execute('SELECT COUNT(*) FROM session_meta').fetchone()[0], 0)

    def test_peer_relay_and_tag_host_sanitization(self):
        peer = {'name': 'worker-1', 'url': 'http://100.64.0.2:7788', 'token': 'tok'}
        captured = {}

        class FakeResponse:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self):
                return json.dumps({
                    'ok': True, 'host': 'worker-1', 'pane': '%2', 'pid': '222',
                    'session_key': 'codex:' + 'a' * 24, 'custom_title': '遠端任務',
                    'tags': ['deploy'], 'known_tags': ['deploy'],
                }).encode()

        def fake_urlopen(req, timeout=0):
            captured['url'] = req.full_url
            captured['body'] = json.loads(req.data.decode())
            return FakeResponse()

        with patch.object(a, 'local_host_name', return_value='hub'), \
             patch.object(a, 'load_peers', return_value=[peer]), \
             patch.object(a, 'peer_urlopen', side_effect=fake_urlopen):
            code, body = a.dispatch_session_meta({
                'host': 'worker-1', 'pane': '%2', 'pid': '222',
                'custom_title': '遠端任務', 'tags': ['#deploy'],
            })
        self.assertEqual(code, 200)
        self.assertEqual(captured['url'], 'http://100.64.0.2:7788/api/session-meta')
        self.assertTrue(captured['body']['_local_only'])
        self.assertEqual(captured['body']['tags'], ['deploy'])
        self.assertEqual(body['custom_title'], '遠端任務')

        # Old peer returning 404 gives a clear upgrade hint.
        err404 = HTTPError('http://100.64.0.2:7788/api/session-meta', 404, 'Not Found', Message(), io.BytesIO(b''))
        with patch.object(a, 'local_host_name', return_value='hub'), \
             patch.object(a, 'load_peers', return_value=[peer]), \
             patch.object(a, 'peer_urlopen', side_effect=err404):
            code, body = a.dispatch_session_meta({'host': 'worker-1', 'pane': '%2', 'pid': '222', 'custom_title': 'x'})
        self.assertEqual(code, 404)
        self.assertIn('更新', body['error'])

        # Untrusted peer fields are sanitized in tag_host().
        bad_row = {
            'pane': '%2', 'pid': '222', 'agent': 'claude', 'state': 'IDLE', 'tracked': True,
            'session_key': 'bad/key', 'custom_title': 'T' * 200,
            'tags': ['#one', 'ONE', 42, 'two', 'three', 'four', 'five', 'six'],
        }
        tagged, _ = a.tag_host({'agents': [bad_row]}, 'worker-1')
        self.assertNotIn('session_key', tagged[0])
        self.assertEqual(len(tagged[0]['custom_title']), a.SESSION_META_TITLE_CHARS)
        self.assertEqual(tagged[0]['tags'], ['one', 'two', 'three', 'four', 'five'])

    def test_feed_snapshots_merges_known_tags_across_hosts(self):
        peers = [{'name': 'peer-a', 'url': 'http://100.64.0.9:7788', 'token': 'tok'}]
        local_payload = {'ok': True, 'agents': [], 'summary': a.empty_summary(), 'known_tags': ['hotfix', 'PR#1']}
        peer_payload = {'ok': True, 'agents': [], 'summary': a.empty_summary(), 'known_tags': ['HOTFIX', 'backend']}
        feeds = a.FeedSnapshots(
            include_local=True,
            local_loader=lambda: local_payload,
            peer_loader=lambda _url: peer_payload,
        )
        with patch.object(a, 'local_host_name', return_value='hub'), \
             patch.object(a, 'load_peers', return_value=peers):
            feeds.start()
            try:
                deadline = time.monotonic() + 3
                fleet = feeds.fleet()
                while time.monotonic() < deadline and not all(h.get('ok') for h in fleet['hosts']):
                    time.sleep(0.02)
                    fleet = feeds.fleet()
            finally:
                feeds.stop()
        self.assertEqual(fleet['known_tags'], ['hotfix', 'PR#1', 'backend'])

    def test_popup_inbox_lines_show_custom_title_and_tags_while_preserving_three_line_contract(self):
        now = time.time()
        with_meta = {
            'pane': '%1', 'pid': '100', 'session': 'main', 'window_id': '@1',
            'agent': 'claude', 'state': 'WAIT', 'reason': 'Approval needed',
            'updated': now - 30, 'revision': 1, 'acknowledged': 0, 'needs_review': 0,
            'unread': True, 'reviewed': False, 'pending': True,
            'path': '/Users/dev/proj/cory', 'window': 'dev',
            'custom_title': '修 OAuth 401', 'tags': ['hotfix', 'PR#412'],
        }
        plain = {
            'pane': '%2', 'pid': '200', 'session': 'main', 'window_id': '@2',
            'agent': 'codex', 'state': 'RUNNING', 'reason': 'Working',
            'updated': now - 10, 'revision': 1, 'acknowledged': 0, 'needs_review': 0,
            'unread': False, 'reviewed': False, 'pending': False,
            'path': '/Users/dev/proj/fx', 'window': 'main',
            'custom_title': '', 'tags': [],
        }
        lines = a.inbox_lines([with_meta, plain])
        meta_lines = [text for identity, text in lines if identity == ('%1', '100')]
        plain_lines = [text for identity, text in lines if identity == ('%2', '200')]
        self.assertEqual(len(meta_lines), 3)
        self.assertTrue(meta_lines[0].startswith('🙋 · claude · '))
        self.assertIn('#hotfix #PR#412', meta_lines[0])
        self.assertEqual(meta_lines[1], '修 OAuth 401 · cory / dev')
        self.assertEqual(len(plain_lines), 3)
        self.assertEqual(plain_lines[1], 'fx / main')

    def test_prune_session_meta_enforces_ttl_and_row_cap(self):
        now = 1_800_000_000.0
        with self.con:
            self.con.execute(
                'INSERT INTO session_meta VALUES(?,?,?,?,?,?)',
                ('claude:' + '1' * 24, 'claude', 'Expired', '["old"]', now - a.SESSION_META_TTL_S - 10, now - a.SESSION_META_TTL_S - 10),
            )
            self.con.execute(
                'INSERT INTO session_meta VALUES(?,?,?,?,?,?)',
                ('claude:' + '2' * 24, 'claude', 'Still Active', '["keep"]', now - a.SESSION_META_TTL_S - 10, now - 100),
            )
        a.prune_session_meta(now=now)
        keys = [r[0] for r in self.con.execute('SELECT session_key FROM session_meta').fetchall()]
        self.assertEqual(keys, ['claude:' + '2' * 24])

    def test_v2_database_upgrades_cleanly_to_v3(self):
        v2_path = self.state / 'inbox.sqlite3'
        self.con.close()
        v2_path.unlink(missing_ok=True)
        self.state.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(v2_path)) as v2:
            v2.execute('''CREATE TABLE panes (
                socket TEXT, pane TEXT, pid TEXT, agent TEXT, state TEXT, reason TEXT,
                updated REAL, revision INTEGER, acknowledged INTEGER DEFAULT 0,
                snoozed_revision INTEGER DEFAULT 0, snoozed_until REAL DEFAULT 0,
                needs_review INTEGER DEFAULT 0, event_key TEXT DEFAULT '',
                last_event_time REAL DEFAULT 0, source TEXT DEFAULT 'hook',
                transcript_path TEXT DEFAULT '', preview_agent TEXT DEFAULT '',
                preview_users TEXT DEFAULT '[]', preview_mtime REAL DEFAULT 0,
                preview_revision INTEGER DEFAULT 0, handoff_response TEXT DEFAULT '',
                handoff_revision INTEGER DEFAULT 0, reset_path TEXT DEFAULT '',
                hint_title TEXT DEFAULT '', hint_model TEXT DEFAULT '',
                hint_effort TEXT DEFAULT '', hint_model_at REAL DEFAULT 0,
                PRIMARY KEY(socket,pane,pid))''')
            v2.execute("INSERT INTO panes (socket,pane,pid,agent,state,reason,updated,revision) VALUES ('s','%1','10','claude','IDLE','ok',1.0,1)")
            v2.execute('PRAGMA user_version = 2')
            v2.commit()
        self.con = a.db()
        self.assertEqual(self.con.execute('PRAGMA user_version').fetchone()[0], a.SCHEMA_VERSION)
        cols = {r[1] for r in self.con.execute('PRAGMA table_info(panes)')}
        self.assertIn('session_id', cols)
        tables = {r[0] for r in self.con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({'session_meta', 'session_meta_panes'} <= tables)
        self.assertEqual(self.con.execute("SELECT agent FROM panes WHERE pane='%1'").fetchone()[0], 'claude')

    def test_observer_codex_thread_switch_clears_stale_pending_meta(self):
        # Pending meta on pane before thread switch should be cleared when codex switches to a different root thread.
        a.record(self.con, self.sock, '%4', '400', 'codex', 'IDLE', 'Ready')
        with self.con:
            self.con.execute('INSERT INTO codex_sessions VALUES(?,?,?,?,?,?,?)',
                             (self.sock, '%4', '400', 4001, 'old-thread-id', '/tmp/old.jsonl', 'resume'))
            self.con.execute('INSERT INTO session_meta_panes VALUES(?,?,?,?,?,?)',
                             (self.sock, '%4', '400', 'Stale Pending', '["x"]', time.time()))
        live = {('%4', '400'): self.live_entry('%4', '400', command='codex')}
        with patch.object(obs, 'native_codex_pids', return_value=[4002]), \
             patch.object(obs, 'process_codex_environment', return_value={}), \
             patch.object(obs, 'codex_home', return_value=Path(self.tmp.name)), \
             patch.object(obs, 'user_home', return_value=Path(self.tmp.name)), \
             patch.object(obs, 'process_cwd', return_value='/proj/demo'), \
             patch.object(obs, 'tmux', return_value='screen'), \
             patch.object(obs, 'resumed_match', return_value=('new-thread-id', '/tmp/new.jsonl')), \
             patch.object(obs, 'read_lifecycle', return_value=(None, None)):
            obs.discover(self.con, self.sock, live, {4002: (400, 'codex resume')}, {})
        self.assertIsNone(self.con.execute('SELECT 1 FROM session_meta_panes').fetchone())
        self.assertEqual(
            self.con.execute("SELECT thread_id FROM codex_sessions WHERE pane='%4'").fetchone()[0],
            'new-thread-id',
        )


if __name__ == '__main__':
    unittest.main()

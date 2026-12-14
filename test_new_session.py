"""A web /new (or /clear, /reset) must also clear what the card shows for the replaced session."""
import importlib.util
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch


spec = importlib.util.spec_from_file_location('attention_new_session_tests', Path(__file__).with_name('attention.py'))
a = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a)


class NewSessionResetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.previous_state = a.STATE
        a.STATE = Path(self.tmp.name)
        self.con = a.db()
        self.old = Path(self.tmp.name) / 'old.jsonl'
        self.old.write_text(json.dumps({'type': 'user', 'message': {'role': 'user', 'content': 'old task'}}) + '\n' + json.dumps({
            'type': 'assistant', 'message': {'role': 'assistant', 'stop_reason': 'end_turn',
                                             'content': [{'type': 'text', 'text': 'old answer'}]}}) + '\n')
        self.live = {('%1', '123'): dict(pane='%1', pid='123', session='work', window='one',
                                         window_id='@1', path='/not-a-real-repo')}
        self.patches = [
            patch.object(a, 'local_host_name', return_value='home'),
            patch.object(a, 'resolve_socket', return_value='socket'),
            patch.object(a, 'live_panes', return_value=self.live),
            patch.object(a, 'maybe_notify_wait'),
        ]
        for mock in self.patches:
            mock.start()
        a.record(self.con, 'socket', '%1', '123', 'claude', 'IDLE', 'Finished', True)
        a.remember_preview(self.con, 'socket', '%1', '123', user='old task', agent='old answer',
                           transcript_path=str(self.old))

    def tearDown(self):
        for mock in reversed(self.patches):
            mock.stop()
        self.con.close()
        a.STATE = self.previous_state
        self.tmp.cleanup()

    def row(self):
        return dict(self.con.execute('SELECT * FROM panes').fetchone())

    def card_preview(self):
        return a.pane_conversation_preview(self.con, self.row() | self.live[('%1', '123')], self.live[('%1', '123')])

    def send(self, text, **extra):
        with patch.object(a, 'send_to_pane', return_value=None):
            return a.dispatch_send({'pane': '%1', 'pid': '123', 'text': text, **extra})

    def test_precondition_card_shows_the_old_conversation(self):
        self.assertEqual(self.card_preview()['agent'], 'old answer')

    def test_new_clears_card_and_ignores_the_ended_transcript(self):
        before = self.row()
        self.assertEqual(self.send('/new')[0], 200)
        after = self.row()
        self.assertEqual((after['state'], bool(after['needs_review'])), ('IDLE', False))
        self.assertGreater(after['revision'], before['revision'])
        self.assertEqual(self.card_preview(), {'users': [], 'agent': ''})
        # The old file is still on disk and may even be touched again; it must stay hidden.
        time.sleep(0.01)
        self.old.write_text(self.old.read_text())
        self.assertEqual(self.card_preview(), {'users': [], 'agent': ''})

    def test_clear_and_reset_aliases_and_case_insensitive(self):
        for command in ('/clear', ' /RESET ', '/New', '/new\n', ' /new \r\n'):
            with self.subTest(command=command):
                a.remember_preview(self.con, 'socket', '%1', '123', user='x', agent='again',
                                   transcript_path=str(self.old))
                self.assertEqual(self.send(command)[0], 200)
                self.assertEqual(self.card_preview()['agent'], '')

    def test_send_to_pane_strips_newline_for_new_session_commands(self):
        with patch.object(a, 'live_pane_meta', return_value=self.live[('%1', '123')]), \
             patch.object(a, 'tmux', side_effect=['123', '']) as tmux_mock, \
             patch.object(a, 'paste_to_pane') as paste_mock, \
             patch.object(a.time, 'sleep'):
            self.assertIsNone(a.send_to_pane('%1', '123', '/new\n', submit=True, sock='socket'))
        paste_mock.assert_called_once_with('%1', '/new', 'socket')
        self.assertEqual(tmux_mock.call_args_list[-1].args, ('send-keys', '-t', '%1', 'Enter'))

    def test_codex_web_new_detaches_codex_session_and_remembers_reset_path(self):
        a.record(self.con, 'socket', '%1', '123', 'codex', 'IDLE', 'Finished', True)
        with self.con:
            self.con.execute(
                "INSERT INTO codex_sessions(socket,pane,pid,cli_pid,thread_id,rollout_path,origin) VALUES('socket','%1','123',456,'t1',?,'native')",
                (str(self.old),),
            )
        a.remember_preview(self.con, 'socket', '%1', '123', user='old task', agent='old answer',
                           transcript_path=str(self.old))
        self.assertEqual(self.send('/new\n')[0], 200)
        self.assertIsNone(self.con.execute("SELECT * FROM codex_sessions WHERE pane='%1'").fetchone())
        self.assertEqual(self.row()['reset_path'], str(self.old))
        self.assertEqual(self.card_preview(), {'users': [], 'agent': ''})

    def test_new_session_transcript_shows_once_it_exists(self):
        self.send('/new')
        fresh = Path(self.tmp.name) / 'fresh.jsonl'
        fresh.write_text(json.dumps({'type': 'user', 'message': {'role': 'user', 'content': 'new task'}}) + '\n')
        a.remember_preview(self.con, 'socket', '%1', '123', user='new task', transcript_path=str(fresh))
        self.assertEqual(self.card_preview()['users'], ['new task'])

    def test_hook_on_the_same_transcript_means_the_session_continued(self):
        self.send('/new')
        a.remember_preview(self.con, 'socket', '%1', '123', user='still here', transcript_path=str(self.old))
        self.assertEqual(self.row()['reset_path'], '')
        self.assertIn('still here', self.card_preview()['users'])

    def test_not_a_reset(self):
        for text, extra in (('/new please', {}), ('new', {}), ('', {'files': ['a' * 32 + '.txt']})):
            with self.subTest(text=text), patch.object(a, 'upload_path', return_value=Path('/x')):
                self.send(text, **extra)
                self.assertEqual(self.card_preview()['agent'], 'old answer')
        self.assertFalse(a.is_new_session_command('/new', files=['f']))
        self.assertFalse(a.is_new_session_command('/new', images=['i']))

    def test_working_agent_keeps_its_card(self):
        a.record(self.con, 'socket', '%1', '123', 'claude', 'RUNNING', 'Working')
        self.send('/new')
        self.assertEqual(self.row()['state'], 'RUNNING')
        self.assertEqual(self.row()['reset_path'], '')

    def test_failed_send_resets_nothing(self):
        with patch.object(a, 'send_to_pane', return_value='pane not found or pid mismatch'):
            self.assertEqual(a.dispatch_send({'pane': '%1', 'pid': '123', 'text': '/new'})[0], 409)
        self.assertEqual(self.card_preview()['agent'], 'old answer')

    def test_reset_failure_does_not_fail_the_send(self):
        with patch.object(a, 'send_to_pane', return_value=None), \
             patch.object(a, 'reset_pane_conversation', side_effect=RuntimeError('boom')):
            code, body = a.dispatch_send({'pane': '%1', 'pid': '123', 'text': '/new'})
        self.assertEqual((code, body['ok']), (200, True))
        self.assertIn('boom', (a.STATE / 'hook-errors.log').read_text())

    def test_untracked_pane_is_ignored(self):
        self.assertFalse(a.reset_pane_conversation('socket', '%9', '999'))


if __name__ == '__main__':
    unittest.main()

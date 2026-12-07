import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import attention as a
import codex_observer as observer


class GrokTests(unittest.TestCase):
    target = ('sock', '%1', '123')

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for ctx in (patch.object(a, 'STATE', self.root), patch.object(a, 'publish_view_revision'),
                    patch.object(a, 'maybe_notify_wait')):
            ctx.start()
            self.addCleanup(ctx.stop)
        self.db = a.db()
        self.addCleanup(self.db.close)

    def row(self):
        return dict(self.db.execute('SELECT * FROM panes').fetchone())

    def event(self, event, session='one', agent='grok', **data):
        payload = dict(data, sessionId=session)
        with patch.object(a, 'grok_hook_target', return_value=self.target), \
             patch.object(a.sys, 'stdin', io.StringIO(json.dumps(payload))), \
             patch.object(a.sys, 'stdout', new_callable=io.StringIO) as output:
            a.event_command(agent, event)
        self.assertEqual(json.loads(output.getvalue()), {})

    def test_native_events_track_only_the_visible_turn(self):
        self.event('SessionStart')
        self.event('UserPromptSubmit', promptId='first', prompt='Build the UI')
        self.event('PreToolUse', toolName='ask_user_question')
        self.assertEqual(self.row()['state'], 'WAIT')
        self.event('PostToolUse', subagentType='explorer')
        self.assertEqual(self.row()['state'], 'WAIT')
        self.event('PostToolUse')
        self.assertEqual(self.row()['state'], 'RUNNING')
        self.event('Notification', notificationType='permission_prompt')
        self.assertEqual(self.row()['state'], 'WAIT')
        self.event('UserPromptSubmit', promptId='second', prompt='Try again')
        self.event('StopCancelled', promptId='first')
        self.assertEqual(self.row()['state'], 'RUNNING')
        self.event('Stop', promptId='second', lastAssistantMessage='Done.')
        row = self.row()
        self.assertEqual((row['state'], row['needs_review'], row['preview_agent']), ('IDLE', 1, 'Done.'))
        self.assertEqual(json.loads(row['preview_users']), ['Build the UI', 'Try again'])
        self.event('Stop', reason='channel_closed')
        self.event('SessionEnd')
        self.assertEqual(self.row()['revision'], row['revision'])
        self.event('SessionStart', session='two')
        self.assertEqual((self.row()['preview_agent'], self.row()['preview_users']), ('', '[]'))
        self.event('StopFailure', session='two')
        self.assertIn('error', self.row()['reason'])
        self.event('StopCancelled', session='two')
        self.assertIn('Interrupted', self.row()['reason'])
        self.assertEqual(a.resolve_transcript_path(self.db, dict(self.row(), transcript_path=__file__), {}), '')

    def test_compatibility_hooks_are_passive(self):
        with patch.dict(a.os.environ, {'GROK_HOOK_EVENT': 'pre_tool_use', 'GROK_SESSION_ID': 'one'}), \
             patch.object(a, 'hook_target') as lookup:
            self.event('PreToolUse', agent='claude')
            self.event('preToolUse', agent='cursor')
            lookup.assert_not_called()
        self.assertEqual(self.db.execute('SELECT count(*) FROM panes').fetchone()[0], 0)

    def test_detached_hooks_require_a_unique_foreground_grok_client(self):
        path = self.root / 'active_sessions.json'
        session = {'session_id': 'one', 'pid': 234}
        with patch.dict(a.os.environ, {'GROK_HOME': str(self.root)}), \
             patch.object(a, 'hook_target', return_value=self.target) as ancestry, \
             patch.object(a.subprocess, 'run') as ps:
            path.write_text(json.dumps([session]))
            ps.return_value.stdout = '234 234 /bin/grok --always-approve'
            self.assertEqual(a.grok_hook_target('one'), self.target)
            ancestry.assert_called_once_with(234)
            for line in ('234 567 grok', '234 234 grok -p hi', '234 234 zsh', '234 234 grok agent'):
                ps.return_value.stdout = line
                self.assertIsNone(a.grok_hook_target('one'), line)
            ps.return_value.stdout = '234 234 grok'
            self.assertIsNone(a.grok_hook_target('other'))
            path.write_text(json.dumps([session, dict(session, session_id='two')]))
            self.assertIsNone(a.grok_hook_target('one'))

    def test_observe_live_composer_and_preserve_hook_wait(self):
        title = '⠹ - Thinking - Setup - Pstack - grok'
        self.assertEqual(a.pane_session_title(title, command='agent-host-2.0.'), 'Setup - Pstack')
        self.assertEqual(a.pane_session_title('Setup - Pstack - grok', command='grok'), 'Setup - Pstack')
        live = {self.target[1:]: {'command': 'agent-host-2.0.', 'pane_title': title}}
        running = '│ ❯   │\n╰──────╯\n Shift+Tab:mode │ Ctrl+c:cancel │ Ctrl+.:shortcuts [unified]'
        idle = running.replace('Ctrl+c:cancel', 'Enter:send')
        with patch.object(observer, 'tmux', return_value=running) as capture:
            observer.observe_grok(self.db, 'sock', live)
            self.assertEqual(self.row()['state'], 'RUNNING')
            self.event('Notification', notificationType='permission_prompt')
            self.db.execute('UPDATE panes SET last_event_time=0')
            self.db.commit()
            observer.observe_grok(self.db, 'sock', live)
            self.assertEqual(self.row()['state'], 'WAIT')
            capture.return_value = idle
            observer.observe_grok(self.db, 'sock', live)
            self.assertEqual((self.row()['state'], self.row()['needs_review']), ('IDLE', 1))
            self.assertIsNone(observer.grok_screen(running, 'shell'))
            self.assertIsNone(observer.grok_screen('Ctrl+c:cancel in some output', title))

    def test_observe_live_watchers_until_the_panel_clears(self):
        title = 'Review checks - grok'
        live = {self.target[1:]: {'command': 'agent-host-2.0.', 'pane_title': title}}
        composer = ('  ╭──────╮\n  │ ❯  │\n  ╰──────╯\n\n'
                    '  Space:prompt │ Ctrl+.:shortcuts [unified]')
        watchers = '   ▾ Watchers 1\n   : Poll checks\n\n'
        with patch.object(observer, 'tmux', return_value=watchers + composer) as capture:
            observer.observe_grok(self.db, 'sock', live)
            self.assertEqual(self.row()['state'], 'RUNNING')
            with self.db:
                self.db.execute('UPDATE panes SET last_event_time=0')
            capture.return_value = composer
            observer.observe_grok(self.db, 'sock', live)
            self.assertEqual((self.row()['state'], self.row()['needs_review']), ('IDLE', 1))
            self.event('Notification', notificationType='permission_prompt')
            with self.db:
                self.db.execute('UPDATE panes SET last_event_time=0')
            capture.return_value = watchers.replace(': Poll', '⁙ Poll') + composer
            observer.observe_grok(self.db, 'sock', live)
            self.assertEqual(self.row()['state'], 'WAIT')

        for screen in (watchers.replace('Watchers 1', 'Watchers 0') + composer,
                       watchers + '     The watcher cleared.\n\n' + composer,
                       '   ▾ Watchers 1\n\n' + composer):
            with self.subTest(screen=screen):
                self.assertEqual(observer.grok_screen(screen, title)[0], 'IDLE')

    def test_observe_foreground_wait_for_task_output(self):
        title = 'Review checks - grok'
        live = {self.target[1:]: {'command': 'agent-host-2.0.', 'pane_title': title}}
        composer = ('  ╭──────╮\n  │ ❯  │\n  ╰──────╯\n\n'
                    '  Shift+Tab:mode  │  Ctrl+.:shortcuts [unified]')
        task = '   ▾ Tasks 1\n   ⁙ Run checks 39s\n\n'
        waiting = '   ⠹ Waiting on task output… 15s      25s ⇣191k [stop]\n\n'
        with patch.object(observer, 'tmux', return_value=waiting + task + composer) as capture:
            observer.observe_grok(self.db, 'sock', live)
            self.assertEqual(self.row()['state'], 'RUNNING')
            with self.db:
                self.db.execute('UPDATE panes SET last_event_time=0')
            capture.return_value = task.replace('⁙', '✓') + composer
            observer.observe_grok(self.db, 'sock', live)
            self.assertEqual((self.row()['state'], self.row()['needs_review']), ('IDLE', 1))

        for marker in '⋅:⁙⸬':
            with self.subTest(marker=marker):
                screen = task.replace('⁙', marker) + composer
                self.assertEqual(observer.grok_screen(screen, title)[0], 'RUNNING')
        mixed = task.replace('Tasks 1', 'Tasks 2\n   ✓ Finished command')
        self.assertEqual(observer.grok_screen(mixed + composer, title)[0], 'RUNNING')
        self.assertEqual(observer.grok_screen(waiting + composer, title)[0], 'RUNNING')
        self.assertEqual(observer.grok_screen(waiting + '  Task completed\n\n' + composer, title)[0], 'IDLE')

    def test_shell_reclaim_settles_a_turn_after_the_client_disappears(self):
        self.event('UserPromptSubmit', promptId='first', prompt='Run checks')
        with self.db:
            self.db.execute('UPDATE panes SET last_event_time=0')
        live = {self.target[1:]: {'command': 'zsh'}}
        observer.observe_grok(self.db, 'sock', live)
        self.assertEqual((self.row()['state'], self.row()['needs_review']), ('IDLE', 1))
        revision = self.row()['revision']
        observer.observe_grok(self.db, 'sock', live)
        self.assertEqual(self.row()['revision'], revision)

import json
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import attention as a
from attention import retry_delay


class AgentRetryTests(unittest.TestCase):
    key = ('socket', '%91', '12345')

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.object(a, 'STATE', self.root))
        self.enterContext(patch.object(a, 'retry_limits', return_value=(5, 1200)))
        self.enterContext(patch.object(a, 'publish_view_revision'))
        self.con = a.db()
        self.addCleanup(self.con.close)
        self.now = time.time()
        self.enterContext(patch.object(a.time, 'time', side_effect=lambda: self.now))
        self.enterContext(patch.object(a, 'retry_delay', return_value=10))
        self.focus = self.enterContext(patch.object(a, 'retry_focused', return_value=False))
        a.record(self.con, *self.key, 'agy', 'IDLE', 'Agent stopped with an error', True)

    def observation(self, failure='error-1', phase='failed', draft='', **kwargs):
        return dict(session_id='session', task_id='task', phase=phase, failure_id=failure,
                    draft=draft, ready=draft == '', can_retry=True, reason='429', **kwargs)

    def observe(self, observation=None, refresh=None, agent='agy', cli_pid=814, key=None):
        observation = observation or self.observation()
        a.observe_agent_retry(self.con, *(key or self.key), agent, cli_pid, observation,
                              refresh or Mock(return_value=observation))
        return a.retry_row(self.con, key or self.key)[0]

    def action(self, action, revision=None, key=None):
        key = key or self.key
        revision = a.retry_row(self.con, key)[1] if revision is None else revision
        with patch.object(a, 'live_pane_meta', return_value={'pane': key[1]}):
            return a.local_retry_action(key, revision, action)

    def schedule(self):
        self.assertEqual(self.observe()['phase'], 'available')
        self.assertEqual(self.action('enable')[0], 200)
        self.assertEqual(self.observe()['next_at'], self.now + 10)

    def test_backoff_is_bounded_and_grows(self):
        bounds = [retry_delay(n, lambda low, high: (low, high)) for n in range(8)]
        self.assertEqual(bounds, [(5, 10), (10, 20), (20, 40), (40, 80)] + [(60, 120)] * 4)

    def test_default_is_opt_in_and_native_wait_does_not_consume_budget(self):
        with patch.object(a, 'paste_to_pane') as paste:
            self.assertEqual(self.observe()['phase'], 'available')
            self.assertEqual(self.action('enable')[0], 200)
            self.assertEqual(self.observe(self.observation(phase='native_retry'))['phase'], 'native_retry')
            quota = self.observe(self.observation(phase='quota_wait', retry_at=self.now + 300, native_resume=True))
            self.assertTrue(quota['native_resume'])
            self.assertEqual(quota['next_at'], self.now + 300)
            self.assertEqual(quota['reserved'], 0)
        paste.assert_not_called()

    def test_one_enter_per_failure_survives_reopening_database(self):
        self.schedule()
        self.now += 10
        refresh = Mock(side_effect=[self.observation(), self.observation(draft='continue')])
        with patch.object(a, 'retry_target_ready', return_value=True), patch.object(a, 'paste_to_pane') as paste, \
             patch.object(a, 'tmux') as tmux:
            sent = self.observe(refresh=refresh)
            self.assertEqual((sent['phase'], sent['sent']), ('working', 1))
            paste.assert_called_once_with(self.key[1], 'continue', self.key[0])
            tmux.assert_called_once_with('send-keys', '-t', self.key[1], 'Enter', sock=self.key[0])
            self.con.close()
            self.con = a.db()
            self.addCleanup(self.con.close)
            self.now += 15
            uncertain = self.observe()
            self.assertEqual((uncertain['phase'], uncertain['sent']), ('blocked', 1))
            self.assertEqual(paste.call_count, 1)
            self.assertEqual(tmux.call_count, 1)

    def test_draft_change_at_paste_time_never_presses_enter(self):
        self.schedule()
        self.now += 10
        refresh = Mock(side_effect=[self.observation(), self.observation(draft='continue plus manual text')])
        with patch.object(a, 'retry_target_ready', return_value=True), patch.object(a, 'paste_to_pane') as paste, \
             patch.object(a, 'tmux') as tmux:
            result = self.observe(refresh=refresh)
            paste.assert_called_once()
            tmux.assert_not_called()
            self.assertEqual((result['phase'], result['reserved'], result['sent']), ('blocked', 1, 0))
            self.assertTrue(result['draft_uncertain'])
        with patch.object(a, 'send_to_pane') as manual:
            pane, pid = self.key[1:]
            payload = dict(pane=pane, pid=pid, text='manual')
            self.assertEqual(a.dispatch_send(payload)[0], 409)
            manual.assert_not_called()
            self.assertFalse(self.observe()['draft_uncertain'])
            manual.return_value = None
            self.assertEqual(a.dispatch_send(payload)[0], 200)

    def test_deadline_can_expire_between_paste_and_enter(self):
        self.schedule()
        self.now += 10
        first = self.observation()
        second = self.observation(draft='continue')

        def refresh():
            if states:
                return states.pop()
            self.now += 1200
            return second

        states = [first]
        with patch.object(a, 'retry_target_ready', return_value=True), patch.object(a, 'paste_to_pane'), \
             patch.object(a, 'tmux') as tmux:
            result = self.observe(refresh=refresh)
        tmux.assert_not_called()
        self.assertTrue(result['draft_uncertain'])

    def test_focus_or_manual_input_cancels_timer(self):
        self.schedule()
        self.now += 10
        self.focus.return_value = True
        refresh = Mock()
        self.assertEqual(self.observe(refresh=refresh)['phase'], 'paused')
        refresh.assert_not_called()
        self.focus.return_value = False
        code, reply = self.action('continue')
        self.assertEqual(code, 200)
        self.assertFalse(reply['retry']['can_continue'])
        a.pause_retry_for_manual_input(self.con, *self.key[1:])
        self.assertEqual(self.observe(refresh=refresh)['phase'], 'paused')
        refresh.assert_not_called()

    def test_manual_send_fails_fast_when_an_automatic_send_holds_the_pane(self):
        pane, pid = self.key[1:]
        with a.retry_input_lock(pane, pid) as acquired, patch.object(a, 'send_to_pane') as send:
            self.assertTrue(acquired)
            self.assertEqual(a.dispatch_send({'pane': pane, 'pid': pid, 'text': 'manual'})[0], 409)
        send.assert_not_called()

    def test_caps_and_reset_on_new_task(self):
        self.schedule()
        old = a.retry_row(self.con, self.key)[0]
        near_cap = dict(old, reserved=5, sent=5)
        self.assertEqual(a.next_retry_state(near_cap, 'agy', 814, self.observation('new'), self.now)['phase'], 'exhausted')
        self.now += 1200
        self.assertEqual(self.observe(self.observation('new'))['phase'], 'exhausted')
        new_task = {**self.observation('another'), 'task_id': 'different-task'}
        fresh = self.observe(new_task)
        self.assertEqual((fresh['phase'], fresh['sent'], fresh['enabled']), ('scheduled', 0, True))
        new_session = self.observe({**new_task, 'session_id': 'another-session'})
        self.assertFalse(new_session['enabled'])

    def test_retry_after_and_stale_revision(self):
        self.schedule()
        stale_revision = a.retry_row(self.con, self.key)[1]
        observation = self.observation(retry_at=self.now + 300)
        self.assertEqual(self.observe(observation)['next_at'], self.now + 300)
        self.assertEqual(self.action('disable', stale_revision)[0], 409)
        self.assertEqual(self.action('continue')[0], 409)
        self.assertEqual(self.action('disable')[0], 200)
        self.assertEqual(self.observe(observation)['phase'], 'available')

    def test_codex_failure_is_visible_without_send_capability(self):
        observation = {**self.observation(), 'can_retry': False}
        with patch.object(a, 'paste_to_pane') as paste:
            self.assertEqual(self.observe(observation, agent='codex')['phase'], 'blocked')
            self.assertEqual(self.action('enable')[0], 200)
            result = self.observe(observation, agent='codex')
            self.assertEqual(result['phase'], 'blocked')
            self.assertFalse(a.retry_public(result, 1)['can_continue'])
        paste.assert_not_called()

    def test_attention_counts_use_running_during_retry_and_wait_when_exhausted(self):
        self.schedule()
        live = {self.key[1:]: {'pane': self.key[1], 'pid': self.key[2]}}
        row = a.items(self.con, self.key[0], live, True)[0][0]
        self.assertEqual(a.attention_category(row), 'running')
        self.assertFalse(row['pending'])
        self.now += 1200
        self.observe()
        self.con.execute("UPDATE panes SET acknowledged=revision,snoozed_revision=revision,snoozed_until=?", (self.now + 100,))
        row = a.items(self.con, self.key[0], live, True)[0][0]
        self.assertEqual(a.attention_category(row), 'wait')
        self.assertEqual(row['retry']['phase'], 'exhausted')
        self.assertTrue(row['pending'])

    def test_claude_hook_keeps_task_across_continue_and_distinguishes_quota(self):
        common = {'session_id': 'claude-thread', 'transcript_path': '/tmp/claude-transcript'}
        self.now += 1
        a.remember_claude_retry_hook(self.con, self.key, 'UserPromptSubmit', dict(common, prompt='Run tests'))
        original = a.agent_retry_hook(self.con, *self.key)
        a.remember_claude_retry_hook(
            self.con, self.key, 'StopFailure',
            dict(common, error='server_error', error_details='529 overloaded_error',
                 headers={'Retry-After': '35'},
                 last_assistant_message='API Error: 529 Overloaded'),
        )
        failure = a.agent_retry_hook(self.con, *self.key)
        self.assertTrue(failure['can_retry'])
        self.assertEqual(failure['retry_at'], self.now + 35)
        a.remember_claude_retry_hook(self.con, self.key, 'UserPromptSubmit', dict(common, prompt='continue'))
        a.remember_claude_retry_hook(
            self.con, self.key, 'StopFailure',
            dict(common, error='rate_limit', last_assistant_message='Usage limit reached, resets at 15:40'),
        )
        quota = a.agent_retry_hook(self.con, *self.key)
        self.assertEqual(quota['phase'], 'quota_wait')
        self.assertFalse(quota['can_retry'])
        self.assertEqual(original['task_id'], quota['task_id'])
        self.assertNotEqual(failure['failure_id'], quota['failure_id'])

    def test_dispatch_forwards_only_bound_action_to_peer(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"ok":true}'
        with patch.object(a, 'local_host_name', return_value='local'), \
             patch.object(a, 'load_peers', return_value=[{'name': 'peer', 'url': 'http://peer'}]), \
             patch.object(a, 'peer_urlopen', return_value=response) as peer:
            code, _ = a.dispatch_retry(dict(host='peer', pane='%91', pid=12345, action='pause', revision=4))
        self.assertEqual(code, 200)
        request = peer.call_args.args[0]
        self.assertEqual(request.full_url, 'http://peer/api/retry')
        self.assertEqual(json.loads(request.data),
                         dict(pane='%91', pid='12345', action='pause', revision=4, _local_only=True))

    @unittest.skipUnless(shutil.which('tmux'), 'tmux is required')
    def test_real_tmux_delivers_continue_once_to_an_isolated_prompt(self):
        socket = str(self.root / 'tmux')
        output = self.root / 'received'
        script = self.root / 'receiver.sh'
        script.write_text("#!/bin/sh\nprintf '> '\nIFS= read -r message\nprintf '%s\\n' \"$message\" > \"$1\"\nsleep 10\n")
        subprocess.run(['tmux', '-S', socket, '-f', '/dev/null', 'new-session', '-d',
                        'sh', str(script), str(output)], check=True)
        self.addCleanup(a.tmux, 'kill-server', check=False, sock=socket)
        pane, pid = a.tmux('display-message', '-p', '#{pane_id} #{pane_pid}', sock=socket).split()
        key = (socket, pane, pid)
        a.record(self.con, *key, 'agy', 'IDLE', 'Agent stopped with an error', True)

        def refresh():
            screen = a.tmux('capture-pane', '-p', '-t', pane, sock=socket)
            return self.observation(draft='continue' if screen.endswith('> continue') else '')

        for _ in range(50):
            if a.tmux('capture-pane', '-p', '-t', pane, sock=socket).endswith('>'):
                break
            time.sleep(.02)
        self.observe(key=key)
        self.assertEqual(self.action('enable', key=key)[0], 200)
        self.observe(key=key)
        self.now += 10
        result = self.observe(refresh=refresh, key=key)
        self.assertEqual(result['sent'], 1)
        for _ in range(50):
            if output.is_file():
                break
            time.sleep(.02)
        self.assertEqual(output.read_text(), 'continue\n')

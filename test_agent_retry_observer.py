from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import codex_observer as observer


RULE = '─' * 30
ERROR_ID = '16f09016-ed29-4f07-b04b-e2a90cca2377-32'
AGY_429 = ('⚠ Resource exhausted. Please try again later. Please refer to '
           'https://cloud.google.com/vertex-ai/generative-ai/docs/error-code-429 for more details.')
AGY_ERROR = 'API error (attempt 8): RESOURCE_EXHAUSTED (code 429): Resource exhausted'
AGY_QUOTA = ('⚠ Individual quota reached. Please upgrade your subscription to increase your limits. '
             'Resets in 49m37s.')
AGY_QUOTA_ID = '1eda8eb8-983b-4c69-bfdf-1369480fd364-486'
CLAUDE_ERROR = 'API Error: 529 Overloaded'
CODEX_FOOTER = 'GPT high · /project · Fix a bug\n← for agents · ? for shortcuts'
CODEX_REPLY = '› Ask Codex to do anything\n\n' + CODEX_FOOTER


def agy_screen(before='', draft='', footer='? for shortcuts   auto · Gemini 4 Neon · xhigh'):
    return f'{before}\n{RULE}\n> {draft}\n{RULE}\n{footer}'


def claude_screen(before=CLAUDE_ERROR, draft='', footer='⏵⏵ auto mode on'):
    return f'{before}\n{RULE}\n❯ {draft}\n{RULE}\n{footer}'


class RetryObserverTests(unittest.TestCase):
    def setUp(self):
        work = self.enterContext(tempfile.TemporaryDirectory())
        self.agy_transcript = Path(work) / 'agy-session' / '.system_generated/logs/transcript.jsonl'
        self.agy_transcript.parent.mkdir(parents=True)
        self.codex_rollout = Path(work) / 'rollout.jsonl'
        self.agy_user = {'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'step_index': 10,
                         'content': '<USER_REQUEST>Fix a bug</USER_REQUEST>'}
        self.agy_error = {'type': 'ERROR_MESSAGE', 'source': 'SYSTEM', 'status': 'DONE',
                          'step_index': 31, 'error': AGY_ERROR, 'created_at': '2026-11-30T17:18:40Z'}
        self.agy_output = f'{AGY_429}\nError ID: {ERROR_ID}'
        self.claude_hook = {'session_id': 'claude-session', 'task_id': 'user-turn',
                            'phase': 'failed', 'failure_id': 'turn:server_error',
                            'screen_error': CLAUDE_ERROR, 'can_retry': True}

    def write_rows(self, path, *rows):
        path.write_text(''.join(json.dumps(row) + '\n' for row in rows))

    def test_agy_matches_latest_terminal_429_to_typed_transcript(self):
        self.write_rows(self.agy_transcript, self.agy_user, self.agy_error)
        result = observer.agy_retry_observation(agy_screen(self.agy_output), self.agy_transcript)
        self.assertEqual((result['session_id'], result['task_id']), ('agy-session', '10'))
        self.assertEqual((result['phase'], result['failure_id']), ('failed', ERROR_ID))
        self.assertTrue(result['ready'])
        self.assertTrue(result['can_retry'])
        self.assertEqual(result['draft'], '')
        self.assertEqual(observer.agy_screen_model(agy_screen(self.agy_output)), ('Gemini 4 Neon', 'xhigh'))

    def test_agy_individual_quota_wait_uses_latest_visible_reset_countdown(self):
        # Live Antigravity logs the user turn, but not an ERROR_MESSAGE for individual quota.
        continue_row = self.agy_user | {
            'content': '<USER_REQUEST>繼續</USER_REQUEST>', 'step_index': 20,
        }
        self.write_rows(self.agy_transcript, self.agy_user, continue_row)
        stale = ('⚠ Individual quota reached. Please upgrade your subscription to increase your limits. '
                 'Resets in 2h34m4s.\nError ID: 1eda8eb8-983b-4c69-bfdf-1369480fd364-482')
        screen = agy_screen(f'{stale}\n{AGY_QUOTA}\nError ID: {AGY_QUOTA_ID}')
        with patch.object(observer.time, 'time', return_value=1_000_000.0):
            result = observer.agy_retry_observation(screen, self.agy_transcript)
        self.assertEqual(result['phase'], 'quota_wait')
        self.assertEqual(result['failure_id'], AGY_QUOTA_ID)
        # 「繼續」is a real user turn id in Antigravity; English "continue" is the only skip.
        self.assertEqual(result['task_id'], '20')
        self.assertFalse(result.get('can_retry', False))
        self.assertFalse(result.get('native_resume', False))
        self.assertEqual(result['retry_at'], 1_000_000.0 + 49 * 60 + 37)
        self.assertIn('配額', result['reason'])
        self.assertIn('重置', result['reason'])
        # A completed planner response means the visible quota text is only scrollback.
        self.write_rows(
            self.agy_transcript, self.agy_user, continue_row,
            {'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE', 'step_index': 33},
        )
        self.assertEqual(
            observer.agy_retry_observation(screen, self.agy_transcript)['phase'], 'idle',
        )

    def test_agy_retries_with_background_rows_and_a_footer_full_of_counts(self):
        self.write_rows(self.agy_transcript, self.agy_user, self.agy_error)
        # agy lists five rows plus a "more" line, which pushes the composer ten lines up.
        rows = [f'  ● [15:54:12] sleep {n} running' for n in range(82, 77, -1)] + ['  ↓ 7 more', RULE]
        footers = ('? for shortcuts   auto · Gemini 4 Neon (Extra High) · xhigh',
                   '? for shortcuts   auto · Gemini Neon · high · 12 task(s) · /tasks')
        for footer in footers:
            with self.subTest(footer=footer):
                captured = '\n'.join([self.agy_output, RULE, '> ', RULE, *rows, footer])
                result = observer.agy_retry_observation(captured, self.agy_transcript)
                self.assertEqual((result['phase'], result.get('failure_id')), ('failed', ERROR_ID))

    def test_agy_retains_error_while_exact_continue_is_staged_but_blocks_draft(self):
        self.write_rows(self.agy_transcript, self.agy_user, self.agy_error)
        for draft in ('continue', 'my draft'):
            result = observer.agy_retry_observation(agy_screen(self.agy_output, draft), self.agy_transcript)
            self.assertEqual((result['failure_id'], result['draft']), (ERROR_ID, draft))
            self.assertFalse(result['ready'])
        result = observer.agy_retry_observation(
            agy_screen(self.agy_output, 'continue\nmore text'), self.agy_transcript,
        )
        self.assertEqual(result['phase'], 'unknown')

    def test_agy_ignores_native_retry_and_historical_or_untyped_errors(self):
        self.write_rows(self.agy_transcript, self.agy_user, self.agy_error)
        native = agy_screen(self.agy_output + '\n⡿  Model unavailable (attempt 1/9), retrying in 3s...',
                            footer='esc to cancel   auto · Gemini 4 Neon · xhigh')
        result = observer.agy_retry_observation(native, self.agy_transcript)
        self.assertEqual(result['phase'], 'native_retry')
        self.assertFalse(result.get('can_retry', False))
        for output in (self.agy_output.replace('-32', '-31'), self.agy_output + '\nNew output',
                       'The docs mention ' + self.agy_output):
            self.assertEqual(
                observer.agy_retry_observation(agy_screen(output), self.agy_transcript)['phase'], 'unknown',
            )
        for row in (self.agy_error | {'source': 'MODEL'}, self.agy_error | {'type': 'PLANNER_RESPONSE'},
                    self.agy_error | {'error': 'Invalid credentials (code 401)'}):
            self.write_rows(self.agy_transcript, self.agy_user, row)
            result = observer.agy_retry_observation(agy_screen(self.agy_output), self.agy_transcript)
            self.assertFalse(result.get('can_retry', False))
        self.write_rows(self.agy_transcript, self.agy_user, self.agy_error)
        with self.agy_transcript.open('a') as f:
            f.write('{"type":"USER_IN')
        self.assertEqual(
            observer.agy_retry_observation(agy_screen(self.agy_output), self.agy_transcript)['phase'], 'unknown',
        )

    def test_agy_keeps_budget_across_continuations_and_forgets_a_stale_error(self):
        continue_row = self.agy_user | {'content': '<USER_REQUEST>continue</USER_REQUEST>', 'step_index': 20}
        self.write_rows(self.agy_transcript, self.agy_user, continue_row, self.agy_error)
        result = observer.agy_retry_observation(agy_screen(self.agy_output), self.agy_transcript)
        self.assertEqual(result['task_id'], '10')
        self.write_rows(self.agy_transcript, self.agy_user, self.agy_error,
                        continue_row | {'step_index': 35})
        result = observer.agy_retry_observation(agy_screen(self.agy_output), self.agy_transcript)
        self.assertEqual(result['phase'], 'unknown')
        self.write_rows(self.agy_transcript, self.agy_user, self.agy_error,
                        {'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE', 'step_index': 33})
        self.assertEqual(
            observer.agy_retry_observation(agy_screen(self.agy_output), self.agy_transcript)['phase'], 'idle',
        )

    def test_agy_refresh_checks_live_ancestry_before_reading_pane_or_transcript(self):
        with patch.object(observer, 'processes', return_value={123: (1, 'zsh')}), \
                patch.object(observer, 'tmux') as tmux:
            self.assertEqual(observer._retry_screen('sock', '%1', '123', 456, observer.native_agy_pids), '')
        tmux.assert_not_called()

    def test_claude_requires_current_matched_stop_failure_and_confirmed_composer(self):
        for draft in ('', 'continue'):
            result = observer.claude_retry_observation(claude_screen(draft=draft), self.claude_hook)
            self.assertEqual(result['failure_id'], 'turn:server_error')
            self.assertEqual(result['draft'], draft)
            self.assertEqual(result['ready'], draft == '')
            self.assertTrue(result['can_retry'])
        for screen in (claude_screen('API Error: 401 Unauthorized'), claude_screen(CLAUDE_ERROR + '\nMore output'),
                       claude_screen(draft='continue\nmore text'), claude_screen().replace(RULE, '')):
            self.assertEqual(observer.claude_retry_observation(screen, self.claude_hook)['phase'], 'unknown')
        working = claude_screen(footer='⏵⏵ auto mode on · esc to interrupt')
        self.assertEqual(observer.claude_retry_observation(working, self.claude_hook)['phase'], 'working')
        result = observer.claude_retry_observation(
            claude_screen(), self.claude_hook | {'transcript_path': '/old'}, {'state': 'IDLE', 'transcript_path': '/new'},
        )
        self.assertEqual(result['phase'], 'unknown')
        result = observer.claude_retry_observation(claude_screen(), self.claude_hook | {'phase': 'working'})
        self.assertFalse(result.get('can_retry', False))

    def test_claude_native_quota_wait_takes_precedence_over_retry_hook(self):
        native = claude_screen(footer='Continuing automatically at 3:40pm · Esc to cancel')
        result = observer.claude_retry_observation(native, self.claude_hook)
        self.assertEqual((result['phase'], result['native_resume']), ('quota_wait', True))
        self.assertFalse(result.get('can_retry', False))
        stopped = claude_screen(footer='Usage limit has reset · Press Enter to continue')
        self.assertEqual(observer.claude_retry_observation(stopped, self.claude_hook)['phase'], 'blocked')

    def test_claude_native_reset_parses_only_known_local_time(self):
        time = datetime(2026, 12, 1, 16, 30).timestamp()
        for label, target in (
            ('at 5pm', datetime(2026, 12, 1, 17)),
            ('at 3:40pm', datetime(2026, 12, 2, 15, 40)),
            ('at Dec 2, 8am', datetime(2026, 12, 2, 8)),
        ):
            self.assertEqual(observer.claude_reset_time(label, time), target.timestamp())
        for label in ('shortly', 'when your usage limit resets', 'at Dec 39, 3pm', 'at Dec 1, 11am',
                      'at Dec 2, 13am', 'at Dec 16, 8am', 'at 3pm (foreign timezone)'):
            self.assertIsNone(observer.claude_reset_time(label, time))
        native = claude_screen(footer='Continuing automatically at 3:40pm · Esc to cancel')
        with patch.object(observer, 'claude_uses_local_clock', return_value=False):
            self.assertIsNone(observer.claude_retry_observation(native, self.claude_hook, cli_pid=456)['retry_at'])
        time = datetime(2026, 12, 1, 16, 30, 15).timestamp()
        self.assertEqual(observer.claude_reset_time('at 4:30pm', time), datetime(2026, 12, 1, 16, 30).timestamp())

    def test_claude_native_529_wrapped_error_effort_footer_and_placeholder(self):
        message = ('API Error: 529 Overloaded. This is a server-side issue, usually temporary — try again '
                   'in a moment. If it persists, check your inference gateway (127.0.0.1:51111).')
        output = ('⏺ ' + message.replace(' inference gateway', '\n  inference gateway')
                  + '\n                         ◐ medium · /effort')
        hook = self.claude_hook | {'screen_error': message}
        for draft in ('Resend your message to try again', 'continue'):
            screen = claude_screen(output + '\n' + observer._CLAUDE_TMUX_CHROME, draft).replace('❯ ', '❯\u00a0')
            result = observer.claude_retry_observation(screen, hook)
            self.assertTrue(result['can_retry'])
            self.assertEqual(result['draft'], 'continue' if draft == 'continue' else '')
            self.assertEqual(result['ready'], draft != 'continue')

    def test_codex_native_retry_quota_and_interrupt_do_not_arm_retry(self):
        def scan(screen, reason='Response finished; review needed'):
            return observer.codex_retry_observation(
                screen, 'thread', self.codex_rollout, (('IDLE', reason, True), 0, 'turn'),
            )

        native = '• Reconnecting... 2/5 (0s • esc to interrupt)\n' + CODEX_REPLY
        self.assertEqual(scan(native)['phase'], 'native_retry')
        self.assertEqual(scan('■ You’ve hit your usage limit.\n' + CODEX_REPLY)['phase'], 'quota_wait')
        stopped = '■ Conversation interrupted - use /feedback if something went wrong\n' + CODEX_REPLY
        self.assertEqual(scan(stopped, 'Interrupted; review current work')['phase'], 'blocked')
        self.assertFalse(scan('  ■ unexpected status 503 Service Unavailable\n' + CODEX_REPLY).get('can_retry'))

    def test_codex_requires_real_renderer_and_latest_root_completion_for_503(self):
        def scan(screen=CODEX_REPLY):
            return observer.codex_retry_observation(
                screen, 'thread', self.codex_rollout, (('IDLE', 'Response finished', True), 0, 'turn'),
            )

        output = 'unexpected status 503 Service Unavailable: fixture'
        terminal = {'type': 'event_msg', 'payload': {'type': 'task_complete', 'turn_id': 'turn',
                                                     'last_agent_message': None}}
        user = {'type': 'response_item', 'timestamp': 'substantive-input',
                'payload': {'type': 'message', 'role': 'user',
                            'content': [{'type': 'input_text', 'text': 'Fix a bug'}]}}
        self.write_rows(self.codex_rollout, user, terminal)
        stopped = f'■ {output}\n{CODEX_REPLY}'
        result = scan(stopped)
        self.assertEqual(result['phase'], 'failed')
        self.assertTrue(result['can_retry'])
        self.assertTrue(result['ready'])
        self.assertEqual(result['task_id'], 'substantive-input')
        self.assertEqual(result['draft'], '')
        staged = f'■ {output}\n› continue\n  GPT high · /project · Fix a bug\n  ⚠ 1 warning · f2 to view'
        result = scan(staged)
        self.assertEqual(result['draft'], 'continue')
        self.assertTrue(result['can_retry'])
        self.assertFalse(result['ready'])
        self.assertFalse(scan(staged.replace('continue', 'unrelated draft')).get('can_retry', False))
        self.assertFalse(scan(stopped.replace('503 Service Unavailable', '502 Bad Gateway'))['can_retry'])
        self.write_rows(self.codex_rollout, user, terminal, user)
        self.assertFalse(scan(stopped)['can_retry'])
        for outcome in ({'last_agent_message': 'Done'}, {'turn_id': 'old'}, {'type': 'turn_aborted'}):
            self.write_rows(self.codex_rollout, user, terminal | {'payload': terminal['payload'] | outcome})
            self.assertFalse(scan(stopped)['can_retry'])
        self.assertEqual(scan(f'{output}\n{CODEX_REPLY}')['phase'], 'idle')


if __name__ == '__main__':
    unittest.main()

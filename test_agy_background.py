"""Antigravity turns that end while shells, timers or subagents are still running.

Screens and payload fields are copied from live agy 1.6.2 captures.
"""
from contextlib import closing
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import attention as a
import codex_observer as observer


RULE = '─' * 45
FOOTER = '? for shortcuts     auto · Gemini Neon · high'
SHELL_ROW = '  ● [15:34:02] sleep 60 && echo th... running'
TIMER_ROW = '  ● [15:32:40] 1m timer running'
SUBAGENT_ROW = '  ● Agent(self: Sleep 70 Probe Runner)   · 6s'
BACKGROUND = ('RUNNING', a.BACKGROUND_WAIT + 'task')
SOCK, PANE, PID = '/tmp/agy-background-test', '%7', '1000'


def screen(*rows, body='  Waiting for it to finish.', footer=FOOTER):
    below = [*rows, RULE] if rows else []
    return '\n'.join([body, RULE, '>', RULE, *below, footer])


# agy 1.6.2's ask_question dialog; the footer keeps saying "esc to cancel" beneath it.
QUESTION_DIALOG = '\n'.join([
    '? Please pick between option A and option B.', 'Question', RULE,
    'Question 1/1: Please pick between option A and option B.', '> 1. Option A', '  2. Option B',
    '  3. Write-in...', '  ↑/↓ Navigate · enter Select · esc Skip',
    'esc to cancel      auto · Gemini Neon · high · ⚑ 1 needs you · alt+[ agents',
])


def stop(**extra):
    return {'terminationReason': 'NO_TOOL_CALL', 'conversationId': 'root', 'rootConversationId': 'root',
            'executionNum': 0, **extra}


class ClassifyTests(unittest.TestCase):
    def test_stop_with_background_work_stays_running(self):
        self.assertEqual(a.classify('agy', 'Stop', stop(fullyIdle=False)), BACKGROUND)

    def test_stop_when_fully_idle_or_unreported_asks_for_review(self):
        for extra in ({'fullyIdle': True}, {}):
            with self.subTest(extra=extra):
                self.assertEqual(a.classify('agy', 'Stop', stop(**extra))[0], 'IDLE')

    def test_a_question_wins_over_background_work(self):
        for ending in ('要我繼續嗎？', 'Proceed?\n'):
            with self.subTest(ending=ending):
                state = a.classify('agy', 'Stop', stop(fullyIdle=False, last_assistant_message=ending))
                self.assertEqual(state[:2], ('IDLE', a.QUESTION_REASON))

    def test_interrupt_and_error_win_over_background_work(self):
        for extra in ({'terminationReason': 'USER_CANCELED'}, {'terminationReason': 'ERROR'}, {'error': 'boom'}):
            with self.subTest(extra=extra):
                self.assertEqual(a.classify('agy', 'Stop', stop(fullyIdle=False, **extra))[0], 'IDLE')


class ScreenTests(unittest.TestCase):
    def test_detects_shell_timer_and_subagent_rows(self):
        for row in (SHELL_ROW, TIMER_ROW, SUBAGENT_ROW,
                    '  ● Agent(self: Runner) · Gemini Neon  Working · 1m 5s',
                    '  ● Agent(self: Senior Principal Distribut...'):
            with self.subTest(row=row):
                self.assertTrue(observer.agy_background_rows(screen(row)))

    def test_ignores_idle_screen_and_text_above_the_composer(self):
        self.assertFalse(observer.agy_background_rows(screen()))
        self.assertFalse(observer.agy_background_rows(screen(body=SHELL_ROW)))
        self.assertFalse(observer.agy_background_rows(''))
        dialog = '\n'.join(['Allow this?', '> 1. Yes', '  2. No', SHELL_ROW])
        self.assertFalse(observer.agy_background_rows(dialog))


class FooterTests(unittest.TestCase):
    def test_reads_idle_state_and_model_under_live_footer_variants(self):
        footers = {
            'auto · Gemini 4 Neon (Extra High) · xhigh': ('Gemini 4 Neon', 'xhigh'),
            'auto · Gemini Neon · high · 1 task(s) · /tasks': ('Gemini Neon', 'high'),
            'auto · Gemini Neon (Extra High) · xhigh · 1 task': ('Gemini Neon', 'xhigh'),
            'auto · Gemini Neon · high · 2 subagents · /agents · 6 task(s) · /tasks': ('Gemini Neon', 'high'),
            'auto · Gemini Neon · high · ⚑ 1 needs you · alt+[ agents': ('Gemini Neon', 'high'),
        }
        for footer, model in footers.items():
            with self.subTest(footer=footer):
                captured = screen(footer='? for shortcuts      ' + footer)
                self.assertEqual(observer.agy_screen(captured)[0], 'IDLE')
                self.assertEqual(observer.agy_screen_model(captured), model)


class StateTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        patcher = patch.object(a, 'STATE', Path(directory.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def hook(self, event, payload):
        with patch.object(a.sys, 'stdin', io.StringIO(json.dumps(payload))), \
             patch.object(a.sys, 'stdout', io.StringIO()), \
             patch.object(a, 'hook_target', return_value=(SOCK, PANE, PID)):
            a.event_command('agy', event)

    def row(self):
        with closing(a.db()) as con:
            return dict(con.execute('SELECT * FROM panes WHERE pane=?', (PANE,)).fetchone())

    def observe(self, captured, transcript=''):
        with closing(a.db()) as con:
            con.execute('UPDATE panes SET updated=0,last_event_time=0')
            con.commit()
            with patch.object(observer, 'native_agy_pids', return_value=[2000]), \
                 patch.object(observer, 'agy_transcript_for_pid', return_value=transcript), \
                 patch.object(observer, 'tmux', return_value=captured):
                observer.observe_agy(con, SOCK, [(PANE, PID)], {})
        return self.row()

    def test_waits_through_background_stop_then_asks_for_review(self):
        self.hook('PreInvocation', stop())
        self.hook('Stop', stop(fullyIdle=False))
        self.assertEqual((self.row()['state'], self.row()['reason']), BACKGROUND)
        self.assertEqual(self.observe(screen(SHELL_ROW))['state'], 'RUNNING')
        self.hook('PreInvocation', stop())
        self.hook('Stop', stop(fullyIdle=True))
        self.assertEqual((self.row()['state'], self.row()['needs_review']), ('IDLE', 1))

    def test_subagent_hooks_do_not_replace_the_parent(self):
        self.hook('Stop', stop(fullyIdle=False))
        before = self.row()
        for event, extra in (('PreInvocation', {}), ('Stop', {'fullyIdle': True})):
            self.hook(event, stop(conversationId='child', **extra))
        self.assertEqual(self.row(), before)

    def test_observer_recovers_a_card_already_marked_idle(self):
        self.hook('Stop', stop(fullyIdle=True))
        row = self.observe(screen(TIMER_ROW))
        self.assertEqual((row['state'], row['reason'], row['needs_review']), (*BACKGROUND, 0))

    def test_observer_reads_rows_when_the_footer_lists_subagents_and_tasks(self):
        footer = '? for shortcuts      auto · Gemini Neon · high · 2 subagents · /agents · 6 task(s) · /tasks'
        captured = screen(SUBAGENT_ROW, SHELL_ROW, '  ↓ 3 more', footer=footer)
        self.hook('Stop', stop(fullyIdle=True))
        self.assertEqual(self.observe(captured)['state'], 'RUNNING')

    def test_observer_recovers_a_long_lived_pane_whose_banner_has_scrolled_away(self):
        captured = screen(SHELL_ROW, footer='? for shortcuts      auto · Gemini Neon · high · 1 task · /tasks')
        self.hook('Stop', stop(fullyIdle=True))
        self.assertEqual(self.observe(captured)['state'], 'RUNNING')

    def test_observer_keeps_a_question_while_the_task_row_is_visible(self):
        self.hook('Stop', stop(fullyIdle=False, last_assistant_message='要我繼續嗎？'))
        row = self.observe(screen(SHELL_ROW))
        self.assertEqual((row['state'], row['reason']), ('IDLE', a.QUESTION_REASON))
        self.assertEqual(a.agent_status_phase(row), 'question')

    def test_observer_keeps_an_open_question_dialog_waiting(self):
        self.assertEqual(observer.agy_screen(QUESTION_DIALOG)[0], 'WAIT')
        self.hook('PreToolUse', stop(toolCall={'name': 'ask_question'}))
        self.assertEqual(self.observe(QUESTION_DIALOG)['state'], 'WAIT')

    def view(self):
        with closing(a.db()) as con:
            con.execute('UPDATE panes SET acknowledged=revision')
            con.commit()

    def test_a_viewed_question_returns_to_the_background_wait(self):
        self.hook('Stop', stop(fullyIdle=False, last_assistant_message='要我繼續嗎？'))
        self.assertEqual(self.observe(screen(SHELL_ROW))['state'], 'IDLE')
        self.view()
        row = self.observe(screen(SHELL_ROW))
        self.assertEqual((row['state'], row['reason']), BACKGROUND)

    def test_a_viewed_question_without_background_work_stays_put(self):
        self.hook('Stop', stop(fullyIdle=True, last_assistant_message='要我繼續嗎？'))
        self.view()
        self.assertEqual(self.observe(screen())['state'], 'IDLE')

    def bind_session(self):
        logs = a.STATE / 'brain/root/.system_generated/logs'
        self.hook('Stop', stop(transcriptPath=str(logs / 'transcript_full.jsonl')))
        self.assertEqual(self.row()['session_id'], 'root')
        return logs

    def test_reading_the_compact_transcript_is_not_a_new_conversation(self):
        logs = self.bind_session()
        row = self.observe(screen(), str(logs / 'transcript.jsonl'))
        self.assertEqual((row['session_id'], row['transcript_path']),
                         ('root', str(logs / 'transcript_full.jsonl')))

    def test_another_conversation_still_resets_the_session(self):
        self.bind_session()
        other = a.STATE / 'brain/other/.system_generated/logs/transcript.jsonl'
        row = self.observe(screen(), str(other))
        self.assertEqual((row['session_id'], row['transcript_path']), ('', str(other)))

    def test_observer_releases_the_card_when_the_task_row_disappears(self):
        self.hook('Stop', stop(fullyIdle=False))
        self.assertEqual(self.observe(screen())['state'], 'IDLE')

    def test_observer_releases_the_card_under_footers_agy_screen_cannot_read(self):
        unreadable = {
            'unknown suffix': screen(footer='? for shortcuts   auto · Gemini Neon · high · something new'),
            'draft typed': screen(footer='').replace('\n>\n', '\n> half typed draft\n'),
        }
        for name, captured in unreadable.items():
            with self.subTest(name):
                self.assertIsNone(observer.agy_screen(captured))
                self.hook('PreInvocation', stop())
                self.hook('Stop', stop(fullyIdle=False))
                self.assertEqual(self.observe(captured)['state'], 'IDLE')

    def test_observer_holds_the_card_when_no_composer_is_visible(self):
        self.hook('Stop', stop(fullyIdle=False))
        self.assertEqual(self.observe('  redrawing')['state'], 'RUNNING')

    def test_observer_keeps_an_interrupted_or_failed_turn(self):
        for extra in ({'terminationReason': 'USER_CANCELED'}, {'error': 'boom'}):
            with self.subTest(extra=extra):
                self.hook('PreInvocation', stop())
                self.hook('Stop', stop(fullyIdle=False, **extra))
                self.assertEqual(self.observe(screen(SHELL_ROW))['state'], 'IDLE')


if __name__ == '__main__':
    unittest.main()

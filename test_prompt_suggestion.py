"""Claude's prompt suggestion: captured from its hook, shown only while the composer shows it."""
import io
import json
import os
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import attention as a
import codex_observer as observer

RULE = '\x1b[38;5;244m────────────────────────\x1b[39m'
SUGGESTION = 'go ahead and apply the fix'


def screen(composer):
    """A Claude composer as `tmux capture-pane -p -e -J` returns it (captured from 2.1.355)."""
    return '\n'.join(['● Done.', '', RULE, composer, RULE,
                      '  \x1b[38;5;220m⏵⏵ auto mode on\x1b[39m'])


GHOST = screen('\x1b[39m❯\xa0\x1b[2mgo ahead and apply the fix\x1b[0m')
CUT = screen('\x1b[39m❯\xa0\x1b[2mgo ahead and apply th…\x1b[0m')
TYPED = screen('\x1b[39m❯\xa0go ahead and apply the fix')
EMPTY = screen('\x1b[39m❯\xa0        ')


class GhostTextTests(unittest.TestCase):
    def test_reads_the_dim_text_in_the_composer(self):
        self.assertEqual(observer.claude_ghost_text(GHOST), SUGGESTION)
        self.assertEqual(observer.claude_ghost_text(CUT), 'go ahead and apply th…')

    def test_typed_or_accepted_text_is_not_a_suggestion(self):
        self.assertEqual(observer.claude_ghost_text(TYPED), '')
        self.assertEqual(observer.claude_ghost_text(EMPTY), '')
        self.assertEqual(observer.claude_ghost_text(screen('\x1b[39m❯\xa0go \x1b[2mahead\x1b[0m')), '')

    def test_colour_arguments_are_not_mistaken_for_dim(self):
        for colour in ('38;2;10;2;30', '38;5;2', '48;2;2;2;2'):
            with self.subTest(colour=colour):
                self.assertEqual(observer.claude_ghost_text(screen(f'❯\xa0\x1b[{colour}mhello\x1b[0m')), '')

    def test_dim_carried_over_from_an_earlier_line_is_respected(self):
        captured = '\n'.join([RULE, '❯\xa0\x1b[2mrun the tests', '\x1b[0m' + RULE])
        self.assertEqual(observer.claude_ghost_text(captured), 'run the tests')

    def test_a_prompt_marker_without_the_composer_rule_is_ignored(self):
        self.assertEqual(observer.claude_ghost_text('some output\n❯\xa0\x1b[2mhint\x1b[0m'), '')

    def test_matching_ignores_spacing_and_accepts_a_cut_off_tail(self):
        matches = observer.suggestion_on_screen
        self.assertTrue(matches(SUGGESTION, SUGGESTION))
        self.assertTrue(matches(SUGGESTION, 'go ahead and apply th…'))
        self.assertTrue(matches('修掉競價問題，補上測試', '修掉競價問題，…'))
        self.assertFalse(matches(SUGGESTION, 'Try "how does it work?"'))
        self.assertFalse(matches(SUGGESTION, 'go ahead'))
        self.assertFalse(matches(SUGGESTION, '…'))
        self.assertFalse(matches(SUGGESTION, ''))


class Case(unittest.TestCase):
    def setUp(self):
        work = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(a, 'STATE', Path(work)))
        self.enterContext(patch.object(a, 'maybe_notify_wait'))
        self.enterContext(patch.object(a, 'publish_view_revision'))
        self.enterContext(patch.object(a, 'hook_target', return_value=('sock', '%1', '123')))

    def hook(self, event, **data):
        with patch('sys.stdin', io.StringIO(json.dumps({'session_id': 's1', **data}))), \
             patch.dict(os.environ, {}, clear=False), redirect_stdout(io.StringIO()):
            a.event_command('claude', event)

    def suggest(self, text=SUGGESTION, agent_type=''):
        self.hook('SubagentStop', agent_type=agent_type, last_assistant_message=text)

    def stored(self):
        with closing(a.db()) as con:
            row = con.execute('SELECT text, shown FROM pane_suggestions').fetchone()
        return None if row is None else (row['text'], row['shown'])


class HookTests(Case):
    def test_keeps_the_side_agent_reply_as_an_unconfirmed_suggestion(self):
        self.suggest()
        self.assertEqual(self.stored(), (SUGGESTION, 0))

    def test_a_suggestion_does_not_change_the_card(self):
        self.hook('Stop', last_assistant_message='Done.')
        with closing(a.db()) as con:
            before = dict(con.execute('SELECT state, reason, revision FROM panes').fetchone())
        self.suggest()
        with closing(a.db()) as con:
            self.assertEqual(dict(con.execute('SELECT state, reason, revision FROM panes').fetchone()), before)

    def test_real_subagents_and_blank_replies_are_not_suggestions(self):
        self.suggest(agent_type='general-purpose')
        self.suggest(text='  ')
        self.hook('SubagentStop', last_assistant_message=SUGGESTION)
        self.assertIsNone(self.stored())

    def test_a_side_question_does_not_replace_the_suggestion(self):
        # `/btw` fires the same event, under a prompt id of its own (observed on 2.1.355).
        self.hook('Stop', prompt_id='turn-1', last_assistant_message='Done.')
        self.hook('SubagentStop', agent_type='', prompt_id='turn-1', last_assistant_message=SUGGESTION)
        self.hook('SubagentStop', agent_type='', prompt_id='btw-9', last_assistant_message='6 times 7 is 42.')
        self.assertEqual(self.stored(), (SUGGESTION, 0))

    def test_a_new_prompt_or_session_end_drops_it(self):
        for event in ('UserPromptSubmit', 'SessionEnd'):
            with self.subTest(event=event):
                self.suggest()
                self.hook(event, prompt='next')
                self.assertIsNone(self.stored())

    def test_pruned_with_its_pane(self):
        self.suggest()
        with closing(a.db()) as con:
            a.prune_stale_panes(con, 'sock', {('%9', '999'): {}})
        self.assertIsNone(self.stored())


class ObserverTests(Case):
    def observe(self, captured, pids=(9,)):
        with closing(a.db()) as con, \
             patch.object(observer, 'native_claude_pids', return_value=list(pids)), \
             patch.object(observer, 'tmux', return_value=captured), \
             patch.object(observer, 'observe_agent_retry'), \
             patch.object(observer, 'parked_shells', return_value=None):
            observer.observe_claude(con, 'sock', {('%1', '123'): {'path': '/p'}}, {})
        return self.stored()

    def setUp(self):
        super().setUp()
        self.hook('Stop', last_assistant_message='Done.')
        self.suggest()

    def test_confirmed_while_the_composer_shows_it(self):
        self.assertEqual(self.observe(GHOST), (SUGGESTION, 1))
        self.assertEqual(self.observe(CUT), (SUGGESTION, 1))

    def test_hidden_while_typing_and_back_when_the_ghost_returns(self):
        self.observe(GHOST)
        self.assertEqual(self.observe(TYPED), (SUGGESTION, 0))
        self.assertEqual(self.observe(GHOST), (SUGGESTION, 1))

    def test_hidden_when_claude_is_gone(self):
        self.observe(GHOST)
        self.assertEqual(self.observe(GHOST, pids=()), (SUGGESTION, 0))


class PayloadTests(Case):
    def payload(self):
        live = {('%1', '123'): {'pane': '%1', 'pid': '123', 'session': 's', 'window': 'w',
                                'command': 'claude', 'path': str(a.STATE)}}
        with closing(a.db()) as con:
            return a.agents_payload(con, 'sock', live)['agents'][0]

    def test_only_a_confirmed_suggestion_reaches_the_web(self):
        self.hook('Stop', last_assistant_message='Done.')
        self.suggest()
        self.assertNotIn('suggestion', self.payload())
        with closing(a.db()) as con, con:
            con.execute('UPDATE pane_suggestions SET shown=1')
        self.assertEqual(self.payload()['suggestion'], SUGGESTION)

    def test_peer_values_are_sanitised(self):
        self.assertEqual(a.sanitized_suggestion({'suggestion': 'ok\x1b[31m\nnow'}), 'ok[31mnow')
        self.assertEqual(len(a.sanitized_suggestion({'suggestion': 'x' * 999})), a.MAX_SUGGESTION_CHARS)
        for value in (None, 3, ['x'], {'a': 1}, ''):
            with self.subTest(value=value):
                self.assertEqual(a.sanitized_suggestion({'suggestion': value}), '')


class OutcomeTests(Case):
    def send(self, text, **extra):
        a.record_suggestion_outcome({'text': text, 'suggestion': SUGGESTION, **extra})

    def counts(self):
        return a.read_quick_replies()['suggestion_outcomes']

    def test_counts_how_each_offered_suggestion_was_used(self):
        self.send(SUGGESTION + ' ', suggestion_used=True)
        self.send(SUGGESTION + ' and test', suggestion_used=True)
        self.send('something else')
        self.send('something else', suggestion_used='yes')
        self.assertEqual(self.counts(), {'verbatim': 1, 'edited': 1, 'ignored': 2})

    def test_nothing_offered_or_not_submitted_is_not_counted(self):
        a.record_suggestion_outcome({'text': 'hi'})
        a.record_suggestion_outcome({'text': 'hi', 'suggestion': 5})
        self.send('hi', submit=False)
        self.assertEqual(self.counts(), {'verbatim': 0, 'edited': 0, 'ignored': 0})


if __name__ == '__main__':
    unittest.main()

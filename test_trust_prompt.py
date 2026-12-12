"""A freshly launched agent must not sit forever on its folder-trust prompt."""
import unittest
from unittest.mock import patch

import attention as a

CLAUDE_NO_SELECTED = """Accessing workspace:

/Volumes/vms/proj/x

Quick safety check: Is this a project you created or one you trust?

 ❯ No, exit
   Yes, I trust this folder

enter to confirm · esc to cancel"""
CLAUDE_YES_SELECTED = CLAUDE_NO_SELECTED.replace('❯ No, exit\n   Yes', '  No, exit\n ❯ Yes')
CODEX = """> You are running Codex in /tmp/x
  Do you trust the contents of this directory? Working with untrusted contents is risky.

› 1. Yes, continue
  2. No, quit"""


class TrustPromptKeysTests(unittest.TestCase):
    def test_moves_down_when_cursor_is_on_the_refusal(self):
        self.assertEqual(a.trust_prompt_key(CLAUDE_NO_SELECTED), 'Down')

    def test_confirms_once_cursor_is_on_yes(self):
        self.assertEqual(a.trust_prompt_key(CLAUDE_YES_SELECTED), 'Enter')

    def test_confirms_codex_default_yes(self):
        self.assertEqual(a.trust_prompt_key(CODEX), 'Enter')

    def test_ignores_screens_without_a_trust_prompt(self):
        self.assertIsNone(a.trust_prompt_key('> please explain "trust this folder" in the docs'))
        self.assertIsNone(a.trust_prompt_key(''))

    def test_waits_while_selection_marker_is_not_rendered(self):
        self.assertIsNone(a.trust_prompt_key('Is this a project you trust?\nYes, I trust this folder'))


class AcceptTrustPromptTests(unittest.TestCase):
    def test_walks_down_then_confirms_and_stops(self):
        screens = iter([CLAUDE_NO_SELECTED, CLAUDE_YES_SELECTED])
        sent = []

        def fake_tmux(*args, **kwargs):
            if args[0] == 'capture-pane':
                return next(screens)
            sent.append(args[3])
            return ''
        with patch.object(a, 'tmux', fake_tmux), patch.object(a.time, 'sleep'):
            self.assertTrue(a.accept_trust_prompt('sock', '%1', timeout=5))
        self.assertEqual(sent, ['Down', 'Enter'])

    def test_gives_up_quietly_when_no_prompt_appears(self):
        clock = iter(range(0, 100))
        with patch.object(a, 'tmux', return_value='claude ready'), patch.object(a.time, 'sleep'), \
                patch.object(a.time, 'monotonic', lambda: next(clock)):
            self.assertFalse(a.accept_trust_prompt('sock', '%1', timeout=3))


if __name__ == '__main__':
    unittest.main()

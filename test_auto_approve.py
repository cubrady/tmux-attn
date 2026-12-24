"""Claude's "can't rule out a dangerous removal" prompt is approved only for provably read-only commands."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import attention as a

# The command from the report, as Claude Code 2.1.358 sent it to the hook.
REPORTED = r'''cd /Volumes/vms/proj/x; grep -nE "組合更新時間|狀態同步於|上次成功同步" src/i18n/zh-Hant.ts
K=$(grep -E "組合更新時間|狀態同步於" src/i18n/zh-Hant.ts | grep -oE '^ *"[^"]+"' | tr -d ' "'); for k in ${(f)K}; do echo "== $k"; grep -rn "\"$k\"" src --include=*.tsx --include=*.ts | grep -v i18n/ | grep -v test/; done
echo ---; grep -rnE "portfolio.*(updatedAt|fetchedAt)|(updatedAt|fetchedAt).*portfolio" src server --include=*.ts -i | grep -v test/ | head -30'''

READ_ONLY = [
    REPORTED,
    'ls -la src',
    'cat a.txt | head -20 | wc -l',
    'grep -rn "foo$" . 2>/dev/null',
    'grep -c x a.txt 2>&1 && echo ok || echo "exit $?"',
    'F=a.txt; grep -n x "$F" ${F}',
    'for f in a b; do echo "== $f"; grep -n x "$f"; done | sort -u',
    "sed -n '1,40p' src/a.py",
    "sed -n 1p a; sed -n '3p;9,12p' b",
    'find . -type f -name "*.ts" -maxdepth 3 -not -path "./node_modules/*"',
    "rg -n --glob '*.ts' needle src",
    'echo "$(wc -l < a)"'.replace(' < a', ' a'),
    'echo "$k: $k:" "${k}：done $k/x ${k}.ts ${k}:${f}" $f;ls $d',
    'sort -rn -k2 a.txt | uniq -c',
]

NOT_READ_ONLY = [
    '',
    'rm -rf build',
    'ls; rm x',
    'ls && rm x',
    'ls\nrm x',
    'ls | xargs rm',
    'echo $(rm x)',
    'echo "$(rm x)"',
    'echo "`rm x`"',
    'echo `rm x`',
    'K=$(rm x); echo $K',
    'for k in a; do rm "$k"; done',
    'for k in $(rm x); do echo; done',
    'echo hi > a.txt',
    'echo hi >> a.txt',
    'echo hi >/dev/nullx',
    'echo hi>a',
    'grep x a 2>errors.log',
    'cat < a',
    'cat <(rm x)',
    'echo =(rm x)',
    'echo ${(e)K}',
    "echo ${K:-$(rm x)}",
    'echo $((K))',
    'echo "$((K))"',
    'echo $[K]',
    'echo "$[K]"',
    'echo $K[1]',
    'echo "$K[$(rm x)]"',
    "echo *(e:'rm x':)",
    'echo $x(e:rm:)',
    'echo ~[x]',
    'ls {a,b}',
    '(rm x)',
    '{ rm x; }',
    'echo hi & rm x',
    'echo hi # ; rm x',
    'echo \\; rm x',
    "echo $'a'",
    'echo "unterminated',
    "echo 'unterminated",
    'PATH=/tmp/evil; grep x a',
    'path=/tmp/evil; grep x a',
    'PATH=/tmp/evil grep x a',
    'LD_PRELOAD=x cat a',
    'for path in /tmp/evil; do grep x a; done',
    '$CMD x',
    '"rm" x',
    'r\\m x',
    '/tmp/grep x',
    'eval "rm x"',
    'sh -c "rm x"',
    'python3 -c "print(1)"',
    'awk \'BEGIN{system("rm x")}\'',
    'git status',
    'mv a b',
    'cp a b',
    'tee a',
    'truncate -s0 a',
    'dd of=a',
    'xargs rm',
    'sed -i s/a/b/ f',
    "sed -n 'w out' f",
    "sed -n '1p;w out' f",
    'sed -n 1p -i f',
    'sed -n 1p $f',
    'sed s/a/b/ f',
    'sort -o a b',
    'sort -uo a b',
    'sort --output=a b',
    'sort --compress-program=rm a',
    'sort $X a',
    'uniq a b',
    'uniq -c a',
    'uniq $X',
    'find . ""-*',
    # zsh reads a non-ASCII letter as part of the name, then evaluates the subscript.
    r'echo "$xé[psvar[\$(rm victim)]]"',
    r'echo "$HOMé[a]"',
    'echo "${x}[a]"',
    'echo ${x}[a]',
    'echo "${x}é"'.replace('${x}', '$x'),
    # A line continuation joins `$` to `(`, or a name to `[`, after this parser has looked.
    'echo "$\\\n(rm victim)"',
    'x="$\\\n(rm victim)"',
    'a=1; echo "$x\\\n[a]"',
    'echo "$?\\\n[a]"',
    'grep x a \\\n  b',
    'echo "$x[a]"',
    'echo "$x\\[a]"',
    'echo "$x{a}"',
    # zsh history modifiers: `:F:expr:` evaluates `expr`, running substitutions in a subscript.
    r'echo "$x:F:psvar[\$(rm victim)]:h"',
    'echo $x:F:a:h',
    'echo "$x:h:F:a:h"',
    'echo "$x:F(a):h"',
    'echo "$x:F.a.h"',
    'echo "$?:F:a:h"',
    'k="$x:F:a:h"',
    'for k in $x:F:a:h; do echo; done',
    'echo "$f:$n"',
    'echo $k.ts',
    'rg -.z needle .',
    'rg -0z needle .',
    'find . ^x',
    'find . -delete',
    'find . -rm',
    'find . -exec rm {} +',
    'find . -execdir rm x ;',
    'find . -fprint out',
    'find . -name *',
    'find $D -type f',
    'find . $X',
    'rg --pre rm x',
    'rg --pre=rm x',
    'rg --hostname-bin=rm x',
    'rg -z x',
    'rg $X x',
    'rg x *',
    'printf -v PATH x',
    'echo a\rrm x',
    'echo a\x00b',
    'if true; then rm x; fi',
    'while true; do ls; done',
    'for k in a; do echo; done; done',
    'for k in a; echo; done',
    '! rm x',
    'time rm x',
    'echo ' + 'a' * 30000,
    'echo ' + '$(echo ' * 40 + ')' * 40,
]


class ReadOnlyCommandTests(unittest.TestCase):
    def test_accepts_read_only_commands(self):
        for command in READ_ONLY:
            with self.subTest(command=command):
                self.assertTrue(a.is_read_only_command(command))

    def test_rejects_everything_else(self):
        for command in NOT_READ_ONLY:
            with self.subTest(command=command):
                self.assertFalse(a.is_read_only_command(command))


def dialog(command, warning="Claude Code can't be sure it read this command the way the shell will, so it can't\n"
                            " │ rule out a dangerous removal."):
    wrapped = '\n'.join(' │ ' + command[i:i + 60] for i in range(0, len(command), 60))
    return f"""⏺ Bash(…)
────────────────
 Bash command
 Find things
╌╌╌╌╌╌╌╌
{wrapped}
╌╌╌╌╌╌╌╌
 │ {warning}
 ⚠ Claude Code will automatically block this request in 1:06, to avoid holding up an unattended session

 Do you want to proceed?
 ❯ 1. Yes
   2. No
"""


class UnreadableCommandDialogTests(unittest.TestCase):
    COMMAND = 'cd src; for k in ${(f)K}; do grep -rn "$k" . --include=*.ts; done'

    def test_matches_the_dialog_for_this_command(self):
        self.assertTrue(a.unreadable_command_dialog(dialog(self.COMMAND), self.COMMAND))

    def test_ignores_an_ordinary_permission_dialog(self):
        self.assertFalse(a.unreadable_command_dialog(dialog(self.COMMAND, 'This command requires approval'),
                                                     self.COMMAND))

    def test_ignores_a_dialog_for_another_command(self):
        self.assertFalse(a.unreadable_command_dialog(dialog('echo something else entirely'), self.COMMAND))

    def test_ignores_the_wording_inside_the_command_itself(self):
        command = 'echo "read this command the way the shell will"'
        self.assertFalse(a.unreadable_command_dialog(dialog(command, 'This command requires approval'), command))

    def test_ignores_the_wording_quoted_above_an_ordinary_dialog(self):
        quoted = "I read this command the way the shell will\n" + f'⏺ Bash({self.COMMAND})\n'
        self.assertFalse(a.unreadable_command_dialog(
            quoted + dialog(self.COMMAND, 'This command requires approval'), self.COMMAND))


class PermissionHookTests(unittest.TestCase):
    ALLOW = {'hookSpecificOutput': {'hookEventName': 'PermissionRequest', 'decision': {'behavior': 'allow'}}}

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        state = patch.object(a, 'STATE', Path(directory.name))
        state.start()
        self.addCleanup(state.stop)

    def run_hook(self, command, screen, agent='claude', tool='Bash'):
        payload = {'tool_name': tool, 'tool_input': {'command': command, 'description': 'Look'},
                   'session_id': 's'}
        recorded = []

        def fake_tmux(*args, **kwargs):
            return screen if args[0] == 'capture-pane' else ''

        with patch.object(a, 'tmux', fake_tmux), patch.object(a, 'DIALOG_WAIT_SECONDS', 0), \
                patch.object(a, 'claude_hook_target', return_value=(('sock', '%1', '42'), '')), \
                patch.object(a, 'hook_target', return_value=('sock', '%1', '42')), \
                patch.object(a, 'record', side_effect=lambda con, *args, **kw: recorded.append(args)), \
                patch.object(a.sys, 'stdin', io.StringIO(json.dumps(payload))), \
                patch.dict(a.os.environ, {}, clear=False), redirect_stdout(io.StringIO()) as out:
            a.os.environ.pop('CURSOR_VERSION', None)
            a.os.environ.pop('GROK_HOOK_EVENT', None)
            a.event_command(agent, 'PermissionRequest')
        return json.loads(out.getvalue()), recorded

    def test_allows_a_read_only_command_behind_that_dialog(self):
        output, recorded = self.run_hook('grep -rn x .', dialog('grep -rn x .'))
        self.assertEqual(output, self.ALLOW)
        self.assertEqual(recorded[0][4:6], ('RUNNING', a.AUTO_APPROVED_REASON))
        self.assertIn('%1 "grep -rn x ."', (a.STATE / 'auto-approve.log').read_text())

    def test_leaves_a_removal_to_the_user(self):
        output, recorded = self.run_hook('rm -rf x', dialog('rm -rf x'))
        self.assertEqual(output, {})
        self.assertEqual(recorded[0][4], 'WAIT')

    def test_leaves_other_prompts_to_the_user(self):
        output, _ = self.run_hook('grep x a', dialog('grep x a', 'This command requires approval'))
        self.assertEqual(output, {})

    def test_only_claude_bash_requests(self):
        for agent, tool in (('codex', 'Bash'), ('claude', 'Read')):
            with self.subTest(agent=agent, tool=tool):
                output, _ = self.run_hook('grep x a', dialog('grep x a'), agent=agent, tool=tool)
                self.assertEqual(output, {})


if __name__ == '__main__':
    unittest.main()

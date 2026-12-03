"""hook_target asks only tmux servers that can answer: a stale socket file must not cost a process."""
import contextlib
import os
import signal
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import attention as a


class SocketDir:
    """A fake /tmp/tmux-<uid> holding live listeners and the stale files a crashed server leaves."""

    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory(dir='/tmp', prefix='ht')  # short: AF_UNIX paths cap near 104 bytes
        self.directory = Path(self.tmp.name).resolve() / f'tmux-{os.getuid()}'
        self.directory.mkdir()
        self.listeners = []

    def live(self, name):
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(str(self.directory / name))
        listener.listen(8)
        self.listeners.append(listener)
        return str(self.directory / name)

    def stale(self, name):
        owner = socket.socket(socket.AF_UNIX)
        owner.bind(str(self.directory / name))
        owner.close()  # the file stays behind, nothing listens
        return str(self.directory / name)

    def close(self):
        for listener in self.listeners:
            listener.close()
        self.tmp.cleanup()


class SocketIsDeadTests(unittest.TestCase):
    def setUp(self):
        self.sockets = SocketDir()
        self.addCleanup(self.sockets.close)

    def test_a_listening_server_is_not_dead(self):
        self.assertFalse(a.socket_is_dead(self.sockets.live('default')))

    def test_a_leftover_socket_file_is_dead(self):
        self.assertTrue(a.socket_is_dead(self.sockets.stale('crashed')))

    def test_a_missing_path_is_dead(self):
        self.assertTrue(a.socket_is_dead(str(self.sockets.directory / 'gone')))

    def test_anything_uncertain_is_left_for_tmux_to_judge(self):
        too_long = str(self.sockets.directory / ('x' * 200))  # OSError, neither refused nor missing
        self.assertFalse(a.socket_is_dead(too_long))
        with patch.object(a.socket_mod.socket, 'connect', side_effect=TimeoutError):
            self.assertFalse(a.socket_is_dead(self.sockets.live('busy')))
        with patch.object(a.socket_mod.socket, 'connect', side_effect=PermissionError):
            self.assertFalse(a.socket_is_dead(self.sockets.live('foreign')))


class HookTargetTests(unittest.TestCase):
    def setUp(self):
        self.sockets = SocketDir()
        self.addCleanup(self.sockets.close)
        self.asked = []
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(a, 'TMUX_SOCKET_BASES', (self.sockets.directory.parent,)))
        stack.enter_context(patch.dict(os.environ, {'TMUX': ''}))
        stack.enter_context(patch.object(a, 'tmux', side_effect=self.fake_tmux))

    def fake_tmux(self, *args, check=True, sock=None):
        self.asked.append(sock)
        # This process is a descendant of the "pane": the hook belongs to %7.
        return f'%7 {os.getpid()}\n%8 1' if args[:2] == ('list-panes', '-a') else ''

    def test_only_live_servers_are_asked(self):
        live = self.sockets.live('default')
        for name in ('old-1', 'old-2', 'old-3'):
            self.sockets.stale(name)
        self.assertEqual(a.hook_target(), (live, '%7', str(os.getpid())))
        self.assertEqual(self.asked, [live])

    def test_many_stale_sockets_cost_no_tmux_calls(self):
        for index in range(60):
            self.sockets.stale(f'attn-test-{index}')
        self.assertIsNone(a.hook_target())
        self.assertEqual(self.asked, [])

    def test_a_dead_socket_named_by_TMUX_is_skipped_too(self):
        stale = self.sockets.stale('inherited')
        with patch.dict(os.environ, {'TMUX': f'{stale},123,0'}):
            self.assertIsNone(a.hook_target())
        self.assertEqual(self.asked, [])

    def test_the_closest_live_server_still_wins_when_nested(self):
        outer, inner = self.sockets.live('outer'), self.sockets.live('inner')
        # origin (sleep) -> inner pane shell (sh) -> this process, which plays the outer pane's shell
        shell = subprocess.Popen(['sh', '-c', 'sleep 30 & echo $!; wait'], stdout=subprocess.PIPE, text=True)
        self.addCleanup(shell.wait)
        self.addCleanup(shell.kill)
        assert shell.stdout is not None  # stdout=PIPE above
        origin = int(shell.stdout.readline())
        self.addCleanup(os.kill, origin, signal.SIGKILL)
        panes = {inner: f'%1 {shell.pid}', outer: f'%2 {os.getpid()}'}

        def nested(*args, check=True, sock=None):
            self.asked.append(sock)
            return panes[sock] if args[:2] == ('list-panes', '-a') else ''

        with patch.object(a, 'tmux', side_effect=nested):
            self.assertEqual(a.hook_target(origin), (inner, '%1', str(shell.pid)))
        self.assertCountEqual(self.asked, [outer, inner])


if __name__ == '__main__':
    unittest.main()

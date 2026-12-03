"""Throwaway tmux servers must not leave dead socket files behind (tmux 3.8's kill-server does)."""
import os
import shutil
import subprocess
import unittest
from pathlib import Path

from tmux_test_support import kill_server


@unittest.skipUnless(shutil.which('tmux'), 'tmux is required')
class KillServerTests(unittest.TestCase):
    def start(self, command):
        subprocess.run(command + ['-f', os.devnull, 'new-session', '-d', '-s', 'probe'], check=True)
        path = subprocess.run(command + ['display-message', '-p', '#{socket_path}'],
                              capture_output=True, text=True, check=True).stdout.strip()
        self.addCleanup(lambda: Path(path).unlink(missing_ok=True))
        self.addCleanup(subprocess.run, command + ['kill-server'], capture_output=True)
        self.assertTrue(Path(path).exists())
        return Path(path)

    def test_stops_the_server_and_removes_its_label_socket(self):
        command = ['tmux', '-L', f'attn-support-{os.getpid()}']
        socket_path = self.start(command)
        kill_server(command)
        self.assertFalse(socket_path.exists())
        self.assertNotEqual(subprocess.run(command + ['has-session'], capture_output=True).returncode, 0)

    def test_stops_the_server_and_removes_its_path_socket(self):
        import tempfile
        with tempfile.TemporaryDirectory(dir='/tmp', prefix='ks') as directory:
            command = ['tmux', '-S', str(Path(directory) / 'sock')]
            socket_path = self.start(command)
            kill_server(command)
            self.assertFalse(socket_path.exists())

    def test_is_quiet_when_no_server_is_running(self):
        kill_server(['tmux', '-L', f'attn-support-none-{os.getpid()}'])  # must not raise


if __name__ == '__main__':
    unittest.main()

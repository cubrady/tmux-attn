"""Test helper: stop a throwaway tmux server without leaving its socket file behind."""
import subprocess
from pathlib import Path


def kill_server(command):
    """`tmux kill-server` (3.8, `-L` and `-S` alike) leaves the socket file in /tmp/tmux-<uid>/.

    Every leftover is a dead entry that each later hook has to rule out, and a developer machine
    collects dozens. `command` is the tmux argv up to the subcommand, e.g. ['tmux', '-L', label]."""
    shown = subprocess.run(command + ['display-message', '-p', '#{socket_path}'], capture_output=True, text=True)
    subprocess.run(command + ['kill-server'], capture_output=True)
    path = shown.stdout.strip()
    if shown.returncode == 0 and path:
        Path(path).unlink(missing_ok=True)

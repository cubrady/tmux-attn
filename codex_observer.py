"""Observe the CLI bound to each tmux pane. Native hooks remain primary."""
from __future__ import annotations
from datetime import datetime, timezone
import fcntl
from collections import Counter, OrderedDict
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import signal
import shlex
import struct
import subprocess
import sys
import time

from attention import (
    STATE, BACKGROUND_WAIT, QUESTION_REASON, agent_retry_hook, is_unread, background_wait, classify, clean_agy_user_text, codex_home,
    codex_root_transcript, codex_transcript_meta, content_to_text, db, live_panes, observe_agent_retry,
    prune_stale_panes, read_transcript, record, resolve_socket, tmux, observer_lock_path, log_observer_error,
    grok_tui_command, user_home, user_text_is_noise, claude_live_sessions, claude_session_meta, claude_sessions_dir,
    claude_titled_job,
)


def processes():
    result = {}
    p = subprocess.run(['ps','-axo','pid=,ppid=,args='],capture_output=True,text=True,timeout=4)
    for line in p.stdout.splitlines():
        fields = line.strip().split(None,2)
        if len(fields) == 3:
            result[int(fields[0])] = (int(fields[1]),fields[2])
    return result


def _process_exe(pid, args=''):
    """Best-effort absolute executable path (ps args may be a short name)."""
    try:
        return os.readlink(f'/proc/{pid}/exe')
    except OSError:
        return (args.split(None, 1)[0] if args else '')


def is_native_codex_cli(pid, args=''):
    """True for interactive Codex CLI; false for app-server / helper daemons."""
    args = args or ''
    tokens = args.split()
    if any(token in args for token in ('app-server', 'pid-update-loop', 'codex-code-mode-host')):
        return False
    if 'daemon' in tokens or '--managed-daemon' in tokens:
        return False
    exe = _process_exe(pid, args)
    name = Path(exe).name if exe else Path((args.split(None, 1)[0] if args else '')).name
    if name != 'codex':
        return False
    # Legacy npm vendor layout, standalone packages, or PATH symlink targets.
    if '/vendor/' in exe or '/packages/standalone/' in exe or '/bin/codex' in exe:
        return True
    # Short argv ("codex …") with /proc exe pointing at a real CLI binary.
    return bool(exe) and Path(exe).name == 'codex'


def native_codex_pids(pane_pid, table):
    descendants = {int(pane_pid)}
    for _ in range(30):
        more = {pid for pid,(parent,_) in table.items() if parent in descendants}
        if more.issubset(descendants):
            break
        descendants |= more
    return [pid for pid in descendants if is_native_codex_cli(pid, table.get(pid, (0, ''))[1])]


def grok_screen(screen, title):
    lines = screen.rstrip().splitlines()
    if not lines or not (title == 'grok' or title.endswith(' - grok')):
        return None
    footer = lines[-1]
    prompt = next((i for i in reversed(range(max(0, len(lines) - 10), len(lines)))
                   if lines[i].lstrip().startswith('│ ❯')), None)
    if 'Ctrl+.:shortcuts' not in footer or prompt is None:
        return None
    if 'Ctrl+c:cancel' in footer:
        return 'RUNNING', 'Working', False
    # Grok aligns the activity line and dock one column inside the composer border.
    # The Tasks dock can include completed rows, so require a running spinner.
    if re.search(
        r'(?m)^( *) (?:'
        r'[\u2800-\u28ff] \S[^\n]* \[stop\] *\n(?: *\n)*'
        r'(?:\1 ▾ Tasks [1-9][0-9]* *\n(?:\1 \S[^\n]*\n)+)?'
        r'|▾ Watchers [1-9][0-9]* *\n(?:\1 \S[^\n]*\n)+'
        r'|▾ Tasks [1-9][0-9]* *\n(?:\1 \S[^\n]*\n)*\1 [⋅:⁙⸬] \S[^\n]*\n(?:\1 \S[^\n]*\n)*'
        r')(?: *\n)*\1╭─[^\n]*\n(?:\1│[^\n]*\n)*\Z',
        '\n'.join(lines[:prompt]) + '\n',
    ):
        return 'RUNNING', 'Working', False
    if any(label in footer for label in ('Enter:send', 'Space:prompt', 'Shift+Tab:mode')):
        return 'IDLE', 'Waiting for next task', False
    return None


def observe_grok(con, sock, live):
    # The client can disappear from Grok's registry before its daemon sends SessionEnd.
    active = con.execute("""SELECT pane,pid,revision,event_key FROM panes
        WHERE socket=? AND agent='grok' AND state IN ('RUNNING','WAIT') AND last_event_time<?""",
                         (sock, time.time() - 2)).fetchall()
    for row in active:
        pane, pid = row['pane'], row['pid']
        if live.get((pane, pid), {}).get('command') not in ('sh', 'bash', 'zsh', 'fish', 'dash', 'ksh'):
            continue
        with con:
            con.execute('BEGIN IMMEDIATE')
            current = con.execute('SELECT revision FROM panes WHERE socket=? AND pane=? AND pid=?',
                                  (sock, pane, pid)).fetchone()
            if current and current['revision'] == row['revision']:
                record(con, sock, pane, pid, 'grok', 'IDLE', 'Agent left foreground; review current work',
                       True, event_key=row['event_key'], source='observer')
    for (pane, pid), meta in live.items():
        if not grok_tui_command(meta.get('command', '')):
            continue
        screen = tmux('capture-pane', '-p', '-J', '-t', pane, check=False, sock=sock)
        state = grok_screen(screen, meta.get('pane_title', ''))
        if not state:
            continue
        with con:
            con.execute('BEGIN IMMEDIATE')
            row = con.execute('SELECT * FROM panes WHERE socket=? AND pane=? AND pid=?',
                              (sock, pane, pid)).fetchone()
            event_key = ''
            if row and row['agent'] == 'grok':
                if row['state'] == state[0] or time.time() - row['last_event_time'] < 2:
                    continue
                if row['state'] == 'WAIT' and row['source'] == 'hook' and state[0] == 'RUNNING':
                    continue
                event_key = row['event_key']
                if state[0] == 'IDLE':
                    state = classify('grok', 'Stop', {})
            record(con, sock, pane, pid, 'grok', *state, event_key=event_key, source='observer')


def native_cursor_pids(pane_pid, table):
    descendants = {int(pane_pid)}
    for _ in range(30):
        more = {pid for pid,(parent,_) in table.items() if parent in descendants}
        if more.issubset(descendants):
            break
        descendants |= more
    return [pid for pid in descendants
            if '/cursor-agent/versions/' in table.get(pid,(0,''))[1]
            and '/index.js' in table[pid][1]]


def cursor_screen(screen, cwd):
    """Only the native Cursor prompt/footer, after verified CLI ancestry."""
    lines = screen.rstrip().splitlines()
    if not cwd or not any(line.strip().startswith(cwd+' · ') for line in lines[-4:]):
        return None
    tail = '\n'.join(lines[-20:])
    if (re.search(r'(?:Run this command(?: outside the sandbox)?|Run this MCP tool|Delete this file|Write to this file|Read this file|Allow this web search|Allow this web fetch)\?',tail)
        and re.search(r'(?:Run .*\(y\)|Proceed \(y\)|Delete \(y\)|Allow once \(y\)|Allow search \(y\)|Fetch \(y\)|Reject & propose changes|Skip \(esc or n\))',tail)):
        return 'WAIT','Approval dialog visible',False
    prompts = [i for i,line in enumerate(lines[-9:]) if re.match(r'^\s*→ Add a follow-up',line)]
    if not prompts:
        return None
    index = len(lines)-min(len(lines),9)+prompts[-1]
    if 'ctrl+c to stop' in lines[index]:
        return 'RUNNING','Working',False
    body = '\n'.join(lines[:index]).rstrip()
    if not body:
        return 'IDLE','Waiting for next task',False
    classified = classify('cursor','Stop',{'last_assistant_message':body})
    return (*classified,False) if len(classified) == 2 else classified


def observe_cursor(con, sock, live, table):
    for (pane,pid),meta in live.items():
        if len(native_cursor_pids(pid,table)) != 1:
            continue
        screen = tmux('capture-pane','-p','-J','-t',pane,check=False,sock=sock)
        state = cursor_screen(screen,meta['path'])
        if state:
            current = con.execute('SELECT * FROM panes WHERE socket=? AND pane=? AND pid=?',(sock,pane,pid)).fetchone()
            # Preserve native hook error/interruption reasons and acknowledged results.
            if current and current['agent'] == 'cursor' and current['state'] == state[0]:
                continue
            record(con,sock,pane,pid,'cursor',*state,source='observer')


def native_claude_pids(pane_pid, table):
    descendants = {int(pane_pid)}
    for _ in range(30):
        more = {pid for pid,(parent,_) in table.items() if parent in descendants}
        if more.issubset(descendants):
            break
        descendants |= more
    candidates = set()
    for pid in descendants:
        args = table.get(pid,(0,''))[1]
        executable = args.split(None,1)[0] if args else ''
        if (Path(executable).name == 'claude' or '/claude/versions/' in executable):
            if not any(flag in args.split() for flag in ('daemon','bg-pty-host','bg-spare','--bg-spare','--bg-pty-host')):
                candidates.add(pid)
    # An inner Claude subprocess is not the visible terminal's primary agent.
    roots = []
    for pid in candidates:
        parent = table[pid][0]
        for _ in range(30):
            if parent in candidates:
                break
            if parent not in descendants or parent not in table:
                roots.append(pid)
                break
            parent = table[parent][0]
    return roots


TAIL_BYTES = 2 * 1024 * 1024
STALE_SECONDS = 3600
_cache = OrderedDict()
CLAUDE_MODAL_RE = re.compile(
    r'(?:Do you want to proceed\?|needs your approval|Enter to (?:select|confirm|continue|submit)'
    r'|Session paused|Esc to cancel|Submit answers|❯\s*\d+\.\s*(?:Yes|Allow|No|Deny|Reject))',
    re.I,
)


def shell_footer(screen):
    """Only a live footer below the final prompt, never a done/scrollback line."""
    lines = screen.rstrip().splitlines()
    if CLAUDE_MODAL_RE.search('\n'.join(lines[-35:])):
        return 0
    prompts = [i for i, line in enumerate(lines) if re.match(r'^\s*❯(?!\s+[⏺◯●◐◌◉])(?:\s|$)', line)]
    if not prompts:
        return 0
    index = prompts[-1]
    if len(lines) - index > 8 or 'Message @' in lines[index]:
        return 0
    after = lines[index + 1:]
    if not any(re.fullmatch(r'[─━-]{4,}', line.strip()) for line in after):
        return 0
    for line in after:
        if line.strip().startswith('⏵') and 'esc to interrupt' not in line.lower():
            counts = [int(n) for n in re.findall(
                r'(?:^|[·,])\s*([1-9]\d*)\s+(?:shells?|monitors?)(?=\s*(?:[·,]|$))', line.strip())]
            if counts:
                return sum(counts)
    return 0


def shell_command(args):
    """Extract Claude's snapshot/eval wrapper without executing its contents."""
    executable = args.split(None, 1)[0] if args else ''
    if Path(executable).name not in ('sh', 'bash', 'zsh', 'dash'):
        return ''
    if ' && eval ' not in args or ' -c ' not in args:
        return ''
    try:
        return shlex.split(args.split(' && eval ', 1)[1].replace('\\012', '\n'))[0].strip()
    except (ValueError, IndexError):
        return ''


def _text(content):
    if isinstance(content, str):
        return content
    return '\n'.join(b['text'] for b in content if isinstance(b, dict)
                     and b.get('type') == 'text' and isinstance(b.get('text'), str)) if isinstance(content, list) else ''


def _stamp(value):
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    except (ValueError, TypeError, AttributeError):
        return 0


def _is_real_user_turn(line):
    if b'"message"' not in line or not (b'"type":"user"' in line or b'"type": "user"' in line):
        return False
    try:
        row = json.loads(line)
    except ValueError:
        return False
    if not isinstance(row, dict) or row.get('isSidechain') or row.get('isMeta'):
        return False
    if row.get('type') != 'user':
        return False
    message = row.get('message')
    if not isinstance(message, dict):
        return False
    content = message.get('content', [])
    text = _text(content)
    if '<task-notification>' in text:
        return False
    results = [b for b in content if isinstance(b, dict) and b.get('type') == 'tool_result'] if isinstance(content, list) else []
    return not results and bool(text.strip())


def _has_prior_user_turn(path, limit):
    """Bounded head check confirming a large transcript actually has a user turn before the tail."""
    budget = min(limit, TAIL_BYTES)
    if budget <= 0:
        return False
    try:
        with path.open('rb') as stream:
            remaining = budget
            buf = b''
            while remaining > 0:
                chunk = stream.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                buf += chunk
                lines = buf.split(b'\n')
                buf = lines.pop()
                for line in lines:
                    if _is_real_user_turn(line):
                        return True
            if buf and _is_real_user_turn(buf):
                return True
    except OSError:
        return False
    return False


def read_tasks(path):
    """Bounded, cached task ledger; None means unavailable, not zero tasks."""
    if not path:
        return None
    path = Path(path)
    try:
        stat = path.stat()
        key = (str(path), stat.st_ino, stat.st_size, stat.st_mtime_ns)
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
        previous = next((value for old, value in reversed(_cache.items())
                         if old[0] == str(path) and old[1] == stat.st_ino
                         and old[2] < stat.st_size
                         and value['offset'] <= stat.st_size
                         and stat.st_size - value['offset'] <= TAIL_BYTES), None)
        with path.open('rb') as stream:
            if previous:
                tail_start = previous['offset']
                stream.seek(tail_start)
            elif stat.st_size > TAIL_BYTES:
                stream.seek(stat.st_size - TAIL_BYTES)
                stream.readline(TAIL_BYTES)
                tail_start = stream.tell()
            else:
                tail_start = 0
            raw = stream.read(TAIL_BYTES)
            # Preserve partial appended records for the next scan.
            complete = raw.rfind(b'\n') + 1
            offset = stream.tell() - len(raw) + complete
            raw = raw[:complete]
    except OSError:
        return None
    calls = dict(previous['calls']) if previous else {}
    tasks = {task['id']: task for task in previous['tasks']} if previous else {}
    known_turn = bool(previous and previous['known_turn'])
    for line in raw.splitlines():
        # Claude also writes enormous API request blobs; those are not task events.
        if b'"message"' not in line or not any(marker in line for marker in
                (b'"tool_use"', b'"tool_result"', b'"type":"user"', b'"type": "user"')):
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get('isSidechain'):
            continue
        message = row.get('message')
        if not isinstance(message, dict):
            continue
        content = message.get('content', [])
        text = _text(content)
        if row.get('type') == 'user' and '<task-notification>' in text:
            task_id = re.search(r'<task-id>([^<]+)</task-id>', text)
            status = (re.search(r'<status>(completed|failed|killed)</status>', text)
                      or '[Monitor expired after ' in text)
            if task_id and status:
                tasks.pop(task_id[1], None)
            continue
        results = [b for b in content if isinstance(b, dict) and b.get('type') == 'tool_result'] if isinstance(content, list) else []
        if row.get('type') == 'user' and not results and not row.get('isMeta') and text.strip():
            calls, tasks, known_turn = {}, {}, True
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            inputs = block.get('input')
            if block.get('type') == 'tool_use' and block.get('name') in ('Bash', 'Monitor') and isinstance(inputs, dict):
                command = inputs.get('command')
                if isinstance(command, str) and block.get('id'):
                    calls[block['id']] = {'command': command.strip(), 'started': _stamp(row.get('timestamp'))}
        for result in results:
            call = calls.pop(result.get('tool_use_id'), None)
            text = _text(result.get('content'))
            match = re.search(r'(?:Command running in background with ID: |Monitor started \(task )([\w-]+)', text)
            if call and match:
                output = re.search(r'Output is being written to: (.+?\.output)(?:\.|\s|$)', text)
                tasks[match[1]] = dict(call, id=match[1], output=output[1] if output else '')
            # TaskOutput's structured result is also a terminal-state source.
        result = row.get('toolUseResult')
        if isinstance(result, dict):
            task = result.get('task')
            if isinstance(task, dict) and task.get('status') in ('completed', 'failed', 'killed'):
                tasks.pop(task.get('task_id') or task.get('id'), None)
    # In long single-turn sessions (> TAIL_BYTES), the turn's opening user prompt
    # lies before tail_start; any unretired task launched inside the tail with no
    # subsequent user turn still belongs to the current turn once a prior user
    # prompt is confirmed.
    if not known_turn and tasks and tail_start > 0 and _has_prior_user_turn(path, tail_start):
        known_turn = True
    answer = {'known_turn': known_turn, 'tasks': list(tasks.values()), 'calls': calls, 'offset': offset}
    for old in list(_cache):
        if old[0] == str(path):
            del _cache[old]
    _cache[key] = answer
    while len(_cache) > 32:
        _cache.popitem(last=False)
    return answer


def claude_shell_owners(root, table, transcript):
    """Return (owner_pids, parked_session_id) for interactive Claude + attached bg-spare worker."""
    owners = {root}
    bg_pids = [pid for pid, (_, args) in table.items() if '--bg-spare' in args.split()]
    if not bg_pids:
        return owners, ''
    sessions_dir = claude_sessions_dir(transcript)
    if not sessions_dir.is_dir():
        return owners, ''
    root_meta = claude_session_meta(sessions_dir, root)
    parked_job = str(root_meta.get('parkedJobId') or '').strip() if root_meta else ''
    transcript_session = Path(transcript).stem if transcript else ''
    if not parked_job and not transcript_session:
        return owners, ''
    parked_session = ''
    for bg_pid in bg_pids:
        meta = claude_session_meta(sessions_dir, bg_pid)
        if not meta or meta.get('kind') != 'bg':
            continue
        job_match = bool(parked_job and meta.get('jobId') == parked_job)
        session_match = bool(transcript_session and meta.get('sessionId') == transcript_session)
        if job_match or session_match:
            owners.add(bg_pid)
            if job_match and isinstance(meta.get('sessionId'), str) and not parked_session:
                parked_session = meta['sessionId']
    return owners, parked_session


def _output_info(task, transcript):
    """Only inspect this session's task output, with a fixed read bound."""
    output = Path(task.get('output') or '')
    if (output.name != task['id'] + '.output' or output.parent.name != 'tasks'
            or output.parent.parent.name != Path(transcript).stem):
        return None
    try:
        stat = output.stat()
        with output.open('rb') as stream:
            stream.seek(max(0, stat.st_size - 8192))
            tail = stream.read(8192).decode(errors='replace')
        error = bool(re.search(r'Traceback \(most recent call last\)|\bError:|exit code [1-9]\d*', tail))
        return stat.st_mtime, error
    except OSError:
        return None


def parked_shells(screen, root, table, transcript, now):
    """A current footer + native shell + task identity outweigh a Stop event."""
    count = shell_footer(screen)
    if not count:
        return None
    owners, parked_session = claude_shell_owners(root, table, transcript)
    commands = Counter(shell_command(args) for parent, args in table.values()
                       if parent in owners and shell_command(args))
    if not commands:
        return None
    ledger = read_tasks(transcript)
    if ledger is None and transcript:
        # Resumed sessions can emit a hook path before that file exists. The
        # native shell wrapper names its owning transcript; never guess "latest".
        session_ids = set()
        for parent, args in table.values():
            if parent in owners and shell_command(args):
                session_ids.update(re.findall(r"CODEX_COMPANION_SESSION_ID='([0-9a-f-]{36})'", args))
        if len(session_ids) == 1:
            transcript = str(Path(transcript).with_name(next(iter(session_ids)) + '.jsonl'))
            ledger = read_tasks(transcript)
    if parked_session and transcript and Path(transcript).stem != parked_session:
        has_match = bool(ledger and ledger['known_turn']
                         and any(commands[task['command']] for task in ledger['tasks']))
        if not has_match:
            alt = str(Path(transcript).with_name(parked_session + '.jsonl'))
            alt_ledger = read_tasks(alt)
            if alt_ledger and alt_ledger['known_turn'] and any(commands[t['command']] for t in alt_ledger['tasks']):
                transcript, ledger = alt, alt_ledger
    tasks = []
    for task in ledger['tasks'] if ledger else []:
        if commands[task['command']]:
            tasks.append(task)
            commands[task['command']] -= 1
    # Missing/truncated identity evidence is unknown, not permission to count old
    # polling shells or MCP services as the current turn's work.
    if not ledger or not ledger['known_turn'] or not tasks:
        return None
    count = min(count, len(tasks))
    reason = f'Background work: waiting on {count} shell' + ('s' if count != 1 else '')
    for task in tasks:
        info = _output_info(task, transcript)
        if info and info[1]:
            reason += '; task output contains an error; check progress'
            break
        if task['started'] and now - max(task['started'], info[0] if info else 0) >= STALE_SECONDS:
            reason += '; possibly stalled (no recent task output); check progress'
            break
    return 'RUNNING', reason, False


def claude_screen(screen):
    lines = screen.rstrip().splitlines()
    tail = '\n'.join(lines[-35:])
    # Permission and question menus may be drawn over earlier activity output.
    if CLAUDE_MODAL_RE.search(tail):
        return None
    for index in range(len(lines)-1,max(-1,len(lines)-35),-1):
        line = lines[index].strip()
        if not re.match(r'^[·✢✳✶✻✽]\s',line):
            continue
        waiting = re.match(r'^[·✢✳✶✻✽]\s+Waiting for (\d+) background agents? to finish\s*$',line)
        if waiting:
            # A prompt drawn after this line means the wait is only scrollback.
            if any(re.match(r'^\s*❯(?:\s|$)', later) for later in lines[index+1:]):
                continue
            return 'RUNNING',f'Background work: waiting on {waiting[1]} subagent',False
        if re.search(r'…\s*\(',line) and 'esc to interrupt' in tail.lower():
            return 'RUNNING','Working',False
        if re.search(r'\bfor\s+\d+[hms](?:\s|\b)',line) and 'esc to interrupt' not in tail.lower():
            body = '\n'.join(lines[:index]).rstrip()
            classified = classify('claude','Stop',{'last_assistant_message':body})
            return (*classified,False) if len(classified) == 2 else classified
    return None


_SGR_RE = re.compile(r'\x1b\[([0-9;:]*)m')


def _dim_after(dim, params):
    codes = iter(params.split(';'))
    for code in codes:
        if code in ('38', '48', '58'):  # Skip colour arguments: 5;N or 2;R;G;B.
            for _ in range({'5': 1, '2': 3}.get(next(codes, ''), 0)):
                next(codes, None)
        elif code in ('', '0', '22'):
            dim = False
        elif code == '2':
            dim = True
    return dim


def claude_ghost_text(screen):
    """The dim prompt suggestion in Claude's composer, from `capture-pane -e`; '' when there is none."""
    lines, dim = [], False
    for raw in (screen or '').split('\n'):
        text, flags = '', []
        for index, piece in enumerate(_SGR_RE.split(raw)):  # Text and parameters alternate.
            if index % 2:
                dim = _dim_after(dim, piece)
            else:
                text += piece
                flags += [dim] * len(piece)
        lines.append((text, flags))
    for index in range(len(lines) - 1, 0, -1):
        text, flags = lines[index]
        if text.startswith('❯') and lines[index - 1][0].startswith('─'):
            typed = [faint for char, faint in zip(text[1:], flags[1:]) if not char.isspace()]
            return text[1:].strip() if typed and all(typed) else ''
    return ''


def suggestion_on_screen(text, ghost):
    """Whether the composer shows this suggestion; narrow panes cut it off with an ellipsis."""
    want, seen = ''.join(text.split()), ''.join(ghost.split())
    return want == seen or (len(seen) > 1 and seen.endswith('…') and want.startswith(seen[:-1]))


def observe_claude_suggestion(con, sock, pane, pid, alive):
    row = con.execute('SELECT text, shown FROM pane_suggestions WHERE socket=? AND pane=? AND pid=?',
                      (sock, pane, pid)).fetchone()
    if not row:
        return
    shown = alive and suggestion_on_screen(
        row['text'], claude_ghost_text(tmux('capture-pane', '-p', '-e', '-J', '-t', pane, check=False, sock=sock)))
    if int(shown) != row['shown']:
        with con:
            # Matching the text too: a hook may have stored a newer suggestion since the read.
            con.execute('UPDATE pane_suggestions SET shown=? WHERE socket=? AND pane=? AND pid=? AND text=?',
                        (int(shown), sock, pane, pid, row['text']))


def claude_parked_job(sessions_dir, cli_pid, title):
    """(session id, transcript, status) of the background job a parked pane shows, or None."""
    meta = claude_session_meta(sessions_dir, cli_pid)
    job = str((meta or {}).get('parkedJobId') or '')
    if not re.fullmatch(r'[\w-]+', job):
        return None
    entries = claude_live_sessions(sessions_dir)
    shown = claude_titled_job(entries, title, job)
    if not shown and title.endswith('claude agents'):
        return None  # The agents list shows no conversation; keep the card as it is.
    job = shown or job
    live = next((entry for entry in entries if entry.get('kind') == 'bg' and entry.get('jobId') == job), None)
    if live:
        session, status = live.get('sessionId'), live.get('status')
    else:
        # An idle job's process is retired; its saved state still names the conversation.
        # `sessionId` there keeps the pre-/clear id; `resumeSessionId` follows the conversation.
        try:
            state = json.loads((sessions_dir.parent / 'jobs' / job / 'state.json').read_text(encoding='utf-8'))
            session, status = state.get('resumeSessionId') or state.get('sessionId'), 'idle'
        except (OSError, ValueError, AttributeError):
            return None
    if not re.fullmatch(r'[\w-]+', str(session or '')):
        return None
    transcript = next((sessions_dir.parent / 'projects').glob(f'*/{session}.jsonl'), None)
    return (session, str(transcript), status) if transcript else None


def follow_parked_job(con, row, cli_pid, title):
    """A pane parked on a background job shows that job: take over its conversation and state.

    True when the pane was switched, so the caller must reread the row.
    """
    old = row['transcript_path'] or ''
    job = claude_parked_job(claude_sessions_dir(old), cli_pid, title)
    if not job or job[1] == old:
        return False
    session, transcript, status = job
    # The stored state describes the conversation the pane no longer shows, and a job
    # already working or blocked may send no further hook.
    state = {'busy': ('RUNNING', 'Working', False),
             'waiting': ('WAIT', 'Approval needed: background job', False)}.get(
                 status, ('IDLE', 'Response finished; review needed', True))
    if state[0] != row['state'] and (state[0] != 'IDLE' or row['state'] in ('RUNNING', 'WAIT')):
        record(con, row['socket'], row['pane'], row['pid'], 'claude', *state, source='observer')
    with con:
        # preview_revision -1 also turns away a poll that read the old transcript and has yet to write.
        con.execute('''UPDATE panes SET session_id=?,transcript_path=?,preview_users='[]',preview_agent='',
                       preview_mtime=0,preview_revision=-1,handoff_response='',handoff_revision=0
                       WHERE socket=? AND pane=? AND pid=? AND transcript_path=?''',
                    (session, transcript, row['socket'], row['pane'], row['pid'], old))
    return True


def observe_claude(con, sock, live, table):
    for (pane,pid) in live:
        current = con.execute('SELECT * FROM panes WHERE socket=? AND pane=? AND pid=?',(sock,pane,pid)).fetchone()
        roots = native_claude_pids(pid,table)
        if current and current['agent'] == 'claude':
            observe_claude_suggestion(con, sock, pane, pid, len(roots) == 1)
        if not current or current['agent'] != 'claude' or len(roots) != 1:
            continue
        if follow_parked_job(con, current, roots[0], live[(pane,pid)].get('pane_title') or ''):
            continue
        screen = tmux('capture-pane','-p','-J','-t',pane,check=False,sock=sock)
        state = claude_screen(screen)
        hook = agent_retry_hook(con, sock, pane, pid)
        observation = claude_retry_observation(screen, hook, current, cli_pid=roots[0])
        observe_agent_retry(
            con, sock, pane, pid, 'claude', roots[0], observation,
            lambda: refresh_claude_retry(con, sock, pane, pid, roots[0]),
        )
        if state and state[0] == 'IDLE' and current['state'] == 'WAIT':
            # A finished line underneath a permission/question overlay is stale.
            # Native tools or a foreground spinner can still clear a stale WAIT.
            continue
        if (state is None or state[0] == 'IDLE') and current['state'] != 'WAIT':
            state = parked_shells(screen, roots[0], table, current['transcript_path'], time.time()) or state
        if (current['reason'] == QUESTION_REASON and is_unread(dict(current))
                and state and state[1].startswith(BACKGROUND_WAIT)):
            continue  # An unseen question; background work must not hide it.
        # Let a freshly emitted native permission/stop event settle before a
        # screen update can replace it. Delayed old notifications still recover.
        running_wait_changed = (state and state[0] == current['state'] == 'RUNNING'
                                and (state[1].startswith(BACKGROUND_WAIT) != background_wait(current)
                                     or (background_wait(current) and current['reason'] != state[1])))
        if (state and (current['state'] != state[0] or running_wait_changed)
                and time.time()-max(current['updated'],current['last_event_time']) >= 2):
            record(con,sock,pane,pid,'claude',*state,source='observer')


def native_pi_pids(pane_pid, table):
    descendants = {int(pane_pid)}
    for _ in range(30):
        more = {pid for pid,(parent,_) in table.items() if parent in descendants}
        if more.issubset(descendants):
            break
        descendants |= more
    candidates = set()
    for pid in descendants:
        args = table.get(pid, (0, ''))[1]
        exe = Path((args.split(None, 1)[0] if args else '')).name
        if exe in ('pi', 'pi-bolt', 'pi-bin', 'pi-agent') or 'pi-coding-agent' in args:
            tokens = args.split()
            if any(flag in tokens for flag in ('daemon', '--managed-daemon', '-p', '--print', '--mode')):
                continue
            candidates.add(pid)
    roots = []
    for pid in sorted(candidates):
        parent = table[pid][0]
        for _ in range(30):
            if parent in candidates:
                break
            if parent not in descendants or parent not in table:
                roots.append(pid)
                break
            parent = table[parent][0]
    return roots


def pi_extension_heartbeat_age(pane):
    path = STATE / 'pi-heartbeats' / f'{str(pane).lstrip("%")}.json'
    try:
        data = json.loads(path.read_text())
        return time.time() - float(data.get('at') or 0)
    except (OSError, ValueError, TypeError):
        return None


def pi_screen(screen):
    """Fallback when extension UI prompts did not report (non-ctx.ui dialogs)."""
    lines = screen.rstrip().splitlines()
    tail = '\n'.join(lines[-30:])
    if re.search(
        r'(?:\(Y/n\)|\(y/N\)|\[Y/n\]|\[y/N\]|Yes\s*/\s*No|Confirm\?|Select an option|Enter a value)',
        tail, re.I,
    ):
        return 'WAIT', 'Answer or decision needed', False
    if re.search(r'(?:Thinking|Working|Running tools|Streaming)\b', tail, re.I):
        return 'RUNNING', 'Working', False
    return None


def observe_pi(con, sock, live, table):
    for (pane, pid) in live:
        if len(native_pi_pids(pid, table)) != 1:
            continue
        current = con.execute(
            'SELECT * FROM panes WHERE socket=? AND pane=? AND pid=?', (sock, pane, pid)
        ).fetchone()
        screen = tmux('capture-pane', '-p', '-J', '-t', pane, check=False, sock=sock)
        state = pi_screen(screen)
        if not state:
            heartbeat_age = pi_extension_heartbeat_age(pane)
            # Extension silent while Pi is alive: keep a tracked IDLE row so status sees it.
            if not current and (heartbeat_age is None or heartbeat_age > 30):
                record(con, sock, pane, pid, 'pi', 'IDLE', 'Pi running; extension heartbeat stale', source='observer')
            continue
        if current and current['agent'] == 'pi' and current['state'] == state[0]:
            continue
        if current and time.time() - max(current['updated'], current['last_event_time']) < 2:
            continue
        record(con, sock, pane, pid, 'pi', *state, source='observer')


_AGY_FD_RE = re.compile(
    r'^(.*?/antigravity-cli)/(?:presence|conversations)/([0-9a-fA-F-]{36})\.(?:lock|db)$'
)
_AGY_FOOTER_MODEL_RE = re.compile(
    r'(?:^|\s{2,})(?:auto\s+·\s+)?([A-Za-z0-9][A-Za-z0-9 ._-]{1,48}?)'
    r'(?:\s+\((?:None|Minimal|Low|Medium|High|Extra High|Max)\))?'
    r'\s+·\s+(low|medium|high|xhigh|max|minimal|none)'
    r'(?:\s+·\s+(?:\d+\s+(?:task|subagent)(?:\(s\)|s)?|/tasks|/agents|⚑[^·]*|alt\+\S[^·]*))*\s*$',
    re.I,
)
_AGY_HEADER_MODEL_RE = re.compile(
    r'(?:▀+|▄+)\s+([A-Za-z0-9][A-Za-z0-9 ._-]{1,48}?)(?:\s*\((low|medium|high|max|minimal|none)\))?\s*$',
    re.I,
)


def native_agy_pids(pane_pid, table):
    descendants = {int(pane_pid)}
    for _ in range(30):
        more = {pid for pid, (parent, _) in table.items() if parent in descendants}
        if more.issubset(descendants):
            break
        descendants |= more
    candidates = set()
    for pid in descendants:
        args = table.get(pid, (0, ''))[1]
        exe = Path((args.split(None, 1)[0] if args else '')).name
        if exe in ('agy', 'antigravity', 'antigravity-cli'):
            tokens = args.split()[1:]
            if any(flag in tokens for flag in (
                '-p', '--prompt', '--print', '--help', '-h', '--version', '-v',
                'version', 'auth', 'login', 'logout', 'update', 'mcp',
            )):
                continue
            candidates.add(pid)
    roots = []
    for pid in sorted(candidates):
        parent = table[pid][0]
        for _ in range(30):
            if parent in candidates:
                break
            if parent not in descendants or parent not in table:
                roots.append(pid)
                break
            parent = table[parent][0]
    return roots


def agy_transcript_for_pid(cli_pid):
    """Discover an active Antigravity CLI conversation transcript from its open lock/db fd."""
    targets = []
    if sys.platform == 'darwin':
        try:
            result = subprocess.run(
                ['lsof', '-n', '-a', '-p', str(int(cli_pid)), '-Fn'],
                capture_output=True, text=True, timeout=4,
            )
            targets = [line[1:] for line in result.stdout.splitlines() if line.startswith('n')]
        except (OSError, subprocess.TimeoutExpired):
            return ''
    else:
        fd_dir = Path(f'/proc/{int(cli_pid)}/fd')
        try:
            entries = list(os.scandir(fd_dir))
        except OSError:
            return ''
        for entry in entries:
            try:
                targets.append(os.readlink(entry.path))
            except OSError:
                continue
    found = set()
    for target in targets:
        match = _AGY_FD_RE.match(target)
        if match:
            base, conv_id = match.group(1), match.group(2)
            transcript = Path(base) / 'brain' / conv_id / '.system_generated' / 'logs' / 'transcript.jsonl'
            if transcript.is_file() or Path(target).exists():
                found.add(str(transcript))
    return next(iter(found)) if len(found) == 1 else ''


_AGY_LOGO_RE = re.compile(r'[▀▄█▌▐░▒▓]')


def agy_welcome_screen(screen):
    """True when the visible Antigravity CLI viewport is only the empty welcome banner."""
    state = agy_screen(screen)
    if not state or state[0] != 'IDLE':
        return False
    composer = _retry_composer(screen, '>')
    if not composer:
        return False
    body, draft = composer
    if draft and not draft.lower().startswith('type your message'):
        return False
    if not body or not any('Antigravity CLI' in line for line in body[:12]):
        return False
    banner_lines = 0
    for line in body:
        stripped = line.strip()
        if _AGY_LOGO_RE.search(stripped):
            banner_lines += 1
            continue
        if re.match(r'^(?:Tip:|Tips?:|Update available\b|/new\b)', stripped, re.I):
            continue
        return False
    return banner_lines >= 2


def agy_screen_model(screen):
    lines = [line.rstrip() for line in (screen or '').splitlines() if line.strip()]
    for line in reversed(lines[-8:]):
        match = _AGY_FOOTER_MODEL_RE.search(line)
        if match:
            return match.group(1).strip(), match.group(2).strip().lower()
    for line in lines[:12]:
        match = _AGY_HEADER_MODEL_RE.search(line)
        if match:
            model = match.group(1).strip()
            effort = (match.group(2) or '').strip().lower()
            if not model.lower().startswith('antigravity cli') and '@' not in model:
                return model, effort
    return '', ''


def agy_screen(screen):
    lines = [line.rstrip() for line in (screen or '').rstrip().splitlines()]
    if not lines:
        return None
    tail = '\n'.join(lines[-25:])
    footer = '\n'.join(lines[-8:])
    if (re.search(r'(?:Requesting permission|Run this command\?|Allow this|Do you want to (?:run|allow|proceed))', tail, re.I)
            and re.search(r'(?:↑/↓\s*Navigate|>\s*1\.\s*(?:Yes|Allow)|1\.\s*Yes.*\n\s*>?\s*2\.\s*No)', tail, re.I)):
        return 'WAIT', 'Approval dialog visible', False
    if re.search(r'↑/↓\s*Navigate', footer) and re.search(
        r'(?:Enter (?:to )?(?:select|submit|confirm)|Space to (?:select|toggle)|tab Amend)', footer, re.I
    ):
        return 'WAIT', 'Answer or decision needed', False
    if re.search(
        r'(?:^|\s)(?:esc to (?:cancel|interrupt)|Press\s+\S+\s+to\s+(?:cancel|edit queued messages))(?:\s|$)',
        footer, re.I,
    ):
        return 'RUNNING', 'Working', False
    if (not re.search(r'\?\s+for shortcuts', footer, re.I)
            and re.search(r'^\s*[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣾⣽⣻⢿⡿⣟⣯⣷]\s+\S', '\n'.join(lines[-15:]), re.M)):
        return 'RUNNING', 'Working', False
    if any(re.match(r'^\s*>\s', line) or line.strip() == '>' for line in lines[-10:]) and (
        _AGY_FOOTER_MODEL_RE.search(footer) or 'Antigravity CLI' in '\n'.join(lines[:10])
    ):
        return 'IDLE', 'Waiting for next task', False
    return None


# Composer, up to five task rows with their "more" line, rules and footer.
_AGY_PANEL_LINES = 16
# Narrow panes cut an agent row off after its name, so only its prefix is dependable.
_AGY_BACKGROUND_ROW_RE = re.compile(r'^\s*●\s+(?:Agent\(|\[\d\d:\d\d:\d\d\]\s.*\srunning\s*$)')


def _agy_below_composer(screen):
    """Lines under the boxed composer, or None when no composer is on screen."""
    lines = (screen or '').rstrip().splitlines()[-_AGY_PANEL_LINES:]
    composer = max((i for i in range(1, len(lines)) if re.match(r'^\s*>(?:\s|$)', lines[i])
                    and _RETRY_RULE.fullmatch(lines[i - 1].strip())), default=None)
    return None if composer is None else lines[composer + 1:]


def agy_background_rows(screen):
    """True when rows below the composer show a shell, timer or subagent still running.

    The footer's task count is dropped on narrow panes, so only the rows are reliable.
    """
    return any(_AGY_BACKGROUND_ROW_RE.match(line) for line in _agy_below_composer(screen) or ())


_RETRY_TAIL_BYTES = 256 * 1024
_retry_log_cache = OrderedDict()
_RETRY_RULE = re.compile(r'[─━═-]{12,}')
_AGY_VISIBLE_429 = re.compile(
    r'⚠\ufe0f? Resource exhausted\. Please try again later\. '
    r'Please refer to https://cloud\.google\.com/vertex-ai/generative-ai/docs/error-code-429 for more details\.'
)
_AGY_VISIBLE_QUOTA = re.compile(
    r'⚠\ufe0f? Individual quota reached\. Please upgrade your subscription to increase your limits\. '
    r'Resets in (?P<reset>(?:\d+h)?(?:\d+m)?(?:\d+s)?)\.'
)
_AGY_RESET_IN = re.compile(r'^(?:(?P<h>\d+)h)?(?:(?P<m>\d+)m)?(?:(?P<s>\d+)s)?$')
_AGY_VISIBLE_ERROR_ID = re.compile(r'Error ID: ([0-9a-fA-F-]{36})-(\d{1,12})')
_AGY_NATIVE_RETRY = re.compile(r'\bModel unavailable \(attempt \d+/\d+\), retrying in \d+s', re.I)
_CLAUDE_NATIVE_WAIT = re.compile(
    r'^\s*(?:Usage limit reached(?: again)?\s*[·•]\s*)?'
    r'continuing automatically (?P<when>[^\n]+?)\s*[·•]\s*Esc to cancel\s*$',
    re.I | re.M,
)
_CLAUDE_RESET_TIME = re.compile(
    r'at (?:(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}), (?:(?P<year>\d{4}), )?)?'
    r'(?P<hour>1[0-2]|[1-9])(?::(?P<minute>[0-5]\d))?\s*(?P<period>am|pm)', re.I,
)
_ENGLISH_MONTHS = ('jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec')
_CLAUDE_API_ERROR = re.compile(r'^(?:[⏺●⎿│└]\s*)*API Error:\s*(\S.*)$', re.I)
_CLAUDE_EFFORT_CHROME = re.compile(r'^\s*[◐◑◒◓●○]\s+[^·\n]{1,28}·\s*/effort\s*$')
_CLAUDE_TMUX_CHROME = "tmux focus-events off · add 'set -g focus-events on' to ~/.tmux.conf and reattach for focus tracking"
_CODEX_NATIVE_RETRY = re.compile(r'^\s*[•◦]\s+Reconnecting(?:\.{3}|…)(?:\s+\d+/\d+)?(?:\s|$)', re.I)
_CODEX_FINAL_HTTP = re.compile(
    r'^■ unexpected status (502 Bad Gateway|503 Service Unavailable|504 Gateway Timeout): \S', re.I,
)
_CODEX_IDLE_PLACEHOLDER = 'Ask Codex to do anything'
_CODEX_QUOTA = re.compile(
    r'^■\s+(?:you[’\x27]ve hit your usage limit|usage limit (?:reached|exceeded))\b', re.I,
)


def _retry_log_rows(path):
    """Read complete records from the current tail of a bound provider log."""
    key = str(path)
    try:
        with Path(path).open('rb') as f:
            stat = os.fstat(f.fileno())
            signature = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
            cached = _retry_log_cache.get(key)
            if cached and cached[0] == signature:
                _retry_log_cache.move_to_end(key)
                return cached[1]
            size = stat.st_size
            if size > _RETRY_TAIL_BYTES:
                f.seek(size - _RETRY_TAIL_BYTES)
                f.readline(_RETRY_TAIL_BYTES)
            tail = f.read(size - f.tell())
            after = os.fstat(f.fileno())
            if (after.st_size, after.st_mtime_ns, after.st_ctime_ns) != signature[2:]:
                return []
    except OSError:
        return []
    # A writer may be logging a newer user turn or another error. Wait until
    # that line is complete before interpreting the preceding event as current.
    if not tail.endswith(b'\n'):
        return []
    rows = []
    for line in tail.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            return []
        if isinstance(row, dict):
            rows.append(row)
    _retry_log_cache[key] = (signature, rows)
    _retry_log_cache.move_to_end(key)
    if len(_retry_log_cache) > 16:
        _retry_log_cache.popitem(last=False)
    return rows


def _retry_composer(screen, marker, *, boxed=True, window=10):
    """Return the current pre-prompt output and the exact single line of draft text."""
    lines = (screen or '').rstrip().splitlines()
    for index in range(len(lines) - 1, max(-1, len(lines) - window), -1):
        line = lines[index].strip()
        if not line.startswith(marker):
            continue
        if not boxed and not lines[index].startswith(marker):
            return None
        draft = line[len(marker):]
        if draft and not draft[0].isspace():
            continue
        if boxed and (index == 0 or index + 1 >= len(lines)
                      or not _RETRY_RULE.fullmatch(lines[index - 1].strip())
                      or not _RETRY_RULE.fullmatch(lines[index + 1].strip())):
            return None
        body = [text.rstrip() for text in lines[:index]
                if text.strip() and not _RETRY_RULE.fullmatch(text.strip())]
        return body, draft.strip()
    return None


def _agy_task_id(rows):
    for row in reversed(rows):
        if row.get('type') != 'USER_INPUT' or row.get('source') != 'USER_EXPLICIT':
            continue
        text = clean_agy_user_text(_text(row.get('content')))
        if text and text.casefold() != 'continue' and type(row.get('step_index')) is int:
            return str(row['step_index'])
    return ''


def agy_reset_in_timestamp(label, now=None):
    """Parse Antigravity's visible ``Resets in 49m37s`` countdown into an epoch."""
    match = _AGY_RESET_IN.fullmatch(str(label or '').strip())
    if not match or not any(match.group(part) for part in ('h', 'm', 's')):
        return None
    seconds = (int(match['h'] or 0) * 3600 + int(match['m'] or 0) * 60 + int(match['s'] or 0))
    if seconds <= 0:
        return None
    return (time.time() if now is None else now) + seconds


def agy_retry_observation(screen, transcript, current=None):
    parts = Path(transcript).parts
    if parts[-3:] != ('.system_generated', 'logs', 'transcript.jsonl') or len(parts) < 4:
        return {'session_id': '', 'phase': 'unknown'}
    result = {'session_id': parts[-4], 'phase': 'unknown'}
    state = agy_screen(screen)
    if (state and state[0] == 'WAIT') or (current and current['state'] == 'WAIT'):
        return result | {'phase': 'blocked'}
    footer = '\n'.join(screen.rstrip().splitlines()[-_AGY_PANEL_LINES:])
    if _AGY_NATIVE_RETRY.search(footer) and 'esc to cancel' in footer.casefold():
        return result | {'phase': 'native_retry'}
    if state and state[0] == 'RUNNING':
        return result | {'phase': 'working'}
    composer = _retry_composer(screen, '>', window=_AGY_PANEL_LINES)
    if not composer or not agy_screen_model(screen)[0]:
        return result
    body, draft = composer
    rows = _retry_log_rows(transcript)
    if not rows:
        return result
    result['task_id'] = _agy_task_id(rows)
    last = rows[-1]
    if last.get('type') == 'PLANNER_RESPONSE' and last.get('status') == 'DONE':
        return result | {'phase': 'idle', 'draft': draft}
    if len(body) < 2:
        return result
    match = _AGY_VISIBLE_ERROR_ID.fullmatch(body[-1].strip())
    quota = _AGY_VISIBLE_QUOTA.fullmatch(body[-2].strip()) if match else None
    if match and quota:
        # Individual quota is screen-only in current Antigravity builds: the transcript
        # keeps the user turn, not an ERROR_MESSAGE, so trust the tip above the composer.
        return result | {
            'phase': 'quota_wait', 'failure_id': f'{match[1]}-{match[2]}',
            'reason': 'agy 個人配額已用盡，等待重置', 'draft': draft, 'ready': draft == '',
            'can_retry': False, 'native_resume': False,
            'retry_at': agy_reset_in_timestamp(quota['reset']),
        }
    error = last.get('error')
    # In the native 1.5.x format the visible final error has the next step
    # number after its last logged API attempt. A mismatch is stale or unknown.
    if not (match and _AGY_VISIBLE_429.fullmatch(body[-2].strip()) and
            last.get('type') == 'ERROR_MESSAGE' and last.get('source') == 'SYSTEM' and
            last.get('status') == 'DONE' and isinstance(error, str) and
            re.match(r'API error \(attempt \d+\): RESOURCE_EXHAUSTED \(code 429\):', error) and
            type(last.get('step_index')) is int and last['step_index'] + 1 == int(match[2])):
        return result
    interrupted = (current and str(current['reason']).startswith('Interrupted') and
                   current['updated'] >= _stamp(last.get('created_at')))
    if interrupted:
        return result | {'phase': 'blocked'}
    return result | {
        'phase': 'failed', 'failure_id': f'{match[1]}-{match[2]}',
        'reason': '429 · 模型暫時無法使用', 'draft': draft, 'ready': draft == '', 'can_retry': True,
    }


def _retry_screen(sock, pane, pid, cli_pid, roots):
    """Verify fresh ancestry where an observation is about to send terminal keys."""
    if roots(pid, processes()) != [cli_pid]:
        return ''
    return tmux('capture-pane', '-p', '-J', '-t', pane, check=False, sock=sock)


def refresh_agy_retry(con, sock, pane, pid, cli_pid):
    screen = _retry_screen(sock, pane, pid, cli_pid, native_agy_pids)
    transcript = agy_transcript_for_pid(cli_pid) if screen else ''
    current = con.execute(
        'SELECT state, reason, updated FROM panes WHERE socket=? AND pane=? AND pid=?', (sock, pane, pid),
    ).fetchone()
    return agy_retry_observation(screen, transcript, current)


def claude_reset_time(label, now=None):
    """Read Claude's local en-US wait footer. Unclear or ambiguous times stay unset."""
    match = _CLAUDE_RESET_TIME.fullmatch(label)
    if not match:
        return None
    now = time.time() if now is None else now
    local = datetime.fromtimestamp(now)
    hour = int(match['hour']) % 12 + (12 if match['period'].casefold() == 'pm' else 0)
    minute = int(match['minute'] or 0)
    try:
        if match['month']:
            month = _ENGLISH_MONTHS.index(match['month'].casefold()) + 1
            candidate = datetime(int(match['year'] or local.year), month, int(match['day']), hour, minute)
        else:
            candidate = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if candidate.timestamp() + 60 <= now:
                candidate = candidate.fromordinal(candidate.toordinal() + 1).replace(hour=hour, minute=minute)
        stamp = candidate.timestamp()
        # DST overlaps/gaps can make a bare local time ambiguous or invalid.
        if candidate.replace(fold=1).timestamp() != stamp:
            return None
        return stamp if -60 < stamp - now <= 7 * 24 * 3600 else None
    except (ValueError, OverflowError, OSError):
        return None


def claude_uses_local_clock(cli_pid):
    try:
        environment = _process_environment(cli_pid)
    except (ValueError, OSError, RuntimeError):
        return False
    timezone_setting = next((item[3:] for item in environment.split(b'\0') if item.startswith(b'TZ=')), None)
    return timezone_setting == os.environb.get(b'TZ')


def claude_current_api_error(body):
    while body and (_CLAUDE_EFFORT_CHROME.fullmatch(body[-1]) or body[-1].strip() == _CLAUDE_TMUX_CHROME):
        body.pop()
    if body and re.match(r'^[·✢✳✶✻✽]\s+\S+\s+for\s+\d', body[-1].strip()):
        body.pop()
    continuation = []
    for line in reversed(body[-8:]):
        match = _CLAUDE_API_ERROR.fullmatch(line.strip())
        if match:
            return ' '.join(' '.join([match[1], *reversed(continuation)]).split())
        if not line.startswith('  '):
            break
        continuation.append(line.strip())
    return ''


def claude_retry_observation(screen, hook, current=None, *, cli_pid=None):
    hook = hook or {}
    result = {key: hook[key] for key in ('session_id', 'task_id') if key in hook}
    result.setdefault('session_id', '')
    result['phase'] = 'unknown'
    lines = screen.rstrip().splitlines()
    footer = '\n'.join(lines[-7:])
    native_wait = _CLAUDE_NATIVE_WAIT.search(footer)
    if native_wait and 'esc to interrupt' not in footer.casefold():
        local_reset = claude_reset_time(native_wait['when']) if (
            cli_pid is None or claude_uses_local_clock(cli_pid)
        ) else None
        return result | {'phase': 'quota_wait', 'native_resume': True,
                         'retry_at': hook.get('retry_at') or local_reset}
    if CLAUDE_MODAL_RE.search(footer) or (current and current['state'] == 'WAIT'):
        return result | {'phase': 'blocked'}
    # The hook watches only API-turn stops. A background shell or a resumed
    # foreground turn takes precedence over the last native error in scrollback.
    if 'esc to interrupt' in footer.casefold() or shell_footer(screen):
        return result | {'phase': 'working'}
    composer = _retry_composer(screen, '❯')
    if not composer:
        return result
    body, draft = composer
    if draft == 'Resend your message to try again':
        draft = ''
    if hook.get('phase') == 'quota_wait':
        return result | {'phase': 'quota_wait', 'reason': hook.get('reason', '等待 Claude 配額重置'),
                         'retry_at': hook.get('retry_at')}
    if hook.get('phase') != 'failed':
        phase = 'idle' if hook.get('phase') == 'idle' or (
            hook.get('phase') != 'blocked' and (claude_screen(screen) or ('',))[0] == 'IDLE'
        ) else hook.get('phase', 'unknown')
        return result | ({'phase': 'idle', 'draft': draft} if phase == 'idle' else {'phase': phase})
    if not hook.get('failure_id') or not result['session_id']:
        return result
    if current and hook.get('transcript_path') and current['transcript_path'] != hook['transcript_path']:
        return result
    visible = claude_current_api_error(body)
    if not visible:
        return result
    expected = hook.get('screen_error', '')
    expected_match = _CLAUDE_API_ERROR.fullmatch(expected.strip()) if isinstance(expected, str) else None
    if expected_match and visible != ' '.join(expected_match[1].split()):
        return result
    return result | {
        'phase': 'failed', 'failure_id': hook['failure_id'],
        'reason': hook.get('reason', 'Claude Code 因 API 錯誤停止'), 'draft': draft, 'ready': draft == '',
        'can_retry': bool(expected_match and hook.get('can_retry')), 'retry_at': hook.get('retry_at'),
    }


def refresh_claude_retry(con, sock, pane, pid, cli_pid):
    screen = _retry_screen(sock, pane, pid, cli_pid, native_claude_pids)
    current = con.execute(
        'SELECT state, transcript_path FROM panes WHERE socket=? AND pane=? AND pid=?', (sock, pane, pid),
    ).fetchone()
    return claude_retry_observation(screen, agent_retry_hook(con, sock, pane, pid), current, cli_pid=cli_pid)


def codex_terminal_retry(path, turn):
    """Prove a completed root turn ended without a final answer or newer input."""
    if not path:
        return False, ''
    rows = _retry_log_rows(path)
    if not rows:
        return False, ''
    last = rows[-1]
    terminal = last.get('payload')
    if (last.get('type') != 'event_msg' or not isinstance(terminal, dict) or
            terminal.get('type') != 'task_complete' or terminal.get('turn_id') != turn or
            'last_agent_message' not in terminal or terminal['last_agent_message'] is not None):
        return False, ''
    for row in reversed(rows[:-1]):
        if row.get('type') != 'response_item' or not isinstance(row.get('payload'), dict):
            continue
        item = row['payload']
        if item.get('type') != 'message' or item.get('role') != 'user':
            continue
        text = content_to_text(item.get('content'))
        if not user_text_is_noise(text) and text.strip().casefold() != 'continue':
            return True, str(row.get('timestamp') or '')
    return True, ''


def codex_retry_observation(screen, thread_id, path, lifecycle_event):
    """A terminal 503 needs the current native prompt and matching root outcome."""
    result = {'session_id': thread_id, 'phase': 'unknown'}
    footer = '\n'.join(screen.rstrip().splitlines()[-10:])
    if approval_screen(screen) or queued_questions_screen(screen):
        return result | {'phase': 'blocked'}
    if 'esc to interrupt' in footer.casefold() and any(
        _CODEX_NATIVE_RETRY.search(line) for line in footer.splitlines()
    ):
        return result | {'phase': 'native_retry'}
    if re.search(r'(?:• Working \(|esc to interrupt)', footer, re.I) or codex_terminal_footer(screen):
        return result | {'phase': 'working'}
    composer = _retry_composer(screen, '›', boxed=False)
    if not composer:
        return result
    body, draft = composer
    # For the staged input Codex replaces its shortcuts footer and retains the
    # model/cwd line. The empty state must show the normal placeholder/footer.
    ready = draft == _CODEX_IDLE_PLACEHOLDER and '← for agents' in footer
    staged = draft == 'continue' and any(
        re.match(r'^\s+[^·\n]{1,100} · (?:[/~])[^·\n]+', line)
        for line in footer.splitlines()[-4:]
    )
    if not (ready or staged):
        return result
    state, _, turn = lifecycle_event or (('UNKNOWN', '', False), 0, '')
    if 'Interrupted' in state[1]:
        return result | {'phase': 'blocked'}
    # These are the actual native TUI markers. Code, assistant prose and tool
    # output can otherwise contain the same words.
    last_line = body[-1] if body else ''
    if _CODEX_QUOTA.match(last_line):
        return result | {'phase': 'quota_wait'}
    if state[0] != 'IDLE':
        return result
    failure = _CODEX_FINAL_HTTP.match(last_line)
    if turn and failure:
        # Interactive 0.172.0 persists task_complete but omits the API error.
        # Require matching native terminal output and the bound root log.
        terminal, task = codex_terminal_retry(path, turn)
        status = failure[1][:3]
        return result | {'phase': 'failed', 'failure_id': str(turn),
                         'reason': f'Codex API 暫時無法使用（{status}）',
                         'task_id': task, 'can_retry': terminal and status == '503',
                         'ready': ready, 'draft': '' if ready else draft}
    return result | {'phase': 'idle', 'draft': '' if ready else draft}


def refresh_codex_retry(con, sock, pane, pid, cli_pid):
    screen = _retry_screen(sock, pane, pid, cli_pid, native_codex_pids)
    mapping = con.execute(
        'SELECT thread_id, rollout_path FROM codex_sessions WHERE socket=? AND pane=? AND pid=?',
        (sock, pane, pid),
    ).fetchone()
    if not screen or not mapping or not codex_root_transcript(mapping['rollout_path'], mapping['thread_id']):
        return {'session_id': '', 'phase': 'unknown'}
    path = mapping['rollout_path']
    _, event = read_lifecycle(path, max(0, Path(path).stat().st_size - _RETRY_TAIL_BYTES))
    result = codex_retry_observation(screen, mapping['thread_id'], path, event)
    if result.get('can_retry'):
        cursor = tmux('display-message', '-p', '-t', pane, '#{cursor_x}', check=False, sock=sock)
        if cursor != ('2' if result.get('ready') else '10'):
            result.update(can_retry=False, ready=False)
    return result


def _agy_log_dir(path):
    return Path(path).parent if path else None


def observe_agy(con, sock, live, table):
    for (pane, pid) in live:
        roots = native_agy_pids(pid, table)
        if len(roots) != 1:
            continue
        cli_pid = roots[0]
        current = con.execute(
            'SELECT * FROM panes WHERE socket=? AND pane=? AND pid=?', (sock, pane, pid)
        ).fetchone()
        screen = tmux('capture-pane', '-p', '-J', '-t', pane, check=False, sock=sock)
        state = agy_screen(screen)
        welcome = agy_welcome_screen(screen)
        model, effort = agy_screen_model(screen)
        transcript = agy_transcript_for_pid(cli_pid)
        if transcript:
            observation = agy_retry_observation(screen, transcript, current)
            observe_agent_retry(
                con, sock, pane, pid, 'agy', cli_pid, observation,
                lambda: refresh_agy_retry(con, sock, pane, pid, cli_pid),
            )
        # Verdicts a background row must not overwrite: the turn needs you, not the task.
        stopped = current and (
            current['reason'].startswith(('Interrupted', 'Agent stopped with an error'))
            or current['reason'] == QUESTION_REASON and is_unread(dict(current)))
        # agy_screen can't read every footer agy draws, hence "not state".
        parked = current and current['reason'].startswith(BACKGROUND_WAIT)
        if (not state or state[0] == 'IDLE') and not stopped and agy_background_rows(screen):
            state = 'RUNNING', BACKGROUND_WAIT + 'task', False
        elif not state and parked and _agy_below_composer(screen) is not None:
            # Same unreadable footers: without this a finished wait would never be released.
            state = 'IDLE', 'Waiting for next task', False
        if state:
            if not current or current['agent'] != 'agy':
                record(con, sock, pane, pid, 'agy', *state, source='observer')
                current = con.execute(
                    'SELECT * FROM panes WHERE socket=? AND pane=? AND pid=?', (sock, pane, pid)
                ).fetchone()
            elif current['state'] != state[0]:
                if state[0] == 'IDLE' and current['state'] in ('RUNNING', 'WAIT'):
                    if time.time() - max(current['updated'], current['last_event_time']) >= 2:
                        if welcome:
                            record(con, sock, pane, pid, 'agy', 'IDLE', 'New session; no work yet',
                                   replace_identity=True, source='observer')
                        else:
                            t_path = transcript or current['transcript_path'] or ''
                            _, last_agent = read_transcript(t_path, 'agy') if t_path else ([], '')
                            done = classify('agy', 'Stop', {'last_assistant_message': last_agent})
                            done = (*done, False) if len(done) == 2 else done
                            record(con, sock, pane, pid, 'agy', *done, source='observer')
                elif time.time() - max(current['updated'], current['last_event_time']) >= 2 or state[0] == 'WAIT':
                    record(con, sock, pane, pid, 'agy', *state, source='observer')
        current = con.execute(
            'SELECT * FROM panes WHERE socket=? AND pane=? AND pid=?', (sock, pane, pid)
        ).fetchone()
        if current and current['agent'] == 'agy':
            old_transcript = current['transcript_path'] or ''
            reset_path = current['reset_path'] or ''
            conversation_changed = bool(transcript and old_transcript
                                        and _agy_log_dir(transcript) != _agy_log_dir(old_transcript))
            has_stale_preview = bool(
                (current['preview_users'] or '[]') != '[]'
                or current['preview_agent']
                or current['needs_review']
                or current['handoff_response']
            )
            if conversation_changed:
                new_users, new_agent = read_transcript(transcript, 'agy') if Path(transcript).is_file() else ([], '')
                if (not state or state[0] == 'IDLE') and not new_users and not new_agent:
                    rev = record(con, sock, pane, pid, 'agy', 'IDLE', 'New session; no work yet',
                                 replace_identity=True, source='observer')
                    with con:
                        con.execute(
                            """UPDATE panes SET preview_users='[]',preview_agent='',preview_mtime=0,
                               preview_revision=0,handoff_response='',handoff_revision=0,
                               session_id='',reset_path='',transcript_path=?
                               WHERE socket=? AND pane=? AND pid=? AND revision=?""",
                            (transcript, sock, pane, pid, rev),
                        )
                        con.execute('DELETE FROM session_meta_panes WHERE socket=? AND pane=? AND pid=?',
                                    (sock, pane, pid))
                else:
                    with con:
                        con.execute(
                            """UPDATE panes SET preview_users='[]',preview_agent='',preview_mtime=0,
                               preview_revision=0,handoff_response='',handoff_revision=0,
                               session_id='',reset_path='',transcript_path=?,revision=revision+1
                               WHERE socket=? AND pane=? AND pid=?""",
                            (transcript, sock, pane, pid),
                        )
                        con.execute('DELETE FROM session_meta_panes WHERE socket=? AND pane=? AND pid=?',
                                    (sock, pane, pid))
                current = con.execute(
                    'SELECT * FROM panes WHERE socket=? AND pane=? AND pid=?', (sock, pane, pid)
                ).fetchone()
            elif welcome and current['state'] == 'IDLE' and has_stale_preview:
                ended = old_transcript or transcript or reset_path
                rev = record(con, sock, pane, pid, 'agy', 'IDLE', 'New session; no work yet',
                             replace_identity=True, source='observer')
                with con:
                    con.execute(
                        """UPDATE panes SET preview_users='[]',preview_agent='',preview_mtime=0,
                           preview_revision=0,handoff_response='',handoff_revision=0,session_id='',reset_path=?
                           WHERE socket=? AND pane=? AND pid=? AND revision=?""",
                        (ended, sock, pane, pid, rev),
                    )
                    con.execute('DELETE FROM session_meta_panes WHERE socket=? AND pane=? AND pid=?',
                                (sock, pane, pid))
                current = con.execute(
                    'SELECT * FROM panes WHERE socket=? AND pane=? AND pid=?', (sock, pane, pid)
                ).fetchone()
            updates, params = [], []
            known = (_agy_log_dir(current['transcript_path']), _agy_log_dir(current['reset_path']))
            if transcript and _agy_log_dir(transcript) not in known:
                updates.append('transcript_path=?')
                params.append(transcript)
            if model and model != (current['hint_model'] or ''):
                updates.append('hint_model=?')
                params.append(model)
            if effort and effort != (current['hint_effort'] or ''):
                updates.append('hint_effort=?')
                params.append(effort)
            if updates:
                with con:
                    con.execute(
                        f"UPDATE panes SET {','.join(updates)} WHERE socket=? AND pane=? AND pid=?",
                        (*params, sock, pane, pid),
                    )


def process_start(pid):
    p = subprocess.run(['ps','-p',str(pid),'-o','lstart='],env=os.environ|{'TZ':'UTC','LC_ALL':'C'},capture_output=True,text=True,timeout=4)
    return int(datetime.strptime(p.stdout.strip(),'%a %b %d %H:%M:%S %Y').replace(tzinfo=timezone.utc).timestamp())


def process_cwd(pid):
    p = subprocess.run(['lsof','-n','-a','-p',str(pid),'-d','cwd','-Fn'],capture_output=True,text=True,timeout=4)
    return next((line[1:] for line in p.stdout.splitlines() if line.startswith('n')),None)


def _darwin_procargs_environment(raw):
    """Extract the NUL-delimited environment after argc, executable, and argv."""
    if len(raw) < 4:
        raise ValueError('Incomplete process arguments')
    argc = struct.unpack_from('=i', raw)[0]
    if not 0 < argc <= 16384:
        raise ValueError('Invalid process argument count')
    position = raw.find(b'\0', 4)
    if position < 0:
        raise ValueError('Missing process executable')
    while position < len(raw) and raw[position] == 0:
        position += 1
    for _ in range(argc):
        position = raw.find(b'\0', position)
        if position < 0:
            raise ValueError('Incomplete process argv')
        position += 1
    return raw[position:]


def _process_environment(pid):
    """Read the target's raw environment without printing it or parsing ps text."""
    pid = int(pid)
    if pid <= 0:
        raise ValueError('Invalid process id')
    if sys.platform.startswith('linux'):
        return Path(f'/proc/{pid}/environ').read_bytes()
    if sys.platform == 'darwin':
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2, pid
        size = ctypes.c_size_t()
        if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0:
            raise OSError(ctypes.get_errno(), 'Cannot read target process environment')
        if not 0 < size.value <= 16 * 1024 * 1024:
            raise ValueError('Invalid process environment size')
        buffer = ctypes.create_string_buffer(size.value)
        if libc.sysctl(mib, 3, buffer, ctypes.byref(size), None, 0) != 0:
            raise OSError(ctypes.get_errno(), 'Cannot read target process environment')
        return _darwin_procargs_environment(buffer.raw[:size.value])
    raise OSError('Target process environment is unavailable on this platform')


def process_codex_environment(pid):
    """Read only the target's HOME/profile fields; unreadable environments fail."""
    environ = {}
    for entry in _process_environment(pid).split(b'\0'):
        key, sep, value = entry.partition(b'=')
        if sep and key in (b'CODEX_HOME', b'HOME'):
            name = key.decode('ascii')
            if name in environ:
                raise ValueError('Ambiguous target Codex profile')
            environ[name] = os.fsdecode(value)
    return environ


def process_codex_home(pid):
    """Absent CODEX_HOME uses the default; unreadable/ambiguous environments fail."""
    return codex_home(process_codex_environment(pid))


def startup_match(state_db, cwd, started):
    """Only an unambiguous validated startup match is accepted, never newest cwd."""
    if not state_db.exists() or not cwd:
        return None
    with closing(sqlite3.connect(state_db.as_uri()+'?mode=ro',uri=True,timeout=1)) as con:
        rows = con.execute('SELECT id,rollout_path FROM threads WHERE cwd=? AND created_at BETWEEN ? AND ? AND agent_path IS NULL', (cwd,started,started+5)).fetchall()
    accepted = []
    for thread,path in rows:
        try:
            with Path(path).open() as f:
                header = json.loads(f.readline())
            meta = header.get('payload',{})
            stamp = datetime.fromisoformat(meta['timestamp'].replace('Z','+00:00')).timestamp()
            if (header.get('type') == 'session_meta' and meta.get('originator') == 'codex-tui'
                and meta.get('id') == thread and meta.get('cwd') == cwd
                and started <= stamp <= started+6):
                accepted.append((thread,path))
        except (OSError,ValueError,KeyError,TypeError):
            continue
    return accepted[0] if len(accepted) == 1 else None


def resumed_match(state_db, cwd, screen, home=None):
    """Bind a named resumed CLI only from an exact footer/cwd and unique root."""
    if not state_db.exists() or not cwd:
        return None
    home = user_home() if home is None else Path(home)
    names, aligned_names = set(), set()
    for line in screen.rstrip().splitlines()[-8:]:
        fields = [part.strip() for part in line.split(' · ')]
        if len(fields) < 3:
            continue
        footer_cwd = fields[1]
        if footer_cwd == '~':
            expanded = home
        elif footer_cwd.startswith('~/'):
            expanded = home / footer_cwd[2:]
        else:
            expanded = Path(footer_cwd).expanduser()
        if str(expanded) == cwd:
            # The terminal puts goal/progress indicators in a separate, right-
            # aligned column on this same line; they are not part of the name.
            names.add(fields[2])
            aligned_names.add(re.split(r'[ \t]{8,}', fields[2], maxsplit=1)[0])
    if not names:
        return None
    try:
        with closing(sqlite3.connect(state_db.as_uri()+'?mode=ro',uri=True,timeout=1)) as con:
            rows = con.execute('SELECT id,rollout_path,name FROM threads WHERE cwd=? AND agent_path IS NULL', (cwd,)).fetchall()
    except sqlite3.Error:
        return None
    # Prefer a complete exact title, including any legitimate internal spaces.
    # Only fall back to removing a wide terminal alignment gap if none matches.
    for candidates in (names, aligned_names):
        accepted = []
        for thread,path,name in rows:
            if name not in candidates or not codex_root_transcript(path,thread):
                continue
            meta = codex_transcript_meta(path)
            if meta and meta.get('originator') == 'codex-tui' and meta.get('cwd') == cwd:
                accepted.append((thread,path))
        if accepted:
            return accepted[0] if len(accepted) == 1 else None
    return None


def lifecycle(entry):
    if entry.get('type') != 'event_msg':
        return None
    payload = entry.get('payload',{})
    kind = payload.get('type')
    if kind not in ('task_started','task_complete','turn_aborted'):
        return None
    try:
        stamp = datetime.fromisoformat(entry['timestamp'].replace('Z','+00:00')).timestamp()
    except (ValueError,KeyError,TypeError):
        return None
    if kind == 'task_started':
        state = ('RUNNING','Working',False)
    elif kind == 'turn_aborted':
        state = ('IDLE','Interrupted; review current work',True)
    else:
        classified = classify('codex','Stop',{'last_assistant_message':payload.get('last_agent_message','')})
        state = (*classified,False) if len(classified) == 2 else classified
    return state,stamp,payload.get('turn_id','')


def read_lifecycle(path, offset=0):
    latest = None
    with Path(path).open('rb') as f:
        if offset > Path(path).stat().st_size:
            offset = 0
        f.seek(offset)
        while True:
            beginning = f.tell()
            line = f.readline()
            if not line:
                break
            if not line.endswith(b'\n'):
                f.seek(beginning)
                break
            try:
                event = lifecycle(json.loads(line))
            except (ValueError,TypeError):
                continue
            if event:
                latest = event
        return f.tell(),latest


def approval_screen(text):
    """Fallback detects the actual approval dialog, never escalation arguments."""
    tail = '\n'.join(text.splitlines()[-35:])
    return (bool(re.search(r'Would you like to (?:run|make|allow|apply)',tail,re.I))
            and bool(re.search(r'1\.\s*(?:Yes|Allow|Approve)',tail,re.I))
            and bool(re.search(r'\b(?:No|deny|reject)\b',tail,re.I)))


def queued_questions_screen(text):
    """Require Codex's actual queued-question footer, not prose or tool args."""
    tail = '\n'.join(text.rstrip().splitlines()[-18:])
    if not re.search(r'^\s*• Queued follow-up inputs\s*$',tail,re.M):
        return 0
    count = re.search(r'^\s*\?\s+(\d+) questions?\s*$',tail,re.M)
    if not count or not re.search(r'^\s*⇧← to answer\s*$',tail,re.M):
        return 0
    return int(count[1])


CODEX_BG_COHORT_SECONDS = 120
_codex_cache = OrderedDict()


def codex_terminal_footer(text):
    """Require Codex's live background-terminal footer above the prompt."""
    lines = text.rstrip().splitlines()
    if approval_screen(text) or queued_questions_screen(text):
        return 0
    prompts = [i for i, line in enumerate(lines) if re.match(r'^\s*›(?:\s|$)', line)]
    if not prompts:
        return 0
    index = prompts[-1]
    if len(lines) - index > 8:
        return 0
    after = lines[index + 1:]
    if not any(' · ' in line or '← for agents' in line or '? for shortcuts' in line for line in after):
        return 0
    # Codex may keep Working on its own line, or merge it onto the terminal footer:
    # `• Working (... esc to interrupt) · N background terminals running · /ps …`.
    # A bare Working line is not a parked-terminal signal; turn_settled decides parking.
    terminal_re = re.compile(
        r'^(?:• Working \([^)\n]*esc to interrupt\)\s*·\s*)?'
        r'([1-9]\d*)\s+background terminals? running\s*·\s*/ps to view\s*·\s*/stop to close$'
    )
    working_re = re.compile(r'(?:• Working \(|esc to interrupt)', re.I)
    for line in reversed(lines[max(0, index - 6):index]):
        stripped = line.strip()
        if not stripped:
            continue
        match = terminal_re.match(stripped)
        if match:
            return int(match[1])
        if working_re.search(stripped):
            return 0
        # Codex tucks a tip under the status line; keep scanning for the footer.
        if stripped.startswith('└') or stripped.lower().startswith('tip:'):
            continue
        break
    return 0


def _codex_output_session_ids(output):
    if isinstance(output, str):
        texts = [output]
    elif isinstance(output, list):
        texts = [b['text'] for b in output if isinstance(b, dict) and isinstance(b.get('text'), str)]
    else:
        return ()
    ids = []
    for text in texts:
        match = re.match(
            r'^Chunk ID: [0-9a-f]+\nWall time: [0-9.]+ seconds\nProcess running with session ID (\d+)\n',
            text,
        )
        if match:
            ids.append(match[1])
            continue
        if 'session_id' not in text or 'chunk_id' not in text:
            continue
        try:
            data = json.loads(text)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        val = data.get('value') if isinstance(data.get('value'), dict) else data
        if (isinstance(val, dict)
                and isinstance(val.get('chunk_id'), str)
                and type(val.get('session_id')) is int
                and val.get('exit_code') is None
                and isinstance(val.get('output'), str)):
            ids.append(str(val['session_id']))
    return ids


def read_codex_terminals(path):
    """Bounded, cached Codex background-terminal ledger; None means unavailable."""
    if not path:
        return None
    path = Path(path)
    try:
        stat = path.stat()
        key = (str(path), stat.st_ino, stat.st_size, stat.st_mtime_ns)
        if key in _codex_cache:
            _codex_cache.move_to_end(key)
            return _codex_cache[key]
        previous = next((value for old, value in reversed(_codex_cache.items())
                         if old[0] == str(path) and old[1] == stat.st_ino
                         and old[2] < stat.st_size
                         and value['offset'] <= stat.st_size
                         and stat.st_size - value['offset'] <= TAIL_BYTES), None)
        with path.open('rb') as stream:
            if previous:
                stream.seek(previous['offset'])
            elif stat.st_size > TAIL_BYTES:
                stream.seek(stat.st_size - TAIL_BYTES)
                stream.readline(TAIL_BYTES)
            raw = stream.read(TAIL_BYTES)
            complete = raw.rfind(b'\n') + 1
            offset = stream.tell() - len(raw) + complete
            raw = raw[:complete]
    except OSError:
        return None
    known_turn = bool(previous and previous['known_turn'])
    turn_id = previous['turn_id'] if previous else ''
    aborted = bool(previous and previous['aborted'])
    stop_stamp = previous['stop_stamp'] if previous else 0
    started = {sid: dict(info) for sid, info in previous['started'].items()} if previous else {}
    completed_in_turn = set(previous['completed_in_turn']) if previous else set()
    completed_after_turn = dict(previous['completed_after_turn']) if previous else {}
    for line in raw.splitlines():
        if not any(marker in line for marker in (
            b'"task_started"', b'"task_complete"', b'"turn_aborted"', b'"user_message"',
            b'"UserMessage"', b'session_id', b'Process running with session ID', b'"CommandExecution"',
        )):
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        payload = row.get('payload')
        if not isinstance(payload, dict):
            continue
        stamp = _stamp(row.get('timestamp'))
        row_turn = payload.get('turn_id') or ''
        if not row_turn and isinstance(payload.get('internal_chat_message_metadata_passthrough'), dict):
            row_turn = payload['internal_chat_message_metadata_passthrough'].get('turn_id') or ''
        if row_turn:
            if turn_id and row_turn != turn_id:
                started, completed_in_turn, completed_after_turn, aborted, stop_stamp = {}, set(), {}, False, 0
            turn_id = row_turn
            known_turn = True
        kind = row.get('type')
        if kind == 'event_msg':
            ptype = payload.get('type')
            if ptype in ('task_started', 'user_message'):
                started, completed_in_turn, completed_after_turn, aborted, stop_stamp = {}, set(), {}, False, 0
                if row_turn:
                    turn_id = row_turn
                known_turn = True
            elif ptype == 'turn_aborted':
                started, completed_in_turn, completed_after_turn, aborted, stop_stamp = {}, set(), {}, True, stamp
                known_turn = True
            elif ptype == 'task_complete':
                aborted = False
                stop_stamp = stamp or -1
                known_turn = True
            elif ptype == 'item_completed':
                item = payload.get('item')
                if isinstance(item, dict):
                    if item.get('type') == 'UserMessage' and not row_turn:
                        started, completed_in_turn, completed_after_turn, aborted, stop_stamp = {}, set(), {}, False, 0
                        known_turn = True
                    elif item.get('type') == 'CommandExecution':
                        sid = str(item.get('process_id') or '')
                        if sid:
                            if stop_stamp:
                                completed_after_turn[sid] = stamp
                            else:
                                completed_in_turn.add(sid)
        elif kind == 'response_item' and payload.get('type') in ('custom_tool_call_output', 'function_call_output'):
            for sid in _codex_output_session_ids(payload.get('output')):
                if sid not in started:
                    started[sid] = {'started': stamp, 'active': stamp}
                else:
                    started[sid]['active'] = max(started[sid]['active'], stamp)
    answer = {
        'known_turn': known_turn, 'turn_id': turn_id, 'aborted': aborted,
        'stop_stamp': stop_stamp, 'started': started,
        'completed_in_turn': completed_in_turn, 'completed_after_turn': completed_after_turn,
        'offset': offset,
    }
    for old in list(_codex_cache):
        if old[0] == str(path):
            del _codex_cache[old]
    _codex_cache[key] = answer
    while len(_codex_cache) > 32:
        _codex_cache.popitem(last=False)
    return answer


def parked_codex_terminals(screen, transcript):
    """Hold RUNNING (⏳) when a completed Codex turn is parked on active background terminals."""
    count = codex_terminal_footer(screen)
    if not count:
        return None
    ledger = read_codex_terminals(transcript)
    if not ledger or not ledger['known_turn'] or ledger['aborted'] or not ledger['started']:
        return None
    stop_stamp = ledger['stop_stamp']
    running_at_stop = {
        sid: info for sid, info in ledger['started'].items()
        if sid not in ledger['completed_in_turn']
    }
    if not running_at_stop:
        return None
    latest_active = max(info['active'] for info in running_at_stop.values())
    cohort = [
        sid for sid, info in running_at_stop.items()
        if latest_active - info['active'] <= CODEX_BG_COHORT_SECONDS
        and (stop_stamp <= 0 or stop_stamp - info['active'] < STALE_SECONDS)
    ]
    running = [sid for sid in cohort if sid not in ledger['completed_after_turn']]
    if not running:
        return None
    count = min(count, len(running))
    reason = f'Background work: waiting on {count} terminal' + ('s' if count != 1 else '')
    return 'RUNNING', reason, False


def sync_attention_overlay(con, sock, pane, pid, key, screen, previous, overlays, rollout_path=None):
    questions = queued_questions_screen(screen)
    reason = ('Approval dialog visible' if approval_screen(screen) else
              f'Queued follow-up questions: {questions}' if questions else None)
    if reason:
        overlays[key] = ('WAIT', reason)
        record(con,sock,pane,pid,'codex','WAIT',reason,source='observer')
        return True
    path = rollout_path if rollout_path is not None else (key[3] if isinstance(key, tuple) and len(key) > 3 else None)
    turn_settled = (not previous) or (previous[0][0] == 'IDLE' and 'Interrupted' not in previous[0][1])
    parked = parked_codex_terminals(screen, path) if turn_settled and path else None
    if parked:
        state, parked_reason, review = parked
        overlays[key] = (state, parked_reason)
        record(con,sock,pane,pid,'codex',state,parked_reason,review,source='observer')
        return True
    # Mapped sessions used to trust lifecycle alone. Codex can keep showing
    # `• Working (... esc to interrupt)` (often merged with background terminals)
    # long after the last task_complete, with an empty unified_exec ledger.
    # Screen Working must beat that stale IDLE the same way unmapped panes do.
    if re.search(r'(?:• Working \(|esc to interrupt)', screen, re.I):
        overlays[key] = ('RUNNING', 'Working')
        record(con, sock, pane, pid, 'codex', 'RUNNING', 'Working', False, source='observer')
        return True
    old = overlays.pop(key,None)
    if isinstance(old, str):
        old = ('WAIT', old)
    current = con.execute(
        'SELECT state,reason,updated,last_event_time FROM panes WHERE socket=? AND pane=? AND pid=?',
        (sock,pane,pid),
    ).fetchone()
    # Recover our persisted screen state after an observer restart, too.
    if not old and current:
        cur_reason = current['reason'] or ''
        if current['state'] == 'WAIT' and (cur_reason == 'Approval dialog visible' or cur_reason.startswith('Queued follow-up questions: ')):
            old = ('WAIT', cur_reason)
        elif current['state'] == 'RUNNING' and re.match(r'^Background work: waiting on \d+ terminals?$', cur_reason):
            old = ('RUNNING', cur_reason)
        elif (current['state'] == 'RUNNING'
              and cur_reason in ('Working', 'Subagent finished; parent may continue', 'Background work: waiting on subagent')
              and previous and previous[0][0] == 'IDLE'
              and re.search(r'^\s*›(?:\s|$)', screen, re.M)
              and not re.search(r'(?:• Working \(|esc to interrupt)', screen)
              and time.time() - max(float(current['updated'] if 'updated' in current.keys() else 0),
                                    float(current['last_event_time'] if 'last_event_time' in current.keys() else 0)) >= 2):
            old = ('RUNNING', cur_reason)
    if previous and current and old and (current['state'], current['reason']) == old:
        state,_,turn = previous
        record(con,sock,pane,pid,'codex',*state,event_key=turn,source='observer')
        return True
    return False


def codex_welcome_screen(screen, cwd, home):
    lines = [line.strip() for line in screen.splitlines() if line.strip()]
    if not cwd or len(lines) < 5:
        return False
    prompt, footer, shortcuts = lines[-3:]
    if prompt != f'› {_CODEX_IDLE_PLACEHOLDER}' or not shortcuts.startswith('← for agents · ? for shortcuts'):
        return False
    fields = footer.split(' · ')
    paths = {cwd}
    if Path(cwd).is_relative_to(home):
        paths.add(str(Path('~') / Path(cwd).relative_to(home)))
    if len(fields) != 2 or fields[1] not in paths:
        return False
    # The welcome panel can contain several rows of Braille artwork. Walk back
    # through that artwork only, so a transcript under the banner can't pass.
    end = len(lines) - 3
    while end > 2 and re.fullmatch(r'[\u2800-\u28ff ]+', lines[end - 1]):
        end -= 1
    return lines[end - 1] in paths and bool(re.fullmatch(r'>_ OpenAI Codex \(v[^()]+\)', lines[end - 2]))


def detach_exited_codex(con, mapping):
    sock, pane, pid, cli_pid, thread, path, origin = (
        mapping[key] for key in ('socket', 'pane', 'pid', 'cli_pid', 'thread_id', 'rollout_path', 'origin')
    )
    with con:
        removed = con.execute("""DELETE FROM codex_sessions
            WHERE socket=? AND pane=? AND pid=? AND cli_pid=? AND thread_id=? AND rollout_path=? AND origin=?
            AND EXISTS (SELECT 1 FROM panes WHERE socket=? AND pane=? AND pid=? AND agent='codex' AND state='IDLE')""",
            (sock, pane, pid, cli_pid, thread, path, origin, sock, pane, pid))
        if removed.rowcount:
            revision = record(con, sock, pane, pid, 'codex', 'IDLE', 'Waiting for next task',
                              replace_identity=True, source='observer', clear_source=True)
            if path and revision is not None:
                con.execute(
                    'UPDATE panes SET reset_path=? WHERE socket=? AND pane=? AND pid=? AND revision=?',
                    (path, sock, pane, pid, revision),
                )
            return True
    return False


def discover(con, sock, live, table, attempted):
    for (pane,pane_pid),meta in live.items():
        candidates = native_codex_pids(pane_pid,table)
        if len(candidates) != 1:
            continue
        cli_pid = candidates[0]
        existing = con.execute('SELECT * FROM codex_sessions WHERE socket=? AND pane=? AND pid=?',(sock,pane,pane_pid)).fetchone()
        args = table[cli_pid][1].split()
        resumed = 'resume' in args
        same_cli = bool(existing and existing['cli_pid'] == cli_pid)
        if not existing and cli_pid in attempted and time.monotonic()-attempted[cli_pid] < 60:
            continue
        attempted[cli_pid] = time.monotonic()
        try:
            environ = process_codex_environment(cli_pid)
            state_db = codex_home(environ) / 'state_5.sqlite'
            home = user_home(environ)
            cwd = process_cwd(cli_pid)
            origin = 'startup'
            match = None
            # /new and in-app resume keep the same PID and original argv.
            # Revalidate their foreground identity just like explicit resume.
            if resumed or existing:
                screen = tmux('capture-pane','-p','-J','-t',pane,check=False,sock=sock)
                match = resumed_match(state_db,cwd,screen,home=home)
                origin = 'resume'
                exited_fresh = bool(not resumed and 'fork' not in args and existing
                                    and existing['cli_pid'] and existing['cli_pid'] not in table)
                same_pid_reset = bool(existing and (same_cli or (not existing['cli_pid'] and not resumed and 'fork' not in args)))
                if not match and (exited_fresh or same_pid_reset) and codex_welcome_screen(screen, cwd, home):
                    detach_exited_codex(con, existing)
                    if exited_fresh:
                        attempted.pop(cli_pid, None)
                    continue
            if not match and not resumed and not same_cli:
                candidate = startup_match(state_db,cwd,process_start(cli_pid))
                pane_row = con.execute(
                    'SELECT reset_path FROM panes WHERE socket=? AND pane=? AND pid=?',
                    (sock, pane, pane_pid),
                ).fetchone()
                if candidate and candidate[1] != ((pane_row['reset_path'] or '') if pane_row else ''):
                    match = candidate
                    origin = 'startup'
            # A slow startup can miss the narrow time window. A verified named
            # foreground root is equally useful for a CLI without a resume argv.
            if not match and not resumed and not existing:
                screen = tmux('capture-pane','-p','-J','-t',pane,check=False,sock=sock)
                match = resumed_match(state_db,cwd,screen,home=home)
                origin = 'resume'
        except (OSError,ValueError,subprocess.SubprocessError,sqlite3.Error):
            continue
        if not match:
            continue
        thread,path = match
        changed = bool(existing and (existing['thread_id'],existing['rollout_path']) != (thread,path))
        if existing and existing['cli_pid'] == cli_pid and not changed:
            continue
        latest = read_lifecycle(path)[1] if origin == 'resume' and changed else None
        with con:
            # Explicit hook registrations have priority over inferred startup matches.
            # A uniquely verified foreground thread can repair an old
            # native registration belonging to a different root conversation.
            if existing and existing['origin'] == 'native' and origin != 'resume':
                con.execute('UPDATE codex_sessions SET cli_pid=? WHERE socket=? AND pane=? AND pid=?',(cli_pid,sock,pane,pane_pid))
            else:
                con.execute('''INSERT INTO codex_sessions(socket,pane,pid,cli_pid,thread_id,rollout_path,origin)
                    VALUES(?,?,?,?,?,?,?) ON CONFLICT(socket,pane,pid) DO UPDATE SET
                    cli_pid=excluded.cli_pid,thread_id=excluded.thread_id,rollout_path=excluded.rollout_path,origin=excluded.origin''', (sock,pane,pane_pid,cli_pid,thread,path,origin))
                if changed:
                    # The former root's cached conversation is a different
                    # identity, even though the terminal PID stayed the same.
                    con.execute("""UPDATE panes SET transcript_path=?,preview_users='[]',
                        preview_agent='',preview_mtime=0,preview_revision=0,
                        handoff_response='',handoff_revision=0,session_id='',reset_path=''
                        WHERE socket=? AND pane=? AND pid=? AND agent='codex'""",
                        (path,sock,pane,pane_pid))
                    con.execute('DELETE FROM session_meta_panes WHERE socket=? AND pane=? AND pid=?',
                                (sock, pane, pane_pid))
                if latest:
                    current = con.execute('SELECT agent FROM panes WHERE socket=? AND pane=? AND pid=?',(sock,pane,pane_pid)).fetchone()
                    if current and current['agent'] == 'codex':
                        state,stamp,turn = latest
                        # Only a changed, verified mapping permits discarding the
                        # incompatible root's timestamp. Subsequent scans retain
                        # ordinary freshness and acknowledgement checks.
                        record(con,sock,pane,pane_pid,'codex',*state,event_time=stamp,event_key=turn,replace_identity=True,source='observer')


def retire_mapping(con,mapping):
    current = con.execute('SELECT * FROM panes WHERE socket=? AND pane=? AND pid=?',
                          (mapping['socket'],mapping['pane'],mapping['pid'])).fetchone()
    if current and current['agent'] == 'codex' and current['state'] in ('RUNNING','WAIT'):
        record(con,mapping['socket'],mapping['pane'],mapping['pid'],'codex','IDLE',
               'Agent exited; review current work',True,event_key='exit:'+str(mapping['cli_pid']),source='observer')


def repair_mapping(con, mapping, state_db=None):
    """One-time recovery from child hooks corrupting a root transcript/turn."""
    if state_db is None:
        try:
            state_db = process_codex_home(mapping['cli_pid']) / 'state_5.sqlite'
        except (OSError, ValueError, subprocess.SubprocessError):
            return False
    if not state_db.exists():
        return False
    with closing(sqlite3.connect(state_db.as_uri()+'?mode=ro',uri=True,timeout=1)) as source:
        canonical = source.execute('SELECT rollout_path FROM threads WHERE id=?',(mapping['thread_id'],)).fetchone()
    if not canonical or not codex_root_transcript(canonical[0], mapping['thread_id']):
        return False
    _, event = read_lifecycle(canonical[0])
    with con:
        current = con.execute('SELECT * FROM panes WHERE socket=? AND pane=? AND pid=?',
                              (mapping['socket'],mapping['pane'],mapping['pid'])).fetchone()
        wrong_path = canonical[0] != mapping['rollout_path']
        wrong_turn = bool(current and event and current['event_key'] and event[2] and current['event_key'] != event[2])
        if not (wrong_path or wrong_turn):
            return False
        con.execute('UPDATE codex_sessions SET rollout_path=? WHERE socket=? AND pane=? AND pid=?',
                    (canonical[0],mapping['socket'],mapping['pane'],mapping['pid']))
        if event and current and current['agent'] == 'codex':
            state, _, turn = event
            # A child may have stamped its completion later than root task_started.
            # Recovery bypasses that invalid freshness stamp exactly once.
            record(con,mapping['socket'],mapping['pane'],mapping['pid'],'codex',*state,event_key=turn,source='observer')
    return True


def observe_codex_unmapped(con, sock, live, table):
    """Screen-track a unique foreground Codex when session→pane discovery has no row yet.

    Idle TUIs often lack a stable thread match; without this, status stays all zeros.
    """
    for (pane, pid), meta in live.items():
        if len(native_codex_pids(pid, table)) != 1:
            continue
        if con.execute('SELECT 1 FROM codex_sessions WHERE socket=? AND pane=? AND pid=?',
                       (sock, pane, pid)).fetchone():
            continue
        screen = tmux('capture-pane', '-p', '-J', '-t', pane, check=False, sock=sock)
        questions = queued_questions_screen(screen)
        if approval_screen(screen):
            record(con, sock, pane, pid, 'codex', 'WAIT', 'Approval dialog visible', source='observer')
            continue
        if questions:
            record(con, sock, pane, pid, 'codex', 'WAIT', f'Queued follow-up questions: {questions}', source='observer')
            continue
        if re.search(r'(?:• Working \(|esc to interrupt)', screen):
            record(con, sock, pane, pid, 'codex', 'RUNNING', 'Working', source='observer')
            continue
        if re.search(r'Ask Codex to do anything', screen) and re.search(r'← for agents', screen):
            record(con, sock, pane, pid, 'codex', 'IDLE', 'Waiting for next task', source='observer')


def observe():
    sock = resolve_socket()
    STATE.mkdir(parents=True,exist_ok=True)
    lock = observer_lock_path(sock)
    with lock.open('a') as handle:
        try:
            fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return
        handle.seek(0); handle.truncate(); handle.write(str(os.getpid())); handle.flush()
        stopping = False
        def stop(*_):
            nonlocal stopping
            stopping = True
        signal.signal(signal.SIGTERM,stop)
        signal.signal(signal.SIGINT,stop)
        con = db()
        cursors, attempted, overlays = {},{},{}
        table = {}; refreshed = 0
        while not stopping and STATE.is_dir() and tmux('list-sessions',check=False,sock=sock):
            try:
                live = live_panes(sock=sock)
                if time.monotonic()-refreshed > 10:
                    table = processes(); refreshed = time.monotonic()
                    prune_stale_panes(con, sock, live)
                    discover(con,sock,live,table,attempted)
                observe_cursor(con,sock,live,table)
                observe_claude(con,sock,live,table)
                observe_pi(con,sock,live,table)
                observe_grok(con,sock,live)
                observe_agy(con,sock,live,table)
                observe_codex_unmapped(con,sock,live,table)
                for mapping in con.execute('SELECT * FROM codex_sessions WHERE socket=?',(sock,)).fetchall():
                    pane,pid = mapping['pane'],mapping['pid']
                    if (pane,pid) not in live:
                        continue
                    if mapping['rollout_path'] and not codex_root_transcript(mapping['rollout_path'], mapping['thread_id']):
                        repair_mapping(con,mapping)
                        continue
                    if mapping['cli_pid'] not in table:
                        if mapping['cli_pid']:
                            retire_mapping(con,mapping)
                        continue
                    key = (pane,pid,mapping['thread_id'],mapping['rollout_path'])
                    offset,previous = cursors.get(key,(0,None))
                    event = None
                    if mapping['rollout_path'] and Path(mapping['rollout_path']).is_file():
                        offset,event = read_lifecycle(mapping['rollout_path'],offset)
                        previous = event or previous
                        cursors[key] = (offset,previous)
                    # The UI can await human input or parked background terminals.
                    screen = tmux('capture-pane','-p','-J','-t',pane,'-S','-35',check=False,sock=sock)
                    cli_pid = mapping['cli_pid']
                    if ('>_ OpenAI Codex (' in screen and _CODEX_IDLE_PLACEHOLDER in screen
                            and native_codex_pids(pid, table) == [cli_pid]):
                        try:
                            cwd = process_cwd(cli_pid)
                            home = user_home(process_codex_environment(cli_pid))
                        except (OSError, ValueError, subprocess.SubprocessError):
                            cwd, home = None, None
                        if cwd and home is not None and codex_welcome_screen(screen, cwd, home):
                            if detach_exited_codex(con, mapping):
                                cursors.pop(key, None)
                                overlays.pop(key, None)
                                continue
                    if not sync_attention_overlay(con,sock,pane,pid,key,screen,previous,overlays) and event:
                        state,stamp,turn = event
                        record(con,sock,pane,pid,'codex',*state,event_time=stamp,event_key=turn,source='observer')
                    if native_codex_pids(pid, table) == [cli_pid]:
                        observation = codex_retry_observation(
                            screen, mapping['thread_id'], mapping['rollout_path'], previous,
                        )
                        observe_agent_retry(
                            con, sock, pane, pid, 'codex', cli_pid, observation,
                            lambda: refresh_codex_retry(con, sock, pane, pid, cli_pid),
                        )
            except Exception as exc:
                log_observer_error(exc)
            time.sleep(2)
        con.close()

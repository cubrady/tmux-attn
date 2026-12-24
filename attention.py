#!/usr/bin/env python3
"""Pane-scoped, event-driven tmux inbox. Python standard library only."""
from __future__ import annotations
import argparse
import base64
import binascii
import curses
import html
import datetime
import fcntl
import faulthandler
import hashlib
import io
import math
import random
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing, contextmanager, nullcontext
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import os
from pathlib import Path
import secrets
import selectors
import shlex
import shutil
import signal
import socket as socket_mod
import sqlite3
import ssl
import stat
import subprocess
import sys
import threading
import time
import tomllib
import traceback
import unicodedata
import zipfile
import zlib
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from feed_snapshots import SnapshotCache
from peer_transport import TOKEN_RE as PEER_TOKEN_RE, open_peer, validate_peer_url
from web_security import AUTH_CLIENT_JS, RAW_UPLOAD_PATH, WebSecurity, login_html

ROOT = Path(__file__).resolve().parent
STATE = Path(os.environ.get('TMUX_ATTN_STATE_DIR', Path.home() / '.local/state/tmux-attn'))
VIEW_HOOKS = ('after-select-window', 'after-select-pane', 'client-session-changed')
VIEW_HOOK_INDEX = 91
VIEW_REVISION_OPTION = '@tmux_attn_view_revision'


def user_home(environ=None):
    """Resolve HOME for one process without borrowing the observer's environment."""
    environ = os.environ if environ is None else environ
    home = environ.get('HOME')
    if home is None:
        import pwd
        home = pwd.getpwuid(os.getuid()).pw_dir
    if not home or not Path(home).is_absolute():
        raise ValueError('HOME must be an absolute path')
    return Path(home)


def codex_home(environ=None):
    """Resolve one caller's Codex profile; an invalid override never means default."""
    environ = os.environ if environ is None else environ
    value = environ.get('CODEX_HOME')
    if value is None or value == '~' or value.startswith('~/'):
        value = str(user_home(environ) / ('.codex' if value is None else value[2:]))
    path = Path(value).expanduser()
    if not value or not path.is_absolute():
        raise ValueError('CODEX_HOME must be an absolute path')
    return path


def tmux(*args, check=True, sock=None):
    command = ['tmux'] + (['-S', sock] if sock else []) + list(args)
    p = subprocess.run(command, capture_output=True, text=True, timeout=None if args and args[0]=='display-popup' else 4)
    if check and p.returncode:
        raise RuntimeError(p.stderr.strip())
    return p.stdout.strip()


def socket():
    return os.environ.get('TMUX', '').split(',')[0] or tmux('display-message', '-p', '#{socket_path}')


def resolve_socket():
    """Socket for long-lived commands that may run outside a tmux client."""
    for key in ('TMUX', 'TMUX_ATTN_SOCKET'):
        value = os.environ.get(key, '')
        if key == 'TMUX':
            value = value.split(',')[0]
        if value:
            return value
    listed = tmux('list-sessions', '-F', '#{socket_path}', check=False)
    if listed:
        return listed.splitlines()[0]
    return socket()


def observer_lock_path(sock):
    return STATE / ('codex-observer-' + hashlib.sha256(sock.encode()).hexdigest()[:12] + '.lock')


# Diagnostic logs keep roughly their newest half once they pass this size, so they cannot grow without bound.
LOG_MAX_BYTES = 1024 * 1024


def _trim_log_handle(log, incoming, max_bytes=None):
    """Make room for `incoming` bytes at the end of an open append-mode log by dropping its oldest lines."""
    if max_bytes is None:
        max_bytes = LOG_MAX_BYTES
    size = log.seek(0, os.SEEK_END)
    if size + incoming <= max_bytes:
        return
    keep = max_bytes // 2
    log.seek(max(0, size - keep))
    tail = log.read()
    if size > keep:
        newline = tail.find(b'\n')
        tail = tail[newline + 1:] if newline >= 0 else b''
    log.seek(0)
    log.truncate()
    log.write(tail)


def append_capped_log(path, text, max_bytes=None):
    """Append one diagnostic line, trimming the oldest lines first when the file is full."""
    data = text.encode('utf-8', errors='replace')
    if not data.endswith(b'\n'):
        data += b'\n'
    with open(path, 'a+b') as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        _trim_log_handle(log, len(data), max_bytes)
        log.seek(0, os.SEEK_END)
        log.write(data)


BACKUP_KEEP = 10


def prune_backups(directory, pattern, keep=BACKUP_KEEP):
    """Keep the newest `keep` backup folders matching `pattern`. Names sort by their timestamp."""
    try:
        found = sorted(Path(directory).glob(pattern))
    except OSError:
        return
    for old in found[:-keep] if keep else found:
        shutil.rmtree(old, ignore_errors=True)


def log_observer_error(exc):
    """Persist diagnostics without repeating the same failure on each status tick."""
    try:
        STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
        message = f'{type(exc).__name__}: {exc}'.replace('\n', ' ')
        with (STATE / 'observer-errors.log').open('a+b') as log:
            fcntl.flock(log, fcntl.LOCK_EX)
            log.seek(0, os.SEEK_END)
            size = log.tell()
            offset = max(0, size - 4096)
            if offset:
                log.seek(offset - 1)
                if log.read(1) != b'\n':
                    # A partial timestamp/message is not a diagnostic record.
                    log.readline()
            else:
                log.seek(0)
            lines = log.read().decode('utf-8', errors='replace').splitlines()
            now = time.time()
            for line in reversed(lines):
                stamp, _, previous = line.partition(' ')
                if previous == message and now - float(stamp) < 60:
                    return
            line = f'{now:.0f} {message}\n'.encode('utf-8')
            _trim_log_handle(log, len(line))
            log.seek(0, os.SEEK_END)
            log.write(line)
    except (OSError, ValueError):
        pass


def ensure_observer(sock):
    """Probe the kernel lock; PID text is diagnostic and may be stale."""
    try:
        STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
        with observer_lock_path(sock).open('a') as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
        # The observer acquires the same lock itself, so concurrent status calls
        # can launch contenders but only one child can become the observer.
        env = os.environ.copy()
        env.pop('TMUX', None)
        env['TMUX_ATTN_SOCKET'] = sock
        env['TMUX_ATTN_STATE_DIR'] = str(STATE)
        subprocess.Popen(
            [sys.executable, str(ROOT / 'attention.py'), 'observe'], env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True,
        )
    except Exception as exc:
        log_observer_error(exc)


def enable_wal(con, timeout=3):
    """Retry WAL activation contention within one total busy-wait budget."""
    deadline = time.monotonic() + timeout
    changed_timeout = False
    try:
        while True:
            try:
                con.execute('PRAGMA journal_mode=WAL')
                return
            except sqlite3.OperationalError as exc:
                code = getattr(exc, 'sqlite_errorcode', 0) & 0xff
                remaining = deadline - time.monotonic()
                if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or remaining <= 0:
                    raise
                # SQLite may skip its busy handler during a journal transition.
                time.sleep(min(0.025, remaining))
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                con.execute(f'PRAGMA busy_timeout={int(remaining * 1000)}')
                changed_timeout = True
    finally:
        if changed_timeout:
            con.execute('PRAGMA busy_timeout=3000')


# Bump when migrate_schema() gains a step. Every step is idempotent, so a connection that
# races the first migration (hooks are separate processes) is harmless, and an older
# release that ignores user_version simply re-runs its own steps.
SCHEMA_VERSION = 4


def migrate_schema(con):
    con.execute('''CREATE TABLE IF NOT EXISTS panes (
        socket TEXT, pane TEXT, pid TEXT, agent TEXT, state TEXT, reason TEXT,
        updated REAL, revision INTEGER, acknowledged INTEGER DEFAULT 0,
        snoozed_revision INTEGER DEFAULT 0, snoozed_until REAL DEFAULT 0, needs_review INTEGER DEFAULT 0,
        PRIMARY KEY(socket,pane,pid))''')
    if 'needs_review' not in {r[1] for r in con.execute('PRAGMA table_info(panes)')}:
        try:
            con.execute('ALTER TABLE panes ADD COLUMN needs_review INTEGER DEFAULT 0')
        except sqlite3.OperationalError as exc:
            if 'duplicate column' not in str(exc):
                raise
    if 'event_key' not in {r[1] for r in con.execute('PRAGMA table_info(panes)')}:
        try:
            con.execute("ALTER TABLE panes ADD COLUMN event_key TEXT DEFAULT ''")
        except sqlite3.OperationalError as exc:
            if 'duplicate column' not in str(exc): raise
    if 'last_event_time' not in {r[1] for r in con.execute('PRAGMA table_info(panes)')}:
        try:
            con.execute('ALTER TABLE panes ADD COLUMN last_event_time REAL DEFAULT 0')
        except sqlite3.OperationalError as exc:
            if 'duplicate column' not in str(exc): raise
    if 'source' not in {r[1] for r in con.execute('PRAGMA table_info(panes)')}:
        try:
            con.execute("ALTER TABLE panes ADD COLUMN source TEXT DEFAULT 'hook'")
        except sqlite3.OperationalError as exc:
            if 'duplicate column' not in str(exc):
                raise
    for column, decl in [
        ('transcript_path', "TEXT DEFAULT ''"),
        ('preview_agent', "TEXT DEFAULT ''"),
        ('preview_users', "TEXT DEFAULT '[]'"),
        ('preview_mtime', 'REAL DEFAULT 0'),
        ('preview_revision', 'INTEGER DEFAULT 0'),
        ('handoff_response', "TEXT DEFAULT ''"),
        ('handoff_revision', 'INTEGER DEFAULT 0'),
        ('reset_path', "TEXT DEFAULT ''"),
        ('hint_title', "TEXT DEFAULT ''"),
        ('hint_model', "TEXT DEFAULT ''"),
        ('hint_effort', "TEXT DEFAULT ''"),
        ('hint_model_at', 'REAL DEFAULT 0'),
        ('session_id', "TEXT DEFAULT ''"),
    ]:
        if column not in {r[1] for r in con.execute('PRAGMA table_info(panes)')}:
            try:
                con.execute(f'ALTER TABLE panes ADD COLUMN {column} {decl}')
            except sqlite3.OperationalError as exc:
                if 'duplicate column' not in str(exc):
                    raise
    con.execute('''CREATE TABLE IF NOT EXISTS codex_sessions (
        socket TEXT, pane TEXT, pid TEXT, cli_pid INTEGER DEFAULT 0,
        thread_id TEXT, rollout_path TEXT, origin TEXT,
        PRIMARY KEY(socket,pane,pid))''')
    con.execute('''CREATE TABLE IF NOT EXISTS cycle_cursors (
        socket TEXT, client TEXT, category TEXT, pane TEXT, pid TEXT,
        PRIMARY KEY(socket,client,category))''')
    for table in ('agent_retries', 'agent_retry_hooks'):
        con.execute(f'''CREATE TABLE IF NOT EXISTS {table} (
            socket TEXT, pane TEXT, pid TEXT, data TEXT NOT NULL,
            revision INTEGER NOT NULL DEFAULT 1, seen REAL NOT NULL,
            PRIMARY KEY(socket,pane,pid))''')
    con.execute('''CREATE TABLE IF NOT EXISTS pane_suggestions (
        socket TEXT, pane TEXT, pid TEXT, text TEXT NOT NULL, shown INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(socket,pane,pid))''')
    con.execute('''CREATE TABLE IF NOT EXISTS session_meta (
        session_key TEXT PRIMARY KEY,
        agent TEXT NOT NULL DEFAULT '',
        custom_title TEXT NOT NULL DEFAULT '',
        tags TEXT NOT NULL DEFAULT '[]',
        updated_at REAL NOT NULL DEFAULT 0,
        last_seen_at REAL NOT NULL DEFAULT 0)''')
    con.execute('''CREATE TABLE IF NOT EXISTS session_meta_panes (
        socket TEXT NOT NULL,
        pane TEXT NOT NULL,
        pid TEXT NOT NULL,
        custom_title TEXT NOT NULL DEFAULT '',
        tags TEXT NOT NULL DEFAULT '[]',
        updated_at REAL NOT NULL DEFAULT 0,
        PRIMARY KEY(socket,pane,pid))''')


def db():
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    con = sqlite3.connect(STATE / 'inbox.sqlite3', timeout=3)
    try:
        con.row_factory = sqlite3.Row
        enable_wal(con)
        # Migrating costs ~1 ms (a dozen PRAGMA table_info scans); checking the version costs nothing.
        # A database stamped by a newer release is used as-is and never downgraded.
        if con.execute('PRAGMA user_version').fetchone()[0] < SCHEMA_VERSION:
            migrate_schema(con)
            con.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
        return con
    except Exception:
        con.close()
        raise


def clean(value, limit=240):
    return ''.join(c for c in str(value) if c.isprintable())[:limit]


PREVIEW_CHARS = 640
PREVIEW_CHARS_FULL = 4000
LEGACY_PREVIEW_CHARS = 160
PREVIEW_USERS = 3


def normalize_preview(text):
    """Printable text with tidy blank lines and no length limit."""
    text = str(text or '').replace('\r\n', '\n').replace('\r', '\n')
    text = ''.join(c for c in text if c in '\n\t' or c.isprintable())
    return re.sub(r'\n{3,}', '\n\n', text).strip('\n')


def clip_preview(text, limit=PREVIEW_CHARS):
    """Trim preview text while keeping markdown structure (newlines / indents)."""
    text = normalize_preview(text)
    if len(text) <= limit:
        return text
    cut = text[:max(0, limit - 1)]
    nl = cut.rfind('\n')
    if nl >= max(24, limit // 3):
        cut = cut[:nl]
    return cut.rstrip() + '…'


def user_text_is_noise(text):
    t = (text or '').strip()
    if not t:
        return True
    head = t[:160].lower()
    markers = (
        '<environment_context>', '<local-command', '<command-', '<permissions',
        '<system-reminder>', '<task-notification>', 'local-command-caveat',
        'caveat: the messages below',
        'filesystem boundary:', 'this session is being continued from a previous conversation',
        'the messages below were generated by the user while running local commands',
        '# agents.md instructions for', '<instructions>',
    )
    return any(head.startswith(m) or m in head for m in markers)


def content_to_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                if part.get('type') in ('text', 'input_text', 'output_text'):
                    parts.append(part.get('text') or '')
                elif part.get('text'):
                    parts.append(str(part.get('text')))
        return '\n'.join(p for p in parts if p)
    return ''


ATTACHMENT_ONLY_TEXT = '[附件]'
_IMAGE_PART_TYPES = ('image', 'input_image')


def user_content_to_text(content):
    """User turn text. A turn that only carries pasted images keeps a placeholder so the sheet still shows it."""
    text = content_to_text(content)
    if text.strip():
        return text
    if isinstance(content, list) and any(isinstance(p, dict) and p.get('type') in _IMAGE_PART_TYPES for p in content):
        return ATTACHMENT_ONLY_TEXT
    return text


def clean_agy_user_text(text):
    text = str(text or '').strip()
    if not text:
        return ''
    match = re.search(r'<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>', text, re.S | re.I)
    if match:
        return match.group(1).strip()
    if '<CONTEXT_SUMMARY>' in text and '<USER_REQUEST>' not in text:
        return ''
    text = re.sub(r'<ADDITIONAL_METADATA>[\s\S]*?</ADDITIONAL_METADATA>', '', text, flags=re.I)
    text = re.sub(r'<USER_SETTINGS_CHANGE>[\s\S]*?</USER_SETTINGS_CHANGE>', '', text, flags=re.I)
    return text.strip()


def hook_user_text(data):
    if not isinstance(data, dict):
        return ''
    for key in ('prompt', 'user_prompt', 'last_user_message', 'lastUserInput', 'message', 'text', 'input', 'query'):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return clean_agy_user_text(value) if '<USER_REQUEST>' in value or '<CONTEXT_SUMMARY>' in value else value
        if isinstance(value, dict):
            text = content_to_text(value.get('content'))
            if text.strip():
                return text
    return ''


def claude_project_dir(cwd):
    if not cwd:
        return None
    return Path.home() / '.claude' / 'projects' / str(cwd).replace('/', '-')


def latest_claude_transcript(cwd):
    directory = claude_project_dir(cwd)
    if not directory or not directory.is_dir():
        return ''
    files = [p for p in directory.glob('*.jsonl') if p.is_file()]
    if not files:
        return ''
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return str(files[0])


def cursor_project_dir(cwd):
    if not cwd:
        return None
    slug = str(Path(cwd)).lstrip('/').replace('/', '-')
    return Path.home() / '.cursor' / 'projects' / slug / 'agent-transcripts'


def _grok_home():
    return Path(os.environ.get('GROK_HOME') or Path.home() / '.grok').expanduser()


def _grok_project_slug(cwd):
    if not cwd:
        return ''
    return re.sub(r'[^A-Za-z0-9-]+', '-', str(Path(cwd))).strip('-')


def grok_transcript_path(session_id, cwd=''):
    """Session-id-bound live transcript for Grok CLI. Never falls back to cwd discovery."""
    sid = clean(session_id or '', 200).strip()
    if not sid or '/' in sid or '\\' in sid or '..' in sid:
        return ''
    projects = _grok_home() / 'agent-host' / 'projects'
    if not projects.is_dir():
        return ''
    slug = _grok_project_slug(cwd)
    if slug:
        candidate = projects / slug / 'agent-transcripts' / sid / f'{sid}.jsonl'
        if candidate.is_file():
            return str(candidate)
    try:
        for proj in projects.iterdir():
            candidate = proj / 'agent-transcripts' / sid / f'{sid}.jsonl'
            if candidate.is_file():
                return str(candidate)
    except OSError:
        return ''
    return ''


def latest_cursor_transcript(cwd):
    directory = cursor_project_dir(cwd)
    if not directory or not directory.is_dir():
        return ''
    files = [p for p in directory.rglob('*.jsonl') if p.is_file()]
    if not files:
        return ''
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return str(files[0])


def pi_project_dir(cwd):
    if not cwd:
        return None
    slug = str(Path(cwd)).lstrip('/').replace('/', '-')
    base = Path(os.environ.get('PI_CODING_AGENT_DIR') or (Path.home() / '.pi' / 'agent'))
    return base / 'sessions' / f'--{slug}--'


def pi_transcript_meta(path):
    try:
        with Path(path).open(errors='replace') as source:
            header = json.loads(source.readline(1024 * 1024))
        return header if isinstance(header, dict) and header.get('type') == 'session' else None
    except (OSError, ValueError, TypeError):
        return None


def pi_child_transcript(path):
    meta = pi_transcript_meta(path) if path else None
    return bool(meta and meta.get('parentSession'))


def pi_child_hook(data):
    if not isinstance(data, dict):
        return False
    if data.get('parent_session'):
        return True
    path = data.get('transcript_path') or ''
    return bool(path and pi_child_transcript(path))


def latest_pi_transcript(cwd):
    directory = pi_project_dir(cwd)
    if not directory or not directory.is_dir():
        return ''
    files = [p for p in directory.glob('*.jsonl') if p.is_file() and not pi_child_transcript(p)]
    if not files:
        return ''
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return str(files[0])


TRANSCRIPT_TAIL_BYTES = 262144


def _iter_transcript_tail_lines(path, tail_bytes=TRANSCRIPT_TAIL_BYTES):
    """Yield lines from the tail of a large transcript starting after a newline boundary."""
    path = Path(path)
    size = path.stat().st_size
    if size <= tail_bytes:
        with path.open(errors='replace') as source:
            yield from source
        return
    with path.open('rb') as raw:
        raw.seek(max(0, size - tail_bytes))
        chunk = raw.read()
    nl = chunk.find(b'\n')
    if nl != -1:
        chunk = chunk[nl + 1:]
    for line in chunk.decode('utf-8', errors='replace').split('\n'):
        if line:
            yield line


def _parse_transcript_lines(lines, parser):
    return parser(lines)


def _parse_with_tail_fallback(path, line_parser, tail_bytes=TRANSCRIPT_TAIL_BYTES):
    path = Path(path)
    try:
        size = path.stat().st_size
    except OSError:
        return [], ''
    if size > tail_bytes:
        users, agent = line_parser(_iter_transcript_tail_lines(path, tail_bytes))
        if len(users) >= PREVIEW_USERS:
            return users, agent
    with path.open(errors='replace') as source:
        return line_parser(source)


def _parse_claude_lines(lines):
    users, agent = [], ''
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        kind = row.get('type')
        if kind == 'user' and not row.get('isMeta'):
            message = row.get('message') or {}
            text = user_content_to_text(message.get('content') if isinstance(message, dict) else message)
            if not user_text_is_noise(text):
                users.append(text.strip())
                agent = ''
        elif kind == 'assistant':
            message = row.get('message') or {}
            text = content_to_text(message.get('content') if isinstance(message, dict) else message).strip()
            if text:
                agent = text
    return users, agent


def parse_claude_style_transcript(path):
    return _parse_with_tail_fallback(path, _parse_claude_lines)


def _parse_codex_lines(lines):
    users, agent = [], ''
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        payload = row.get('payload') if isinstance(row.get('payload'), dict) else {}
        if row.get('type') == 'event_msg':
            if payload.get('type') == 'user_message':
                text = str(payload.get('message') or '').strip()
                if not user_text_is_noise(text):
                    users.append(text)
                    agent = ''
            elif payload.get('type') == 'agent_message':
                text = str(payload.get('message') or '').strip()
                if text:
                    agent = text
        elif row.get('type') == 'response_item' and payload.get('type') == 'message':
            role = payload.get('role')
            raw = payload.get('content')
            text = (user_content_to_text(raw) if role == 'user' else content_to_text(raw)).strip()
            if not text:
                continue
            if role == 'user' and not user_text_is_noise(text):
                users.append(text)
                agent = ''
            elif role == 'assistant':
                agent = text
    return users, agent


def parse_codex_transcript(path):
    return _parse_with_tail_fallback(path, _parse_codex_lines)


def clean_cursor_user_text(text):
    text = str(text or '').strip()
    if not text:
        return ''
    # IDE agent wraps prompts in <user_query>; prefer the inner task text.
    match = re.search(r'<user_query>\s*(.*?)\s*</user_query>', text, re.S | re.I)
    if match:
        text = match.group(1).strip()
    text = re.sub(r'<timestamp>[\s\S]*?</timestamp>', '', text, flags=re.I).strip()
    return text


def _parse_cursor_lines(lines):
    users, agent = [], ''
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        role = row.get('role') or ''
        message = row.get('message') if isinstance(row.get('message'), dict) else {}
        text = ''
        if message:
            content = message.get('content')
            text = (user_content_to_text(content) if role == 'user' else content_to_text(content)).strip()
        if not text and isinstance(row.get('message'), str):
            text = row.get('message').strip()
        if not text:
            continue
        if role == 'user':
            text = clean_cursor_user_text(text)
            if text and not user_text_is_noise(text):
                users.append(text)
                agent = ''
        elif role == 'assistant':
            agent = text
    return users, agent


def parse_cursor_transcript(path):
    """Cursor IDE/agent-transcripts jsonl: {role, message:{content:[...]}}."""
    return _parse_with_tail_fallback(path, _parse_cursor_lines)


def _parse_pi_lines(lines):
    users, agent = [], ''
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get('type') != 'message':
            continue
        message = row.get('message') if isinstance(row.get('message'), dict) else {}
        role = message.get('role')
        if role == 'user':
            text = user_content_to_text(message.get('content')).strip()
            if text and not user_text_is_noise(text):
                users.append(text)
                agent = ''
        elif role == 'assistant':
            text = content_to_text(message.get('content')).strip()
            if text:
                agent = text
    return users, agent


def parse_pi_transcript(path):
    """Pi coding-agent session jsonl (v3): {type:'message', message:{role, content:[...]}}."""
    return _parse_with_tail_fallback(path, _parse_pi_lines)


def _parse_agy_lines(lines):
    users, agent = [], ''
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        kind = row.get('type')
        if kind == 'USER_INPUT':
            text = clean_agy_user_text(user_content_to_text(row.get('content')))
            if text and not user_text_is_noise(text):
                users.append(text)
                agent = ''
        elif kind == 'PLANNER_RESPONSE':
            text = content_to_text(row.get('content')).strip()
            if text:
                agent = text
    return users, agent


def parse_agy_transcript(path):
    """Antigravity CLI transcript.jsonl / transcript_full.jsonl."""
    p = Path(path)
    if p.name == 'transcript.jsonl':
        full_path = p.with_name('transcript_full.jsonl')
        if full_path.is_file():
            p = full_path
    return _parse_with_tail_fallback(p, _parse_agy_lines)


def read_transcript(path, agent=''):
    """Raw (user messages, latest agent message) from a transcript. ([], '') if unreadable."""
    path = Path(path) if path else None
    if not path or not path.is_file():
        return [], ''
    try:
        parts = {p.lower() for p in path.parts}
        if 'rollout' in path.name or agent == 'codex':
            return parse_codex_transcript(path)
        if agent in ('cursor', 'grok') or 'agent-transcripts' in parts:
            return parse_cursor_transcript(path)
        if agent == 'pi' or '.pi' in parts:
            return parse_pi_transcript(path)
        if agent == 'agy' or 'antigravity-cli' in parts:
            return parse_agy_transcript(path)
        return parse_claude_style_transcript(path)
    except OSError:
        return [], ''


def conversation_preview(path, agent='', limit=PREVIEW_CHARS_FULL):
    """Last user intents + latest agent text from a transcript. Empty if unreadable."""
    users, agent_text = read_transcript(path, agent)
    users = [clip_preview(text, limit) for text in users[-PREVIEW_USERS:]]
    return {'users': users, 'agent': clip_preview(agent_text, limit) if agent_text else ''}


_MODEL_CACHE = {}
_MODEL_CACHE_LIMIT = 256
_CLAUDE_MODEL = re.compile(r'claude-(?:(?P<fam>opus|sonnet|haiku|fable)-(?P<ver>\d+(?:-\d{1,2})?)'
                           r'|(?P<ver2>\d+(?:-\d{1,2})?)-(?P<fam2>opus|sonnet|haiku))(?:-\d{8})?')
_AGY_MODEL_LABEL_RE = re.compile(
    r'^\s*([^\n(·]+?)(?:\s*(?:\(\s*([^)\n]+?)\s*\)|·\s*([^\s\n]+)))\s*$'
)
_AGY_SETTINGS_MODEL_RE = re.compile(
    r'changed setting `Model Selection` from [^\n`]+ to ([^\n]+?)\.(?:\s|$)'
)


def parse_agy_model_label(raw):
    text = clean(raw or '', 120).strip()
    if not text or text.lower() == 'none':
        return '', ''
    match = _AGY_MODEL_LABEL_RE.match(text)
    if match:
        model = match.group(1).strip()
        effort = (match.group(2) or match.group(3) or '').strip().lower()
        return model, effort
    return text, ''


def _scan_model(lines, agent):
    model, effort = '', ''
    for line in lines:
        if agent == 'codex':
            if '"turn_context"' not in line:
                continue
        elif agent == 'pi':
            if not any(tag in line for tag in ('"model_change"', '"thinking_level_change"', '"assistant"')):
                continue
        elif agent == 'agy':
            if 'Model Selection' not in line:
                continue
        elif '"assistant"' not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if agent == 'codex':
            payload = row.get('payload') if isinstance(row.get('payload'), dict) else {}
            if row.get('type') == 'turn_context' and payload.get('model'):
                model, effort = str(payload['model']), str(payload.get('effort') or '')
        elif agent == 'pi':
            kind = row.get('type')
            if kind == 'model_change' and row.get('modelId'):
                model = str(row['modelId'])
            elif kind == 'thinking_level_change' and row.get('thinkingLevel'):
                effort = str(row['thinkingLevel'])
            elif kind == 'message':
                message = row.get('message') if isinstance(row.get('message'), dict) else {}
                if message.get('role') == 'assistant':
                    found = str(message.get('model') or '')
                    if found and not found.startswith('<'):
                        model = found
        elif agent == 'agy':
            if row.get('type') == 'USER_INPUT':
                text = content_to_text(row.get('content'))
                for match in _AGY_SETTINGS_MODEL_RE.finditer(text):
                    parsed_model, parsed_effort = parse_agy_model_label(match.group(1))
                    if parsed_model:
                        model = parsed_model
                        effort = parsed_effort
        elif row.get('type') == 'assistant':
            message = row.get('message') if isinstance(row.get('message'), dict) else {}
            found = str(message.get('model') or '')
            if found and not found.startswith('<'):
                model = found
    return model, effort


def transcript_model(path, agent=''):
    """(model id, reasoning effort) last seen in a transcript; ('', '') when unknown.

    Claude, Codex, Pi, and Antigravity transcripts record the model. The tail scan can miss it
    during a long turn, so the last value seen for a file is kept rather than blanking the badge.
    """
    key = str(path or '')
    try:
        stat_result = Path(key).stat()
    except OSError:
        return '', ''
    parts = {p.lower() for p in Path(key).parts}
    rollout = 'rollout' in Path(key).name or agent == 'codex'
    kind = 'codex' if rollout else ('pi' if agent == 'pi' or '.pi' in parts else (
        'agy' if agent == 'agy' or 'antigravity-cli' in parts else agent))
    if kind not in ('codex', 'claude', 'pi', 'agy'):
        return '', ''
    signature = (stat_result.st_mtime_ns, stat_result.st_size)
    cached = _MODEL_CACHE.get(key)
    if cached and cached[0] == signature:
        return cached[1], cached[2]
    try:
        model, effort = _scan_model(_iter_transcript_tail_lines(key), kind)
        if (not model or (kind in ('pi', 'agy') and not effort)) and not cached and stat_result.st_size > TRANSCRIPT_TAIL_BYTES:
            # Codex writes turn_context once per turn and Pi/Antigravity write model selection
            # at session start, so a long turn can push them past the tail.
            with open(key, errors='replace') as source:
                full_model, full_effort = _scan_model(source, kind)
                model = model or full_model
                effort = effort or full_effort
    except OSError:
        return (cached[1], cached[2]) if cached else ('', '')
    if cached:
        model = model or cached[1]
        effort = effort or cached[2]
    if len(_MODEL_CACHE) >= _MODEL_CACHE_LIMIT:
        _MODEL_CACHE.clear()
    _MODEL_CACHE[key] = (signature, model, effort)
    return model, effort


def pane_model(con, row):
    """(model id, effort) for a tracked pane's transcript, or the plugin's live hint."""
    agent = row.get('agent') or ''
    h_model = (row.get('hint_model') or '').strip()
    h_effort = (row.get('hint_effort') or '').strip()
    if agent == 'opencode':
        return (h_model, h_effort)
    transcript = resolve_transcript_path(con, row, row)
    t_model, t_effort = transcript_model(transcript, agent)
    if agent == 'agy':
        model = (h_model if h_model and h_model.lower() != 'auto' else '') or t_model or h_model
        effort = h_effort or t_effort
        return model, effort
    hint_at = float(row.get('hint_model_at') or 0)
    if hint_at > 0 and (h_model or h_effort):
        t_mtime = 0.0
        if transcript:
            try:
                t_mtime = Path(transcript).stat().st_mtime
            except OSError:
                t_mtime = 0.0
        if t_mtime <= hint_at:
            return (h_model or t_model, h_effort or t_effort)
        if not t_effort and h_effort:
            return (t_model, h_effort)
    return t_model, t_effort


TASK_MAX_ITEMS = 32
TASK_SCAN_MAX_BYTES = 8 * 1024 * 1024
TASK_CHUNK_BYTES = 524288
TASK_OVERLAP_BYTES = 65536
_TASK_CACHE = {}
_TASK_CACHE_LIMIT = 256
_ANSI_ESCAPE_RE = re.compile(r'\x1b\[[0-9;?]*[ -/]*[@-~]')
_SCREEN_TASK_HEADER_RE = re.compile(
    r'^[●•]\s*(?:任务清单|任務清單|Tasks|Todo(?:\s+list)?)\s*\(\s*(\d+)\s*/\s*(\d+)\s*\)\s*$',
    re.I,
)
_SCREEN_TASK_LINE_RE = re.compile(
    r'^[├└│─\s]*[├└]─\s*([✓✔●◐◑◓◒○])\s*(?:#(\d+)\s+)?(.+?)\s*$'
)
_SCREEN_TASK_DEP_RE = re.compile(r'\s+⛓\s*#?(\d+(?:\s*,\s*#?\d+)*)\s*$')
_AGY_SCREEN_TASK_HEADER_RE = re.compile(
    r'^[\u2800-\u28ff✓✔●•○◐◑◓◒]\s+(\d+)\s*/\s*(\d+)\s+steps(?:\s*·\s*(.*?))?(?:\s+\d+[smh]\d*[sm]?)?\s*$',
    re.I,
)
_AGY_SCREEN_TASK_LINE_RE = re.compile(
    r'^\s*(?:⎿\s*)?([✓✔●○◐◑◓◒✕✗⊘–-])\s+(.+?)\s*$'
)
_AGY_SCREEN_SPINNER_RE = re.compile(
    r'^[\u2800-\u28ff]\s+(?:\d+\s*/\s*\d+\s+steps\s*·\s*)?(.+?)(?:\s+\d+[smh]\d*[sm]?)?\s*$'
)
_GROK_SCREEN_TASK_HEADER_RE = re.compile(r'^▾\s*Tasks\s+(\d+)\s*$', re.I)
_GROK_SCREEN_TASK_LINE_RE = re.compile(r'^([✓✔●◐◑◓◒⋅:∶⁙⸬○])\s+(.+?)\s*$')
_GROK_TRAILING_DURATION_RE = re.compile(r'\s+\d+(?:\.\d+)?[smh](?:\d+[sm])?\s*$')
_GROK_SCREEN_SPINNER_RE = re.compile(
    r'^[\u2800-\u28ff]\s+(.+?)\s+(?:\d+[smh]\d*[sm]?\s+)?(?:⇣[\d.]+[kmg]?\s+)?(?:\[↓\])?\[stop\]\s*$',
    re.I,
)
_GROK_SCREEN_EXPLORE_RE = re.compile(r'^[◈◆]\s+(.+?)\s*$')
_GROK_NOISE_SPINNER_RE = re.compile(
    r'^(?:Running\s+\d+\s+(?:pre|post)_tool_use\s+hooks|Waiting\s+for\s+response|Working|Loading)\b',
    re.I,
)
_GROK_NOISE_EXPLORE_RE = re.compile(
    r'^(?:Thought\s+for\b|(?:pre|post)_tool_use\s+hook\b)',
    re.I,
)
_TASK_STATUS_ALIASES = {
    'done': 'completed',
    'skipped': 'completed',
    'failed': 'pending',
}
_ACTIVITY_CACHE = {}
_ACTIVITY_CACHE_LIMIT = 256
_THINKING_HEADING_RE = re.compile(r'^\*\*([^*\n]{1,120})\*\*\s*')


def _normalize_task_items(raw_items):
    if not isinstance(raw_items, list):
        return []
    items, seen_ids = [], set()
    for idx, raw in enumerate(raw_items):
        if len(items) >= TASK_MAX_ITEMS:
            break
        if not isinstance(raw, dict):
            continue
        status = str(raw.get('status') or '').strip().lower()
        status = _TASK_STATUS_ALIASES.get(status, status)
        if status not in ('completed', 'in_progress', 'pending'):
            continue
        subject = clean(raw.get('subject') or raw.get('content') or raw.get('title') or '', 240).strip()
        if not subject:
            continue
        raw_id = raw.get('id')
        if isinstance(raw_id, int) and not isinstance(raw_id, bool) and 0 < raw_id <= 9999:
            task_id = raw_id
        elif isinstance(raw_id, str) and raw_id.lstrip('#').isdigit() and 0 < int(raw_id.lstrip('#')) <= 9999:
            task_id = int(raw_id.lstrip('#'))
        else:
            task_id = idx + 1
        while task_id in seen_ids:
            task_id += 1
        seen_ids.add(task_id)
        active_form = clean(raw.get('activeForm') or raw.get('active_form') or '', 240).strip()
        raw_deps = raw.get('blockedBy') if 'blockedBy' in raw else raw.get('blocked_by')
        blocked_by = []
        if isinstance(raw_deps, list):
            for dep in raw_deps[:16]:
                if isinstance(dep, int) and not isinstance(dep, bool) and 0 < dep <= 9999:
                    if dep not in blocked_by:
                        blocked_by.append(dep)
                elif isinstance(dep, str) and dep.lstrip('#').isdigit():
                    val = int(dep.lstrip('#'))
                    if 0 < val <= 9999 and val not in blocked_by:
                        blocked_by.append(val)
        items.append({
            'id': task_id,
            'subject': subject,
            'status': status,
            'active_form': active_form,
            'blocked_by': blocked_by,
        })
    return items


def _build_tasks_summary(raw_items):
    items = _normalize_task_items(raw_items)
    if not items:
        return None
    completed = sum(1 for item in items if item['status'] == 'completed')
    in_progress = sum(1 for item in items if item['status'] == 'in_progress')
    pending = sum(1 for item in items if item['status'] == 'pending')
    return {
        'total': len(items),
        'completed': completed,
        'in_progress': in_progress,
        'pending': pending,
        'items': items,
    }


def _extract_raw_tasks_from_line(line):
    if '"todo"' not in line and '"TodoWrite"' not in line and '"update_steps"' not in line:
        return False, None
    try:
        row = json.loads(line)
    except ValueError:
        return False, None
    if not isinstance(row, dict):
        return False, None
    if row.get('type') == 'PLANNER_RESPONSE':
        tool_calls = row.get('tool_calls')
        if isinstance(tool_calls, list):
            for call in reversed(tool_calls):
                if not isinstance(call, dict) or call.get('name') != 'update_steps':
                    continue
                args = call.get('args') if 'args' in call else call.get('arguments')
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = None
                if not isinstance(args, dict):
                    continue
                steps = args.get('steps')
                if isinstance(steps, str):
                    try:
                        steps = json.loads(steps)
                    except ValueError:
                        steps = None
                if isinstance(steps, list):
                    return True, _normalize_task_items(steps)
    message = row.get('message') if isinstance(row.get('message'), dict) else {}
    if row.get('type') == 'message' and message.get('role') == 'toolResult' and message.get('toolName') == 'todo':
        details = message.get('details')
        if isinstance(details, dict) and isinstance(details.get('tasks'), list):
            return True, _normalize_task_items(details['tasks'])
    content = message.get('content')
    if isinstance(content, list):
        for part in reversed(content):
            if isinstance(part, dict) and part.get('type') == 'tool_use' and part.get('name') == 'TodoWrite':
                inp = part.get('input')
                if isinstance(inp, dict) and isinstance(inp.get('todos'), list):
                    return True, _normalize_task_items(inp['todos'])
    return False, None


def _extract_task_list_from_line(line):
    found, items = _extract_raw_tasks_from_line(line)
    return (True, _build_tasks_summary(items)) if found else (False, None)


def _is_transcript_user_turn_line(raw_line):
    if b'"user"' not in raw_line and b'"USER_INPUT"' not in raw_line:
        return False
    try:
        row = json.loads(raw_line.decode('utf-8', errors='replace'))
    except ValueError:
        return False
    if not isinstance(row, dict) or row.get('isSidechain') or row.get('isMeta'):
        return False
    if row.get('type') == 'USER_INPUT':
        text = clean_agy_user_text(user_content_to_text(row.get('content')))
        return bool(text and not user_text_is_noise(text))
    if row.get('type') == 'user':
        message = row.get('message')
        content = message.get('content') if isinstance(message, dict) else message
        text = content_to_text(content).strip()
        return bool(text and not user_text_is_noise(text))
    if row.get('type') == 'message':
        message = row.get('message') if isinstance(row.get('message'), dict) else {}
        if message.get('role') == 'user':
            text = content_to_text(message.get('content')).strip()
            return bool(text and not user_text_is_noise(text))
    return False


def _scan_transcript_tasks_reverse(path, min_offset=0):
    """Scan backwards from EOF for the current turn's active task list.

    Tasks that were already completed before the latest user prompt belong to an
    earlier finished turn and are excluded so Web matches the live TUI widget.
    """
    path = Path(path)
    saw_user_before_latest = False
    latest_items = None
    saw_user_after_latest = False
    prior_items = None
    try:
        with path.open('rb') as f:
            size = f.seek(0, 2)
            floor = max(0, min_offset, size - TASK_SCAN_MAX_BYTES)
            pos = size
            carry = b''
            done = False
            while pos > floor and not done:
                read_start = max(floor, pos - TASK_CHUNK_BYTES)
                f.seek(read_start)
                chunk = f.read(pos - read_start) + carry
                if read_start > 0:
                    nl = chunk.find(b'\n')
                    if nl == -1:
                        carry = chunk
                        pos = read_start
                        continue
                    carry = chunk[:nl]
                    body = chunk[nl + 1:]
                else:
                    carry = b''
                    body = chunk
                for raw_line in reversed(body.splitlines()):
                    if b'"todo"' in raw_line or b'"TodoWrite"' in raw_line or b'"update_steps"' in raw_line:
                        found, items = _extract_raw_tasks_from_line(raw_line.decode('utf-8', errors='replace'))
                        if found:
                            if latest_items is None:
                                latest_items = items
                                if saw_user_before_latest:
                                    prior_items = items
                                    done = True
                                    break
                            elif saw_user_after_latest:
                                prior_items = items
                                done = True
                                break
                            continue
                    if _is_transcript_user_turn_line(raw_line):
                        if latest_items is None:
                            saw_user_before_latest = True
                        else:
                            saw_user_after_latest = True
                pos = read_start
    except OSError:
        return False, None
    if latest_items is None:
        return False, None
    if prior_items is latest_items:
        retired_ids = {item['id'] for item in prior_items if item['status'] == 'completed'}
    else:
        prior_done = {
            (item['id'], item['subject'])
            for item in (prior_items or [])
            if item['status'] == 'completed'
        }
        retired_ids = {
            item['id']
            for item in latest_items
            if item['status'] == 'completed' and (item['id'], item['subject']) in prior_done
        }
    active_items = [
        {**item, 'blocked_by': [dep for dep in item.get('blocked_by', ()) if dep not in retired_ids]}
        for item in latest_items
        if item['id'] not in retired_ids
    ]
    return True, _build_tasks_summary(active_items)


def _agy_preferred_transcript(path):
    p = Path(path)
    if p.name == 'transcript.jsonl':
        full_path = p.with_name('transcript_full.jsonl')
        if full_path.is_file():
            return full_path
    return p


def transcript_tasks(path, agent=''):
    """Latest structured task list from a Pi, Claude, or Antigravity transcript; None when absent."""
    key = str(path or '')
    if not key:
        return None
    parts = {p.lower() for p in Path(key).parts}
    kind = ('pi' if agent == 'pi' or '.pi' in parts else (
        'agy' if agent == 'agy' or 'antigravity-cli' in parts else agent))
    if kind not in ('pi', 'claude', 'agy', ''):
        return None
    target = _agy_preferred_transcript(key) if kind == 'agy' else Path(key)
    try:
        stat_result = target.stat()
    except OSError:
        return None
    cache_key = str(target)
    signature = (stat_result.st_mtime_ns, stat_result.st_size)
    cached = _TASK_CACHE.get(cache_key)
    if cached and cached[0] == signature:
        return cached[1]
    _, result = _scan_transcript_tasks_reverse(target, min_offset=0)
    if len(_TASK_CACHE) >= _TASK_CACHE_LIMIT:
        _TASK_CACHE.clear()
    _TASK_CACHE[cache_key] = (signature, result)
    return result


def _split_trailing_active_form(text):
    """Split 'Subject (active form (x3))' into ('Subject', 'active form (x3)')."""
    text = text.strip()
    if not text.endswith(')'):
        return text, ''
    depth = 0
    for i in range(len(text) - 1, -1, -1):
        ch = text[i]
        if ch == ')':
            depth += 1
        elif ch == '(':
            depth -= 1
            if depth == 0:
                if i > 0 and text[i - 1].isspace():
                    subject = text[:i].rstrip()
                    active = text[i + 1:-1].strip()
                    if subject and active:
                        return subject, active
                break
    return text, ''


def parse_screen_tasks(screen):
    """Parse a TUI task list block (Pi/Claude '● 任务清单 (0/2)' or Antigravity '⣽ 1/4 steps') from screen text."""
    if not screen:
        return None
    cleaned = _ANSI_ESCAPE_RE.sub('', str(screen))
    lines = cleaned.splitlines()
    blocks = []
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        header = _SCREEN_TASK_HEADER_RE.match(stripped)
        if header:
            i += 1
            raw_items = []
            while i < len(lines):
                match = _SCREEN_TASK_LINE_RE.match(lines[i])
                if not match:
                    break
                glyph, num_str, body = match.group(1), match.group(2), match.group(3)
                status = (
                    'completed' if glyph in ('✓', '✔', '●')
                    else 'in_progress' if glyph in ('◐', '◑', '◓', '◒')
                    else 'pending'
                )
                deps = []
                dep_match = _SCREEN_TASK_DEP_RE.search(body)
                if dep_match:
                    deps = [int(x.lstrip('#').strip()) for x in dep_match.group(1).split(',') if x.lstrip('#').strip().isdigit()]
                    body = body[:dep_match.start()].rstrip()
                subject, active_form = _split_trailing_active_form(body) if status == 'in_progress' else (body.strip(), '')
                raw_items.append({
                    'id': int(num_str) if num_str else len(raw_items) + 1,
                    'subject': subject,
                    'status': status,
                    'active_form': active_form,
                    'blocked_by': deps,
                })
                i += 1
            if raw_items:
                blocks.append(raw_items)
            continue
        agy_header = _AGY_SCREEN_TASK_HEADER_RE.match(stripped)
        if agy_header:
            i += 1
            raw_items = []
            while i < len(lines):
                match = _AGY_SCREEN_TASK_LINE_RE.match(lines[i])
                if not match:
                    break
                glyph, body = match.group(1), match.group(2)
                status = (
                    'completed' if glyph in ('✓', '✔', '⊘', '–', '-')
                    else 'in_progress' if glyph in ('●', '◐', '◑', '◓', '◒')
                    else 'pending'
                )
                raw_items.append({
                    'id': len(raw_items) + 1,
                    'subject': body.strip(),
                    'status': status,
                    'active_form': '',
                    'blocked_by': [],
                })
                i += 1
            if raw_items:
                blocks.append(raw_items)
            continue
        grok_header = _GROK_SCREEN_TASK_HEADER_RE.match(stripped)
        if grok_header and int(grok_header.group(1)) > 0:
            i += 1
            raw_items = []
            while i < len(lines):
                item_line = lines[i].strip()
                if not item_line or item_line.startswith(('╭', '│', '╰')):
                    break
                match = _GROK_SCREEN_TASK_LINE_RE.match(item_line)
                if not match:
                    break
                glyph, body = match.group(1), match.group(2)
                body = _GROK_TRAILING_DURATION_RE.sub('', body).strip()
                if not body:
                    i += 1
                    continue
                status = (
                    'completed' if glyph in ('✓', '✔')
                    else 'in_progress' if glyph in ('⋅', ':', '∶', '⁙', '⸬', '●', '◐', '◑', '◓', '◒')
                    else 'pending'
                )
                raw_items.append({
                    'id': len(raw_items) + 1,
                    'subject': body,
                    'status': status,
                    'active_form': '',
                    'blocked_by': [],
                })
                i += 1
            if raw_items:
                blocks.append(raw_items)
            continue
        i += 1
    if not blocks:
        return None
    return _build_tasks_summary(blocks[-1])


def parse_grok_screen_activity(screen):
    """Extract live progress text from a Grok CLI TUI screen."""
    if not screen:
        return None
    cleaned = _ANSI_ESCAPE_RE.sub('', str(screen))
    raw_lines = cleaned.splitlines()
    composer_at = next(
        (idx for idx in range(len(raw_lines) - 1, max(-1, len(raw_lines) - 15), -1)
         if raw_lines[idx].lstrip().startswith(('╭─', '│ ❯'))),
        len(raw_lines),
    )
    lines = [line.strip() for line in raw_lines[:composer_at] if line.strip()]
    if not lines:
        return None
    spinner_summary, explore_summary, phase = '', '', ''
    for line in reversed(lines[-25:]):
        if not spinner_summary and not phase:
            spinner = _GROK_SCREEN_SPINNER_RE.match(line)
            if spinner:
                label = _GROK_TRAILING_DURATION_RE.sub('', spinner.group(1) or '').strip()
                if label.lower().startswith('thinking'):
                    phase = 'thinking'
                elif label and not _GROK_NOISE_SPINNER_RE.match(label):
                    spinner_summary = clean(label, 240).strip()
                    phase = 'tool'
                continue
        if not explore_summary:
            explore = _GROK_SCREEN_EXPLORE_RE.match(line)
            if explore:
                candidate = clean(explore.group(1) or '', 240).strip()
                if candidate and not _GROK_NOISE_EXPLORE_RE.match(candidate):
                    explore_summary = candidate
    summary = spinner_summary or explore_summary
    action = explore_summary if spinner_summary and explore_summary and explore_summary != spinner_summary else ''
    if not summary and phase == 'thinking':
        summary = explore_summary
    if not phase and summary:
        phase = 'tool'
    return _normalize_activity({'title': '', 'summary': summary, 'action': action, 'tools': 0, 'phase': phase})


def _merge_grok_activity(transcript_act, screen_act):
    if not transcript_act:
        return screen_act
    if not screen_act:
        return transcript_act
    summary = screen_act.get('summary') or transcript_act.get('summary') or ''
    action = transcript_act.get('action') or screen_act.get('action') or ''
    if action == summary:
        action = screen_act.get('action') if screen_act.get('action') != summary else ''
    phase = 'thinking' if screen_act.get('phase') == 'thinking' else (
        transcript_act.get('phase') or screen_act.get('phase') or ''
    )
    return _normalize_activity({
        'title': transcript_act.get('title') or screen_act.get('title') or '',
        'summary': summary,
        'action': action,
        'tools': transcript_act.get('tools', 0) or screen_act.get('tools', 0),
        'phase': phase,
    })


def parse_agy_screen_activity(screen):
    """Extract live progress text from an Antigravity CLI screen when transcript data is unavailable."""
    if not screen:
        return None
    cleaned = _ANSI_ESCAPE_RE.sub('', str(screen))
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    for line in reversed(lines[-25:]):
        header = _AGY_SCREEN_TASK_HEADER_RE.match(line)
        if header:
            summary = clean(header.group(3) or '', 240).strip()
            if summary:
                return {'title': '', 'summary': summary, 'action': '', 'tools': 0}
        spinner = _AGY_SCREEN_SPINNER_RE.match(line)
        if spinner:
            summary = clean(spinner.group(1) or '', 240).strip()
            if summary and summary.lower() not in ('thinking…', 'thinking...', 'working…', 'working...'):
                return {'title': '', 'summary': summary, 'action': '', 'tools': 0}
    return None


def _capture_live_screen(pane, sock=None):
    if not pane:
        return ''
    if sock and tmux is _DEFAULT_TMUX and not Path(sock).exists():
        return ''
    return str(tmux('capture-pane', '-p', '-J', '-t', pane, check=False, sock=sock) or '')


def _parse_thinking_summary(raw):
    text = str(raw or '').strip()
    if not text:
        return '', ''
    heading = ''
    match = _THINKING_HEADING_RE.match(text)
    if match:
        heading = clean(match.group(1), 80).strip()
        text = text[match.end():].strip()
    paragraphs = [p.strip() for p in re.split(r'\n\s*\n', text) if p.strip()]
    first = re.sub(r'\s+', ' ', paragraphs[0] if paragraphs else text).strip()
    summary = clip_preview(first, 240)
    return heading, summary


def _parse_tool_args(raw):
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _short_basename(path_val):
    text = str(path_val or '').strip()
    if not text:
        return ''
    return clean(Path(text).name or text, 80)


def _format_tool_call_action(name, raw_args):
    tool = str(name or '').strip()
    if not tool:
        return ''
    if tool in ('update_steps', 'TodoWrite', 'todo'):
        return ''
    args = _parse_tool_args(raw_args)
    if tool == 'CallDynamicTool' and args.get('toolName'):
        return _format_tool_call_action(args.get('toolName'), args.get('arguments'))
    if tool == 'run_command':
        summary = clean(args.get('toolSummary') or '', 160).strip()
        if summary:
            return summary
        cmd = clean((str(args.get('CommandLine') or '').splitlines() or [''])[0], 120).strip()
        return f'Run {cmd}' if cmd else 'Run command'
    if tool == 'exec' and isinstance(raw_args, str):
        cmd_match = re.search(r'cmd:\s*[`"\']([^\n`"\']+)', raw_args)
        if cmd_match:
            return f'Run {clip_preview(cmd_match.group(1).strip(), 120)}'
        return 'Run command'
    if tool in ('Bash', 'bash', 'exec_command', 'shell', 'Shell', 'shell_command'):
        desc = clip_preview(clean(args.get('description') or '', 240).strip(), 160)
        if desc:
            return desc
        cmd = clip_preview(clean((str(args.get('command') or args.get('cmd') or '').splitlines() or [''])[0], 240).strip(), 120)
        return f'Run {cmd}' if cmd else 'Run command'
    if tool == 'AwaitShell':
        desc = clip_preview(clean(args.get('description') or '', 240).strip(), 160)
        return desc or 'Wait for command'
    if tool in ('read_file', 'Read', 'view_file'):
        base = _short_basename(args.get('Path') or args.get('file_path') or args.get('AbsolutePath') or args.get('path'))
        return f'Read {base}' if base else 'Read file'
    if tool in ('edit_file', 'Edit', 'StrReplace', 'replace_file_content', 'multi_replace_file_content'):
        base = _short_basename(args.get('Path') or args.get('file_path') or args.get('TargetFile') or args.get('path'))
        return f'Edit {base}' if base else 'Edit file'
    if tool in ('write_file', 'Write', 'write_to_file'):
        base = _short_basename(args.get('Path') or args.get('file_path') or args.get('TargetFile') or args.get('path'))
        return f'Write {base}' if base else 'Write file'
    if tool in ('grep_search', 'Grep'):
        query = clean(args.get('Query') or args.get('pattern') or '', 100).strip()
        return f'Search {query}' if query else 'Search code'
    if tool in ('find_by_name', 'Glob'):
        pattern = clean(args.get('Pattern') or args.get('pattern') or args.get('glob_pattern') or '', 100).strip()
        return f'Find {pattern}' if pattern else 'Find files'
    if tool in ('search_web', 'WebSearch'):
        query = clean(args.get('query') or '', 100).strip()
        return f'Web search: {query}' if query else 'Web search'
    if tool in ('invoke_subagent', 'Agent', 'Task'):
        role = clean(args.get('Role') or args.get('description') or args.get('TypeName') or '', 120).strip()
        return f'Subagent: {role}' if role else 'Run subagent'
    return clean(tool, 80)


_ACTIVITY_PHASES = {'thinking', 'tool'}


def _normalize_activity(raw):
    if not isinstance(raw, dict):
        return None
    title = clip_preview(clean(raw.get('title') or '', 160).strip(), 80)
    summary = clip_preview(clean(raw.get('summary') or '', 400).strip(), 240)
    action = clip_preview(clean(raw.get('action') or '', 240).strip(), 160)
    raw_tools = raw.get('tools', 0)
    tools = raw_tools if isinstance(raw_tools, int) and not isinstance(raw_tools, bool) and raw_tools >= 0 else 0
    tools = min(tools, 9999)
    raw_phase = clean(raw.get('phase') or '', 24).strip().lower()
    phase = raw_phase if raw_phase in _ACTIVITY_PHASES else ''
    if not (title or summary or action or tools > 0):
        return None
    result = {'title': title, 'summary': summary, 'action': action, 'tools': tools}
    if phase:
        result['phase'] = phase
    return result


def _parse_activity_lines(lines, kind):
    title, summary, action, tools, phase = '', '', '', 0, ''
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if kind == 'agy':
            row_type = row.get('type')
            if row_type == 'USER_INPUT':
                text = clean_agy_user_text(user_content_to_text(row.get('content')))
                if text and not user_text_is_noise(text):
                    title, summary, action, tools, phase = '', '', '', 0, ''
            elif row_type == 'PLANNER_RESPONSE':
                heading, text = _parse_thinking_summary(row.get('thinking'))
                if heading:
                    title = heading
                if text:
                    summary = text
                if heading or text:
                    phase = 'thinking'
                tool_calls = row.get('tool_calls')
                if isinstance(tool_calls, list):
                    for call in tool_calls:
                        if not isinstance(call, dict):
                            continue
                        tools += 1
                        phase = 'tool'
                        label = _format_tool_call_action(
                            call.get('name'),
                            call.get('args') if 'args' in call else call.get('arguments'),
                        )
                        if label:
                            action = label
        elif kind == 'claude':
            row_type = row.get('type')
            if row_type == 'user' and not row.get('isMeta'):
                message = row.get('message') or {}
                text = user_content_to_text(message.get('content') if isinstance(message, dict) else message)
                if text and not user_text_is_noise(text):
                    title, summary, action, tools, phase = '', '', '', 0, ''
            elif row_type == 'assistant':
                message = row.get('message') if isinstance(row.get('message'), dict) else {}
                content = message.get('content')
                if isinstance(content, list):
                    for part in content:
                        if not isinstance(part, dict):
                            continue
                        ptype = part.get('type')
                        if ptype == 'thinking':
                            heading, text = _parse_thinking_summary(part.get('thinking'))
                            if heading:
                                title = heading
                            if text:
                                summary = text
                            if heading or text or part.get('thinking'):
                                phase = 'thinking'
                        elif ptype == 'tool_use':
                            tools += 1
                            phase = 'tool'
                            label = _format_tool_call_action(part.get('name'), part.get('input'))
                            if label:
                                action = label
        elif kind == 'codex':
            row_type = row.get('type')
            payload = row.get('payload') if isinstance(row.get('payload'), dict) else {}
            if row_type == 'event_msg' and payload.get('type') == 'user_message':
                text = str(payload.get('message') or '').strip()
                if text and not user_text_is_noise(text):
                    title, summary, action, tools, phase = '', '', '', 0, ''
            elif row_type == 'response_item':
                ptype = payload.get('type')
                if ptype == 'message' and payload.get('role') == 'user':
                    text = user_content_to_text(payload.get('content')).strip()
                    if text and not user_text_is_noise(text):
                        title, summary, action, tools, phase = '', '', '', 0, ''
                elif ptype == 'reasoning':
                    items = payload.get('summary')
                    if isinstance(items, list):
                        for item in items:
                            if isinstance(item, dict) and item.get('text'):
                                heading, text = _parse_thinking_summary(item.get('text'))
                                if heading:
                                    title = heading
                                if text:
                                    summary = text
                                phase = 'thinking'
                elif ptype in ('function_call', 'custom_tool_call'):
                    tools += 1
                    phase = 'tool'
                    label = _format_tool_call_action(payload.get('name'), payload.get('arguments') or payload.get('input'))
                    if label:
                        action = label
        elif kind == 'pi':
            if row.get('type') != 'message':
                continue
            message = row.get('message') if isinstance(row.get('message'), dict) else {}
            role = message.get('role')
            if role == 'user':
                text = user_content_to_text(message.get('content')).strip()
                if text and not user_text_is_noise(text):
                    title, summary, action, tools, phase = '', '', '', 0, ''
            elif role == 'assistant':
                content = message.get('content')
                if isinstance(content, list):
                    for part in content:
                        if not isinstance(part, dict):
                            continue
                        ptype = part.get('type')
                        if ptype == 'thinking':
                            heading, text = _parse_thinking_summary(part.get('thinking'))
                            if heading:
                                title = heading
                            if text:
                                summary = text
                            if heading or text or part.get('thinking'):
                                phase = 'thinking'
                        elif ptype in ('toolCall', 'tool_use'):
                            tools += 1
                            phase = 'tool'
                            label = _format_tool_call_action(part.get('name'), part.get('arguments') or part.get('input'))
                            if label:
                                action = label
        elif kind in ('grok', 'cursor'):
            role = row.get('role')
            message = row.get('message') if isinstance(row.get('message'), dict) else {}
            content = message.get('content')
            if role == 'user':
                text = clean_cursor_user_text(user_content_to_text(content))
                if text and not user_text_is_noise(text):
                    title, summary, action, tools, phase = '', '', '', 0, ''
            elif role == 'assistant' and isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    ptype = part.get('type')
                    if ptype in ('thinking', 'reasoning'):
                        heading, text = _parse_thinking_summary(part.get('thinking') or part.get('text'))
                        if heading:
                            title = heading
                        if text:
                            summary = text
                        if heading or text:
                            phase = 'thinking'
                    elif ptype in ('tool_use', 'tool-call'):
                        tools += 1
                        phase = 'tool'
                        label = _format_tool_call_action(part.get('name') or part.get('toolName'),
                                                         part.get('input') or part.get('args'))
                        if label:
                            action = label
    return _normalize_activity({'title': title, 'summary': summary, 'action': action, 'tools': tools, 'phase': phase})


def transcript_activity(path, agent=''):
    """Latest turn's live thinking/tool activity from a transcript; None when absent."""
    key = str(path or '')
    if not key:
        return None
    parts = {p.lower() for p in Path(key).parts}
    rollout = 'rollout' in Path(key).name or agent == 'codex'
    kind = 'codex' if rollout else ('pi' if agent == 'pi' or '.pi' in parts else (
        'agy' if agent == 'agy' or 'antigravity-cli' in parts else (
            agent if agent in ('grok', 'cursor') else ('cursor' if 'agent-transcripts' in parts else agent))))
    if kind not in ('codex', 'claude', 'pi', 'agy', 'grok', 'cursor'):
        return None
    target = _agy_preferred_transcript(key) if kind == 'agy' else Path(key)
    try:
        stat_result = target.stat()
    except OSError:
        return None
    cache_key = (str(target), kind)
    signature = (stat_result.st_mtime_ns, stat_result.st_size)
    cached = _ACTIVITY_CACHE.get(cache_key)
    if cached and cached[0] == signature:
        return cached[1]
    try:
        result = _parse_activity_lines(_iter_transcript_tail_lines(target), kind)
    except OSError:
        return None
    if len(_ACTIVITY_CACHE) >= _ACTIVITY_CACHE_LIMIT:
        _ACTIVITY_CACHE.clear()
    _ACTIVITY_CACHE[cache_key] = (signature, result)
    return result


def pane_tasks(con, row, screen=None):
    """Structured task list for a tracked pane; None when absent."""
    tasks = transcript_tasks(resolve_transcript_path(con, row, row), row.get('agent') or '')
    if tasks is not None:
        return tasks
    if row.get('agent') in ('agy', 'grok') and row.get('state') == 'RUNNING' and row.get('pane'):
        captured = _capture_live_screen(row.get('pane'), sock=row.get('socket')) if screen is None else screen
        return parse_screen_tasks(captured)
    return None


def pane_activity(con, row, screen=None):
    """Live thinking/tool activity for a RUNNING tracked pane; None when idle or absent."""
    if row.get('state') != 'RUNNING':
        return None
    agent_name = row.get('agent') or ''
    activity = transcript_activity(resolve_transcript_path(con, row, row), agent_name)
    if agent_name == 'grok' and row.get('pane'):
        captured = _capture_live_screen(row.get('pane'), sock=row.get('socket')) if screen is None else screen
        return _merge_grok_activity(activity, parse_grok_screen_activity(captured))
    if activity is not None:
        return activity
    if agent_name == 'agy' and row.get('pane'):
        captured = _capture_live_screen(row.get('pane'), sock=row.get('socket')) if screen is None else screen
        return parse_agy_screen_activity(captured)
    return None


SHELL_PREVIEW_COLLAPSED_LINES = 3
SHELL_PREVIEW_EXPANDED_LINES = 12
SHELL_PREVIEW_LINE_CHARS = 240
_DEFAULT_TMUX = tmux


def _normalize_shell_lines(raw_lines, max_lines=SHELL_PREVIEW_EXPANDED_LINES, line_limit=SHELL_PREVIEW_LINE_CHARS):
    if not isinstance(raw_lines, list):
        return []
    lines = []
    for raw in raw_lines:
        if not isinstance(raw, str):
            continue
        cleaned = _ANSI_ESCAPE_RE.sub('', raw).replace('\r', '').rstrip()
        if not cleaned.strip():
            continue
        cleaned = ''.join(ch if ch == '\t' or ord(ch) >= 32 else ' ' for ch in cleaned).rstrip()
        if not cleaned:
            continue
        if len(cleaned) > line_limit:
            cleaned = cleaned[:line_limit - 1].rstrip() + '…'
        lines.append(cleaned)
    return lines[-max_lines:]


def shell_pane_preview(pane, sock=None, max_lines=SHELL_PREVIEW_EXPANDED_LINES):
    """Capture recent non-empty terminal lines for an untracked shell/utility pane."""
    empty = {'users': [], 'agent': ''}
    if not pane:
        return empty
    if sock and tmux is _DEFAULT_TMUX and not Path(sock).exists():
        return empty
    raw = tmux('capture-pane', '-p', '-J', '-t', pane, '-S', '-40', check=False, sock=sock)
    if not raw:
        return empty
    lines = _normalize_shell_lines(str(raw).splitlines(), max_lines=max_lines)
    if not lines:
        return empty
    return {'users': [], 'agent': '', 'lines': lines}


def sanitized_shell_preview(preview):
    """Validate optional terminal tail lines on untracked shell pane previews."""
    if not isinstance(preview, dict):
        return {'users': [], 'agent': ''}
    lines = _normalize_shell_lines(preview.get('lines'))
    if not lines:
        return {'users': [], 'agent': ''}
    return {'users': [], 'agent': '', 'lines': lines}


def sanitized_tasks(agent):
    """Validate optional task list summaries on local or peer /api/agents payloads."""
    if not isinstance(agent, dict) or not agent.get('tracked'):
        return None
    value = agent.get('tasks')
    if not isinstance(value, dict):
        return None
    return _build_tasks_summary(value.get('items'))


def sanitized_activity(agent):
    """Validate optional live activity summaries on RUNNING tracked agents."""
    if not isinstance(agent, dict) or not agent.get('tracked') or agent.get('state') != 'RUNNING':
        return None
    return _normalize_activity(agent.get('activity'))


def model_label(model):
    """Short card label: 'claude-sonnet-5-5' -> 'sonnet 5.5'; unknown ids pass through."""
    model = clean(model, 80)
    match = _CLAUDE_MODEL.fullmatch(model)
    if not match:
        return model
    family = match.group('fam') or match.group('fam2')
    version = match.group('ver') or match.group('ver2')
    return f'{family} {version.replace("-", ".")}'


def remember_preview(con, sock, pane, pid, *, user=None, agent=None, transcript_path=None, expected_revision=None):
    row = con.execute('SELECT * FROM panes WHERE socket=? AND pane=? AND pid=?', (sock, pane, pid)).fetchone()
    if not row or (expected_revision is not None and row['revision'] != expected_revision):
        return
    old_path = (row['transcript_path'] if 'transcript_path' in row.keys() else '') or ''
    incoming_path = clean(transcript_path or '', 500) if transcript_path else ''
    switched_transcript = bool(old_path and incoming_path and incoming_path != old_path)
    users = []
    if not switched_transcript:
        try:
            users = list(json.loads(row['preview_users'] if 'preview_users' in row.keys() else '[]') or [])
        except (TypeError, ValueError):
            users = []
    if user and not user_text_is_noise(user):
        clipped = clip_preview(user, PREVIEW_CHARS_FULL)
        if not users or users[-1] != clipped:
            users = (users + [clipped])[-PREVIEW_USERS:]
    prior_agent = '' if switched_transcript else (row['preview_agent'] if 'preview_agent' in row.keys() else '')
    agent_text = (
        clip_preview(agent, PREVIEW_CHARS_FULL) if agent and str(agent).strip()
        else prior_agent
    )
    path = incoming_path or old_path
    baseline_mtime = 0 if switched_transcript else row['preview_mtime']
    if (user or agent) and path:
        try:
            baseline_mtime = Path(path).stat().st_mtime
        except OSError:
            pass
    prior_preview_revision = 0 if switched_transcript else row['preview_revision']
    with con:
        con.execute(
            '''UPDATE panes SET preview_users=?, preview_agent=?, preview_revision=?, preview_mtime=?, transcript_path=CASE
                WHEN ?<>'' THEN ? ELSE transcript_path END,
                reset_path=CASE WHEN ?<>'' AND reset_path=? THEN '' ELSE reset_path END
               WHERE socket=? AND pane=? AND pid=? AND revision=?''',
            (json.dumps(users, ensure_ascii=False), agent_text or '',
             row['revision'] if agent and str(agent).strip() else prior_preview_revision,
             baseline_mtime, path, path, incoming_path, incoming_path, sock, pane, pid, row['revision']),
        )
        if agent and isinstance(agent, str) and agent.strip():
            con.execute('''UPDATE panes SET handoff_response=?,handoff_revision=?
                           WHERE socket=? AND pane=? AND pid=? AND revision=?''',
                        (agent[:INBOX_SCAN_CHARS + 1], row['revision'], sock, pane, pid, row['revision']))
        elif switched_transcript:
            con.execute('''UPDATE panes SET handoff_response='',handoff_revision=0
                           WHERE socket=? AND pane=? AND pid=? AND revision=?''',
                        (sock, pane, pid, row['revision']))


def _select_unclaimed_transcript(candidates, claimed, cached_agent='', agent=''):
    unclaimed = [str(p) for p in candidates if str(p) not in claimed]
    if not unclaimed:
        return ''
    if cached_agent:
        for candidate in unclaimed[:8]:
            _, cand_agent = read_transcript(candidate, agent)
            if cand_agent and (
                clip_preview(cand_agent, len(cached_agent)) == cached_agent
                or clip_preview(cached_agent, len(cand_agent)) == cand_agent
            ):
                return candidate
    return unclaimed[0]


def resolve_transcript_path(con, row, meta):
    """The pane's transcript, except one a web /new has already ended (see reset_pane_conversation)."""
    path = _resolve_transcript_path(con, row, meta)
    return '' if path and path == (row.get('reset_path') or '') else path


def _resolve_transcript_path(con, row, meta):
    agent = row.get('agent') or ''
    path = ''
    if 'transcript_path' in row.keys():
        path = row['transcript_path'] or ''
    # OpenCode supplies previews directly; Grok resolves strictly by its own session_id
    # (never by cwd discovery, which can belong to another CLI or sibling Grok pane).
    if agent == 'opencode':
        return ''
    if agent == 'grok':
        sid = (row.get('session_id') or '').strip() if 'session_id' in row.keys() else ''
        if not sid:
            sid = (row.get('event_key') or '').partition('/')[0].strip()
        cwd = (meta or {}).get('path') or row.get('path') or ''
        return grok_transcript_path(sid, cwd)
    if agent == 'pi' and path and Path(path).is_file() and pi_child_transcript(path):
        header = pi_transcript_meta(path) or {}
        parent = header.get('parentSession') or ''
        path = parent if parent and not pi_child_transcript(parent) else ''
    # A new Claude, Pi, Cursor, or Antigravity session can bind its transcript before the file is created.
    if path and (agent in ('claude', 'pi', 'cursor', 'agy') or Path(path).is_file()):
        return path
    mapping = con.execute(
        'SELECT rollout_path FROM codex_sessions WHERE socket=? AND pane=? AND pid=?',
        (row['socket'], row['pane'], row['pid']),
    ).fetchone() if con is not None and agent == 'codex' else None
    if mapping and mapping['rollout_path'] and Path(mapping['rollout_path']).is_file():
        return mapping['rollout_path']
    # A cwd identifies a project, not a Codex/Antigravity thread or a different CLI's transcript.
    if agent in ('codex', 'agy'):
        return ''
    cwd = (meta or {}).get('path') or ''
    claimed = set()
    if con is not None and row.get('socket'):
        try:
            claimed = {
                r['transcript_path']
                for r in con.execute(
                    "SELECT pane, pid, transcript_path FROM panes WHERE socket=? AND transcript_path<>''",
                    (row['socket'],),
                )
                if (r['pane'], r['pid']) != (row.get('pane'), row.get('pid'))
            }
        except sqlite3.Error:
            claimed = set()
    cached_agent = (row.get('preview_agent') if 'preview_agent' in row.keys() else '') or ''
    if agent == 'pi':
        found = latest_pi_transcript(cwd)
        if found and (found in claimed or cached_agent):
            directory = pi_project_dir(cwd)
            if directory and directory.is_dir():
                files = sorted(
                    (p for p in directory.glob('*.jsonl') if p.is_file() and not pi_child_transcript(p)),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
                picked = _select_unclaimed_transcript(files, claimed, cached_agent, 'pi')
                if picked or found in claimed:
                    found = picked
        if found:
            return found
        return path if path and Path(path).is_file() else ''
    if agent == 'cursor':
        found = latest_cursor_transcript(cwd)
        if found and (found in claimed or cached_agent):
            directory = cursor_project_dir(cwd)
            if directory and directory.is_dir():
                files = sorted(
                    (p for p in directory.rglob('*.jsonl') if p.is_file()),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
                picked = _select_unclaimed_transcript(files, claimed, cached_agent, 'cursor')
                if picked or found in claimed:
                    found = picked
        if found:
            return found
    if agent in ('claude', 'cursor') or cwd:
        found = latest_claude_transcript(cwd)
        if found and (found in claimed or cached_agent):
            directory = claude_project_dir(cwd)
            if directory and directory.is_dir():
                files = sorted(
                    (p for p in directory.glob('*.jsonl') if p.is_file()),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
                picked = _select_unclaimed_transcript(files, claimed, cached_agent, 'claude')
                if picked or found in claimed:
                    found = picked
        if found:
            return found
    return path if path and Path(path).is_file() else ''


def completed_transcript_matches_revision(path, row, displayed_agent, *, lines=None):
    """Recognize an already cached final turn from its completion marker.

    Callers must separately verify transcript ownership. Text or file changes
    are unnecessary when the root turn marker identifies the stored completion.
    """
    from datetime import datetime

    agent = row.get('agent')
    if agent not in ('codex', 'claude', 'agy', 'grok') or not displayed_agent.strip():
        return False
    reason = str(row.get('reason') or '').lower()
    if any(outcome in reason for outcome in ('interrupted', 'error', 'exited')):
        return False
    if agent == 'codex' and not row.get('event_key'):
        return False
    final_text, final_time, matched = '', None, False

    def timestamp(entry):
        try:
            value = datetime.fromisoformat(entry['timestamp'].replace('Z', '+00:00'))
            return value.timestamp() if value.tzinfo is not None else None
        except (KeyError, ValueError, TypeError, AttributeError):
            return None

    target_path = Path(path)
    if agent == 'agy' and lines is None and target_path.name == 'transcript.jsonl':
        full_path = target_path.with_name('transcript_full.jsonl')
        if full_path.is_file():
            target_path = full_path

    try:
        with (target_path.open(errors='replace') if lines is None else nullcontext(lines)) as source:
            for line in source:
                if not line.endswith('\n'):
                    return False
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict) or entry.get('isSidechain'):
                    continue
                kind = entry.get('type')
                if agent == 'codex':
                    payload = entry.get('payload')
                    if not isinstance(payload, dict):
                        continue
                    if kind == 'session_meta':
                        origin = payload.get('source')
                        if isinstance(origin, dict) and 'subagent' in origin:
                            return False
                    elif kind == 'turn_context':
                        matched = False
                    elif kind == 'event_msg':
                        event = payload.get('type')
                        if event in ('task_started', 'turn_aborted'):
                            final_text, matched = '', False
                        elif event == 'user_message':
                            if not user_text_is_noise(str(payload.get('message') or '')):
                                final_text, matched = '', False
                        elif event == 'agent_message':
                            final_text, matched = str(payload.get('message') or '').strip(), False
                        elif event == 'task_complete':
                            last_message = str(payload.get('last_agent_message') or '').strip()
                            matched = (payload.get('turn_id') == row['event_key'] and bool(final_text)
                                       and (not last_message or clip_preview(last_message, PREVIEW_CHARS_FULL)
                                            == clip_preview(final_text, PREVIEW_CHARS_FULL)))
                    elif kind == 'response_item' and payload.get('type') == 'message':
                        text = content_to_text(payload.get('content')).strip()
                        if payload.get('role') == 'user' and not user_text_is_noise(text):
                            final_text, matched = '', False
                        elif payload.get('role') == 'assistant' and text:
                            final_text, matched = text, False
                elif agent == 'agy':
                    if kind == 'USER_INPUT':
                        text = clean_agy_user_text(content_to_text(entry.get('content')))
                        if text and not user_text_is_noise(text):
                            final_text, matched = '', False
                    elif kind == 'PLANNER_RESPONSE':
                        text = content_to_text(entry.get('content')).strip()
                        if text:
                            final_text = text
                            matched = entry.get('status') == 'DONE' and not entry.get('tool_calls')
                elif agent == 'grok':
                    role = entry.get('role')
                    message = entry.get('message') if isinstance(entry.get('message'), dict) else {}
                    content = message.get('content')
                    if role == 'user':
                        text = clean_cursor_user_text(user_content_to_text(content))
                        if text and not user_text_is_noise(text):
                            final_text, matched = '', False
                    elif role == 'assistant' and isinstance(content, list):
                        text = content_to_text(content).strip()
                        has_tool = any(isinstance(p, dict) and p.get('type') in ('tool_use', 'tool-call') for p in content)
                        if has_tool:
                            matched = False
                            if text:
                                final_text = text
                        elif text:
                            final_text, matched = text, True
                else:
                    message = entry.get('message')
                    message = message if isinstance(message, dict) else {}
                    text = content_to_text(message.get('content')).strip()
                    if kind == 'user' and not entry.get('isMeta') and not user_text_is_noise(text):
                        final_text, final_time, matched = '', None, False
                    elif kind == 'assistant' and message.get('content'):
                        final_text = text if message.get('stop_reason') == 'end_turn' else ''
                        final_time, matched = timestamp(entry), False
                    elif kind == 'system' and entry.get('subtype') == 'stop_hook_summary':
                        stopped = timestamp(entry)
                        updated = float(row['updated'])
                        within_window = (
                            stopped is not None and stopped <= updated + 2
                            if row.get('source') == 'observer'
                            else stopped is not None and 0 <= stopped - updated <= 2
                        )
                        matched = (bool(final_text) and final_time is not None and stopped is not None
                                   and stopped >= final_time and not entry.get('preventedContinuation')
                                   and within_window)
    except (OSError, TypeError, ValueError):
        return False
    return matched and clip_preview(final_text, PREVIEW_CHARS_FULL) == displayed_agent


def pane_conversation_preview(con, row, meta=None, limit=PREVIEW_CHARS, snapshot=False):
    """Cached preview, refreshed from transcript when the file changes.

    Store a long cache; callers choose card (short) vs sheet (full) clip length.
    """
    users = []
    try:
        users = list(json.loads(row['preview_users'] if 'preview_users' in row.keys() else '[]') or [])
    except (TypeError, ValueError):
        users = []
    agent_text = (row['preview_agent'] if 'preview_agent' in row.keys() else '') or ''
    preview_revision = row['preview_revision'] if 'preview_revision' in row.keys() else 0
    cached_mtime = float(row['preview_mtime'] if 'preview_mtime' in row.keys() else 0) or 0
    path = resolve_transcript_path(con, row, meta)
    # A hook's current result is authoritative; a lagging transcript must not replace it.
    hook_authoritative = (row['state'] == 'IDLE' and row['needs_review']
                          and preview_revision == row['revision'] and bool(agent_text))
    if path and hook_authoritative and (not users or not (row.get('transcript_path') or '')):
        parsed = conversation_preview(path, row.get('agent') or '', limit=PREVIEW_CHARS_FULL)
        same_agent = bool(parsed['agent']) and (
            clip_preview(parsed['agent'], len(agent_text)) == agent_text
            or clip_preview(agent_text, len(parsed['agent'])) == parsed['agent']
        )
        if parsed['users'] and (not users or same_agent):
            users = parsed['users']
            if same_agent and len(parsed['agent']) > len(agent_text):
                agent_text = parsed['agent']
            if con is not None and same_agent:
                try:
                    con.execute('PRAGMA busy_timeout = 50')
                    with con:
                        con.execute(
                            '''UPDATE panes SET preview_users=?, preview_agent=?, transcript_path=CASE
                                WHEN transcript_path='' THEN ? ELSE transcript_path END
                               WHERE socket=? AND pane=? AND pid=? AND revision=?''',
                            (json.dumps(users, ensure_ascii=False), agent_text, path,
                             row['socket'], row['pane'], row['pid'], row['revision']),
                        )
                except sqlite3.OperationalError:
                    pass
                finally:
                    try:
                        con.execute('PRAGMA busy_timeout = 3000')
                    except sqlite3.OperationalError:
                        pass
    elif path and not hook_authoritative:
        try:
            mtime = Path(path).stat().st_mtime
        except OSError:
            mtime = 0
        # Sheet asks for a long limit; old installs may also have short clipped cache.
        force_full = limit > PREVIEW_CHARS
        stale_clip = any(
            str(text).endswith('…') and len(str(text)) <= LEGACY_PREVIEW_CHARS
            for text in list(users) + ([agent_text] if agent_text else [])
        )
        if mtime and (force_full or stale_clip or mtime != cached_mtime
                      or not (users or agent_text) or (row['state'] == 'RUNNING' and not agent_text)):
            parsed = conversation_preview(path, row.get('agent') or '', limit=PREVIEW_CHARS_FULL)
            if parsed['users'] or parsed['agent']:
                # Only forward progress in an identified transcript may confirm a turn.
                # Cwd-based discovery remains useful for display, but isn't proof of ownership.
                mapping = con.execute('SELECT rollout_path FROM codex_sessions WHERE socket=? AND pane=? AND pid=?',
                                      (row['socket'], row['pane'], row['pid'])).fetchone()
                grok_bound = (row.get('agent') == 'grok' and bool(row.get('session_id'))
                              and Path(path).stem == row.get('session_id'))
                bound_path = (path == row.get('transcript_path') or grok_bound
                              or bool(mapping and path == mapping['rollout_path']))
                forward_users = not users or parsed['users'] == users or any(
                    users[-overlap:] == parsed['users'][:overlap] and len(parsed['users']) > overlap
                    for overlap in range(1, len(users) + 1)
                )
                if not (force_full or stale_clip or mtime != cached_mtime or not (users or agent_text)) and not (parsed['agent'] and forward_users):
                    parsed = None
            if parsed and (parsed['users'] or parsed['agent']):
                advanced = parsed['agent'] != agent_text or parsed['users'] != users
                verified = (row['state'] == 'IDLE' and bool(row['needs_review']) and bool(parsed['agent'])
                            and bound_path and ((mtime > cached_mtime and forward_users and advanced)
                                                or (forward_users and completed_transcript_matches_revision(path, row, parsed['agent']))))
                preview_revision = row['revision'] if verified else 0
                users, agent_text = parsed['users'], parsed['agent']
                try:
                    con.execute('PRAGMA busy_timeout = 50')
                    with con:
                        updated = con.execute(
                            '''UPDATE panes SET preview_users=?, preview_agent=?, preview_mtime=?, preview_revision=?
                               WHERE socket=? AND pane=? AND pid=? AND revision=?
                               AND preview_revision=?''',
                            (json.dumps(users, ensure_ascii=False), agent_text, mtime, preview_revision,
                             row['socket'], row['pane'], row['pid'], row['revision'], row['preview_revision']),
                        )
                        if not updated.rowcount:
                            preview_revision = 0
                except sqlite3.OperationalError:
                    # Do not fail or stall read-only status polls if a hook holds the write lock.
                    preview_revision = 0
                finally:
                    try:
                        con.execute('PRAGMA busy_timeout = 3000')
                    except sqlite3.OperationalError:
                        pass
    preview = {
        'users': [clip_preview(text, limit) for text in users[-PREVIEW_USERS:] if str(text).strip()],
        'agent': clip_preview(agent_text, limit) if agent_text else '',
    }
    return (preview, preview_revision) if snapshot else preview


def local_preview_for_pane(con, pane, pid, limit=PREVIEW_CHARS_FULL, snapshot=False):
    """Resolve a live tracked pane and return a (longer) conversation preview."""
    sock = resolve_socket()
    live = live_panes(sock)
    meta = live.get((pane, pid))
    if not meta:
        return None, 'pane is not live'
    row = con.execute(
        'SELECT * FROM panes WHERE socket=? AND pane=? AND pid=?',
        (sock, pane, pid),
    ).fetchone()
    if not row:
        # Foreground agent CLI is interactive before the first hook; sheet opens empty.
        if known_agent_from_command(meta.get('command') or ''):
            empty = {'users': [], 'agent': ''}
            if snapshot:
                return {'preview': empty, 'revision': 0, 'viewable': False, 'questions': []}, None
            return empty, None
        return None, 'pane is not tracked'
    item = dict(row) | meta
    if snapshot:
        preview, preview_revision = pane_conversation_preview(con, item, meta, limit=limit, snapshot=True)
    else:
        preview = pane_conversation_preview(con, item, meta, limit=limit)
    if not snapshot:
        return preview, None
    current = con.execute('SELECT revision FROM panes WHERE socket=? AND pane=? AND pid=?',
                          (sock, pane, pid)).fetchone()
    if not current or current['revision'] != row['revision']:
        return None, 'content changed; refresh preview'
    return {'preview': preview, 'revision': row['revision'],
            'viewable': row['state'] == 'IDLE' and bool(row['needs_review'])
            and preview_revision == row['revision'] and bool(preview['agent'].strip()),
            'questions': [public_question(q) for q in pane_questions(con, item, meta, sock)]}, None


MAX_MESSAGE_CHARS = 200000


def full_message_for_pane(con, pane, pid, role, index, sig):
    """Unclipped text of one message the sheet shows. Returns (message dict, error).

    `index` counts within the last PREVIEW_USERS user messages; `sig` is the start of the text the
    sheet displayed, so a conversation that moved on is reported instead of showing a different message.
    """
    if role not in ('user', 'agent'):
        return None, 'role must be user or agent'
    sock = resolve_socket()
    meta = live_panes(sock).get((pane, pid))
    if not meta:
        return None, 'pane is not live'
    row = con.execute('SELECT * FROM panes WHERE socket=? AND pane=? AND pid=?', (sock, pane, pid)).fetchone()
    if not row:
        return None, 'pane is not tracked'
    item = dict(row) | meta
    try:
        cached_users = list(json.loads(row['preview_users'] if 'preview_users' in row.keys() else '[]') or [])
    except (TypeError, ValueError):
        cached_users = []
    cached_agent = (row['preview_agent'] if 'preview_agent' in row.keys() else '') or ''
    # A hook's final result can land before the transcript flushes, so the (clipped) cache is a second source.
    sources = [read_transcript(resolve_transcript_path(con, item, meta), item.get('agent') or ''),
               (cached_users, cached_agent)]
    for number, (users, agent_text) in enumerate(sources):
        # Same list the sheet builds: last messages, normalised, empties dropped.
        shown = [text for text in (normalize_preview(t) for t in users[-PREVIEW_USERS:] if str(t).strip()) if text]
        text = normalize_preview(agent_text) if role == 'agent' else (shown[index] if index < len(shown) else '')
        if text and text.startswith(sig):
            # Cached text was clipped for the sheet; say so, so the reader can ask the user to retry later.
            partial = number == 1 and text.endswith('…') and len(text) > PREVIEW_CHARS_FULL // 3
            return {'role': role, 'text': text[:MAX_MESSAGE_CHARS], 'chars': len(text),
                    'truncated': len(text) > MAX_MESSAGE_CHARS or partial, 'partial': partial}, None
    return None, 'content changed; refresh preview'


def record(con, sock, pane, pid, agent, state, reason, needs_review=False, event_time=None, event_key="", replace_identity=False, source='hook', clear_source=False):
    reason = clean(reason)
    source = clean(source or 'hook', 32) or 'hook'
    notify = False
    with con:
        old = con.execute('SELECT * FROM panes WHERE socket=? AND pane=? AND pid=?', (sock, pane, pid)).fetchone()
        stamp = event_time if event_time is not None else time.time()
        if old and not replace_identity and event_time is not None and max(old['updated'],old['last_event_time']) > event_time:
            return
        same_state = (old and not replace_identity
                      and not (needs_review and event_key and event_key != old['event_key'])
                      and (old['state'], old['reason'], old['agent'], bool(old['needs_review'])) == (state, reason, agent, needs_review))
        if same_state:
            old_source = old['source'] if 'source' in old.keys() else 'hook'
            # Source-only flips (hook→observer) must not bump revision or re-notify.
            if old_source != source:
                con.execute("UPDATE panes SET source=?,last_event_time=?,event_key=CASE WHEN ?<>'' THEN ? ELSE event_key END WHERE socket=? AND pane=? AND pid=?",
                            (source,stamp,event_key,event_key,sock,pane,pid))
            else:
                con.execute("UPDATE panes SET last_event_time=?,event_key=CASE WHEN ?<>'' THEN ? ELSE event_key END WHERE socket=? AND pane=? AND pid=?",
                            (stamp,event_key,event_key,sock,pane,pid))
            return old['revision']
        became_wait = state == 'WAIT' and (not old or old['state'] != 'WAIT' or old['revision'] <= old['acknowledged'])
        con.execute('''INSERT INTO panes(socket,pane,pid,agent,state,reason,updated,revision,needs_review,event_key,last_event_time,source)
            VALUES(?,?,?,?,?,?,?,1,?,?,?,?) ON CONFLICT(socket,pane,pid) DO UPDATE SET
            agent=excluded.agent,state=excluded.state,reason=excluded.reason,
            updated=excluded.updated,revision=panes.revision+1,needs_review=excluded.needs_review,event_key=excluded.event_key,last_event_time=excluded.last_event_time,source=excluded.source''',
            (sock, pane, pid, agent, state, reason,stamp,int(needs_review),event_key,stamp,source))
        if old and (old['agent'] != agent or clear_source):
            # Source-bound previews, transcripts and hints describe one CLI session;
            # a pane reused by another agent or OpenCode session must not inherit them.
            con.execute("""UPDATE panes SET hint_title='',hint_model='',hint_effort='',hint_model_at=0,
                session_id='',transcript_path='',reset_path='',preview_users='[]',preview_agent='',preview_revision=0,
                preview_mtime=0,handoff_response='',handoff_revision=0
                WHERE socket=? AND pane=? AND pid=?""",
                        (sock, pane, pid))
            con.execute('DELETE FROM session_meta_panes WHERE socket=? AND pane=? AND pid=?',
                        (sock, pane, pid))
        notify = became_wait
        revision = con.execute('SELECT revision FROM panes WHERE socket=? AND pane=? AND pid=?',
                               (sock, pane, pid)).fetchone()['revision']
    if notify:
        maybe_notify_wait(agent, reason, pane)
    publish_view_revision(sock, pane, pid, revision if state == 'IDLE' and needs_review else 0)
    return revision


# Reserved for a visible, explicit wait on background work. A Stop hook's
# background_tasks only says those tasks exist; it does not mean the turn waits.
BACKGROUND_WAIT = 'Background work: waiting on '
QUESTION_REASON = 'Response ends with a question; review suggested'


MAX_SUGGESTION_CHARS = 400


def sanitized_suggestion(agent):
    value = agent.get('suggestion')
    return clean(value, MAX_SUGGESTION_CHARS).strip() if isinstance(value, str) else ''


def remember_claude_suggestion(con, key, event, data):
    """Keep Claude's prompt suggestion until the next turn; the observer shows it once it is on screen."""
    if event == 'SubagentStop' and data.get('agent_type') == '':
        # `/btw` and other side questions arrive the same way, under a prompt id of their own.
        turn = retry_row(con, key, 'agent_retry_hooks')[0].get('prompt_id')
        if turn and clean(data.get('prompt_id') or '', 80) != turn:
            return
        text = sanitized_suggestion({'suggestion': data.get('last_assistant_message')})
        if text:
            with con:
                con.execute('INSERT OR REPLACE INTO pane_suggestions(socket,pane,pid,text,shown) VALUES(?,?,?,?,0)',
                            (*key, text))
    elif event in ('UserPromptSubmit', 'SessionStart', 'SessionEnd'):
        with con:
            con.execute('DELETE FROM pane_suggestions WHERE socket=? AND pane=? AND pid=?', key)


def classify(agent, event, data):
    if agent == 'grok':
        if data.get('subagentType') or (event == 'Stop' and data.get('reason') in ('shutdown', 'channel_closed')):
            return None
        if event == 'StopCancelled':
            event = 'Interrupt'
        if event == 'PreToolUse' and data.get('tool_name') == 'ask_user_question':
            return 'WAIT', 'Answer or decision needed'
    if agent == 'cursor':
        event = {
            'sessionStart': 'SessionStart', 'sessionEnd': 'SessionEnd',
            'postToolUse': 'PostToolUse', 'preToolUse': 'PreToolUse',
            'beforeSubmitPrompt': 'UserPromptSubmit', 'stop': 'Stop',
            'beforeShellExecution': 'beforeShellExecution',
            'beforeMCPExecution': 'beforeMCPExecution',
            'afterAgentResponse': 'afterAgentResponse',
            'subagentStop': 'subagentStop',
            'postToolUseFailure': 'PostToolUseFailure',
        }.get(event, event)
        if event == 'Stop' and data.get('status') == 'aborted':
            return 'IDLE', 'Interrupted; review current work', True
        if event == 'Stop' and data.get('status') == 'error':
            return 'IDLE', 'Agent stopped with an error; review needed', True
        if event == 'subagentStop':
            # Never park the parent pane IDLE; the parent agent often keeps working.
            status = data.get('status') or 'completed'
            if status == 'error':
                return 'RUNNING', 'Subagent error; parent may continue'
            if status == 'aborted':
                return 'RUNNING', 'Subagent interrupted; parent may continue'
            return 'RUNNING', 'Subagent finished; parent may continue'
        if event == 'afterAgentResponse':
            return 'RUNNING', 'Working'
        if event in ('beforeShellExecution', 'beforeMCPExecution'):
            # Observational only: Cursor has no waiting-for-approval hook. Returning
            # allow must not invent 🙋 WAIT (auto-run would false-positive). Pane
            # scrape remains the WAIT source; this marks early RUNNING.
            detail = (data.get('command') or data.get('tool_name') or 'tool')
            return 'RUNNING', 'Tool proposed: ' + clean(str(detail), 120)
    if agent == 'agy':
        if event in ('PreInvocation', 'PostInvocation', 'PostToolUse'):
            return 'RUNNING', 'Working'
        if event == 'PreToolUse':
            tool = data.get('tool_name') or (
                data.get('toolCall', {}).get('name') if isinstance(data.get('toolCall'), dict) else ''
            ) or ''
            if str(tool).split('__')[-1].rsplit('.', 1)[-1] in (
                'AskUserQuestion', 'request_user_input', 'request_user_input_async', 'ask_question',
            ):
                return 'WAIT', 'Answer or decision needed'
            return 'RUNNING', 'Working'
        if event == 'Stop':
            term = str(data.get('terminationReason') or '')
            if term == 'USER_CANCELED':
                return 'IDLE', 'Interrupted; review current work', True
            if term in (
                'ERROR', 'MAX_INVOCATIONS', 'MAX_FORCED_INVOCATIONS', 'MAX_TOKEN_BUDGET_EXCEEDED',
            ) or data.get('error'):
                return 'IDLE', 'Agent stopped with an error; review needed', True
            asks = str(data.get('last_assistant_message') or '').rstrip().endswith(('?', '？'))
            if data.get('fullyIdle') is False and not asks:
                # Shells, timers or subagents are still running; agy wakes itself when they end.
                return 'RUNNING', BACKGROUND_WAIT + 'task'
    if event in ('SessionStart', 'session_start'):
        return 'IDLE', 'Registered; no new work yet'
    if event in ('SessionEnd', 'session_shutdown'):
        return 'IDLE', 'Agent exited'
    if event == 'idle_no_review':
        return 'IDLE', 'Waiting for next task'
    if event in ('UserPromptSubmit', 'agent_start', 'ui_prompt_end', 'PostToolUse',
                 'ElicitationResult', 'tool_execution_start'):
        return 'RUNNING', 'Working'
    if event in ('Interrupt',):
        return 'IDLE', 'Interrupted; review current work', True
    if event == 'PermissionRequest':
        return 'WAIT', 'Approval needed: ' + (data.get('tool_input', {}).get('description') or 'Tool operation')
    if event == 'Elicitation':
        return 'WAIT', data.get('message') or data.get('url') or 'MCP elicitation needs input'
    if event == 'ui_prompt_start':
        kind = data.get('kind')
        title = data.get('title') or 'Answer or decision needed'
        return 'WAIT', f'{kind}: {title}' if kind else title
    if event == 'PreToolUse':
        if data.get('tool_name', '').split('__')[-1].rsplit('.',1)[-1] in ('AskUserQuestion', 'request_user_input', 'request_user_input_async', 'ask_question'):
            return 'WAIT', 'Answer or decision needed'
        return 'RUNNING', 'Working'
    if event == 'SubagentStart':
        return 'RUNNING', BACKGROUND_WAIT + 'subagent'
    if event == 'SubagentStop':
        if data.get('agent_type') == '':
            return None  # An internal side agent (prompt suggestion); it fires after the turn ended.
        return 'RUNNING', 'Subagent finished; parent may continue'
    if event == 'TeammateIdle':
        return 'IDLE', 'Teammate idle; review or continue', True
    if event == 'PostToolUseFailure':
        tool = data.get('tool_name') or 'tool'
        return 'RUNNING', f'Tool failed ({tool}); continuing'
    if event == 'Notification':
        note = data.get('notification_type')
        if note in ('permission_prompt', 'elicitation_dialog', 'elicitation_url_dialog',
                    'agent_needs_input', 'worker_permission_prompt'):
            return 'WAIT', data.get('message') or 'Input needed'
        if note == 'agent_completed':
            return 'IDLE', data.get('message') or 'Agent completed; review needed', True
        return None
    if event == 'StopFailure':
        return 'IDLE', 'Agent stopped with an error; review needed', True
    if event in ('Stop', 'agent_settled'):
        last = str(data.get('last_assistant_message') or '').rstrip()
        # Soft hint only: trailing ? is not proof of WAIT (Fleet-style). Explicit
        # Permission / AskUserQuestion / ui_prompt events remain hard WAIT.
        if last.endswith(('?', '？')):
            return 'IDLE', QUESTION_REASON, True
        return 'IDLE', 'Response finished; review needed', True
    return None


def load_notify_config():
    path = Path(os.environ.get('TMUX_ATTN_NOTIFY', Path.home() / '.config/tmux-attn/notify.json'))
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def maybe_notify_wait(agent, reason, pane):
    """Optional ntfy push when a pane newly enters WAIT. No auth; Tailscale/LAN only."""
    cfg = load_notify_config()
    if not cfg.get('enabled'):
        return
    base = clean(cfg.get('server') or 'https://ntfy.sh').rstrip('/')
    topic = clean(cfg.get('topic') or '')
    if not topic:
        return
    title = clean(cfg.get('title') or 'tmux-attn')
    host = local_host_name()
    body = f'{host} {agent} {pane}: {reason}'
    try:
        request = Request(
            f'{base}/{topic}',
            data=body.encode(),
            headers={
                'Title': title,
                'Priority': clean(cfg.get('priority') or 'default'),
                'Tags': clean(cfg.get('tags') or 'raising_hand'),
            },
            method='POST',
        )
        urlopen(request, timeout=2).read()
    except Exception as exc:
        STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
        append_capped_log(STATE / 'notify-errors.log', f'{time.time():.0f} ntfy: {type(exc).__name__}: {exc}\n')


MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_SEND_CHARS = 200000
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
# Padded Base64 uses four bytes per three input bytes, plus room for JSON and metadata.
MAX_UPLOAD_BODY_BYTES = 4 * ((MAX_UPLOAD_BYTES + 2) // 3) + 64 * 1024
MAX_IMAGES = 30
UPLOAD_TTL_SECONDS = 7 * 24 * 3600
UPLOAD_MAX_FILES = 200
UPLOAD_MAX_TOTAL_BYTES = 512 * 1024 * 1024
# A zip upload is unpacked next to the uploads so the agent can read its files directly.
EXTRACT_MAX_ENTRIES = 2000
EXTRACT_MAX_BYTES = 128 * 1024 * 1024
EXTRACT_MAX_TOTAL_BYTES = 512 * 1024 * 1024
EXTRACT_MAX_DEPTH = 12
EXTRACT_JUNK_NAMES = {'.DS_Store', 'Thumbs.db'}
TEXT_EXTENSIONS = (
    'txt', 'md', 'csv', 'tsv', 'json', 'log', 'xml', 'yaml', 'yml', 'ini', 'cfg', 'toml',
    'py', 'js', 'ts', 'jsx', 'tsx', 'mjs', 'cjs', 'go', 'rs', 'java', 'kt', 'kts',
    'c', 'cc', 'cpp', 'cxx', 'h', 'hpp', 'hh', 'cs', 'rb', 'php', 'swift', 'm', 'mm',
    'r', 'pl', 'pm', 'lua', 'sql', 'html', 'htm', 'css', 'scss', 'less', 'vue', 'svelte',
    'sh', 'bash', 'zsh', 'fish', 'ps1', 'conf', 'env', 'gitignore', 'dockerignore',
    'editorconfig', 'npmrc', 'prettierrc', 'eslintrc', 'babelrc', 'tf', 'hcl', 'proto',
    'graphql', 'gql', 'dart', 'scala', 'clj', 'cljs', 'ex', 'exs', 'hs', 'ml', 'mli',
    'zig', 'nim', 'rst', 'tex', 'bib', 'org', 'adoc', 'diff', 'patch',
)
OFFICE_EXTENSIONS = ('doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx')
OPENDOC_EXTENSIONS = ('odt', 'ods', 'odp')
# Binary documents validated by magic bytes (not encoding / Office structure).
BINARY_EXTENSIONS = ('pdf', 'zip', 'gz', 'tgz', 'bz2', 'xz', '7z', 'rar', 'tar', 'rtf')
# Short clips; same size cap as other uploads. Validated by container magic bytes.
VIDEO_EXTENSIONS = ('mp4', 'm4v', 'mov', 'webm', 'mkv', 'avi', 'ogv')
FILE_EXTENSIONS = TEXT_EXTENSIONS + OFFICE_EXTENSIONS + OPENDOC_EXTENSIONS + BINARY_EXTENSIONS + VIDEO_EXTENSIONS
IMAGE_ID_RE = re.compile(r'^[0-9a-f]{32}\.(?:png|jpg|gif|webp)\Z')
FILE_ID_RE = re.compile(r'^[0-9a-f]{32}\.(?:' + '|'.join(FILE_EXTENSIONS) + r')\Z')
UPLOAD_ID_RE = re.compile(r'^[0-9a-f]{32}\.(?:png|jpg|gif|webp|' + '|'.join(FILE_EXTENSIONS) + r')\Z')
# The browser sends an attachment as a raw body (no base64) on RAW_UPLOAD_PATH; the query carries these fields.
RAW_UPLOAD_PARAMS = ('host', 'pane', 'pid', 'filename', 'raw_sha256')
PEER_UPLOAD_TIMEOUT = 20
PEER_ATTACHMENT_UPLOAD_TIMEOUT = 125
# A peer's 404 on a new route means that host has not been updated; say so instead of passing 'not found' on.
PEER_OUTDATED = 'peer is running an older tmux-attn without this feature'
# TUIs can process a paste asynchronously (including Claude's image paths). Give
# them time to finish handling it before sending the separate submit key.
PASTE_SETTLE_SECONDS = 0.4
PASTE_SETTLE_MAX_SECONDS = 1.5


def image_extension(data):
    """File extension for the image formats we accept, judged by magic bytes only."""
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'jpg'
    if data[:6] in (b'GIF87a', b'GIF89a'):
        return 'gif'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'webp'
    return ''


def upload_dir():
    return STATE / 'uploads'


def upload_path(image_id):
    """Resolve a server-issued attachment id to its file. Anything else is None."""
    if not isinstance(image_id, str) or not UPLOAD_ID_RE.match(image_id):
        return None
    path = upload_dir() / image_id
    return path if path.is_file() else None


def prune_uploads(now=None):
    """Drop uploads past their TTL, then the oldest ones beyond the file-count and total-byte caps."""
    now = time.time() if now is None else now
    entries = []
    try:
        for entry in os.scandir(upload_dir()):
            if entry.is_file():
                info = entry.stat()
                entries.append((info.st_mtime, info.st_size, entry.path))
    except OSError:
        return
    entries.sort()
    keep = [row for row in entries if now - row[0] <= UPLOAD_TTL_SECONDS]
    keep = keep[max(0, len(keep) - UPLOAD_MAX_FILES):]
    total = sum(row[1] for row in keep)
    while keep and total > UPLOAD_MAX_TOTAL_BYTES:
        total -= keep.pop(0)[1]
    survivors = {row[2] for row in keep}
    for _, _, path in entries:
        if path not in survivors:
            try:
                os.unlink(path)
            except OSError:
                pass
    prune_upload_aliases()


def upload_alias_dir():
    return STATE / 'upload-aliases'


def valid_digest(value):
    return isinstance(value, str) and SHA256_RE.match(value) is not None


def record_upload_aliases(upload_id, stored_sha256, extra_digests=()):
    """Remember digest -> upload so a later identical file need not be sent again.

    The stored bytes' own digest is always safe to alias. Extra digests are what the client says
    the file hashed to before it shrank it, so a re-shrunk copy of the same original still matches.
    """
    if not isinstance(upload_id, str) or not UPLOAD_ID_RE.match(upload_id) or not valid_digest(stored_sha256):
        return
    line = f'{upload_id} {stored_sha256}'.encode()
    directory = upload_alias_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(directory, 0o700)
        for digest in {stored_sha256, *extra_digests}:
            if not valid_digest(digest):
                continue
            temp = directory / f'.{secrets.token_hex(8)}.tmp'
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'wb') as handle:
                handle.write(line)
            os.replace(temp, directory / digest)
    except OSError:
        pass  # dedupe is an optimisation: a failed alias only means the next identical file is sent again


def find_upload_by_digest(digest, kind):
    """The stored upload for a digest, if it is still on disk and usable as `kind` ('image' | 'file')."""
    if not valid_digest(digest) or kind not in ('image', 'file'):
        return None
    alias = upload_alias_dir() / digest
    try:
        upload_id, _, stored = alias.read_text().partition(' ')
    except (OSError, UnicodeError):
        return None
    path = upload_path(upload_id)
    if path is None or not valid_digest(stored):
        alias.unlink(missing_ok=True)
        return None
    if not (IMAGE_ID_RE if kind == 'image' else FILE_ID_RE).match(upload_id):
        return None
    if upload_id.endswith('.zip') and extracted_folder(upload_id) is None:
        return None  # the agent reads a zip through its unpacked folder, which has since been pruned
    try:
        os.utime(path)  # a reused upload should not expire on the schedule of its first use
        size = path.stat().st_size
    except OSError:
        return None
    return {'id': upload_id, 'bytes': size, 'sha256': stored}


def prune_upload_aliases(now=None):
    """Drop aliases whose upload is gone, and stray temp files left by an interrupted write."""
    now = time.time() if now is None else now
    try:
        entries = list(os.scandir(upload_alias_dir()))
    except OSError:
        return
    for entry in entries:
        try:
            if SHA256_RE.match(entry.name):
                keep = upload_path(Path(entry.path).read_text().partition(' ')[0]) is not None
            else:
                keep = now - entry.stat().st_mtime < 3600
            if not keep:
                os.unlink(entry.path)
        except (OSError, UnicodeError):
            pass


def binary_magic_ok(ext, data):
    """True when bytes match the declared binary document type."""
    if ext == 'pdf':
        head = data[:1024]
        if head.startswith(b'\xef\xbb\xbf'):
            head = head[3:]
        head = head.lstrip(b' \t\r\n\x00')
        return head.startswith(b'%PDF')
    if ext == 'zip':
        return data.startswith((b'PK\x03\x04', b'PK\x05\x06', b'PK\x07\x08'))
    if ext in ('gz', 'tgz'):
        return data.startswith(b'\x1f\x8b')
    if ext == 'bz2':
        return data.startswith(b'BZh')
    if ext == 'xz':
        return data.startswith(b'\xfd7zXZ\x00')
    if ext == '7z':
        return data.startswith(b'7z\xbc\xaf\'\x1c')
    if ext == 'rar':
        return data.startswith((b'Rar!\x1a\x07\x00', b'Rar!\x1a\x07\x01\x00'))
    if ext == 'tar':
        return len(data) >= 262 and data[257:262] == b'ustar'
    if ext == 'rtf':
        return data.lstrip().startswith(b'{\\rtf')
    if ext in ('mp4', 'm4v'):
        return len(data) >= 12 and data[4:8] == b'ftyp'
    if ext == 'mov':
        return len(data) >= 12 and data[4:8] in (b'ftyp', b'moov', b'mdat', b'wide', b'free', b'skip', b'pnot')
    if ext in ('webm', 'mkv'):
        return data.startswith(b'\x1a\x45\xdf\xa3')
    if ext == 'avi':
        return len(data) >= 12 and data.startswith(b'RIFF') and data[8:12] == b'AVI '
    if ext == 'ogv':
        return data.startswith(b'OggS')
    return False


def document_extension(data, filename):
    """Allowlisted extension plus text encoding, Office/OpenDocument structure, or binary magic."""
    ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
    if ext in TEXT_EXTENSIONS:
        try:
            text = data.decode('utf-16' if data.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig')
        except UnicodeError:
            return ''
        return ext if all(ch >= ' ' or ch in '\t\r\n\f' for ch in text) else ''
    if ext in ('docx', 'xlsx', 'pptx'):
        part, content_type = {
            'docx': ('word/document.xml', 'wordprocessingml.document'),
            'xlsx': ('xl/workbook.xml', 'spreadsheetml.sheet'),
            'pptx': ('ppt/presentation.xml', 'presentationml.presentation'),
        }[ext]
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                info = archive.getinfo('[Content_Types].xml')
                if (info.file_size > 128 * 1024 or part not in archive.namelist()
                        or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
                    return ''
                root = ET.fromstring(archive.read(info))
                expected = f'application/vnd.openxmlformats-officedocument.{content_type}.main+xml'
                for node in root.findall('{http://schemas.openxmlformats.org/package/2006/content-types}Override'):
                    if node.get('PartName') == '/' + part and node.get('ContentType') == expected:
                        return ext
        except (KeyError, ValueError, OSError, RuntimeError, EOFError, zlib.error, zipfile.BadZipFile, ET.ParseError):
            pass
        return ''
    if ext in ('doc', 'xls', 'ppt'):
        names = {'doc': ('WordDocument',), 'xls': ('Workbook', 'Book'), 'ppt': ('PowerPoint Document',)}[ext]
        return ext if compound_has_stream(data, names) else ''
    if ext in OPENDOC_EXTENSIONS:
        expected = {
            'odt': b'application/vnd.oasis.opendocument.text',
            'ods': b'application/vnd.oasis.opendocument.spreadsheet',
            'odp': b'application/vnd.oasis.opendocument.presentation',
        }[ext]
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                info = archive.getinfo('mimetype')
                if info.compress_type != zipfile.ZIP_STORED or info.file_size > 256:
                    return ''
                return ext if archive.read(info) == expected else ''
        except (KeyError, ValueError, OSError, RuntimeError, EOFError, zlib.error, zipfile.BadZipFile):
            return ''
    if ext in BINARY_EXTENSIONS or ext in VIDEO_EXTENSIONS:
        return ext if binary_magic_ok(ext, data) else ''
    return ''


def compound_has_stream(data, names):
    """Follow the compound file's FAT and directory, rather than searching file contents."""
    if len(data) < 512 or not data.startswith(b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1') or data[28:30] != b'\xfe\xff':
        return False
    major = int.from_bytes(data[26:28], 'little')
    shift = int.from_bytes(data[30:32], 'little')
    if (major, shift) not in ((3, 9), (4, 12)):
        return False
    size = 1 << shift
    count = len(data) // size - 1
    if len(data) % size or count < 2:
        return False

    def number(offset):
        return int.from_bytes(data[offset:offset + 4], 'little')

    def sector(index):
        if index >= count:
            raise ValueError('invalid sector')
        return data[(index + 1) * size:(index + 2) * size]

    try:
        fat_count = number(44)
        difat_count = number(72)
        if not 0 < fat_count <= count or difat_count > count:
            return False
        fat_ids = [number(pos) for pos in range(76, 512, 4)]
        next_difat = number(68)
        seen = set()
        for _ in range(difat_count):
            if next_difat in seen:
                return False
            seen.add(next_difat)
            block = sector(next_difat)
            fat_ids.extend(int.from_bytes(block[pos:pos + 4], 'little') for pos in range(0, size - 4, 4))
            next_difat = int.from_bytes(block[-4:], 'little')
        fat_ids = [index for index in fat_ids if index != 0xffffffff]
        if len(fat_ids) != fat_count or len(set(fat_ids)) != fat_count:
            return False
        fat = b''.join(sector(index) for index in fat_ids)
        directory = number(48)
        seen = set()
        found = False
        has_root = False
        while directory != 0xfffffffe:
            if directory in seen or directory * 4 + 4 > len(fat):
                return False
            seen.add(directory)
            block = sector(directory)
            for offset in range(0, size, 128):
                entry = block[offset:offset + 128]
                has_root |= entry[66] == 5
                for name in names:
                    encoded = (name + '\0').encode('utf-16le')
                    if entry[66] == 2 and int.from_bytes(entry[64:66], 'little') == len(encoded) and entry.startswith(encoded):
                        found = True
            directory = int.from_bytes(fat[directory * 4:directory * 4 + 4], 'little')
        return has_root and found
    except ValueError:
        return False


def extract_dir():
    return STATE / 'unzipped'


def extracted_folder(upload_id):
    """Directory a zip upload was unpacked into, or None when it was not (or no longer is)."""
    if not isinstance(upload_id, str) or not upload_id.endswith('.zip') or not UPLOAD_ID_RE.match(upload_id):
        return None
    folder = extract_dir() / upload_id[:-len('.zip')]
    return folder if folder.is_dir() else None


def zip_member_parts(info):
    """Safe relative path components of a zip entry, or None for names we refuse to write.

    Zip stores no encoding for old archives: Python assumes cp437, so undo that and try UTF-8,
    then GBK, before giving up and keeping what it decoded.
    """
    name = info.filename
    if not info.flag_bits & 0x800:
        for encoding in ('utf-8', 'gbk'):
            try:
                name = name.encode('cp437').decode(encoding)
                break
            except (UnicodeError, LookupError):
                continue
    parts = [part for part in name.replace('\\', '/').split('/') if part not in ('', '.')]
    if (not parts or name.startswith(('/', '\\')) or '..' in parts or len(parts) > EXTRACT_MAX_DEPTH
            or ':' in parts[0] or parts[0] == '__MACOSX' or parts[-1] in EXTRACT_JUNK_NAMES
            or any(has_control_chars(part) or len(part.encode()) > 255 for part in parts)):
        return None
    return parts


def extract_zip(data, folder):
    """Unpack zip bytes into a fresh folder, refusing anything that could escape it or balloon.

    Skips symlinks, devices, encrypted entries and nested-archive recursion. Declared sizes are
    not trusted: bytes are counted as they are written. Returns the number of files written and
    removes the folder on any failure.
    """
    files = total = 0
    folder.mkdir(parents=True, mode=0o700)
    root = folder.resolve()
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            if len(infos) > EXTRACT_MAX_ENTRIES:
                raise ValueError('too many entries')
            for info in infos:
                parts = zip_member_parts(info)
                kind = stat.S_IFMT(info.external_attr >> 16)
                if parts is None or info.flag_bits & 1 or kind not in (0, stat.S_IFREG, stat.S_IFDIR):
                    continue
                target = root.joinpath(*parts)
                if root not in target.resolve().parents and target.resolve() != root:
                    continue
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True, mode=0o700)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                try:
                    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                except FileExistsError:
                    continue
                with os.fdopen(fd, 'wb') as out, archive.open(info) as source:
                    while chunk := source.read(1 << 16):
                        total += len(chunk)
                        if total > EXTRACT_MAX_BYTES:
                            raise ValueError('extracted size too large')
                        out.write(chunk)
                files += 1
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    if not files:
        shutil.rmtree(folder, ignore_errors=True)
    return files


def prune_extracted():
    """Drop folders whose zip is gone, then the oldest ones past the total-size cap."""
    try:
        folders = [entry for entry in os.scandir(extract_dir()) if entry.is_dir(follow_symlinks=False)]
    except OSError:
        return
    sizes, keep = {}, []
    for entry in folders:
        if not (upload_dir() / f'{entry.name}.zip').is_file():
            shutil.rmtree(entry.path, ignore_errors=True)
            continue
        size = 0
        for base, _, names in os.walk(entry.path):
            for name in names:
                try:
                    size += os.lstat(os.path.join(base, name)).st_size
                except OSError:
                    pass
        sizes[entry.path] = size
        keep.append((entry.stat().st_mtime, entry.path))
    keep.sort()
    total = sum(sizes.values())
    while keep and total > EXTRACT_MAX_TOTAL_BYTES:
        total -= sizes[keep[0][1]]
        shutil.rmtree(keep.pop(0)[1], ignore_errors=True)


def describe_extracted(folder):
    """(file count, bytes) of an extracted folder."""
    count = size = 0
    for base, _, names in os.walk(folder):
        for name in names:
            try:
                size += os.lstat(os.path.join(base, name)).st_size
                count += 1
            except OSError:
                pass
    return count, size


def zip_note(folder):
    """The line pasted in place of a zip's own path: where its files are and what to do with them."""
    count, size = describe_extracted(folder)
    return (f'(A zip archive was attached and extracted to the temporary folder {shlex.quote(str(folder))} '
            f'with {count} file{"s" if count != 1 else ""}, {size} bytes. Read the files in that folder.)')


def store_upload(data, filename=''):
    """Persist validated attachment bytes under a server-chosen name."""
    kind = 'file' if filename else 'image'
    if not data:
        return None, f'empty {kind}'
    if len(data) > MAX_UPLOAD_BYTES:
        return None, f'{kind} too large'
    ext = document_extension(data, filename) if filename else image_extension(data)
    if not ext:
        return None, f'unsupported {kind} type'
    directory = upload_dir()
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    prune_uploads()
    image_id = f'{secrets.token_hex(16)}.{ext}'
    path = directory / image_id
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    if ext == 'zip':
        # Best effort: a zip we cannot unpack safely is still attached as the plain file it always was.
        try:
            extract_dir().mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(extract_dir(), 0o700)
            try:
                extract_zip(data, extract_dir() / image_id[:-len('.zip')])
            finally:
                prune_extracted()
        except (OSError, ValueError, RuntimeError, EOFError, zlib.error, zipfile.BadZipFile):
            pass
    return image_id, None


def live_pane_meta(pane, pid, sock=None):
    return next((row for row in live_panes(sock).values() if row['pane'] == pane and row['pid'] == str(pid)), None)


def paste_settle_seconds(text):
    """Short pastes settle in PASTE_SETTLE_SECONDS; larger pastes get extra time for the TUI to drain the PTY."""
    extra = max(0, len(text) - 8000) / 100000
    return min(PASTE_SETTLE_MAX_SECONDS, PASTE_SETTLE_SECONDS + extra)


def paste_to_pane(pane, content, sock=None):
    """Bracketed-paste content into a pane through a throwaway tmux buffer."""
    buf = f'tmux-attn-{os.getpid()}-{time.time_ns()}'
    subprocess.run(
        ['tmux'] + (['-S', sock] if sock else []) + ['load-buffer', '-b', buf, '-'],
        input=content.encode(), capture_output=True, timeout=10, check=True,
    )
    try:
        tmux('paste-buffer', '-b', buf, '-t', pane, '-p', '-d', sock=sock)
    except BaseException:
        tmux('delete-buffer', '-b', buf, check=False, sock=sock)
        raise


def has_control_chars(text, allowed=''):
    """ESC would end a bracketed paste early and reach the TUI as keys; a lone surrogate cannot be pasted at all."""
    return any(unicodedata.category(c) in ('Cc', 'Cs') and c not in allowed for c in text)


def send_to_pane(pane, pid, text, submit=True, sock=None, images=(), files=()):
    """Paste text and uploaded attachment paths after verifying pane_pid. Returns None on success.

    Each image goes in as its own paste of its bare absolute path, separated by a space:
    Claude Code and Codex turn that into an attachment, Pi keeps the path as text.
    Document paths remain text for the agent's file-reading tools.
    """
    text = str(text)
    if not text.strip() and not images and not files:
        return 'empty message'
    if len(text) > MAX_SEND_CHARS:
        return f'message too long (max {MAX_SEND_CHARS} characters)'
    if has_control_chars(text, '\n\r\t'):
        return 'message contains control characters'
    paths = []
    for image_id in images:
        path = upload_path(image_id)
        if not path:
            return 'image not found'
        paths.append(str(path))
    for file_id in files:
        path = upload_path(file_id)
        if not path:
            return 'file not found'
        folder = extracted_folder(file_id)
        paths.append(zip_note(folder) if folder else shlex.quote(str(path)))
    if not live_pane_meta(pane, pid, sock):
        return 'pane not found or pid mismatch'
    # Verify again at paste time — pane ids are reused.
    actual = tmux('display-message', '-p', '-t', pane, '#{pane_pid}', check=False, sock=sock)
    if actual != str(pid):
        return 'pane pid changed'
    try:
        pasted = False
        if text.strip():
            content = text.strip() if is_new_session_command(text, images, files) else text
            paste_to_pane(pane, content, sock)
            pasted = True
        for path in paths:
            if pasted:
                tmux('send-keys', '-t', pane, 'Space', sock=sock)
            paste_to_pane(pane, path, sock)
            pasted = True
        if submit:
            time.sleep(paste_settle_seconds(text))
            tmux('send-keys', '-t', pane, 'Enter', sock=sock)
    except (RuntimeError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        return f'paste failed: {exc}'
    return None


# Typing one of these in an agent CLI discards its conversation and starts a fresh one.
NEW_SESSION_COMMANDS = frozenset({'/new', '/clear', '/reset'})


def is_new_session_command(text, images=(), files=()):
    return not images and not files and str(text).strip().lower() in NEW_SESSION_COMMANDS


def reset_pane_conversation(sock, pane, pid):
    """Forget the cached conversation of a pane whose agent session was just replaced.

    Not every CLI tells us (Claude Code's SessionStart source=clear is the exception), and the old
    transcript would otherwise keep feeding the card. The ended transcript is remembered in
    reset_path and ignored until a hook reports it again, which means the session did continue.
    A working or waiting agent did not take the command, so its pane is left alone.
    """
    with closing(db()) as con:
        row = con.execute('SELECT * FROM panes WHERE socket=? AND pane=? AND pid=?', (sock, pane, pid)).fetchone()
        if not row or row['state'] in ('RUNNING', 'WAIT'):
            return False
        item = dict(row) | (live_panes(sock).get((pane, pid)) or {})
        ended = resolve_transcript_path(con, item, item)
        revision = record(con, sock, pane, pid, row['agent'], 'IDLE', 'New session; no work yet',
                          event_key=row['event_key'] or '', replace_identity=True)
        with con:
            if row['agent'] == 'codex':
                con.execute('DELETE FROM codex_sessions WHERE socket=? AND pane=? AND pid=?', (sock, pane, pid))
            con.execute('DELETE FROM session_meta_panes WHERE socket=? AND pane=? AND pid=?', (sock, pane, pid))
            return bool(con.execute(
                """UPDATE panes SET preview_users='[]',preview_agent='',preview_mtime=0,preview_revision=0,
                   handoff_response='',handoff_revision=0,session_id='',reset_path=?
                   WHERE socket=? AND pane=? AND pid=? AND revision=?""",
                (ended or row['reset_path'] or '', sock, pane, pid, revision)).rowcount)


SESSION_META_TITLE_CHARS = 80
SESSION_META_MAX_TAGS = 5
SESSION_META_TAG_CHARS = 24
SESSION_META_TTL_S = 90 * 86400
SESSION_META_MAX_ROWS = 2000
SESSION_META_KNOWN_TAGS_LIMIT = 100
SESSION_META_TOUCH_INTERVAL_S = 3600
SESSION_META_FRESH_WAIT_S = 1.5
SESSION_KEY_RE = re.compile(r'^[a-z0-9_-]{1,24}:[0-9a-f]{24}\Z')
_UUID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z', re.I)
_TRAILING_UUID_RE = re.compile(r'([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\Z', re.I)


def sanitize_session_key(value):
    return value if isinstance(value, str) and SESSION_KEY_RE.match(value) else ''


def sanitize_custom_title(value):
    if not isinstance(value, str):
        return ''
    return clean(value, SESSION_META_TITLE_CHARS).strip()


def _normalize_one_tag(value):
    if not isinstance(value, str):
        return ''
    text = re.sub(r'\s+', ' ', clean(value, SESSION_META_TAG_CHARS * 2)).strip()
    text = text.lstrip('#').strip()
    return text[:SESSION_META_TAG_CHARS].strip()


def sanitize_session_tags(value, limit=SESSION_META_MAX_TAGS):
    if not isinstance(value, list):
        return []
    result, seen = [], set()
    for raw in value:
        tag = _normalize_one_tag(raw)
        if not tag:
            continue
        key = tag.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(tag)
        if len(result) >= limit:
            break
    return result


def sanitize_known_tags(value, limit=SESSION_META_KNOWN_TAGS_LIMIT):
    return sanitize_session_tags(value, limit=limit)


def merge_known_tags(tag_lists, limit=SESSION_META_KNOWN_TAGS_LIMIT):
    merged, seen = [], set()
    for items_list in tag_lists:
        if not isinstance(items_list, list):
            continue
        for raw in items_list:
            tag = _normalize_one_tag(raw)
            if not tag:
                continue
            key = tag.casefold()
            if key in seen:
                continue
            seen.add(key)
            merged.append(tag)
            if len(merged) >= limit:
                return merged
    return merged


def validate_session_meta_input(payload):
    """Strictly validate user-submitted custom_title and tags for /api/session-meta."""
    raw_title = payload.get('custom_title', '')
    if raw_title is None:
        raw_title = ''
    if not isinstance(raw_title, str):
        return '', [], 'custom_title must be a string'
    title_clean = ''.join(c for c in raw_title if c.isprintable()).strip()
    if len(title_clean) > SESSION_META_TITLE_CHARS:
        return '', [], f'custom_title must be at most {SESSION_META_TITLE_CHARS} characters'
    raw_tags = payload.get('tags', [])
    if raw_tags is None:
        raw_tags = []
    if not isinstance(raw_tags, list):
        return '', [], 'tags must be a list of strings'
    tags, seen = [], set()
    for entry in raw_tags:
        if not isinstance(entry, str):
            return '', [], 'each tag must be a string'
        text = re.sub(r'\s+', ' ', ''.join(c for c in entry if c.isprintable())).strip().lstrip('#').strip()
        if not text:
            continue
        if len(text) > SESSION_META_TAG_CHARS:
            return '', [], f'each tag must be at most {SESSION_META_TAG_CHARS} characters'
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        tags.append(text)
        if len(tags) > SESSION_META_MAX_TAGS:
            return '', [], f'at most {SESSION_META_MAX_TAGS} tags are allowed'
    return title_clean, tags, ''


def _decode_stored_tags(raw):
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    return sanitize_session_tags(parsed)


def _uuid_stem_from_path(path):
    if not path:
        return ''
    stem = Path(path).stem
    return stem.lower() if _UUID_RE.match(stem) else ''


def _agy_conversation_id_from_path(path):
    if not path:
        return ''
    parts = Path(path).parts
    if (len(parts) >= 4 and parts[-3:-1] == ('.system_generated', 'logs')
            and parts[-1] in ('transcript.jsonl', 'transcript_full.jsonl')):
        return parts[-4].strip()
    return ''


def _codex_thread_id_from_path(path):
    if not path:
        return ''
    match = _TRAILING_UUID_RE.search(Path(path).stem)
    return match.group(1).lower() if match else ''


def canonical_session_key(con, row):
    """Derive a stable, privacy-safe key for a bound conversation so metadata survives resume."""
    agent = clean(row.get('agent') or '', 24).lower()
    if not agent:
        return ''
    reset_path = row.get('reset_path') or ''
    raw_tpath = row.get('transcript_path') or ''
    tpath = '' if (raw_tpath and raw_tpath == reset_path) else raw_tpath
    sid = clean(row.get('session_id') or '', 200).strip()
    event_key = clean(row.get('event_key') or '', 240).strip()
    raw_id = ''
    if agent == 'codex':
        mapping = con.execute(
            'SELECT thread_id FROM codex_sessions WHERE socket=? AND pane=? AND pid=?',
            (row.get('socket') or '', row.get('pane') or '', row.get('pid') or ''),
        ).fetchone() if con is not None else None
        if mapping and mapping['thread_id']:
            raw_id = str(mapping['thread_id']).strip().lower()
        elif sid:
            raw_id = sid.lower() if _UUID_RE.match(sid) else sid
        elif tpath:
            raw_id = _codex_thread_id_from_path(tpath) or os.path.normpath(tpath)
    elif agent == 'agy':
        t_id = _agy_conversation_id_from_path(tpath) if tpath else ''
        if t_id:
            raw_id = t_id
        elif sid:
            raw_id = sid
        elif event_key:
            conv = event_key.partition(':')[0].strip()
            if conv:
                raw_id = conv
        elif tpath:
            raw_id = os.path.normpath(tpath)
    elif agent == 'opencode':
        raw_id = sid or event_key
    elif agent == 'grok':
        raw_id = sid or event_key.partition('/')[0].strip()
    elif agent == 'claude':
        t_id = _uuid_stem_from_path(tpath) if tpath else ''
        if t_id:
            raw_id = t_id
        elif sid:
            raw_id = sid.lower() if _UUID_RE.match(sid) else sid
        elif tpath:
            raw_id = os.path.normpath(tpath)
    elif agent == 'cursor':
        t_id = _uuid_stem_from_path(tpath) if tpath else ''
        if t_id:
            raw_id = t_id
        elif sid:
            raw_id = sid.lower() if _UUID_RE.match(sid) else sid
        elif tpath:
            raw_id = os.path.normpath(tpath)
    elif agent == 'pi':
        if tpath:
            raw_id = os.path.normpath(tpath)
        elif sid:
            raw_id = sid
    else:
        raw_id = sid or (os.path.normpath(tpath) if tpath else '')
    if not raw_id:
        return ''
    digest = hashlib.sha256(raw_id.encode('utf-8')).hexdigest()[:24]
    return f'{agent}:{digest}'


def attach_session_meta(con, sock, rows, now=None):
    """Attach saved custom_title/tags to live rows, promoting unbound pane metadata once a conversation binds."""
    if not rows:
        return rows
    if con is None:
        for row in rows:
            row.setdefault('session_key', '')
            row.setdefault('custom_title', '')
            row.setdefault('tags', [])
        return rows
    now = time.time() if now is None else float(now)
    pending_rows = {
        (r['pane'], r['pid']): (
            sanitize_custom_title(r['custom_title']),
            _decode_stored_tags(r['tags']),
            float(r['updated_at'] or 0),
        )
        for r in con.execute(
            'SELECT pane, pid, custom_title, tags, updated_at FROM session_meta_panes WHERE socket=?',
            (sock,),
        ).fetchall()
    }
    row_keys = []
    promotions = []
    for row in rows:
        skey = canonical_session_key(con, row)
        row_keys.append(skey)
        pending = pending_rows.get((row['pane'], row['pid']))
        if skey and pending:
            promotions.append((skey, row.get('agent') or '', row['pane'], row['pid'], pending))
    if promotions:
        with (nullcontext() if con.in_transaction else con):
            for skey, agent_name, pane, pid, pending in promotions:
                p_title, p_tags, p_updated = pending
                existing = con.execute(
                    'SELECT updated_at FROM session_meta WHERE session_key=?', (skey,)
                ).fetchone()
                if not existing or p_updated >= float(existing['updated_at'] or 0):
                    if p_title or p_tags:
                        con.execute(
                            '''INSERT INTO session_meta(session_key,agent,custom_title,tags,updated_at,last_seen_at)
                               VALUES(?,?,?,?,?,?) ON CONFLICT(session_key) DO UPDATE SET
                               agent=excluded.agent,custom_title=excluded.custom_title,
                               tags=excluded.tags,updated_at=excluded.updated_at,last_seen_at=excluded.last_seen_at''',
                            (skey, clean(agent_name, 24), p_title,
                             json.dumps(p_tags, ensure_ascii=False), p_updated, now),
                        )
                con.execute('DELETE FROM session_meta_panes WHERE socket=? AND pane=? AND pid=?',
                            (sock, pane, pid))
                pending_rows.pop((pane, pid), None)
    wanted = sorted({k for k in row_keys if k})
    saved = {}
    if wanted:
        placeholders = ','.join('?' for _ in wanted)
        for r in con.execute(
            f'SELECT session_key, custom_title, tags, last_seen_at FROM session_meta WHERE session_key IN ({placeholders})',
            wanted,
        ).fetchall():
            saved[r['session_key']] = (
                sanitize_custom_title(r['custom_title']),
                _decode_stored_tags(r['tags']),
                float(r['last_seen_at'] or 0),
            )
    to_touch = []
    for row, skey in zip(rows, row_keys):
        row['session_key'] = skey
        meta = saved.get(skey) if skey else None
        if meta is not None:
            m_title, m_tags, m_last_seen = meta
            row['custom_title'] = m_title
            row['tags'] = list(m_tags)
            if now - m_last_seen >= SESSION_META_TOUCH_INTERVAL_S:
                to_touch.append(skey)
        else:
            pending = pending_rows.get((row['pane'], row['pid']))
            if pending is not None:
                p_title, p_tags, _ = pending
                row['custom_title'] = p_title
                row['tags'] = list(p_tags)
            else:
                row['custom_title'] = ''
                row['tags'] = []
    if to_touch:
        unique_touch = sorted(set(to_touch))
        placeholders = ','.join('?' for _ in unique_touch)
        with (nullcontext() if con.in_transaction else con):
            con.execute(
                f'UPDATE session_meta SET last_seen_at=? WHERE session_key IN ({placeholders})',
                [now, *unique_touch],
            )
    return rows


def known_session_tags(con, limit=SESSION_META_KNOWN_TAGS_LIMIT):
    """Recently used tags across persisted conversations and pending panes for autocomplete."""
    if con is None:
        return []
    rows = con.execute(
        '''SELECT tags, updated_at FROM session_meta WHERE tags<>'[]'
           UNION ALL
           SELECT tags, updated_at FROM session_meta_panes WHERE tags<>'[]'
           ORDER BY updated_at DESC LIMIT 400'''
    ).fetchall()
    return merge_known_tags([_decode_stored_tags(r['tags']) for r in rows], limit=limit)


def prune_session_meta(now=None):
    """Retain session titles/tags for 90 days (capped at 2,000 rows) so resumed sessions recover them."""
    now = time.time() if now is None else float(now)
    cutoff = now - SESSION_META_TTL_S
    with closing(db()) as con, con:
        con.execute('DELETE FROM session_meta WHERE MAX(updated_at, last_seen_at) < ?', (cutoff,))
        con.execute(
            '''DELETE FROM session_meta WHERE session_key NOT IN (
                   SELECT session_key FROM session_meta
                   ORDER BY MAX(updated_at, last_seen_at) DESC LIMIT ?
               )''',
            (SESSION_META_MAX_ROWS,),
        )


RETRY_AGENTS = {'agy', 'claude', 'codex'}
RETRY_DEFAULT_LIMIT = 5
RETRY_WINDOW_SECONDS = 20 * 60
RETRY_OBSERVATION_MAX_AGE = 25
RETRY_IN_PROGRESS = {'native_retry', 'quota_wait', 'scheduled', 'sending'}


def retry_delay(attempt, uniform=random.uniform):
    """A capped exponential window with jitter in its upper half."""
    ceiling = min(120, 10 * 2 ** min(attempt, 4))
    return uniform(ceiling / 2, ceiling)


def retry_timestamp(value):
    if type(value) in (int, float) and 0 < value < 10 ** 12 and math.isfinite(value):
        return value
    return None


def retry_after_timestamp(value, now):
    """Only parse Retry-After exposed by the provider, in seconds or as an HTTP date."""
    raw = str(value or '').strip()
    if re.fullmatch(r'\d{1,12}', raw):
        return retry_timestamp(now + int(raw))
    try:
        date = parsedate_to_datetime(raw)
        return retry_timestamp(date.timestamp()) if date.tzinfo else None
    except (OverflowError, ValueError, TypeError):
        return None


def retry_limits():
    """Optional host defaults for newly observed sessions."""
    path = Path.home() / '.config/tmux-attn/retry.json'
    try:
        settings = json.loads(path.read_text())
    except (OSError, ValueError):
        return RETRY_DEFAULT_LIMIT, RETRY_WINDOW_SECONDS
    if not isinstance(settings, dict):
        return RETRY_DEFAULT_LIMIT, RETRY_WINDOW_SECONDS
    attempts = settings.get('max_attempts')
    seconds = settings.get('window_seconds')
    return (
        attempts if type(attempts) is int and 1 <= attempts <= 20 else RETRY_DEFAULT_LIMIT,
        seconds if type(seconds) is int and 60 <= seconds <= 4 * 3600 else RETRY_WINDOW_SECONDS,
    )


def retry_row(con, key, table='agent_retries'):
    row = con.execute(f'SELECT data,revision,seen FROM {table} WHERE socket=? AND pane=? AND pid=?', key).fetchone()
    return (json.loads(row['data']), row['revision'], row['seen']) if row else ({}, 0, 0)


def save_retry_row(con, key, data, previous, now, table='agent_retries'):
    old, revision, seen = previous
    if data == old and now - seen < 8:
        return revision
    next_revision = revision + (data != old)
    with con:
        if not revision:
            changed = con.execute(f'INSERT OR IGNORE INTO {table} VALUES(?,?,?,?,?,?)',
                                  (*key, json.dumps(data), next_revision, now))
        else:
            changed = con.execute(f'''UPDATE {table} SET data=?,revision=?,seen=?
                WHERE socket=? AND pane=? AND pid=? AND revision=?''',
                (json.dumps(data), next_revision, now, *key, revision))
    return next_revision if changed.rowcount else 0


def agent_retry_hook(con, sock, pane, pid):
    data, _, seen = retry_row(con, (sock, pane, pid), 'agent_retry_hooks')
    return {**data, 'seen_at': seen} if data else {}


def remember_claude_retry_hook(con, key, event, data):
    if data.get('agent_id') or event not in (
        'SessionStart', 'UserPromptSubmit', 'StopFailure', 'Stop', 'SessionEnd',
        'PermissionRequest', 'Elicitation',
    ):
        return
    session = clean(data.get('session_id') or '', 180)
    if not session:
        return
    previous = retry_row(con, key, 'agent_retry_hooks')
    old = previous[0] if previous[0].get('session_id') == session else {}
    hook = {
        'session_id': session,
        'transcript_path': clean(data.get('transcript_path') or old.get('transcript_path') or '', 800),
        'turn_id': old.get('turn_id') or str(time.time_ns()),
        'task_id': old.get('task_id') or str(time.time_ns()),
    }
    if event == 'Stop':
        hook['prompt_id'] = clean(data.get('prompt_id') or '', 80)
    if event == 'UserPromptSubmit':
        hook.update(phase='working', turn_id=str(time.time_ns()))
        prompt = hook_user_text(data).strip().casefold()
        if prompt and prompt not in ('continue', 'continue.', '繼續', '继续'):
            hook['task_id'] = hook['turn_id']
    elif event == 'StopFailure':
        error = data.get('error')
        message = clean(data.get('last_assistant_message') or '', 500)
        details = clean(data.get('error_details') or '', 600)
        quota = bool(re.search(r'\b(?:usage limit|out of (?:extra )?usage|resets? (?:at|in)|quota exceeded)\b',
                               f'{message} {details}', re.I))
        overloaded = bool(re.search(r'\b(?:502|503|504|529|overloaded_error)\b', details, re.I)
                          or re.match(r'API Error:\s*(?:502|503|504|529)\b', message, re.I))
        temporary = not quota and (error == 'rate_limit' or (error == 'server_error' and overloaded))
        reason = ('等待 Claude 配額重置' if quota else 'Claude API 暫時無法使用' if temporary
                  else 'Claude Code 因 API 錯誤停止')
        hook.update(phase='quota_wait' if quota else 'failed', can_retry=temporary, reason=reason,
                    failure_id=f"{hook['turn_id']}:{clean(error or 'unknown', 60)}", screen_error=message)
        headers = data.get('headers')
        if isinstance(data.get('error_details'), dict):
            headers = data['error_details'].get('headers', headers)
        if temporary and isinstance(headers, dict):
            header = next((value for name, value in headers.items() if name.lower() == 'retry-after'), None)
            hook['retry_at'] = retry_after_timestamp(header, time.time())
        if hook['failure_id'] == old.get('failure_id') and old.get('retry_at'):
            hook['retry_at'] = old['retry_at']
    elif event in ('PermissionRequest', 'Elicitation'):
        hook['phase'] = 'blocked'
    else:
        hook['phase'] = 'idle' if event != 'SessionEnd' else 'unknown'
    save_retry_row(con, key, hook, previous, time.time(), 'agent_retry_hooks')


def retry_public(data, revision, seen=None, now=None):
    phase = data['phase']
    fresh = seen is None or (time.time() if now is None else now) - seen <= RETRY_OBSERVATION_MAX_AGE
    return dict(
        enabled=data['enabled'], phase=phase if fresh else 'idle',
        attempts=data['sent'], max_attempts=data['max_attempts'],
        next_at=data.get('next_at') if fresh else None, reason=data.get('reason', '') if fresh else '',
        can_enable=fresh and data['agent'] in RETRY_AGENTS,
        can_continue=fresh and data.get('can_continue', False),
        native_resume=fresh and data.get('native_resume', False), revision=revision,
    )


def retry_episode(data):
    return dict(data, started_at=None, reserved=0, sent=0, paused=False, manual=False,
                failure_id='', provider_retry_at=None, dispatched_at=None, draft_uncertain=False)


def next_retry_state(old, agent, cli_pid, observation, now, focused=False):
    session = observation.get('session_id')
    if not session:
        return old
    if (old.get('agent'), old.get('cli_pid'), old.get('session_id')) != (agent, cli_pid, session):
        attempts, seconds = retry_limits()
        old = retry_episode(dict(agent=agent, cli_pid=cli_pid, session_id=session, enabled=False,
                                 claims=[], task_id='', max_attempts=attempts, window_seconds=seconds))
    task_id = observation.get('task_id') or old['task_id']
    if old['task_id'] and task_id != old['task_id']:
        old = retry_episode(old)
    phase = observation['phase']
    data = dict(old, task_id=task_id, phase=phase, next_at=None, can_continue=False,
                native_resume=False, reason=observation.get('reason') or '')
    if observation.get('draft') == '' or (phase == 'working' and data.get('dispatched_at')):
        data['draft_uncertain'] = False
    if phase == 'idle':
        return dict(retry_episode(data), draft_uncertain=data['draft_uncertain'])
    if phase == 'quota_wait':
        return dict(data, next_at=retry_timestamp(observation.get('retry_at')),
                    native_resume=bool(observation.get('native_resume')), manual=False)
    if phase == 'unknown':
        return dict(data, phase='paused' if data['enabled'] and old.get('phase') in ('scheduled', 'sending', 'paused')
                    else 'idle', paused=data['paused'] or old.get('phase') in ('scheduled', 'sending'), manual=False)
    if phase != 'failed':
        return dict(data, manual=False)
    failure = observation.get('failure_id')
    if not failure or not observation.get('can_retry') or agent not in RETRY_AGENTS:
        return dict(data, phase='blocked', failure_id=failure or '', manual=False)
    if failure in data['claims']:
        awaiting_start = old.get('phase') == 'working' and now - (data.get('dispatched_at') or 0) < 12
        phase = 'working' if awaiting_start else 'blocked'
        reason = '續跑送出結果未確認，請檢查終端機' if phase == 'blocked' else ''
        return dict(data, phase=phase, reason=reason, failure_id=failure, manual=False)
    same_failure = old['failure_id'] == failure
    manual = same_failure and data['manual']
    started = data['started_at'] if data['started_at'] is not None else now
    deadline = started + data['window_seconds']
    retry_at = retry_timestamp(observation.get('retry_at')) or 0
    data.update(failure_id=failure, started_at=started, manual=manual, provider_retry_at=retry_at or None)
    if data['enabled'] and (data['reserved'] >= data['max_attempts'] or now >= deadline):
        return dict(data, phase='exhausted', manual=False)
    if not observation.get('ready'):
        if old.get('phase') == 'scheduled':
            data['paused'] = True
        return dict(data, phase='paused' if data['paused'] else 'available', manual=False)
    data['can_continue'] = data['reserved'] < data['max_attempts'] and retry_at <= now < deadline
    if manual and old.get('phase') == 'scheduled':
        return dict(data, phase='scheduled', next_at=max(old['next_at'], retry_at), can_continue=False)
    if not data['enabled']:
        return dict(data, phase='available')
    if focused and old.get('phase') == 'scheduled':
        data['paused'] = True
    if data['paused']:
        return dict(data, phase='paused')
    if focused:
        return dict(data, phase='available')
    if same_failure and old.get('phase') == 'scheduled':
        when = max(old['next_at'], retry_at)
    else:
        when = max(now + retry_delay(data['reserved']), retry_at)
    if when >= deadline:
        return dict(data, phase='exhausted', can_continue=False, manual=False)
    return dict(data, phase='scheduled', next_at=when)


@contextmanager
def retry_input_lock(pane, pid):
    """Serialize automatic and dashboard input across the watcher/web processes."""
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Bound lock files even when a long-running tmux server creates new panes.
    bucket = hashlib.sha256(f'{pane}/{pid}'.encode()).hexdigest()[0]
    with (STATE / f'agent-retry-input-{bucket}.lock').open('a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def retry_focused(sock, pane):
    clients = tmux('list-clients', '-F', '#{client_control_mode} #{pane_id}', sock=sock)
    return f'0 {pane}' in clients.splitlines()


def retry_target_ready(con, key, manual):
    sock, pane, pid = key
    meta = tmux('display-message', '-p', '-t', pane, '#{pane_pid} #{pane_in_mode} #{pane_dead}', sock=sock)
    if meta != f'{pid} 0 0' or (not manual and retry_focused(sock, pane)):
        return False
    row = con.execute('SELECT state FROM panes WHERE socket=? AND pane=? AND pid=?', key).fetchone()
    return bool(row and row['state'] != 'WAIT')


def retry_matches(observation, data, draft):
    return (observation.get('phase') == 'failed' and observation.get('can_retry')
            and observation.get('session_id') == data['session_id']
            and observation.get('failure_id') == data['failure_id']
            and observation.get('draft') == draft
            and (retry_timestamp(observation.get('retry_at')) or 0) <= time.time())


def observe_agent_retry(con, sock, pane, pid, agent, cli_pid, observation, refresh):
    """Run by the socket-local observer. Persist a claim before touching the TUI."""
    if agent not in RETRY_AGENTS or not observation.get('session_id'):
        return
    key = (sock, pane, pid)
    previous = retry_row(con, key)
    focused = (observation['phase'] == 'failed' and previous[0].get('enabled')
               and retry_focused(sock, pane))
    now = time.time()
    data = next_retry_state(previous[0], agent, cli_pid, observation, now, focused)
    revision = save_retry_row(con, key, data, previous, now)
    if not revision or data['phase'] != 'scheduled' or data['next_at'] > now:
        return
    with retry_input_lock(pane, pid) as acquired:
        if not acquired:
            return
        previous = retry_row(con, key)
        if previous[1] != revision:
            return
        try:
            fresh = refresh()
            safe = (retry_matches(fresh, data, '') and fresh.get('ready')
                    and retry_target_ready(con, key, data['manual']))
        except (OSError, RuntimeError, subprocess.SubprocessError):
            safe = False
        if not safe:
            save_retry_row(con, key, dict(data, phase='paused', paused=True, manual=False,
                                         next_at=None, can_continue=False), previous, time.time())
            return
        now = time.time()
        if now >= data['started_at'] + data['window_seconds']:
            save_retry_row(con, key, dict(data, phase='exhausted', manual=False, next_at=None,
                                         can_continue=False), previous, now)
            return
        claimed = dict(data, claims=(data['claims'] + [data['failure_id']])[-64:],
                       phase='sending', reserved=data['reserved'] + 1, can_continue=False,
                       next_at=None, draft_uncertain=True, dispatched_at=None)
        revision = save_retry_row(con, key, claimed, previous, now)
        if not revision:
            return
        try:
            paste_to_pane(pane, 'continue', sock)
            time.sleep(PASTE_SETTLE_SECONDS)
            safe = (retry_matches(refresh(), claimed, 'continue')
                    and retry_target_ready(con, key, data['manual'])
                    and time.time() < claimed['started_at'] + claimed['window_seconds'])
            if safe:
                tmux('send-keys', '-t', pane, 'Enter', sock=sock)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            safe = False
        result = dict(claimed, phase='working' if safe else 'blocked',
                      sent=claimed['sent'] + int(safe), manual=False, paused=not safe,
                      dispatched_at=time.time() if safe else None,
                      reason='' if safe else '續跑送出結果未確認，請檢查終端機')
        save_retry_row(con, key, result, (claimed, revision, now), time.time())


def pause_retry_for_manual_input(con, pane, pid):
    rows = con.execute('SELECT socket, data, revision, seen FROM agent_retries WHERE pane=? AND pid=?',
                       (pane, pid)).fetchall()
    for row in rows:
        data = json.loads(row['data'])
        if data.get('draft_uncertain'):
            return 'a previous continue may still be in the input field; check the terminal before sending'
        if data['phase'] == 'scheduled':
            save_retry_row(con, (row['socket'], pane, pid), dict(data, phase='paused', paused=True,
                           manual=False, next_at=None, can_continue=False),
                           (data, row['revision'], row['seen']), time.time())
    return None


# Questions an agent is waiting on (Codex request_user_input_async, Claude AskUserQuestion).
# The transcript supplies the wording; the pane's screen decides what is still answerable.

QUESTION_SCAN_BYTES = 64 * 1024 * 1024
QUESTION_MATCH_CHARS = 24
QUESTION_POLL_SECONDS = 0.1
QUESTION_WAIT_SECONDS = 2.5
CODEX_QUESTION_MARKERS = (b'request_user_input_async', b'send_user_message_question_reply',
                          b'"task_complete"', b'"turn_aborted"')
CODEX_REPLY_RE = re.compile(r'<send_user_message_question_reply>\s*(.*?)\s*</send_user_message_question_reply>', re.S)
# One writer at a time: a reply must not interleave with the keys an answer is sending.
PANE_INPUT_LOCK = threading.Lock()


def transcript_rows(path, wanted, limit=QUESTION_SCAN_BYTES):
    """JSON rows from the transcript tail whose raw line passes wanted(line); skips parsing the rest."""
    path = Path(path)
    size = path.stat().st_size
    with path.open('rb') as raw:
        if size > limit:
            raw.seek(size - limit)
            raw.readline()
        for line in raw:
            if wanted(line):
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    yield row


def codex_question_id(call_id, index):
    """Codex's own question identity, as echoed back in the answer envelope."""
    return json.dumps(['request_user_input_async', call_id, index], separators=(',', ':'))


def codex_pending_questions(path):
    """request_user_input_async questions in the current turn that have no delivered answer."""
    pending = {}
    for row in transcript_rows(path, lambda line: any(m in line for m in CODEX_QUESTION_MARKERS)):
        payload = row.get('payload') if isinstance(row.get('payload'), dict) else {}
        kind = payload.get('type')
        if kind in ('task_complete', 'turn_aborted'):
            # Codex drops unanswered async questions when the turn ends.
            pending.clear()
        elif kind == 'function_call' and payload.get('name') == 'request_user_input_async':
            try:
                questions = json.loads(payload.get('arguments') or '{}').get('questions') or []
            except (ValueError, AttributeError):
                continue
            call_id = str(payload.get('call_id') or '')
            for index, question in enumerate(questions if isinstance(questions, list) else []):
                title = str(question.get('title') or '').strip() if isinstance(question, dict) else ''
                if not call_id or not title:
                    continue
                options = question.get('options') if isinstance(question.get('options'), list) else []
                qid = codex_question_id(call_id, index)
                pending[qid] = {
                    'id': qid, 'group': qid, 'title': clip_preview(title, PREVIEW_CHARS_FULL), 'header': '',
                    'options': [{'label': clip_preview(str(o), 512), 'description': ''} for o in options[:32]],
                    'multi': False, 'free_text': True, '_title': title,
                }
        elif kind == 'message' and payload.get('role') == 'user':
            for match in CODEX_REPLY_RE.finditer(content_to_text(payload.get('content'))):
                try:
                    replies = json.loads(match.group(1))
                except ValueError:
                    continue
                for reply in replies if isinstance(replies, list) else []:
                    if isinstance(reply, dict):
                        pending.pop(str(reply.get('questionItemId') or ''), None)
    return list(pending.values())


def claude_pending_questions(path):
    """AskUserQuestion calls in a Claude transcript that have no tool_result yet, one entry per question."""
    pending = {}

    def wanted(line):
        return b'"AskUserQuestion"' in line or (b'"tool_result"' in line and any(key.encode() in line for key in pending))

    for row in transcript_rows(path, wanted):
        message = row.get('message') if isinstance(row.get('message'), dict) else {}
        for block in message.get('content') if isinstance(message.get('content'), list) else []:
            if not isinstance(block, dict):
                continue
            if block.get('type') == 'tool_result':
                pending.pop(str(block.get('tool_use_id') or ''), None)
            elif block.get('type') == 'tool_use' and block.get('name') == 'AskUserQuestion' and block.get('id'):
                questions = (block.get('input') or {}).get('questions') if isinstance(block.get('input'), dict) else None
                group = str(block['id'])
                entries = []
                for index, question in enumerate(questions if isinstance(questions, list) else []):
                    title = str(question.get('question') or '').strip() if isinstance(question, dict) else ''
                    options = [o for o in question.get('options') or [] if isinstance(o, dict)] if title else []
                    if not title or not options:
                        entries = []
                        break
                    multi = bool(question.get('multiSelect'))
                    # Options with a preview change the layout: digits only move the cursor, no free-text row.
                    previews = any(o.get('preview') for o in options)
                    entries.append({
                        'id': f'{group}:{index}', 'group': group, 'title': clip_preview(title, PREVIEW_CHARS_FULL),
                        'header': clean(question.get('header') or '', 40),
                        'options': [{'label': clip_preview(str(o.get('label') or ''), 512),
                                     'description': clip_preview(str(o.get('description') or ''), 512)} for o in options],
                        'multi': multi, 'free_text': not multi and not previews, '_title': title, '_previews': previews,
                    })
                if entries:
                    pending[group] = entries
    return [question for entries in pending.values() for question in entries]


def squash(text):
    # Drop whitespace and markdown marks so transcript text matches how a TUI wrapped and styled it.
    return re.sub(r'[\s`*]+', '', str(text or ''))


def keyed_questions(questions):
    """Give each question the shortest title prefix (at least QUESTION_MATCH_CHARS) that no other one starts with.

    Screens are matched on these keys; a question that cannot be told apart gets '' and is not answered from the web.
    """
    titles = [squash(q['_title']) for q in questions]
    keyed = []
    for i, (question, title) in enumerate(zip(questions, titles)):
        shared = max((len(os.path.commonprefix([title, other])) for j, other in enumerate(titles) if j != i), default=0)
        keyed.append(question | {'_key': title[:max(QUESTION_MATCH_CHARS, shared + 1)] if shared < len(title) else ''})
    return keyed


def pasted_into(before, after, text):
    """True once the pasted text shows up more often than before the paste (it may already be an option or title)."""
    text = squash(text)
    return any(after.count(part) > before.count(part) for part in (text[:QUESTION_MATCH_CHARS], text[-QUESTION_MATCH_CHARS:]))


def codex_queued_answers(screen):
    """Answers the TUI accepted but has not yet handed to the model ("↳ > question" rows)."""
    return [squash(line.split('↳ >', 1)[1]) for line in screen.splitlines() if line.lstrip().startswith('↳ >')]


def codex_visible_questions(questions, screen):
    # A queued row shows the title, cut with "…" when the terminal is narrow.
    queued = [text.removesuffix('…') for text in codex_queued_answers(screen)]
    return [q for q in questions if not any(text and squash(q['_title']).startswith(text) for text in queued)]


def codex_panel(screen):
    """(position, total, text) of Codex's expanded question panel, or None when it is not open."""
    lines = screen.rstrip('\n').split('\n')
    start = max((i + 1 for i, line in enumerate(lines) if line[:1] not in ('', ' ')), default=0)
    lines = lines[start:]
    if not any('enter submit' in line for line in [l for l in lines if l.strip()][-3:]):
        return None
    text = '\n'.join(lines)
    # The text returned starts at the question title.
    position = re.search(r'^\s*(\d+) of (\d+)\s*$', text, re.M)
    return (int(position[1]), int(position[2]), text[position.end():]) if position else (1, 1, text)


def codex_collapsed(screen):
    return bool(re.search(r'^\s*\?\s+\d+ questions?\s*$', screen, re.M)) and bool(re.search(r'^\s*⇧← to answer\s*$', screen, re.M))


class PaneKeys:
    """The few tmux operations an answer needs, kept apart so tests can drive a fake TUI."""

    def __init__(self, pane, sock=None):
        self.pane, self.sock = pane, sock

    def screen(self):
        return tmux('capture-pane', '-p', '-J', '-t', self.pane, check=False, sock=self.sock)

    def keys(self, *keys):
        tmux('send-keys', '-t', self.pane, *keys, sock=self.sock)

    def paste(self, text):
        paste_to_pane(self.pane, text, self.sock)

    def wait(self, ready, seconds=None):
        """Poll the screen until ready(screen) is truthy; returns the last screen and the result."""
        deadline = time.monotonic() + (QUESTION_WAIT_SECONDS if seconds is None else seconds)
        while True:
            screen = self.screen()
            result = ready(screen)
            if result or time.monotonic() >= deadline:
                return screen, result
            time.sleep(QUESTION_POLL_SECONDS)


def codex_close_panel(driver, screen):
    """Collapse the panel with ⇧→ (Esc would interrupt the turn); best effort, stops once a press changes nothing."""
    def state(s):
        # The narrow-terminal notice replaces the panel footer while it shows.
        return codex_panel(s), 'Expand terminal' in s

    for _ in range(40):
        before = state(screen)
        if before == (None, False):
            return
        driver.keys('S-Right')
        screen, moved = driver.wait(lambda s: state(s) != before)
        if not moved:
            return


def answer_codex_question(driver, question, option=None, text=None):
    """Open Codex's queued question panel, find the question, answer it, and confirm it left the panel."""
    def shows(screen):
        panel = codex_panel(screen)
        return bool(panel) and squash(panel[2]).startswith(question['_key'])

    def move(screen, key, step):
        # Wait for the new position itself: pressing again on a stale screen could overshoot the last question.
        target = codex_panel(screen)[0] + step
        driver.keys(key)
        return driver.wait(lambda s: (codex_panel(s) or (0,))[0] == target)

    if option is not None and option >= 9:
        return '選項超過 9 個，請在終端機回答'
    screen = driver.screen()
    if not codex_panel(screen):
        if not codex_collapsed(screen):
            return 'Codex 畫面上沒有待回答的問題（可能已回答或該輪已結束）'
        driver.keys('S-Left')
        screen, opened = driver.wait(codex_panel)
        if not opened:
            return '無法開啟 Codex 的問題面板'
    # Walk back to the first question, then forward. ⇧← past the last one would open a queued message instead.
    while codex_panel(screen)[0] > 1:
        screen, moved = move(screen, 'S-Right', -1)
        if not moved:
            codex_close_panel(driver, screen)
            return 'Codex 的問題面板沒有回應，已停止'
    while not shows(screen):
        panel = codex_panel(screen)
        if panel[0] >= panel[1]:
            codex_close_panel(driver, screen)
            return '找不到這個問題（可能已回答、略過或已失效）'
        screen, moved = move(screen, 'S-Left', 1)
        if not moved:
            codex_close_panel(driver, screen)
            return 'Codex 的問題面板沒有回應，已停止'
    if option is not None:
        driver.keys(str(option + 1))
    else:
        before = squash(codex_panel(screen)[2])
        driver.paste(text)
        screen, pasted = driver.wait(lambda s: shows(s) and pasted_into(before, squash(codex_panel(s)[2]), text))
        if not pasted:
            # Enter now would submit the preselected option instead of the text.
            codex_close_panel(driver, screen)
            return 'Codex 沒有顯示貼上的回答，已取消送出'
        driver.keys('Enter')
    screen, gone = driver.wait(lambda s: not shows(s) and 'Expand terminal' not in s)
    if not gone:
        flash = 'Expand terminal' in screen
        codex_close_panel(driver, screen)
        return ('終端機太小，Codex 未完整顯示選項而拒絕送出；請放大該 pane 後再試' if flash
                else 'Codex 沒有接受這個回答')
    codex_close_panel(driver, screen)
    return None


CLAUDE_TABS_RE = re.compile(r'^\s*(?:←\s+)?[☐☒]\s+\S')
CLAUDE_OPTION_RE = re.compile(r'^\s*(?:❯\s*)?(\d+)\.\s')


def claude_dialog(screen):
    """Claude's AskUserQuestion dialog at the bottom of the screen: a question tab or the review step."""
    lines = screen.rstrip('\n').split('\n')
    header = max((i for i, line in enumerate(lines) if CLAUDE_TABS_RE.match(line)), default=None)
    if header is None:
        return None
    body = lines[header + 1:]
    shown = [line.strip() for line in body if line.strip()]
    if not shown:
        return None
    footer = shown[-1]
    if footer.startswith('Enter to select') and footer.endswith('Esc to cancel'):
        question = []
        for line in body:
            if CLAUDE_OPTION_RE.match(line):
                break
            question.append(line)
        checked = {int(m[1]) - 1: m[2] != ' ' for m in
                   (re.match(r'^\s*(?:❯\s*)?(\d+)\.\s+\[(.)\]', line) for line in body) if m}
        cursor = next((int(m[1]) - 1 for m in (re.match(r'^\s*❯\s*(\d+)\.\s', line) for line in body) if m), None)
        return {'kind': 'question', 'title': squash('\n'.join(question)), 'body': '\n'.join(body),
                'footer': footer, 'checked': checked, 'cursor': cursor}
    if 'Ready to submit your answers?' in shown and any(re.match(r'^❯\s*1\.\s*Submit answers$', line) for line in shown):
        return {'kind': 'review', 'title': '', 'body': '\n'.join(body), 'footer': footer, 'checked': {}, 'cursor': None}
    return None


def claude_review(body):
    """[(question, answer)], squashed, from Claude's "Review your answers" step."""
    text = squash(body.split('Ready to submit your answers?')[0])
    return [tuple(item.partition('→')[::2]) for item in text.split('●')[1:]]


def answer_claude_questions(driver, questions, answers):
    """Answer one AskUserQuestion call tab by tab, confirming each step on screen; never sends Esc."""
    def on(screen, question):
        dialog = claude_dialog(screen)
        return bool(dialog) and dialog['kind'] == 'question' and dialog['title'].startswith(question['_key'])

    # Digits pick options; a two-digit number would arrive as two keys.
    if any(len(question['options']) > 8 for question in questions):
        return '選項太多，請在終端機回答'
    screen = driver.screen()
    if not claude_dialog(screen):
        return 'Claude 畫面上沒有開啟中的問題'
    # The dialog may sit on a later tab or the review step; ← moves back without losing answers.
    for _ in range(len(questions) + 1):
        before = claude_dialog(screen)
        if on(screen, questions[0]) or not before or (before['kind'] == 'question' and len(questions) == 1):
            break
        driver.keys('Left')
        screen, _ = driver.wait(lambda s: claude_dialog(s) not in (None, before))
    if not on(screen, questions[0]):
        return 'Claude 對話框顯示的不是這組問題'
    for question, answer in zip(questions, answers):
        if not on(screen, question):
            return 'Claude 對話框沒有切到預期的問題，已停止'
        before = claude_dialog(screen)
        if question['multi']:
            for index in range(len(question['options'])):
                if not on(screen, question):
                    return 'Claude 對話框沒有切到預期的問題，已停止'
                if claude_dialog(screen)['checked'].get(index, False) != (index in answer['options']):
                    driver.keys(str(index + 1))
                    screen, flipped = driver.wait(
                        lambda s, i=index: on(s, question) and claude_dialog(s)['checked'].get(i, False) == (i in answer['options']))
                    if not flipped:
                        return 'Claude 沒有切換這個選項，已停止'
            driver.keys('Tab')
        elif question['_previews']:
            driver.keys(str(answer['option'] + 1))
            screen, moved = driver.wait(lambda s: on(s, question) and claude_dialog(s)['cursor'] == answer['option'])
            if not moved:
                return 'Claude 沒有選到這個選項，已停止'
            driver.keys('Enter')
        elif answer.get('text') is None:
            driver.keys(str(answer['option'] + 1))
        else:
            driver.keys(str(len(question['options']) + 1))
            screen, focused = driver.wait(lambda s: on(s, question) and 'ctrl+g to edit in nano' in claude_dialog(s)['footer'])
            if not focused:
                return 'Claude 沒有進入自訂回答欄位，已停止'
            shown = squash(claude_dialog(screen)['body'])
            driver.paste(answer['text'])
            screen, typed = driver.wait(
                lambda s: on(s, question) and pasted_into(shown, squash(claude_dialog(s)['body']), answer['text']))
            if not typed:
                return 'Claude 沒有顯示貼上的回答，已停止'
            driver.keys('Enter')
        screen, _ = driver.wait(lambda s: claude_dialog(s) != before and not on(s, question))
    dialog = claude_dialog(screen)
    if dialog and dialog['kind'] == 'review':
        # "2" here would cancel the whole call, so confirm the summary before choosing "1. Submit answers".
        review = claude_review(dialog['body'])
        for question, answer in zip(questions, answers):
            labels = [question['options'][i]['label'] for i in answer.get('options') or [answer.get('option')] if i is not None]
            expected = squash(answer['text'] if answer.get('text') is not None else ', '.join(labels))
            if not any(title.startswith(question['_key']) and given == expected for title, given in review):
                return 'Claude 確認頁的答案與選擇不符，未送出'
        driver.keys('1')
        screen, _ = driver.wait(lambda s: claude_dialog(s) is None)
        dialog = claude_dialog(screen)
    if dialog:
        return 'Claude 沒有接受這組回答，對話框仍開著'
    return None


QUESTION_PARSERS = {'codex': codex_pending_questions, 'claude': claude_pending_questions}
MAX_ANSWER_CHARS = 2000


def pane_questions(con, row, meta, sock=None):
    """Answerable questions for a waiting Codex/Claude pane, with their internal matching fields."""
    parser = QUESTION_PARSERS.get(row.get('agent'))
    if row.get('state') != 'WAIT' or not parser:
        return []
    path = resolve_transcript_path(con, row, meta)
    if not path:
        return []
    try:
        questions = parser(path)
    except (OSError, ValueError):
        return []
    if questions and row['agent'] == 'codex':
        questions = codex_visible_questions(questions, PaneKeys(row['pane'], sock).screen())
    return keyed_questions(questions)


def public_question(question):
    return {key: value for key, value in question.items() if not key.startswith('_')}


def normalize_answer(question, answer):
    """One validated answer: exactly one of option, options (multi-select) or text. Returns (answer, error)."""
    if not isinstance(answer, dict) or answer.get('id') != question['id']:
        return None, 'answers do not match the questions'
    given = [key for key in ('option', 'options', 'text') if answer.get(key) is not None]
    if len(given) != 1:
        return None, 'each answer needs exactly one of option, options or text'
    count = len(question['options'])
    if given == ['option']:
        option = answer['option']
        if question['multi'] or type(option) is not int or not 0 <= option < count:
            return None, 'invalid option'
        return {'option': option}, None
    if given == ['options']:
        options = answer['options']
        if (not question['multi'] or not isinstance(options, list) or not options
                or not all(type(i) is int and 0 <= i < count for i in options) or len(set(options)) != len(options)):
            return None, 'invalid options'
        return {'options': sorted(options)}, None
    text = answer['text']
    if not question['free_text'] or not isinstance(text, str):
        return None, 'this question does not take a typed answer'
    # One line: a pasted newline reaches the TUI as Enter.
    text = ' '.join(text.split())
    if not text or len(text) > MAX_ANSWER_CHARS:
        return None, 'answer is empty or too long'
    if has_control_chars(text):
        return None, 'answer contains control characters'
    # The screen checks look for the answer with whitespace and markdown marks removed.
    if not squash(text):
        return None, 'answer is empty or too long'
    return {'text': text}, None


def answer_pane_questions(pane, pid, group, answers, sock=None):
    """Validate answers against the pane's pending questions, then drive its TUI. Returns None on success."""
    sock = sock or resolve_socket()
    meta = live_pane_meta(pane, pid, sock)
    if not meta:
        return 'pane not found or pid mismatch'
    with closing(db()) as con:
        row = con.execute('SELECT * FROM panes WHERE socket=? AND pane=? AND pid=?', (sock, pane, pid)).fetchone()
        if not row:
            return 'pane is not tracked'
        row = dict(row) | meta
        questions = [q for q in pane_questions(con, row, meta, sock) if q['group'] == group]
    if not questions:
        return '找不到這個問題（可能已回答或已失效）'
    if not isinstance(answers, list) or len(answers) != len(questions):
        return 'answers do not match the questions'
    if not all(q['_key'] for q in questions):
        return '有其他問題的開頭與這題相同，請在終端機回答'
    normalized = []
    for question, answer in zip(questions, answers):
        value, error = normalize_answer(question, answer)
        if error:
            return error
        normalized.append(value)
    if not PANE_INPUT_LOCK.acquire(timeout=QUESTION_WAIT_SECONDS * 4):
        return 'another answer is still being sent'
    try:
        # Verify again at key time — pane ids are reused.
        if tmux('display-message', '-p', '-t', pane, '#{pane_pid}', check=False, sock=sock) != str(pid):
            return 'pane pid changed'
        driver = PaneKeys(pane, sock)
        if row['agent'] == 'codex':
            return answer_codex_question(driver, questions[0], option=normalized[0].get('option'),
                                         text=normalized[0].get('text'))
        return answer_claude_questions(driver, questions, normalized)
    except (RuntimeError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        return f'tmux failed: {exc}'
    finally:
        PANE_INPUT_LOCK.release()


TMUX_SOCKET_BASES = (Path('/tmp'), Path('/private/tmp'))


def socket_is_dead(path):
    """True only when nothing can be listening there.

    A crashed server or a test run leaves its socket file behind, and asking tmux about it costs a
    process (~17 ms) to learn nothing; a connect() probe costs ~0.02 ms. Anything short of a definite
    refusal (busy, timed out, not ours) is not "dead": let tmux decide."""
    probe = socket_mod.socket(socket_mod.AF_UNIX, socket_mod.SOCK_STREAM)
    probe.settimeout(0.5)
    try:
        probe.connect(str(path))
    except (FileNotFoundError, ConnectionRefusedError):
        return True
    except OSError:
        return False
    finally:
        probe.close()
    return False


def hook_target(origin_pid=None):
    # Codex may construct a hook environment from an older shell snapshot.
    # Prefer the live process tree over TMUX_PANE (which can be stale).
    process = subprocess.run(['ps','-axo','pid=,ppid='],capture_output=True,text=True,timeout=3)
    parents = {}
    children = {}
    for line in process.stdout.splitlines():
        fields = line.split()
        if len(fields) == 2:
            pid, ppid = int(fields[0]), int(fields[1])
            parents[pid] = ppid
            children.setdefault(ppid, []).append(pid)
    ancestors = []
    pid = origin_pid if origin_pid is not None else os.getpid()
    while pid > 1 and pid not in ancestors:
        ancestors.append(pid)
        pid = parents.get(pid, 0)
    ancestor_set = set(ancestors)
    candidates = set()
    env_socket = os.environ.get('TMUX','').split(',')[0]
    if env_socket:
        candidates.add(str(Path(env_socket).resolve()))
    for base in TMUX_SOCKET_BASES:
        directory = base / f'tmux-{os.getuid()}'
        if directory.exists():
            for path in directory.iterdir():
                try:
                    if stat.S_ISSOCK(path.stat().st_mode):
                        candidates.add(str(path.resolve()))
                except OSError:
                    pass
    matches = []
    for candidate in candidates:
        if socket_is_dead(candidate):
            continue
        output = tmux('list-panes','-a','-F','#{pane_id} #{pane_pid}',check=False,sock=candidate)
        for line in output.splitlines():
            fields = line.split()
            if len(fields) != 2 or not fields[1].isdigit():
                continue
            pane_id, pane_pid = fields[0], int(fields[1])
            # Hook is under the pane shell (typical CLI).
            if pane_pid in ancestor_set:
                matches.append((ancestors.index(pane_pid), candidate, pane_id, str(pane_pid)))
                continue
            # Or hook was reparented but still descends from the pane tree.
            stack = [pane_pid]
            seen = set()
            while stack:
                current = stack.pop()
                if current in seen:
                    continue
                seen.add(current)
                if current in ancestor_set:
                    matches.append((len(seen), candidate, pane_id, str(pane_pid)))
                    break
                stack.extend(children.get(current, ()))
    if matches:
        _, sock, pane, pane_pid = min(matches)
        return sock, pane, pane_pid
    return None


def claude_sessions_dir(transcript):
    """Claude Code's registry of live sessions, one <pid>.json per process."""
    if transcript:
        candidate = Path(transcript).parent.parent.parent / 'sessions'
        if candidate.is_dir():
            return candidate
    return user_home() / '.claude' / 'sessions'


def claude_session_meta(sessions_dir, pid):
    try:
        data = json.loads((sessions_dir / f'{pid}.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get('pid') == pid else None


def claude_live_sessions(sessions_dir):
    entries = (claude_session_meta(sessions_dir, int(path.stem))
               for path in sessions_dir.glob('*.json') if path.stem.isdigit())
    return [entry for entry in entries if entry]


def claude_titled_job(sessions, title, parked):
    """The job a parked pane's title names; '' when it names none (the agents list, say).

    parkedJobId only records the job the CLI first moved to the background: switching in the agents
    view leaves it unchanged, but titles the terminal after the job now being watched.
    """
    names = {title, re.sub(r'^[^\w\s]+\s+', '', title)}
    named = {str(entry.get('jobId')) for entry in sessions
             if entry.get('kind') == 'bg' and not entry.get('unwatched') and entry.get('name') in names}
    if parked in named:
        return parked
    return named.pop() if len(named) == 1 else ''


def claude_hook_target(event, data):
    """(pane a Claude hook speaks for, or None; 'job', 'parked' for a CLI that left for one, or '').

    Background sessions descend from the Claude daemon, itself a child of whichever pane happened
    to start it, so their process tree says nothing about what is on screen. Only a pane parked on
    the job shows it.
    """
    sessions = claude_sessions_dir(data.get('transcript_path'))
    pid = os.environ.get('CLAUDE_PID', '')
    job_dir = os.environ.get('CLAUDE_JOB_DIR', '')
    own = (claude_session_meta(sessions, int(pid)) if pid.isdecimal() else None) or {}
    # A terminal CLI launched from a background job's shell inherits the job directory.
    if own.get('kind') != 'bg' and (own.get('kind') == 'interactive' or not job_dir):
        return hook_target(), 'parked' if own.get('parkedJobId') else ''
    # A stopped job leaves the registry before its SessionEnd hook runs; the directory still names it.
    job = str(own.get('jobId') or Path(job_dir).name)
    entries, fallback = claude_live_sessions(sessions), None
    for entry in entries:
        parked = entry.get('parkedJobId')
        target = hook_target(origin_pid=entry['pid']) if parked and job else None
        if not target:
            continue
        sock, pane, _ = target
        shown = claude_titled_job(entries, tmux('display-message', '-p', '-t', pane, '#{pane_title}',
                                                check=False, sock=sock), parked)
        if shown == job:
            return target, 'job'
        # No job named on screen: the one its card follows, else the one it left for.
        if not shown and not fallback:
            with closing(db()) as con:
                row = con.execute('SELECT session_id FROM panes WHERE socket=? AND pane=? AND pid=?', target).fetchone()
            followed = row['session_id'] if row else ''
            elsewhere = any(other.get('kind') == 'bg' and other.get('sessionId') == followed
                            and other.get('jobId') != job for other in entries)
            if followed == data.get('session_id') or (parked == job and not elsewhere):
                fallback = target
    return fallback, 'job'


def codex_transcript_meta(path):
    try:
        with Path(path).open() as source:
            header = json.loads(source.readline(1024*1024))
        return header.get('payload', {}) if header.get('type') == 'session_meta' else None
    except (OSError, ValueError, TypeError):
        return None


def codex_root_transcript(path, session_id):
    meta = codex_transcript_meta(path) if path else None
    source = meta.get('source') if meta else None
    return bool(meta and meta.get('id') == session_id and not (isinstance(source, dict) and 'subagent' in source))


def codex_child_hook(data):
    meta = codex_transcript_meta(data['transcript_path']) if data.get('transcript_path') else None
    source = meta.get('source') if meta else None
    return bool(meta and (meta.get('id') != data.get('session_id') or (isinstance(source, dict) and 'subagent' in source)))


def register_codex_session(con,sock,pane,pid,data):
    path = data.get('transcript_path') or ''
    if path and not codex_root_transcript(path, data['session_id']):
        path = ''
    if not path:
        try:
            database = codex_home() / 'state_5.sqlite'
        except (OSError, ValueError):
            database = None
        if database is not None and database.exists():
            try:
                with closing(sqlite3.connect(database.as_uri()+'?mode=ro',uri=True,timeout=1)) as source:
                    row = source.execute('SELECT rollout_path FROM threads WHERE id=?',(data['session_id'],)).fetchone()
                    if row and codex_root_transcript(row[0], data['session_id']): path = row[0]
            except sqlite3.Error:
                pass
    with con:
        con.execute("""INSERT INTO codex_sessions(socket,pane,pid,thread_id,rollout_path,origin)
            VALUES(?,?,?,?,?,'native') ON CONFLICT(socket,pane,pid) DO UPDATE SET
            cli_pid=CASE WHEN codex_sessions.thread_id=excluded.thread_id THEN codex_sessions.cli_pid ELSE 0 END,
            thread_id=excluded.thread_id,rollout_path=CASE
            WHEN excluded.rollout_path<>'' THEN excluded.rollout_path
            WHEN codex_sessions.thread_id=excluded.thread_id THEN codex_sessions.rollout_path
            ELSE '' END,origin='native' """,
            (sock,pane,pid,data['session_id'],path))


HINT_FIELDS = (('title', 'hint_title', 120), ('model', 'hint_model', 120), ('effort', 'hint_effort', 60))


def event_hints(agent, data):
    """Metadata the OpenCode TUI plugin or Antigravity hook knows."""
    if not isinstance(data, dict):
        return {}
    if agent == 'agy':
        raw_model = data.get('modelName')
        if not isinstance(raw_model, str) or not raw_model.strip():
            return {}
        model, effort = parse_agy_model_label(raw_model)
        if not model or model.lower() == 'auto':
            return {}
        hints = {'hint_model': clean(model, 120).strip()}
        if effort:
            hints['hint_effort'] = clean(effort, 60).strip()
        return hints
    if agent != 'opencode':
        return {}
    return {
        column: clean(data[source], limit).strip()
        for source, column, limit in HINT_FIELDS
        if isinstance(data.get(source), str)
    }


def remember_hints(con, sock, pane, pid, hints, session_key='', agent='opencode'):
    """Store live title/model hints without touching the pane's attention revision."""
    if not hints:
        return
    existing = con.execute('SELECT agent, event_key FROM panes WHERE socket=? AND pane=? AND pid=?', (sock, pane, pid)).fetchone()
    if not existing or existing['agent'] != agent:
        record(con, sock, pane, pid, agent, 'IDLE', 'Registered; no new work yet', event_key=session_key)
    elif session_key and existing['event_key'] and existing['event_key'] != session_key and agent == 'opencode':
        record(con, sock, pane, pid, agent, 'IDLE', 'Registered; no new work yet',
               event_key=session_key, replace_identity=True, clear_source=True)
    elif session_key and not existing['event_key']:
        with con:
            con.execute('UPDATE panes SET event_key=?, session_id=? WHERE socket=? AND pane=? AND pid=?',
                        (session_key, session_key, sock, pane, pid))
    elif session_key and agent == 'opencode':
        with con:
            con.execute("UPDATE panes SET session_id=? WHERE socket=? AND pane=? AND pid=? AND session_id<>?",
                        (session_key, sock, pane, pid, session_key))
    assignments = ','.join(f'{column}=?' for column in hints)
    with con:
        con.execute(f'UPDATE panes SET {assignments} WHERE socket=? AND pane=? AND pid=?',
                    (*hints.values(), sock, pane, pid))


def grok_hook_target(session_id):
    """Daemon hooks can be detached from the TUI. Route by the registered foreground client."""
    if not session_id:
        return None
    home = Path(os.environ.get('GROK_HOME') or Path.home() / '.grok').expanduser()
    try:
        sessions = json.loads((home / 'active_sessions.json').read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(sessions, list):
        return None
    rows = [s for s in sessions if isinstance(s, dict)]
    pids = [s.get('pid') for s in rows if s.get('session_id') == session_id]
    if len(pids) != 1 or type(pids[0]) is not int or pids[0] <= 1:
        return None
    pid = pids[0]
    if sum(s.get('pid') == pid for s in rows) != 1:
        return None
    result = subprocess.run(['ps', '-p', str(pid), '-o', 'pgid=,tpgid=,args='],
                            capture_output=True, text=True, timeout=3)
    fields = result.stdout.split()
    if (len(fields) < 3 or fields[0] != fields[1] or Path(fields[2]).name != 'grok'
            or any(arg.split('=')[0] in ('-p', '--single', '--prompt-file', '--prompt-json') for arg in fields[3:])
            or (len(fields) > 3 and fields[3] in ('agent', 'agent-host', 'ah'))):
        return None
    return hook_target(pid)


def grok_event(event, data):
    session_id = clean(data.get('sessionId') or data.get('session_id') or '', 200)
    prompt_id = clean(data.get('promptId') or '', 200)
    data = dict(data, tool_name=data.get('toolName') or data.get('tool_name') or '',
                notification_type=data.get('notificationType') or data.get('notification_type'),
                last_assistant_message=data.get('lastAssistantMessage') or data.get('last_assistant_message'))
    state = classify('grok', event, data)
    target = grok_hook_target(session_id) if state else None
    if not target:
        return
    with closing(db()) as con:
        con.execute('BEGIN IMMEDIATE')
        row = con.execute('SELECT * FROM panes WHERE socket=? AND pane=? AND pid=?', target).fetchone()
        old_key = row['event_key'] if row and row['agent'] == 'grok' else ''
        old_session, _, old_prompt = (old_key or '').partition('/')
        changed = bool(old_session and old_session != session_id)
        if row and row['agent'] == 'grok' and not changed:
            if event == 'SessionStart' and row['reason'] != 'Agent exited':
                return
            if event == 'SessionEnd':
                if row['state'] == 'IDLE' and row['needs_review']:
                    return
                if row['state'] in ('WAIT', 'RUNNING'):
                    state = ('IDLE', 'Agent exited; review current work', True)
            if event in ('Stop', 'StopFailure', 'StopCancelled') and old_prompt and prompt_id and prompt_id != old_prompt:
                return
        if not prompt_id and not changed and event != 'UserPromptSubmit':
            prompt_id = old_prompt
        revision = record(con, *target, 'grok', *state, event_key=session_id + '/' + prompt_id,
                          replace_identity=changed, clear_source=changed)
        if session_id:
            tpath = grok_transcript_path(session_id)
            if tpath:
                con.execute('UPDATE panes SET session_id=?, transcript_path=? WHERE socket=? AND pane=? AND pid=?',
                            (session_id, tpath, *target))
            else:
                con.execute('UPDATE panes SET session_id=? WHERE socket=? AND pane=? AND pid=?',
                            (session_id, *target))
        if event == 'UserPromptSubmit':
            remember_preview(con, *target, user=hook_user_text(data), expected_revision=revision)
        elif event in ('Stop', 'StopCancelled', 'StopFailure') and data['last_assistant_message']:
            remember_preview(con, *target, agent=data['last_assistant_message'], expected_revision=revision)


# Claude Code asks before any command it cannot parse reliably, in every permission mode, because
# it cannot rule out a removal there. That prompt is approved only for a command this small shell
# subset can prove read-only; anything it does not recognise stays with the user.
UNREADABLE_WARNING = 'readthiscommandthewaytheshellwill'  # compared with all whitespace removed
AUTO_APPROVED_REASON = 'Auto-approved read-only command'
DIALOG_WAIT_SECONDS = 1.0
DIALOG_POLL_SECONDS = 0.1
READ_ONLY_MAX_CHARS = 20000
READ_ONLY_MAX_DEPTH = 8
# No option of these writes a file or runs a program, so their arguments may be anything.
# `grep` is ugrep inside Claude Code; its wrapper hands --filter/--pager/--view/--save-config
# to the system grep, which rejects them.
ANY_ARG_COMMANDS = frozenset({'basename', 'cat', 'cd', 'cut', 'dirname', 'echo', 'egrep', 'fgrep',
                              'grep', 'head', 'ls', 'nl', 'pwd', 'tail', 'tr', 'true', 'wc'})
# Scalar names no shell treats specially (unlike PATH, path, IFS, ...).
SAFE_VARIABLES = frozenset('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ') | {
    'DIR', 'FILE', 'FILES', 'KEY', 'KEYS', 'ROOT', 'SRC', 'dir', 'file', 'files', 'key', 'keys',
    'name', 'root', 'src'}
FIND_VALUE_PRIMARIES = frozenset({'-iname', '-ipath', '-maxdepth', '-mindepth', '-mmin', '-mtime',
                                  '-name', '-newer', '-path', '-size', '-type'})
FIND_PRIMARIES = frozenset({'-a', '-empty', '-not', '-o', '-print', '-prune', '!'})
SED_PRINT_RE = re.compile(r'(?:\d+|\$)(?:,(?:\d+|\$))?p(?:;(?:\d+|\$)(?:,(?:\d+|\$))?p)*')
SHELL_REDIRECT_RE = re.compile(r'(?:[12]?>[ \t]*/dev/null|2>&1|1?>&2)(?=$|[ \t\n;|&)])')
SHELL_PLAIN_RE = re.compile(r'[A-Za-z0-9_./:=,@%+\-!^~*?]')
SHELL_NAME_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
SHELL_BRACED_RE = re.compile(r'\{(?:\(f\))?[A-Za-z_][A-Za-z0-9_]*\}')
# A bare `$name` or `$?` must visibly end there. zsh reads on otherwise: a non-ASCII letter joins
# the name, `[` subscripts it and `:F:expr:` is a modifier, and each of those can run commands.
SHELL_EXPANSION_END = frozenset({'', ' ', '\t', '\n', '"', "'", '/', ';', '|', '&', ')'})
SHELL_EXPANSION_END_PAIRS = frozenset({': ', ':"', '\\"'})


class _ShellWord:
    def __init__(self):
        self.text = ''        # literal characters; expansions contribute nothing
        self.plain = ''       # the leading unquoted characters
        self.quoted = False
        self.expands = False
        self.glob = False

    @property
    def literal(self):
        return not (self.expands or self.glob)


def _shell_expansion(command, i, word, quoted, depth):
    """Consume the `$...` at `i`; return the index after it."""
    following = command[i + 1:i + 2]
    if following == '(':
        if command[i + 2:i + 3] == '(':
            raise ValueError('arithmetic')
        word.expands = True
        return _shell_list(command, i + 2, ')', depth + 1)
    match = SHELL_BRACED_RE.match(command, i + 1) or SHELL_NAME_RE.match(command, i + 1)
    end = match.end() if match else i + 2 if following == '?' else None
    if end is None:
        literal = ('', '"', '|', ')', ' ', "'") if quoted else ('', ' ', '\n', ';', '|', ')')
        if following not in literal:
            raise ValueError('unsupported expansion')
        word.text += '$'
        return i + 1
    if command[i + 1:i + 2] == '{':  # `}` ends the name, so only `[` could still subscript it
        ended = command[end:end + 1] != '['
    else:
        ended = command[end:end + 1] in SHELL_EXPANSION_END or command[end:end + 2] in SHELL_EXPANSION_END_PAIRS
    if not ended:
        raise ValueError('the shell may read more into this expansion')
    word.expands = True
    return end


def _shell_double_quoted(command, i, word, depth):
    while i < len(command):
        char = command[i]
        if char == '"':
            return i + 1
        if char == '`':
            raise ValueError('backticks')
        if char == '\\' and command[i + 1:i + 2] in ('$', '`', '"', '\\'):
            word.text += command[i + 1]
            i += 2
        elif char == '$':
            i = _shell_expansion(command, i, word, True, depth)
        else:
            word.text += char
            i += 1
    raise ValueError('unterminated quote')


def _shell_word(command, i, depth):
    word = _ShellWord()
    while i < len(command) and command[i] not in ' \t\n;|&)<>':
        char = command[i]
        if char == "'":
            end = command.index("'", i + 1)
            word.text += command[i + 1:end]
            word.quoted = True
            i = end + 1
        elif char == '"':
            word.quoted = True
            i = _shell_double_quoted(command, i + 1, word, depth)
        elif char == '$':
            i = _shell_expansion(command, i, word, False, depth)
        elif SHELL_PLAIN_RE.match(char):
            word.text += char
            if not (word.quoted or word.expands):
                word.plain += char
            word.glob = word.glob or char in '*?^'
            i += 1
        else:
            raise ValueError('unsupported character')
    return word, i


def _shell_token(command, i, depth):
    """(kind, value, index after): kind is 'word', 'op', 'redirect' or 'end'."""
    while i < len(command) and command[i] in ' \t':
        i += 1
    if i >= len(command):
        return 'end', '', i
    redirect = SHELL_REDIRECT_RE.match(command, i)
    if redirect:
        return 'redirect', redirect[0], redirect.end()
    for operator in ('&&', '||', ';', '\n', '|', ')'):
        if command.startswith(operator, i):
            return 'op', operator, i + len(operator)
    if command[i] in '&<>':
        raise ValueError('background job or file redirection')
    word, end = _shell_word(command, i, depth)
    return 'word', word, end


def _require_read_only(words):
    """Raise unless this simple command cannot change anything."""
    first, args = words[0], words[1:]
    assignment = re.match(r'([A-Za-z_][A-Za-z0-9_]*)=', first.plain)
    if assignment:
        # Its value may be computed: substitutions inside it were already checked.
        if args or assignment[1] not in SAFE_VARIABLES:
            raise ValueError('assignment')
        return
    if first.quoted or not first.literal:
        raise ValueError('command name is not literal')
    name = first.text
    if name in ANY_ARG_COMMANDS:
        return
    # Below, one option can write or execute, so nothing may be decided at run time.
    if not all(arg.literal for arg in args):
        raise ValueError('argument is not literal')
    texts = [arg.text for arg in args]
    if name == 'sort':
        ok = all(not t.startswith('-') or re.fullmatch(r'-(?:[bdfghinrsuVM]+|k[0-9.,bnr]*|t.?)', t)
                 for t in texts)
    elif name == 'uniq':
        ok = all(re.fullmatch(r'-[cdiu]+', t) for t in texts)
    elif name == 'sed':
        ok = (len(texts) >= 2 and texts[0] == '-n' and bool(SED_PRINT_RE.fullmatch(texts[1]))
              and not any(t.startswith('-') for t in texts[2:]))
    elif name == 'rg':
        ok = not any(t.startswith(('--pre', '--hostname-bin', '--search-zip'))
                     or re.match(r'-[^-]*z', t) for t in texts)
    elif name == 'find':
        ok, rest = True, iter(texts)
        for text in rest:
            if text in FIND_VALUE_PRIMARIES:
                next(rest, None)
            elif text.startswith('-') and text not in FIND_PRIMARIES:
                ok = False
    else:
        ok = False
    if not ok:
        raise ValueError('command or option not known to be read-only')


def _shell_list(command, i, closer, depth):
    """Check commands up to `closer` (None, ')' or 'done'); return the index after it."""
    if depth > READ_ONLY_MAX_DEPTH:
        raise ValueError('nested too deeply')
    words, finished = [], False  # `finished`: a loop just ended, only an operator may follow
    while True:
        kind, value, i = _shell_token(command, i, depth)
        if kind == 'word':
            if finished:
                raise ValueError('text after done')
            if not words and value.plain == value.text == 'for' and value.literal:
                i, finished = _shell_for(command, i, depth), True
            elif not words and closer == 'done' and value.plain == value.text == 'done':
                return i
            else:
                words.append(value)
            continue
        if kind == 'redirect':
            continue
        if words:
            _require_read_only(words)
            words = []
        finished = False
        if kind == 'end':
            if closer is None:
                return i
            raise ValueError('unterminated block')
        if value == ')':
            if closer != ')':
                raise ValueError('unexpected parenthesis')
            return i


def _shell_for(command, i, depth):
    """`for NAME in WORD...; do LIST done`, entered after `for`."""
    header = []
    while True:
        kind, value, i = _shell_token(command, i, depth)
        if kind != 'word':
            break
        header.append(value)
    if (len(header) < 2 or header[0].text not in SAFE_VARIABLES or not header[0].literal
            or header[1].text != 'in' or value not in (';', '\n')):
        raise ValueError('unsupported loop')
    kind, value, i = _shell_token(command, i, depth)
    while kind == 'op' and value == '\n':
        kind, value, i = _shell_token(command, i, depth)
    if kind != 'word' or value.quoted or value.expands or value.text != 'do':
        raise ValueError('loop without do')
    return _shell_list(command, i, 'done', depth + 1)


def is_read_only_command(command):
    """True only when every part of the command is known not to write, delete or run anything else."""
    if not isinstance(command, str) or not command.strip() or len(command) > READ_ONLY_MAX_CHARS:
        return False
    # A line continuation can join `$` to `(`, or a name to `[`, behind this parser's back.
    if has_control_chars(command, '\n\t') or '\\\n' in command:
        return False
    try:
        _shell_list(command, 0, None, 0)
    except ValueError:
        return False
    return True


def unreadable_command_dialog(screen, command):
    """True when the pane is asking about this command because Claude Code could not parse it.

    The dialog reads command, warning, question in that order. Requiring it keeps the same wording
    quoted earlier in the conversation from matching an ordinary prompt.
    """
    shown, wanted = (re.sub(r'[\s│]', '', text) for text in (screen, command))
    if UNREADABLE_WARNING in wanted:
        return False
    asked = max(shown.rfind(wanted[:40]), shown.rfind(wanted[-40:]))
    warning = shown.rfind(UNREADABLE_WARNING)
    return 0 <= asked < warning < shown.rfind('Doyouwanttoproceed?')


def approve_unreadable_read_only(agent, event, data, target):
    """Whether this hook call may answer "Yes" to Claude Code's could-not-parse prompt."""
    if agent != 'claude' or event != 'PermissionRequest' or data.get('tool_name') != 'Bash' or not target:
        return False
    command = (data.get('tool_input') or {}).get('command')
    if not is_read_only_command(command):
        return False
    sock, pane, _ = target
    deadline = time.monotonic() + DIALOG_WAIT_SECONDS
    while True:
        screen = str(tmux('capture-pane', '-p', '-t', pane, check=False, sock=sock) or '')
        if unreadable_command_dialog(screen, command):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(DIALOG_POLL_SECONDS)


def event_command(agent, event):
    # Hooks must never block or fail the agent's own work. The one thing they approve is
    # approve_unreadable_read_only().
    approved = False
    try:
        data = json.load(sys.stdin)
        # Grok also imports Claude and Cursor hooks. Only its native hooks own this session.
        if agent in ('claude', 'cursor') and os.environ.get('GROK_HOOK_EVENT') and os.environ.get('GROK_SESSION_ID'):
            print('{}')
            return
        if agent == 'grok':
            grok_event(event, data)
            print('{}')
            return
        # Cursor imports Claude hooks; retain the identity of the actual caller.
        if agent == 'claude' and (os.environ.get('CURSOR_VERSION') or data.get('cursor_version')):
            agent = 'cursor'
        if agent == 'agy' and isinstance(data, dict):
            if data.get('transcriptPath') and not data.get('transcript_path'):
                data['transcript_path'] = data['transcriptPath']
            if isinstance(data.get('toolCall'), dict):
                data.setdefault('tool_name', data['toolCall'].get('name') or '')
            if event == 'Stop' and not data.get('last_assistant_message') and data.get('transcript_path'):
                _, last_msg = read_transcript(data['transcript_path'], 'agy')
                if last_msg:
                    data['last_assistant_message'] = last_msg
        # Child transcripts share the parent's session_id/pane but have their own id.
        # Their completion/tool hooks must never replace the visible parent's state.
        if (agent == 'codex' and codex_child_hook(data)) or (agent == 'pi' and pi_child_hook(data)):
            print('{}')
            return
        hints = event_hints(agent, data)
        session_key = clean(data.get('session_id'), 200) if agent == 'opencode' else ''
        incoming_session_id = ''
        if isinstance(data, dict):
            if agent == 'agy':
                incoming_session_id = clean(data.get('conversationId') or data.get('session_id') or '', 200)
            elif agent == 'cursor':
                incoming_session_id = clean(data.get('conversation_id') or data.get('session_id') or '', 200)
            else:
                incoming_session_id = clean(data.get('session_id') or '', 200)
        agy_turn_key = ''
        if agent == 'agy' and isinstance(data, dict):
            conv_id = clean(data.get('conversationId') or '', 120)
            exec_num = data.get('executionNum')
            agy_turn_key = f'{conv_id}:{exec_num}' if conv_id and exec_num is not None else conv_id
        state = classify(agent, event, data)
        if agent == 'agy' and data.get('rootConversationId') not in (None, '', data.get('conversationId')):
            # A subagent shares the pane; only the root conversation owns the card.
            state, hints = None, {}
        # A side agent's SubagentStop changes no state, but carries the prompt suggestion.
        suggesting = agent == 'claude' and event == 'SubagentStop' and data.get('agent_type') == ''
        target, role = None, ''
        if state or hints or suggesting:
            if agent == 'claude':
                target, role = claude_hook_target(event, data)
            else:
                target = hook_target()
        if state and not target and agent == 'codex' and data.get('session_id'):
            with closing(db()) as con:
                mappings = con.execute('SELECT * FROM codex_sessions WHERE thread_id=?',(data['session_id'],)).fetchall()
                valid = []
                for mapping in mappings:
                    actual = tmux('display-message','-p','-t',mapping['pane'],'#{pane_id} #{pane_pid}',check=False,sock=mapping['socket'])
                    if actual == f"{mapping['pane']} {mapping['pid']}":
                        valid.append((mapping['socket'],mapping['pane'],mapping['pid']))
                if len(valid) == 1:
                    target = valid[0]
        if role == 'parked':
            # That CLI's own conversation is not on screen, so it must not become the card's. Its
            # "agent finished" note is about some job, and each job reports for itself.
            data = {key: value for key, value in data.items() if key not in ('transcript_path', 'session_id')}
            incoming_session_id = ''
            if data.get('notification_type') == 'agent_completed':
                state = None
        if state and not target and role != 'job' and os.environ.get('TMUX'):
            STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
            append_capped_log(STATE / 'hook-errors.log', f'{time.time():.0f} {agent}/{event}: no tmux pane in hook process ancestry; ignored stale environment\n')
        approved = approve_unreadable_read_only(agent, event, data, target)
        if approved and target:
            state = ('RUNNING', AUTO_APPROVED_REASON)
            STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
            append_capped_log(STATE / 'auto-approve.log',
                              f"{time.time():.0f} {target[1]} {json.dumps(data['tool_input']['command'], ensure_ascii=False)[:2000]}\n")
        if target:
            sock,pane,pid = target
            with closing(db()) as con:
                if agent == 'codex' and data.get('session_id'):
                    register_codex_session(con,sock,pane,pid,data)
                if agent == 'claude':
                    remember_claude_retry_hook(con, (sock, pane, pid), event, data)
                    remember_claude_suggestion(con, (sock, pane, pid), event, data)
                # Reattaching/restarting must not discard an unread completion.
                existing = con.execute('SELECT * FROM panes WHERE socket=? AND pane=? AND pid=?', (sock,pane,pid)).fetchone()
                session_changed = bool(session_key and existing and existing['event_key'] and existing['event_key'] != session_key)
                recorded_revision = None
                transcript = data.get('transcript_path') or ''
                is_start_event = event in ('SessionStart', 'session_start', 'sessionStart')
                clear_session = (agent == 'claude' and event in ('SessionStart', 'session_start')
                                 and data.get('source') == 'clear')
                existing_unread = bool(existing and is_unread(dict(existing)))
                reset_session = clear_session or bool(
                    is_start_event and existing and not existing_unread
                    and existing['state'] not in ('RUNNING', 'WAIT')
                    and ((transcript and clean(transcript, 500) != (existing['transcript_path'] or ''))
                         or existing['agent'] != agent
                         or existing['reason'] == 'Agent exited')
                )
                if event in ('SessionEnd','session_shutdown','sessionEnd') and existing:
                    if existing_unread:
                        # Keep an unread completed response after the agent exits.
                        state = None
                    if existing['state'] in ('RUNNING','WAIT'):
                        state = ('IDLE', 'Agent exited; review current work', True)
                if event == 'SessionEnd' and role == 'job':
                    # The job ended, not the pane's agent: only settle a turn it can no longer finish.
                    state = (('IDLE', 'Background job ended; review current work', True)
                             if existing and existing['state'] in ('RUNNING', 'WAIT') and data.get('reason') != 'clear'
                             and existing['session_id'] == incoming_session_id else None)
                if reset_session or not is_start_event or not existing:
                    if state:
                        recorded_revision = record(con, sock, pane, pid, agent, *state,
                                                   event_key=(data.get('generation_id','') if agent == 'cursor'
                                                              else session_key if agent == 'opencode'
                                                              else agy_turn_key if agent == 'agy'
                                                              else data.get('turn_id','')),
                                                   replace_identity=session_changed or reset_session,
                                                   clear_source=session_changed)
                user_text = hook_user_text(data) if event in (
                    'UserPromptSubmit', 'beforeSubmitPrompt', 'agent_start', 'PreInvocation',
                ) else ''
                agent_text = str(data.get('last_assistant_message') or '').strip() if event in (
                    'Stop', 'stop', 'agent_settled', 'StopFailure',
                ) else ''
                if reset_session and recorded_revision is not None:
                    # Starting a new conversation resets stale previews/tasks from the prior session.
                    with con:
                        # record() leaves the revision alone when the state did not change, so bump it here:
                        # a poll that read the row before the reset must not be able to write the old cache back.
                        con.execute('''UPDATE panes SET preview_users='[]',preview_agent='',preview_mtime=0,
                            preview_revision=0,handoff_response='',handoff_revision=0,reset_path='',
                            transcript_path=?,session_id=?,revision=revision+1
                            WHERE socket=? AND pane=? AND pid=? AND revision=?''',
                            (clean(transcript, 500), incoming_session_id, sock, pane, pid, recorded_revision))
                        con.execute('DELETE FROM session_meta_panes WHERE socket=? AND pane=? AND pid=?',
                                    (sock, pane, pid))
                elif user_text or agent_text or (transcript and not (is_start_event and existing_unread and (existing['transcript_path'] or ''))):
                    if not con.execute('SELECT 1 FROM panes WHERE socket=? AND pane=? AND pid=?', (sock, pane, pid)).fetchone():
                        record(con, sock, pane, pid, agent, 'IDLE', 'Registered; no new work yet')
                    remember_preview(
                        con, sock, pane, pid,
                        user=user_text or None,
                        agent=agent_text or None,
                        transcript_path=transcript or None,
                        expected_revision=recorded_revision,
                    )
                remember_hints(con, sock, pane, pid, hints, session_key, agent=agent)
                keep_unread_identity = bool(
                    is_start_event and existing_unread
                    and ((existing['transcript_path'] or '') or (existing['session_id'] or ''))
                )
                if incoming_session_id and not (reset_session and recorded_revision is not None) and not keep_unread_identity:
                    if not con.execute('SELECT 1 FROM panes WHERE socket=? AND pane=? AND pid=?', (sock, pane, pid)).fetchone():
                        record(con, sock, pane, pid, agent, 'IDLE', 'Registered; no new work yet')
                    with con:
                        con.execute(
                            'UPDATE panes SET session_id=? WHERE socket=? AND pane=? AND pid=? AND session_id<>?',
                            (incoming_session_id, sock, pane, pid, incoming_session_id),
                        )
    except Exception as exc:
        STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
        append_capped_log(STATE / 'hook-errors.log', f'{time.time():.0f} {agent}/{event}: {type(exc).__name__}: {exc}\n')
    # Cursor and Antigravity hooks require schema-valid decisions; never block agent work.
    if agent == 'cursor' and event in (
        'beforeShellExecution', 'beforeMCPExecution',
        'preToolUse', 'PreToolUse', 'beforeReadFile', 'beforeTabFileRead',
    ):
        print(json.dumps({'permission': 'allow'}))
    elif agent == 'agy' and event == 'PreToolUse':
        print(json.dumps({'decision': 'allow'}))
    elif agent == 'agy' and event == 'Stop':
        print(json.dumps({'decision': 'stop'}))
    elif approved:
        print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PermissionRequest',
                                                 'decision': {'behavior': 'allow'}}}))
    else:
        print('{}')


def tmux_index(value):
    """tmux's window/pane position as an int (base-index may be 0 or 1); None when unknown."""
    return int(value) if str(value).isdecimal() else None


def live_panes(sock=None):
    fmt = '#{pane_id}\t#{pane_pid}\t#{session_name}\t#{window_name}\t#{pane_current_path}\t#{?@tmux_attn_sidebar,1,0}\t#{window_id}\t#{pane_current_command}\t#{@tmux_attn_view_revision}\t#{window_index}\t#{pane_index}\t#{pane_title}'
    result = {}
    for line in tmux('list-panes', '-a', '-F', fmt, check=False, sock=sock).splitlines():
        parts = line.split('\t')
        if len(parts) >= 7 and parts[5] != '1':
            result[(parts[0], parts[1])] = dict(
                pane=parts[0], pid=parts[1], session=parts[2], window=clean(parts[3]),
                path=parts[4], window_id=parts[6], command=clean(parts[7] if len(parts) > 7 else ''),
                view_revision=parts[8] if len(parts) > 8 else '',
                window_index=tmux_index(parts[9] if len(parts) > 9 else ''),
                pane_index=tmux_index(parts[10] if len(parts) > 10 else ''),
                pane_title=clean('\t'.join(parts[11:])),
            )
    return result


SESSION_TITLE_CHARS = 80
# Agents write their session title into the tmux pane title: Claude Code as "<glyph> title",
# Codex as "title | project". Anything else here is a shell prompt or a default placeholder.
GENERIC_PANE_TITLES = {'claude code', 'claude', 'codex', 'opencode', 'grok', 'cursor', 'cursor agent', 'agent', 'pi', 'pi-bolt', 'pi-bin', 'pi-agent', 'π', 'agy', 'antigravity', 'antigravity cli', 'zsh', 'bash', 'fish', 'sh', 'tmux', 'new session'}
CLI_TITLE_COMMANDS = {'claude', 'claude-code', 'codex', 'agent', 'cursor', 'opencode',
                      'pi', 'pi-bolt', 'pi-bin', 'pi-agent', 'agy', 'antigravity', 'antigravity-cli', 'grok'}


def cli_launch_title(title):
    """Recognize a CLI invocation, without rejecting task titles mentioning flags."""
    try:
        argv = shlex.split(title)
    except ValueError:
        return False
    return bool(argv and Path(argv[0]).name.lower() in CLI_TITLE_COMMANDS
                and (len(argv) == 1 or argv[1].startswith('-')))


def grok_tui_command(command):
    # tmux may display the truncated basename of Grok's versioned agent-host binary.
    return command == 'grok' or bool(re.fullmatch(r'agent-host(?:-[\d.]+)?', command or ''))


def _local_hostname_titles():
    try:
        host = socket_mod.gethostname().strip().lower()
    except OSError:
        return set()
    if not host:
        return set()
    short = host.split('.', 1)[0]
    return {host, short} if short else {host}


def pane_session_title(raw, path='', command='', hint=''):
    hinted = clean(hint).strip()
    if hinted and hinted.lower() not in GENERIC_PANE_TITLES and not cli_launch_title(hinted):
        return hinted[:SESSION_TITLE_CHARS]
    title = clean(raw).strip()
    if grok_tui_command(command) and title.endswith(' - grok'):
        title = re.sub(r'^[\u2800-\u28ff]\s+-\s+.*?(?:\s+-\s+|$)', '', title.removesuffix(' - grok'))
    title = re.sub(r'^[^\w]+\s+', '', title)  # status glyph or spinner frame
    title = re.sub(r'^(?:pi(?:-bolt)?|π)\s+-\s+', '', title, flags=re.I).strip()
    project = Path(path).name if path else ''
    if project:
        for sep in (' | ', ' - '):
            if title.endswith(f'{sep}{project}'):
                title = title[:-len(project) - len(sep)].strip()
                break
    lowered = title.lower()
    if (not title or lowered in GENERIC_PANE_TITLES or lowered in _local_hostname_titles()
            or cli_launch_title(title)
            or lowered in {project.lower(), clean(command).lower()}
            or re.fullmatch(r'[\w.-]+@[\w.-]+', title)):
        return ''
    return title[:SESSION_TITLE_CHARS]


def items(con, sock, live, all_states=False, now=None):
    now = time.time() if now is None else now
    result, running = [], 0
    retry_rows = {
        (row['pane'], row['pid']): row for row in con.execute(
            'SELECT pane,pid,data,revision,seen FROM agent_retries WHERE socket=?', (sock,))
    }
    for row in con.execute('SELECT * FROM panes WHERE socket=?', (sock,)):
        meta = live.get((row['pane'], row['pid']))
        if not meta:
            continue
        item = dict(row) | meta
        retry = retry_rows.get((row['pane'], row['pid']))
        if retry:
            retry_data = json.loads(retry['data'])
            if retry_data['agent'] == row['agent']:
                item['retry'] = retry_public(retry_data, retry['revision'], retry['seen'], now)
                apply_retry_attention(item)
        running += item['state'] == 'RUNNING'
        reviewable = item['state'] == 'WAIT' or bool(item['needs_review'])
        item['unread'] = is_unread(item)
        item['reviewed'] = reviewable and not item['unread']
        pending = item['unread']
        snoozed = (not item.get('retry_attention_required')
                   and row['snoozed_revision'] == row['revision'] and row['snoozed_until'] > now)
        # Allow immediate continuation hooks to settle before showing completion.
        stable = not item['needs_review'] or now - row['updated'] >= 2
        item['pending'] = pending and not snoozed and stable
        if item['pending'] or all_states:
            result.append(item)
    attach_session_meta(con, sock, result, now=now)
    result.sort(key=lambda x: (0 if x['pending'] and x['state'] == 'WAIT' else 1 if x['pending'] else 2, -x['updated'], x['pane']))
    return result, running


def apply_retry_attention(item):
    retry = item['retry']
    phase = retry['phase']
    progressing = (phase in RETRY_IN_PROGRESS
                   and (phase != 'quota_wait' or retry['native_resume'] or retry['next_at']))
    if item['state'] != 'WAIT' and (progressing or (phase == 'working' and retry['attempts'])):
        item.update(state='RUNNING', needs_review=False)
    elif phase == 'exhausted' or (phase == 'blocked' and retry['enabled']):
        item.update(state='WAIT', needs_review=False, reason=retry['reason'], retry_attention_required=True)


def acknowledge(con, item, seconds=0):
    # Navigation serializes cursor changes and confirmation in one transaction.
    with (nullcontext() if con.in_transaction else con):
        if seconds:
            con.execute('UPDATE panes SET snoozed_revision=?,snoozed_until=? WHERE socket=? AND pane=? AND pid=? AND revision=?',
                        (item['revision'], time.time()+seconds, item['socket'], item['pane'], item['pid'], item['revision']))
        else:
            con.execute('UPDATE panes SET acknowledged=MAX(acknowledged,?) WHERE socket=? AND pane=? AND pid=?',
                        (item['revision'], item['socket'], item['pane'], item['pid']))


STATUS_GROUPS = [('wait','🙋'),('review','👀'),('running','🏃'),('idle','💤')]
STATUS_EMOJI = dict(STATUS_GROUPS) | {'shell': '💻'}
# Running by proxy: counts and navigation stay in 🏃, only the icon tells them apart.
BACKGROUND_WAIT_EMOJI = '⏳'
STATUS_ORDER = {key: index for index, (key, _) in enumerate(STATUS_GROUPS)}


def is_unread(row):
    if row.get('retry_attention_required'):
        return True
    reviewable = row['state'] == 'WAIT' or row.get('needs_review', row.get('unread', row.get('pending', False)))
    if not reviewable:
        return False
    revision = row.get('revision')
    if isinstance(revision, int) and revision > 0:
        return revision > (row.get('acknowledged') or 0)
    return bool(row.get('unread', row.get('pending', not row.get('reviewed', False))))


def attention_category(row):
    """One policy for counts, icons, lists and navigation; viewing keeps history."""
    if not row.get('tracked', True) or row['state'] == 'SHELL':
        return 'shell'
    if row['state'] == 'WAIT':
        return 'wait'
    if row['state'] == 'RUNNING':
        return 'running'
    return 'review' if is_unread(row) else 'idle'


def status_groups(rows):
    groups = {key:[] for key,_ in STATUS_GROUPS}
    for row in rows:
        category = attention_category(row)
        if category in groups:
            groups[category].append(row)
    for group in groups.values():
        # Keep stable navigation for working/waiting panes; review follows recency below.
        group.sort(key=lambda row:(row['session'],int(row['window_id'][1:]),int(row['pane'][1:])))
    groups['review'].sort(key=lambda row: (-float(row.get('updated') or 0), row['pane']))
    return groups


def status_text(groups, clickable=False):
    labels = []
    for index,(key,emoji) in enumerate(STATUS_GROUPS):
        count = len(groups[key])
        label = f'{emoji} {count}'
        if clickable:
            label = f'#[range=control|{index}]'+label+'#[norange]'
        labels.append(label)
    return ' · '.join(labels)


def cycle_category(con, sock, client, category):
    if category not in dict(STATUS_GROUPS) or not client:
        return
    # Serialize rapid clicks, keeping every client's four cursors separate.
    with con:
        con.execute('BEGIN IMMEDIATE')
        registered,_ = items(con,sock,live_panes(),True)
        group = status_groups(registered)[category]
        if not group:
            return
        cursor = con.execute('SELECT pane,pid FROM cycle_cursors WHERE socket=? AND client=? AND category=?',
                             (sock,client,category)).fetchone()
        identities = [(row['pane'],row['pid']) for row in group]
        previous = tuple(cursor) if cursor else None
        index = (identities.index(previous)+1)%len(group) if previous in identities else 0
        target = group[index]
        if jump_and_acknowledge(con,target,client):
            con.execute('''INSERT INTO cycle_cursors(socket,client,category,pane,pid) VALUES(?,?,?,?,?)
                ON CONFLICT(socket,client,category) DO UPDATE SET pane=excluded.pane,pid=excluded.pid''',
                (sock,client,category,target['pane'],target['pid']))


def window_badge(rows):
    categories = {attention_category(row) for row in rows}
    badge = next((emoji for key, emoji in STATUS_GROUPS if key in categories), '')
    # A window reads ⏳ only when every running agent in it is parked; real work keeps 🏃.
    if badge == STATUS_EMOJI['running'] and all(background_wait(row) for row in rows if attention_category(row) == 'running'):
        return BACKGROUND_WAIT_EMOJI
    return badge


def window_project_path(rows):
    badge = window_badge(rows)
    row = next((x for x in rows if window_badge([x]) == badge), None)
    if not row:
        return ''
    return row['path']


def load_project_aliases():
    path = Path.home()/'.config/tmux-attn/project-aliases.json'
    try:
        aliases = json.loads(path.read_text()).get('aliases', {})
        return {key: clean(value).strip() for key, value in aliases.items()
                if isinstance(key, str) and isinstance(value, str) and clean(value).strip()}
    except (OSError, ValueError, AttributeError):
        return {}


# tmux window labels stay compact; a web card title has room for much more.
WEB_LABEL_CHARS = 28


def project_labels(paths, aliases, limit=12):
    labels = {}
    for path in sorted(set(paths)):
        name = clean(Path(path).name)
        labels[path] = aliases.get(path) or aliases.get(name) or (name if len(name) <= limit else name[:limit-1]+'…')
    duplicates = {label for label in labels.values() if list(labels.values()).count(label) > 1}
    for path, label in list(labels.items()):
        if label in duplicates:
            suffix = clean(Path(path).name).rsplit('-', 1)[-1]
            candidate = label[:max(1, limit-1-len(suffix))]+'-'+suffix
            # Prefer a readable suffix; use the full path when names are identical.
            if len(candidate) <= limit and suffix not in label and candidate not in labels.values():
                labels[path] = candidate
            else:
                digest = hashlib.sha256(path.encode()).hexdigest()
                for length in range(4, limit-1):
                    candidate = label[:limit-1-length]+'-'+digest[:length]
                    if candidate not in labels.values():
                        labels[path] = candidate
                        break
    return labels


def update_window_badges(rows, live=None, sock=None):
    live = live_panes(sock=sock) if live is None else live
    groups = {}
    for row in rows:
        groups.setdefault(row['window_id'], []).append(row)
    paths = {window: window_project_path(group) for window, group in groups.items()}
    # Names are useful even before a fresh/resumed agent registers its lifecycle.
    # An untracked pane gets its cwd label, never a fabricated state badge.
    for meta in live.values():
        paths.setdefault(meta['window_id'], meta['path'])
    labels = project_labels([path for path in paths.values() if path], load_project_aliases())
    commands = []
    for row in rows:
        token = f"{row['pid']}:{row['revision']}" if row['state'] == 'IDLE' and row.get('needs_review') else ''
        if live.get((row['pane'], row['pid']), {}).get('view_revision', '') != token:
            if commands:
                commands.append(';')
            commands.extend(['set-option', '-p', '-t', row['pane'], VIEW_REVISION_OPTION, token])
    for line in tmux('list-windows', '-a', '-F', '#{window_id}\t#{@tmux_attn_badge}\t#{@tmux_attn_project}', check=False, sock=sock).splitlines():
        window, current, project = (line.split('\t') + ['', ''])[:3]
        group = groups.get(window, [])
        for key, previous, desired in [('@tmux_attn_badge', current, window_badge(group)), ('@tmux_attn_project', project, labels.get(paths.get(window), ''))]:
            if desired != previous:
                if commands:
                    commands.append(';')
                commands.extend(['set-option', '-w', '-t', window, key, desired])
    if commands:
        # One server command for changed windows; no process per window per refresh.
        tmux(*commands, check=False, sock=sock)


def jump(item, client=None):
    # Verify pane PID as well: an old row must never target a reused pane.
    pid = tmux('display-message', '-p', '-t', item['pane'], '#{pane_pid}', check=False)
    if pid != item['pid']:
        return False
    tmux('select-pane', '-t', item['pane'])
    tmux('select-window', '-t', item['pane'])
    if client:
        tmux('switch-client', '-c', client, '-t', item['pane'])
    return True


def jump_and_acknowledge(con, item, client=None):
    """Confirm only the completion version selected before a successful jump."""
    if not jump(item, client):
        return False
    if item['state'] == 'IDLE' and item.get('needs_review'):
        acknowledge(con, item)
    return True


def publish_view_revision(sock, pane, pid, revision):
    """Mirror a version into tmux so the selection hook can snapshot it immediately."""
    try:
        actual = tmux('display-message', '-p', '-t', pane, '#{pane_pid}', check=False, sock=sock)
        if actual == str(pid):
            token = f'{pid}:{revision}' if revision else ''
            tmux('set-option', '-p', '-t', pane, VIEW_REVISION_OPTION, token, check=False, sock=sock)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        pass  # A departed pane must never fail an agent hook.


def acknowledge_visible_pane(con, sock, client, pane, pid, token):
    """Confirm the pane/version captured by a human client's selection event."""
    match = re.fullmatch(r'([0-9]+):([1-9][0-9]*)', token or '')
    if not client or not match or match[1] != str(pid):
        return False
    # Background selections and control-mode clients must not clear human attention.
    visible = tmux('display-message', '-p', '-c', client,
                   '#{pane_id} #{pane_pid} #{client_control_mode}', check=False, sock=sock)
    if visible != f'{pane} {pid} 0':
        return False
    revision = int(match[2])
    with (nullcontext() if con.in_transaction else con):
        if not con.in_transaction:
            con.execute('BEGIN IMMEDIATE')
        row = con.execute('SELECT * FROM panes WHERE socket=? AND pane=? AND pid=?',
                          (sock, pane, pid)).fetchone()
        if not row or row['state'] != 'IDLE' or not row['needs_review'] or revision > row['revision']:
            return False
        acknowledge(con, dict(row) | {'revision': revision})
    return True


def view_hooks_config(launch):
    command = f'{launch} viewed "#{{client_name}}" "#{{pane_id}}" "#{{pane_pid}}" "#{{{VIEW_REVISION_OPTION}}}"'
    hook = 'run-shell -b ' + shlex.quote(command)
    return ''.join(f'set-hook -g {shlex.quote(name + "[" + str(VIEW_HOOK_INDEX) + "]")} {shlex.quote(hook)}\n'
                   for name in VIEW_HOOKS)


def install_view_hooks(sock=None):
    """Add viewing hooks to an existing installation without replacing its settings."""
    config = Path.home() / '.config/tmux-attn/sidebar.conf'
    start, end = '# Begin automatic viewing hooks\n', '# End automatic viewing hooks\n'
    original = config.read_text()
    prior = []
    for name in VIEW_HOOKS:
        value = tmux('show-hooks', '-g', f'{name}[{VIEW_HOOK_INDEX}]', check=False, sock=sock)
        command = value.partition(' ')[2].strip()
        if command and str(ROOT / 'attention.py') not in command:
            raise RuntimeError(f'Hook index {VIEW_HOOK_INDEX} already used: {name}')
        prior.append(value)
    backup = STATE / 'backups' / f'view-hooks-{time.time_ns()}'
    backup.mkdir(parents=True)
    prune_backups(STATE / 'backups', 'view-hooks-*')
    (backup / 'sidebar.conf').write_text(original)
    (backup / 'runtime-hooks.conf').write_text('\n'.join(prior) + '\n')
    launch = shlex.join(['env', 'TMUX_ATTN_STATE_DIR=' + str(STATE), sys.executable, str(ROOT / 'attention.py')])
    block = start + view_hooks_config(launch) + end
    updated = re.sub(re.escape(start) + r'.*?' + re.escape(end), '', original, flags=re.S)
    # Existing installer versions may include unmarked copies of these same hooks.
    updated = '\n'.join(line for line in updated.splitlines()
                        if not any(line.startswith(f'set-hook -g {name}[{VIEW_HOOK_INDEX}] ') for name in VIEW_HOOKS))
    config.write_text(updated.rstrip() + '\n' + block)
    runtime = backup / 'apply.conf'
    runtime.write_text(block)
    tmux('source-file', str(runtime), sock=sock)
    with closing(db()) as con:
        live = live_panes(sock=sock)
        rows, _ = items(con, sock or resolve_socket(), live, True)
        update_window_badges(rows, live, sock=sock)
    return str(backup)


def age(stamp):
    seconds = max(0, int(time.time()-stamp))
    return f'{seconds//3600}h' if seconds >= 3600 else f'{seconds//60}m' if seconds >= 60 else f'{seconds}s'


def background_wait(row):
    """Running only by proxy: parked on background work. Peers relay this as a flag, not a reason."""
    keys = row.keys()
    return bool('background_wait' in keys and row['background_wait']) or (
        row['state'] == 'RUNNING' and str(row['reason'] or '').startswith(BACKGROUND_WAIT))


def agent_emoji(row):
    category = attention_category(row)
    return BACKGROUND_WAIT_EMOJI if category == 'running' and background_wait(row) else STATUS_EMOJI[category]


STATUS_PHASES = {
    'approval', 'decision', 'exhausted',
    'cooldown', 'stalled', 'background', 'tool', 'thinking', 'working',
    'error', 'question', 'done', 'idle',
}


def agent_status_phase(row, activity=None):
    """Fine-grained sub-state for UI motion/tone without changing top-level buckets."""
    category = attention_category(row)
    reason = str(row.get('reason') or '')
    low = reason.lower()
    retry = row.get('retry') if isinstance(row.get('retry'), dict) else None
    rphase = str(retry.get('phase') or '') if retry else ''
    if category == 'wait':
        if rphase in ('exhausted', 'blocked'):
            return 'exhausted'
        if 'approval' in low or '批准' in reason:
            return 'approval'
        return 'decision'
    if category == 'running':
        if rphase in ('quota_wait', 'scheduled', 'native_retry'):
            return 'cooldown'
        if background_wait(row):
            if 'error' in low or 'stalled' in low or '錯誤' in reason or '卡住' in reason:
                return 'stalled'
            return 'background'
        act = activity if isinstance(activity, dict) else (
            row.get('activity') if isinstance(row.get('activity'), dict) else None
        )
        act_phase = str(act.get('phase') or '').lower() if act else ''
        if act_phase in ('thinking', 'tool'):
            return act_phase
        return 'working'
    if category == 'review':
        if agent_severity(row) in ('error', 'interrupt') or '錯誤' in reason or '中斷' in reason:
            return 'error'
        if 'question' in low or '問號' in reason:
            return 'question'
        return 'done'
    return 'idle'


def sanitized_status_phase(agent):
    if not isinstance(agent, dict) or not agent.get('tracked'):
        return ''
    raw = clean(agent.get('phase') or '', 24).strip().lower()
    if raw in STATUS_PHASES:
        return raw
    return agent_status_phase(agent)


def agent_severity(row):
    reason = row.get('reason') or ''
    if 'error' in reason.lower():
        return 'error'
    if 'Interrupted' in reason:
        return 'interrupt'
    retry = row.get('retry') if isinstance(row.get('retry'), dict) else None
    if retry and retry.get('phase') == 'quota_wait':
        return 'error'
    return ''


KNOWN_CLI_ICONS = ('claude', 'codex', 'agent', 'pi', 'opencode', 'agy', 'grok')


def cli_label(agent):
    """Human-facing CLI name for the web panel."""
    key = clean(agent).lower()
    return {
        'claude': 'claude',
        'codex': 'codex',
        'cursor': 'agent',
        'pi': 'pi',
        'opencode': 'opencode',
        'agy': 'agy',
    }.get(key, key or 'unknown')


def known_agent_from_command(command):
    """Canonical agent id when pane_current_command is a known agent CLI, else ''."""
    raw = clean(command).strip()
    if not raw:
        return ''
    if grok_tui_command(raw):
        return 'grok'
    key = Path(raw).name.lower()
    mapping = {
        'claude': 'claude', 'claude-code': 'claude',
        'codex': 'codex',
        'agent': 'cursor', 'cursor': 'cursor',
        'pi': 'pi', 'pi-bolt': 'pi', 'pi-bin': 'pi', 'pi-agent': 'pi',
        'opencode': 'opencode',
        'agy': 'agy', 'antigravity': 'agy', 'antigravity-cli': 'agy',
        'grok': 'grok',
    }
    if key in mapping:
        return mapping[key]
    # Claude Code sometimes surfaces as a version-looking binary name.
    if key.replace('.', '').isdigit() and key.count('.') >= 2:
        return 'claude'
    return ''


def command_cli(command):
    """Map tmux pane_current_command to a display cli label when possible."""
    agent = known_agent_from_command(command)
    if agent:
        return cli_label(agent)
    raw = clean(command).strip()
    if not raw:
        return 'shell'
    return Path(raw).name.lower()[:24]


def agent_sort_key(row):
    """Band by attention need; within a band, newest activity first."""
    host = row.get('host') or ''
    # Negate updated so the most recently completed / active pane floats up.
    fresh = -float(row.get('updated') or 0)
    return (STATUS_ORDER.get(attention_category(row), len(STATUS_GROUPS)), fresh, host, row['pane'])


def local_host_name():
    return clean(os.environ.get('TMUX_ATTN_HOST') or socket_mod.gethostname().split('.')[0]) or 'local'


def peers_config_path():
    return Path(os.environ.get('TMUX_ATTN_PEERS', Path.home() / '.config/tmux-attn/peers.json'))


def load_peers():
    path = peers_config_path()
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    peers = data.get('peers', []) if isinstance(data, dict) else []
    if not isinstance(peers, list):
        return []
    result = []
    for peer in peers:
        if len(result) >= 64:
            break
        if not isinstance(peer, dict):
            continue
        name = clean(peer.get('name') or '')
        url = clean(peer.get('url') or '').rstrip('/')
        if name and name not in {item['name'] for item in result} and url.startswith(('http://', 'https://')):
            item = {'name': name, 'url': url}
            if isinstance(peer.get('token'), str):
                item['token'] = peer['token']
            result.append(item)
    return result


def upsert_peer(name, url, token=None, config_path=None):
    """Add or update a peer in peers.json. Returns (ok, detail)."""
    name = clean(name or '')
    url = clean(url or '').rstrip('/')
    if not name:
        return False, 'name required'
    try:
        url = validate_peer_url(url)
    except ValueError as exc:
        return False, str(exc)
    if not isinstance(token, str) or not PEER_TOKEN_RE.fullmatch(token):
        return False, 'peer token required (run tmux-attn auth-token on that host)'
    path = Path(config_path) if config_path is not None else peers_config_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Serialize enrollment across API threads/processes, and publish atomically.
    with (path.with_suffix('.lock')).open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _write_peer_config(path, name, url, token)


def _write_peer_config(path, name, url, token):
    data = {'peers': []}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text() or '{}')
            if isinstance(loaded, dict):
                data = loaded
        except ValueError:
            return False, 'peers.json is not valid JSON'
    peers = list(data.get('peers') or [])
    action = 'added'
    for row in peers:
        if isinstance(row, dict) and clean(row.get('name') or '') == name:
            row['url'] = url
            row['token'] = token
            action = 'updated'
            break
    else:
        if len(peers) >= 64:
            return False, 'peer limit reached (64)'
        peers.append({'name': name, 'url': url, 'token': token})
    data['peers'] = peers
    temp = path.with_name('.peers-' + secrets.token_hex(12))
    try:
        descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, 'w') as stream:
            stream.write(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    return True, action


def kill_pane(pane, pid, sock=None):
    """Kill a live pane after verifying pane_pid. Returns None on success."""
    pane = clean(pane or '')
    pid = clean(str(pid or ''))
    if not pane or not pid:
        return 'pane and pid required'
    live = live_panes(sock)
    meta = next((row for row in live.values() if row['pane'] == pane and row['pid'] == str(pid)), None)
    if not meta:
        return 'pane not found or pid mismatch'
    actual = tmux('display-message', '-p', '-t', pane, '#{pane_pid}', check=False, sock=sock)
    if actual != str(pid):
        return 'pane pid changed'
    try:
        tmux('kill-pane', '-t', pane, sock=sock)
    except RuntimeError as exc:
        return f'kill failed: {exc}'
    return None


PEER_FETCH_TIMEOUT = 3.5
# After a successful kill the response waits this long for the rebuilt snapshot, so the
# browser's next read no longer lists the pane it just closed. A slow collector only delays
# the response by this much; it never fails the kill. A hub forwarding a kill to a peer allows
# for the peer's wait on top of the usual socket timeout, so it does not report a pane that is
# already gone as a failed close.
KILL_FRESH_WAIT_S = 2.0
# work/start returns only after the rebuilt snapshot can list the new pane, then keeps
# recollecting until that pane is tracked. The dashboard must not wait out the snapshot TTL.
WORK_FRESH_WAIT_S = 1.5
WORK_READY_WATCH_S = 90.0
WORK_READY_POLL_S = 0.15
_FLEET_HOST_CACHE = {}
_FLEET_STALE_TTL = 35.0


def peer_urlopen(request, timeout=PEER_FETCH_TIMEOUT):
    endpoint = urlparse(request.full_url)
    peer = next((row for row in load_peers()
                 if urlparse(row['url']).scheme == endpoint.scheme
                 and urlparse(row['url']).netloc == endpoint.netloc), None)
    if peer is None:
        raise ValueError('Unknown peer origin')
    return open_peer(request, peer.get('token'), timeout=timeout)


def fetch_peer_agents(url, timeout=PEER_FETCH_TIMEOUT):
    """Pull a machine-local /api/agents document. Never call /api/fleet here."""
    request = Request(url.rstrip('/') + '/api/agents', headers={'Accept': 'application/json'})
    with peer_urlopen(request, timeout=timeout) as response:
        raw = response.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024:
            raise ValueError('Peer feed exceeds 4 MiB')
        data = json.loads(raw.decode())
    if not isinstance(data, dict) or not data.get('ok'):
        raise RuntimeError(data.get('error') if isinstance(data, dict) else 'invalid peer payload')
    metadata = data.get('snapshot') or {}
    if (metadata.get('state') in ('cold', 'error') or metadata.get('available') is False
            or metadata.get('last_error') or (metadata.get('age_s') or 0) > _FLEET_STALE_TTL):
        raise RuntimeError('Peer snapshot not ready or degraded')
    return data


def empty_summary():
    return {'wait': 0, 'review': 0, 'review_seen': 0, 'running': 0, 'idle': 0, 'tracked': 0, 'untracked': 0}


def attention_summary(rows):
    summary = empty_summary()
    for row in rows:
        category = attention_category(row)
        if category == 'shell':
            summary['untracked'] += 1
        else:
            summary[category] += 1
            summary['tracked'] += 1
    return summary


def merge_summaries(parts):
    summary = empty_summary()
    for part in parts:
        for key in summary:
            summary[key] += int(part.get(key) or 0)
    return summary


def tag_host(payload, host):
    agents = []
    for row in payload.get('agents') or []:
        item = dict(row)
        item['host'] = host
        # Older peers can mistake a shell's launch command for a session title.
        if cli_launch_title(clean(item.get('title')).strip()):
            item['title'] = ''
        if not item.get('tracked', True) or item.get('state') == 'SHELL':
            command = item.get('command') or ''
            agent_name = known_agent_from_command(command) or known_agent_from_command(item.get('cli') or '')
            if agent_name:
                # Promote legacy shell cards for known agent CLIs into interactive mode.
                item['tracked'] = True
                item['agent'] = agent_name
                item['cli'] = cli_label(agent_name)
                item['state'] = 'IDLE'
                item['needs_review'] = False
                item['unread'] = False
                item['reviewed'] = False
                item['revision'] = int(item['revision']) if isinstance(item.get('revision'), int) else 0
                item['acknowledged'] = int(item['acknowledged']) if isinstance(item.get('acknowledged'), int) else 0
                item['background_wait'] = False
                item['source'] = 'command'
                item['reason'] = '已啟動 · 等待狀態事件'
                item['title'] = pane_session_title(
                    item.get('pane_title') or item.get('title'), item.get('path', ''), command or agent_name)
                item['preview'] = {'users': [], 'agent': ''}
            else:
                item['preview'] = sanitized_shell_preview(item.get('preview'))
        item['category'] = attention_category(item)
        item['emoji'] = agent_emoji(item)
        safe = sanitized_handoff(item)
        item.pop('handoff', None)
        item.pop('workstream_label', None)
        if safe is not None:
            item['handoff'] = safe
        safe_tasks = sanitized_tasks(item)
        item.pop('tasks', None)
        if safe_tasks is not None:
            item['tasks'] = safe_tasks
        safe_activity = sanitized_activity(item)
        item.pop('activity', None)
        if safe_activity is not None:
            item['activity'] = safe_activity
        safe_suggestion = sanitized_suggestion(item)
        item.pop('suggestion', None)
        if safe_suggestion:
            item['suggestion'] = safe_suggestion
        if item.get('tracked', True) and item.get('state') != 'SHELL':
            item['phase'] = sanitized_status_phase(item)
        else:
            item.pop('phase', None)
        safe_session_key = sanitize_session_key(item.get('session_key'))
        item.pop('session_key', None)
        if safe_session_key:
            item['session_key'] = safe_session_key
        safe_custom_title = sanitize_custom_title(item.get('custom_title'))
        item.pop('custom_title', None)
        if safe_custom_title:
            item['custom_title'] = safe_custom_title
        safe_tags = sanitize_session_tags(item.get('tags'))
        item.pop('tags', None)
        if safe_tags:
            item['tags'] = safe_tags
        agents.append(item)
    # Reclassify older peers too; their summary may still count viewed results as review.
    return agents, attention_summary(agents)


def _remember_fleet_host(cache_key, now, tagged, summary):
    _FLEET_HOST_CACHE[cache_key] = (
        float(now),
        [dict(item) for item in tagged],
        dict(summary),
    )


def _cached_fleet_host(cache_key, now, stale_ttl):
    entry = _FLEET_HOST_CACHE.get(cache_key)
    if not entry or stale_ttl <= 0:
        return None
    cached_at, tagged, summary = entry
    age_s = float(now) - cached_at
    if age_s < 0 or age_s > stale_ttl:
        return None
    return [dict(item) for item in tagged], dict(summary), int(age_s)


def fleet_plan(include_local=True):
    """Fast host roster for progressive web loads. No tmux/peer I/O."""
    hosts = []
    if include_local:
        hosts.append({'name': local_host_name(), 'source': 'local'})
    for peer in load_peers():
        hosts.append({'name': peer['name'], 'source': 'peer'})
    return {'ok': True, 'hosts': hosts, 'version': install_version()}


_AGENT_FEED_LOCK = threading.Lock()
_AGENT_FEED_ACTIVE = {}
_AGENT_FEED_LAST = {'last_success_at': None, 'last_duration_s': None, 'last_error': None}


def local_agents_payload():
    """Instrument the real feed separately from the process liveness check."""
    token, started = object(), time.monotonic()
    with _AGENT_FEED_LOCK:
        _AGENT_FEED_ACTIVE[token] = started
    try:
        with closing(db()) as con:
            payload = agents_payload(con)
        remember_work_projects(payload.get('agents', []))
        with _AGENT_FEED_LOCK:
            _AGENT_FEED_LAST.update(last_success_at=time.time(), last_error=None)
        return payload
    except Exception as exc:
        with _AGENT_FEED_LOCK:
            _AGENT_FEED_LAST['last_error'] = type(exc).__name__
        raise
    finally:
        with _AGENT_FEED_LOCK:
            _AGENT_FEED_ACTIVE.pop(token, None)
            _AGENT_FEED_LAST['last_duration_s'] = round(time.monotonic() - started, 3)


def agent_feed_status():
    now = time.monotonic()
    with _AGENT_FEED_LOCK:
        return {**_AGENT_FEED_LAST, 'active': len(_AGENT_FEED_ACTIVE),
                'oldest_active_age_s': round(max((now - at for at in _AGENT_FEED_ACTIVE.values()), default=0), 3)}



class LocalSnapshotCollector:
    """Keep scanner caches warm; restart the isolated process after a deadline."""

    def __init__(self, timeout=8):
        self.proc = None
        self.closed = False
        self.timeout = timeout
        self.lifecycle_lock = threading.Lock()

    def close(self):
        with self.lifecycle_lock:
            self.closed = True
            proc = self.proc
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=.2)
            except subprocess.TimeoutExpired:
                return
        if proc is not None:
            proc.stdin.close()
            proc.stdout.close()
            with self.lifecycle_lock:
                if self.proc is proc:
                    self.proc = None

    def __call__(self):
        token, started = object(), time.monotonic()
        with _AGENT_FEED_LOCK:
            _AGENT_FEED_ACTIVE[token] = started
        try:
            if self.closed:
                raise RuntimeError('Collector stopped')
            if self.proc is None or self.proc.poll() is not None:
                if self.proc is not None:
                    self.proc.stdin.close()
                    self.proc.stdout.close()
                candidate = subprocess.Popen(
                    [sys.executable, str(ROOT / 'attention.py'), 'snapshot-worker'],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                with self.lifecycle_lock:
                    self.proc = candidate
                    stopped = self.closed
                if stopped:
                    raise RuntimeError('Collector stopped')
            proc = self.proc
            proc.stdin.write(b'{}\n')
            proc.stdin.flush()
            deadline, raw = time.monotonic() + self.timeout, bytearray()
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while not raw.endswith(b'\n'):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise subprocess.TimeoutExpired('snapshot-worker', self.timeout)
                    chunk = os.read(proc.stdout.fileno(), 65536)
                    if not chunk:
                        raise ValueError('Local snapshot collector exited')
                    raw.extend(chunk)
                    if len(raw) > 4 * 1024 * 1024:
                        raise ValueError('Local snapshot exceeds 4 MiB')
            payload = json.loads(raw)
            if not isinstance(payload, dict) or not payload.get('ok') or not isinstance(payload.get('agents'), list):
                raise ValueError('Invalid local snapshot')
            for row in payload['agents']:
                row['project_technology'] = project_technology(row.get('path', ''))
                row.update(cached_git_workdir_info(row.get('path', '')))
            with _AGENT_FEED_LOCK:
                _AGENT_FEED_LAST.update(last_success_at=time.time(), last_error=None)
            return payload
        except Exception as exc:
            with _AGENT_FEED_LOCK:
                _AGENT_FEED_LAST['last_error'] = type(exc).__name__
            failed = self.proc
            if failed is not None:
                if failed.poll() is None:
                    try:
                        failed.kill()
                    except ProcessLookupError:
                        pass
                # The sole collector slot remains occupied until the child is reaped.
                failed.wait()
                failed.stdin.close()
                failed.stdout.close()
                with self.lifecycle_lock:
                    if self.proc is failed:
                        self.proc = None
            raise
        finally:
            with _AGENT_FEED_LOCK:
                _AGENT_FEED_ACTIVE.pop(token, None)
                _AGENT_FEED_LAST['last_duration_s'] = round(time.monotonic() - started, 3)


class FeedSnapshots:
    """One local collector and a bounded peer pool shared by every viewer."""

    def __init__(self, include_local=True, local_loader=None, peer_loader=None):
        self.include_local = include_local
        self.local_loader = local_loader if local_loader is not None else LocalSnapshotCollector()
        self.peer_loader = peer_loader or fetch_peer_agents
        self.local = SnapshotCache(max_workers=1, capacity=1)
        self.peers = SnapshotCache(ttl=3, max_workers=4, capacity=64)

    def start(self):
        if self.include_local:
            self.local.register('local', self.local_loader)
            self.local.start()
        self._sync_peers()
        self.peers.start()

    @staticmethod
    def _peer_key(peer):
        # Re-enrollment must never reuse data or credentials from another origin.
        return peer['name'], peer['url'], hashlib.sha256(peer.get('token', '').encode()).hexdigest()

    def _sync_peers(self):
        peers = load_peers()[:64]
        self.peers.retain(self._peer_key(peer) for peer in peers)
        for peer in peers:
            self.peers.register(self._peer_key(peer), lambda peer=peer: self.peer_loader(peer['url']))
        return peers

    def agents(self):
        entry = self.local.get('local', self.local_loader)
        payload = entry['payload'] or {'ok': True, 'agents': [], 'summary': empty_summary()}
        metadata = {**entry['snapshot'], 'available': entry['payload'] is not None}
        return {**payload, 'version': install_version(), 'snapshot': metadata}

    def _slice(self, name, peers):
        if self.include_local and name == local_host_name():
            payload = self.agents()
            metadata = payload['snapshot']
            available = metadata['available']
            source = 'local'
            row = {'name': name, 'source': source}
        else:
            peer = next((peer for peer in peers if peer['name'] == name), None)
            if peer is None:
                return {'ok': False, 'error': 'unknown host'}
            entry = self.peers.get(self._peer_key(peer))
            payload = entry['payload'] or {'agents': []}
            metadata = entry['snapshot']
            available = entry['payload'] is not None
            source = 'peer'
            row = {'name': name, 'source': source, 'url': peer['url']}
            if payload.get('snapshot'):
                row['source_snapshot'] = {**payload['snapshot'],
                    'age_s': round((payload['snapshot'].get('age_s') or 0) + (metadata['age_s'] or 0), 3)}
        ready = available and metadata['state'] not in ('cold', 'error')
        row.update(ok=ready and not metadata['last_error'], version=payload.get('version', ''), snapshot=metadata)
        if metadata['state'] == 'cold':
            row.update(pending=True, error='snapshot warming')
        if metadata['stale']:
            row.update(stale=True, stale_age=metadata['age_s'])
        if metadata['last_error']:
            row['error'] = metadata['last_error']
        agents, summary = tag_host(payload, name)
        return {'ok': True, 'agents': agents, 'summary': summary, 'hosts': [row],
                'known_tags': sanitize_known_tags(payload.get('known_tags')),
                'version': install_version(), 'snapshot': metadata}

    def host(self, name):
        payload = self._slice(clean(name), self._sync_peers())
        return web_later_fleet(payload) if payload.get('ok') else payload

    def fleet(self):
        peers = self._sync_peers()
        names = ([local_host_name()] if self.include_local else []) + [peer['name'] for peer in peers]
        parts = [self._slice(name, peers) for name in names]
        return web_later_fleet({'ok': True, 'version': install_version(),
                               'agents': sorted([row for part in parts for row in part['agents']], key=agent_sort_key),
                               'hosts': [host for part in parts for host in part['hosts']],
                               'known_tags': merge_known_tags([part.get('known_tags', []) for part in parts]),
                               'summary': merge_summaries(part['summary'] for part in parts)})

    def invalidate(self, host=''):
        if not host or host == local_host_name():
            self.local.invalidate('local')
        for peer in self._sync_peers():
            if not host or host == peer['name']:
                self.peers.invalidate(self._peer_key(peer))

    def wait_fresh(self, host='', timeout=0.0):
        """Wait for the rebuild after ``invalidate(host)`` of the host a writer changed."""
        deadline = time.monotonic() + timeout
        if self.include_local and (not host or host == local_host_name()):
            self.local.wait_fresh('local', timeout)
        for peer in self._sync_peers():
            if host == peer['name']:
                self.peers.wait_fresh(self._peer_key(peer), deadline - time.monotonic())

    def pane_tracked(self, host, pane, pid):
        """True when the latest snapshot already tracks this pane."""
        try:
            payload = self.host(host) if host else self.agents()
        except Exception:
            return False
        for row in payload.get('agents') or ():
            if row.get('pane') == pane and str(row.get('pid')) == str(pid) and row.get('tracked'):
                return True
        return False

    def status(self):
        return {'local': self.local.status(), 'peers': self.peers.status()}

    def stop(self):
        self.local.stop()
        self.peers.stop()
        if isinstance(self.local_loader, LocalSnapshotCollector):
            self.local_loader.close()


def watch_started_work(snapshots, host, pane, pid):
    """Keep the launch host snapshot fresh until the new pane is tracked."""
    deadline = time.monotonic() + WORK_READY_WATCH_S
    pane, pid = str(pane), str(pid)
    while time.monotonic() < deadline:
        if snapshots.pane_tracked(host, pane, pid):
            return
        snapshots.invalidate(host)
        remaining = deadline - time.monotonic()
        snapshots.wait_fresh(host, min(1.0, max(0.0, remaining)))
        if snapshots.pane_tracked(host, pane, pid):
            return
        time.sleep(WORK_READY_POLL_S)


def _fleet_local_slice(now, stale_ttl):
    host = local_host_name()
    cache_key = ('local', host)
    try:
        local = local_agents_payload()
        tagged, summary = tag_host(local, host)
        _remember_fleet_host(cache_key, now, tagged, summary)
        return {'name': host, 'ok': True, 'source': 'local', 'version': install_version()}, tagged, summary
    except Exception as exc:
        cached = _cached_fleet_host(cache_key, now, stale_ttl)
        host_row = {'name': host, 'ok': False, 'source': 'local', 'error': f'{type(exc).__name__}'}
        if cached:
            tagged, summary, stale_age = cached
            host_row['stale'] = True
            host_row['stale_age'] = stale_age
            return host_row, tagged, summary
        return host_row, [], empty_summary()


def _fleet_peer_slice(peer, peer_timeout, now, stale_ttl):
    cache_key = ('peer', peer['name'], peer['url'])
    try:
        payload = fetch_peer_agents(peer['url'], peer_timeout)
        tagged, summary = tag_host(payload, peer['name'])
        _remember_fleet_host(cache_key, now, tagged, summary)
        host_row = {
            'name': peer['name'], 'ok': True, 'source': 'peer', 'url': peer['url'],
            'version': str(payload.get('version') or ''),
        }
        return host_row, tagged, summary
    except Exception as exc:
        cached = _cached_fleet_host(cache_key, now, stale_ttl)
        host_row = {
            'name': peer['name'], 'ok': False, 'source': 'peer', 'url': peer['url'],
            'error': f'{type(exc).__name__}',
        }
        if cached:
            tagged, summary, stale_age = cached
            host_row['stale'] = True
            host_row['stale_age'] = stale_age
            return host_row, tagged, summary
        return host_row, [], empty_summary()


def fleet_host_slice(name, include_local=True, peer_timeout=PEER_FETCH_TIMEOUT, now=None, stale_ttl=_FLEET_STALE_TTL):
    """One host's agents for progressive /api/fleet/host loads."""
    now = time.time() if now is None else float(now)
    want = clean(name)
    if not want:
        return {'ok': False, 'error': 'host required'}
    if include_local and want == local_host_name():
        host_row, tagged, summary = _fleet_local_slice(now, stale_ttl)
    else:
        peer = next((row for row in load_peers() if row['name'] == want), None)
        if peer is None:
            return {'ok': False, 'error': 'unknown host'}
        host_row, tagged, summary = _fleet_peer_slice(peer, peer_timeout, now, stale_ttl)
    tagged = sorted(tagged, key=agent_sort_key)
    return web_later_fleet({
        'ok': True,
        'summary': summary,
        'agents': tagged,
        'hosts': [host_row],
        'version': install_version(),
    })


def fleet_payload(include_local=True, peer_timeout=PEER_FETCH_TIMEOUT, now=None, stale_ttl=_FLEET_STALE_TTL):
    """Aggregate local and/or Tailscale/LAN peer /api/agents feeds."""
    now = time.time() if now is None else float(now)
    agents = []
    summaries = []
    hosts = []
    peers = load_peers()
    # Start peer I/O before the local tmux/DB scan so the two waits overlap.
    with ThreadPoolExecutor(max_workers=max(1, min(8, len(peers)))) as pool:
        futures = {pool.submit(_fleet_peer_slice, peer, peer_timeout, now, stale_ttl): peer for peer in peers}
        if include_local:
            host_row, tagged, summary = _fleet_local_slice(now, stale_ttl)
            agents.extend(tagged)
            summaries.append(summary)
            hosts.append(host_row)
        if futures:
            for future in as_completed(futures):
                host_row, tagged, summary = future.result()
                agents.extend(tagged)
                summaries.append(summary)
                hosts.append(host_row)
    agents.sort(key=agent_sort_key)
    hosts.sort(key=lambda row: (0 if row.get('ok') else 1, row.get('name') or ''))
    return {
        'ok': True,
        'summary': merge_summaries(summaries) if summaries else empty_summary(),
        'agents': agents,
        'hosts': hosts,
        'version': install_version(),
    }


USAGE_PROVIDERS = ('codex', 'claude', 'cursor', 'antigravity')
_USAGE_CACHE = {}
_USAGE_FETCH_ERRORS = {}  # At most one scrubbed diagnostic per supported provider.
_USAGE_TTL = 180.0
_USAGE_STALE_TTL = 1800.0
_USAGE_TIMEOUT = 15.0


def codexbar_bin():
    override = clean(os.environ.get('TMUX_ATTN_CODEXBAR') or '')
    if override:
        return override if Path(override).is_file() or shutil.which(override) else None
    found = shutil.which('codexbar')
    if found:
        return found
    for candidate in ('/opt/homebrew/bin/codexbar', '/usr/local/bin/codexbar'):
        if Path(candidate).is_file():
            return candidate
    return None


def _short_usage_window_label(raw_label, window_minutes, key):
    label = clean(str(raw_label or ''))
    low = label.lower()
    if window_minutes == 300 or low == 'session':
        return '5h', label or 'Session'
    if window_minutes == 10080 or low == 'weekly':
        return '週', label or 'Weekly'
    if window_minutes == 1440 or low == 'daily':
        return '日', label or 'Daily'
    if low in ('included', 'monthly', 'month') or (isinstance(window_minutes, int) and 38000 <= window_minutes <= 46000):
        return '月', label or 'Included'
    if low in ('api', 'auto'):
        return label, label
    if isinstance(window_minutes, int) and window_minutes > 0:
        if window_minutes % 1440 == 0:
            days = window_minutes // 1440
            return f'{days}d', label or f'{days}d'
        if window_minutes % 60 == 0:
            hours = window_minutes // 60
            return f'{hours}h', label or f'{hours}h'
    fallback = label or key
    return fallback[:6], fallback


def _short_account_label(account, provider):
    text = clean(str(account or ''))
    if not text:
        return provider.capitalize()
    local_part = text.split('@', 1)[0] or text
    return local_part[:24]


_RESET_MONTHS = {
    'jan': 1, 'january': 1, 'feb': 2, 'february': 2, 'mar': 3, 'march': 3,
    'apr': 4, 'april': 4, 'may': 5, 'jun': 6, 'june': 6,
    'jul': 7, 'july': 7, 'aug': 8, 'august': 8, 'sep': 9, 'sept': 9, 'september': 9,
    'oct': 10, 'october': 10, 'nov': 11, 'november': 11, 'dec': 12, 'december': 12,
}
_RESET_OFFSET_RE = re.compile(r'^(?:UTC|GMT)?\s*([+-])(\d{1,2})(?::?(\d{2}))?$', re.I)
_RESET_TZ_RE = re.compile(r'\s*\(([^()]+)\)\s*$')
_RESET_REL_TOKEN_RE = re.compile(r'(\d+)\s*([dhms])', re.I)
_RESET_DATE_RE = re.compile(
    r'^([A-Za-z]+)\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s*(\d{4}))?'
    r'(?:(?:\s+at\s+|\s*,\s*|\s+)(\d{1,2})(?::(\d{2}))?\s*(am|pm)?)?$',
    re.I,
)
_RESET_TIME_RE = re.compile(r'^(\d{1,2})(?::(\d{2}))?\s*(am|pm)?$', re.I)


def _parse_reset_tz(tz_label):
    label = str(tz_label or '').strip()
    if not label:
        return datetime.datetime.now().astimezone().tzinfo or datetime.timezone.utc
    if label.upper() in ('UTC', 'GMT', 'Z'):
        return datetime.timezone.utc
    offset = _RESET_OFFSET_RE.match(label)
    if offset:
        sign = 1 if offset.group(1) == '+' else -1
        hours, mins = int(offset.group(2)), int(offset.group(3) or 0)
        if 0 <= hours <= 23 and 0 <= mins <= 59:
            return datetime.timezone(datetime.timedelta(hours=sign * hours, minutes=sign * mins))
        return None
    try:
        return ZoneInfo(label)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return None


def _parse_reset_clock(hour_s, minute_s, ampm_s):
    hour = int(hour_s)
    minute = int(minute_s) if minute_s is not None else 0
    if not (0 <= minute <= 59):
        return None
    if ampm_s:
        if not (1 <= hour <= 12):
            return None
        hour = 0 if hour == 12 else hour
        if ampm_s.lower() == 'pm':
            hour += 12
        return hour, minute
    if minute_s is None or not (0 <= hour <= 23):
        return None
    return hour, minute


def _within_reset_window(delta_s, window_minutes):
    if delta_s <= 0:
        return False
    if isinstance(window_minutes, int) and not isinstance(window_minutes, bool) and window_minutes > 0:
        slack_mins = max(120, window_minutes // 10)
        if delta_s > (window_minutes + slack_mins) * 60:
            return False
    return True


def _parse_reset_description(reset_desc, now_s=None, window_minutes=None):
    """Derive an ISO-8601 UTC resetsAt string from textual descriptions like Claude CLI's /usage."""
    raw = str(reset_desc or '').replace('\u202f', ' ').replace('\u00a0', ' ').strip()
    if not raw:
        return ''
    head = raw.split('·', 1)[0].strip()
    body = re.sub(r'^resets?\s+', '', head, flags=re.I).strip()
    if not body:
        return ''
    tz_match = _RESET_TZ_RE.search(body)
    if tz_match:
        tz = _parse_reset_tz(tz_match.group(1))
        if tz is None:
            return ''
        body = body[:tz_match.start()].strip()
    else:
        tz = _parse_reset_tz('')
    if not body:
        return ''
    ref_s = time.time() if now_s is None else float(now_s)
    rel_match = re.match(r'^in\s+(.+)$', body, re.I)
    if rel_match:
        rel_text = rel_match.group(1).strip()
        tokens = list(_RESET_REL_TOKEN_RE.finditer(rel_text))
        if tokens and ''.join(m.group(0) for m in tokens).replace(' ', '') == rel_text.replace(' ', ''):
            unit_sec = {'d': 86400, 'h': 3600, 'm': 60, 's': 1}
            total_s = sum(int(m.group(1)) * unit_sec[m.group(2).lower()] for m in tokens)
            if _within_reset_window(total_s, window_minutes):
                return datetime.datetime.fromtimestamp(ref_s + total_s, tz=datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        return ''
    ref_dt = datetime.datetime.fromtimestamp(ref_s, tz=tz)
    cand = None
    date_match = _RESET_DATE_RE.match(body)
    if date_match:
        month = _RESET_MONTHS.get(date_match.group(1).lower())
        if month is None:
            return ''
        day = int(date_match.group(2))
        if date_match.group(4) is not None:
            clock = _parse_reset_clock(date_match.group(4), date_match.group(5), date_match.group(6))
            if clock is None:
                return ''
            hour, minute = clock
        else:
            hour, minute = 0, 0
        if date_match.group(3):
            try:
                cand = datetime.datetime(int(date_match.group(3)), month, day, hour, minute, tzinfo=tz)
            except ValueError:
                return ''
        else:
            try:
                same_year = datetime.datetime(ref_dt.year, month, day, hour, minute, tzinfo=tz)
            except ValueError:
                same_year = None
            if same_year is not None and same_year > ref_dt:
                cand = same_year
            elif same_year is not None and (ref_dt - same_year).total_seconds() <= 3600:
                return ''
            else:
                try:
                    cand = datetime.datetime(ref_dt.year + 1, month, day, hour, minute, tzinfo=tz)
                except ValueError:
                    return ''
    else:
        time_match = _RESET_TIME_RE.match(body)
        if not time_match:
            return ''
        clock = _parse_reset_clock(time_match.group(1), time_match.group(2), time_match.group(3))
        if clock is None:
            return ''
        hour, minute = clock
        today_dt = datetime.datetime(ref_dt.year, ref_dt.month, ref_dt.day, hour, minute, tzinfo=tz)
        if today_dt > ref_dt:
            cand = today_dt
        else:
            next_date = ref_dt.date() + datetime.timedelta(days=1)
            cand = datetime.datetime(next_date.year, next_date.month, next_date.day, hour, minute, tzinfo=tz)
    if cand is None or not _within_reset_window(cand.timestamp() - ref_s, window_minutes):
        return ''
    return cand.astimezone(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _pace_from_window(used_pct, resets_at, window_minutes, now_s=None):
    """Derive burn-rate pace when upstream only supplies percent + reset window."""
    end_s = usage_timestamp(resets_at)
    if end_s is None or not isinstance(window_minutes, int) or isinstance(window_minutes, bool) or window_minutes <= 0:
        return None
    end_ms = int(round(end_s * 1000.0))
    start_ms = end_ms - int(window_minutes) * 60_000
    return _cursor_window_pace(used_pct, start_ms, end_ms, time.time() if now_s is None else float(now_s))


def _normalize_usage_window(key, raw_win, raw_label, raw_pace, now_s=None):
    if not isinstance(raw_win, dict):
        return None
    used = raw_win.get('usedPercent')
    if not isinstance(used, (int, float)) or isinstance(used, bool):
        return None
    used_pct = max(0, min(100, round(float(used))))
    win_mins = raw_win.get('windowMinutes')
    if not isinstance(win_mins, int) or isinstance(win_mins, bool) or win_mins <= 0:
        win_mins = None
    short_label, full_label = _short_usage_window_label(raw_label, win_mins, key)
    resets_at = clean(str(raw_win.get('resetsAt') or ''))
    reset_desc = clean(str(raw_win.get('resetDescription') or ''))
    if not resets_at and reset_desc:
        resets_at = _parse_reset_description(reset_desc, now_s=now_s, window_minutes=win_mins)
    window = {
        'key': key,
        'label': full_label,
        'shortLabel': short_label,
        'usedPercent': used_pct,
        'windowMinutes': win_mins,
        'resetsAt': resets_at,
        'resetDescription': reset_desc,
    }
    if isinstance(raw_pace, dict):
        will_last = raw_pace.get('willLastToReset')
        eta = raw_pace.get('etaSeconds')
        delta = raw_pace.get('deltaPercent')
        expected = raw_pace.get('expectedUsedPercent')
        window['pace'] = {
            'stage': clean(str(raw_pace.get('stage') or '')),
            'summary': clean(str(raw_pace.get('summary') or '')),
            'willLastToReset': will_last if isinstance(will_last, bool) else None,
            'etaSeconds': int(eta) if isinstance(eta, (int, float)) and not isinstance(eta, bool) and eta >= 0 else None,
            'deltaPercent': round(float(delta)) if isinstance(delta, (int, float)) and not isinstance(delta, bool) else None,
            'expectedUsedPercent': round(float(expected)) if isinstance(expected, (int, float)) and not isinstance(expected, bool) else None,
        }
    pace = window.get('pace')
    if not isinstance(pace, dict) or pace.get('willLastToReset') is None:
        synthesized = _pace_from_window(used_pct, window['resetsAt'], win_mins, now_s=now_s)
        if synthesized is not None:
            window['pace'] = synthesized
    return window


def _normalize_usage_account(item, fallback_provider):
    if not isinstance(item, dict) or item.get('error'):
        return None
    usage = item.get('usage')
    if not isinstance(usage, dict):
        return None
    provider = clean(str(item.get('provider') or fallback_provider or '')).lower()
    if provider not in USAGE_PROVIDERS:
        return None
    identity = usage.get('identity') if isinstance(usage.get('identity'), dict) else {}
    account = clean(str(item.get('account') or usage.get('accountEmail') or identity.get('accountEmail') or ''))
    plan = clean(str(usage.get('loginMethod') or identity.get('loginMethod') or ''))
    labels = item.get('rateWindowLabels') if isinstance(item.get('rateWindowLabels'), dict) else {}
    paces = item.get('pace') if isinstance(item.get('pace'), dict) else {}
    updated_at = clean(str(usage.get('updatedAt') or ''))
    ref_now = usage_timestamp(updated_at)
    windows = []
    for key in ('primary', 'secondary', 'tertiary'):
        win = _normalize_usage_window(key, usage.get(key), labels.get(key), paces.get(key), now_s=ref_now)
        if win is not None:
            windows.append(win)
    if provider == 'antigravity':
        # Rich CLI quota buckets include weekly/model limits absent from primary/secondary.
        extra_windows = []
        extras = usage.get('extraRateWindows')
        for index, extra in enumerate(extras if isinstance(extras, list) else []):
            if not isinstance(extra, dict):
                continue
            win = _normalize_usage_window(
                clean(str(extra.get('id') or f'extra-{index}')),
                extra.get('window'), extra.get('title'), None,
                now_s=ref_now,
            )
            if win is not None:
                extra_windows.append(win)
        if extra_windows:
            windows = extra_windows
    if not windows:
        return None
    result = {
        'provider': provider,
        'account': account or provider,
        'label': _short_account_label(account, provider),
        'plan': plan,
        'windows': windows,
        'updatedAt': updated_at,
    }
    # Cache provenance (live/saved-cache) is separate from the provider selected
    # by CodexBar (app/cli/ide/oauth). Retain the latter for quota comparisons.
    upstream_source = clean(str(item.get('source') or ''), 64)
    if upstream_source:
        result['upstream_source'] = upstream_source
    if item.get('auth_scope') in ('file', 'keychain'):
        result['auth_scope'] = item['auth_scope']
    return result


def _run_codexbar_json(cmd, timeout=_USAGE_TIMEOUT):
    env = None
    scope = os.environ.get('TMUX_ATTN_AGY_AUTH_SCOPE', 'inherit')
    if 'antigravity' in cmd and scope in ('file', 'keychain'):
        env = dict(os.environ)
        for key in ('SSH_TTY', 'SSH_CONNECTION', 'SSH_CLIENT'):
            env.pop(key, None)
        if scope == 'file':
            # agy uses file tokens when SSH_TTY is set; scope this to quota reads.
            env['SSH_TTY'] = 'tmux-attn-file-auth'
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **({'env': env} if env is not None else {}))
    raw = (proc.stdout or '').strip()
    if not raw:
        return []
    data = json.loads(raw)
    items = data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])
    if env is not None:
        items = [{**item, 'auth_scope': scope} if isinstance(item, dict) else item for item in items]
    return items


def _cursor_access_tokens(home=None):
    tokens = []
    env_tok = (os.environ.get('CURSOR_ACCESS_TOKEN') or '').strip()
    if env_tok:
        tokens.append(env_tok)
    if sys.platform == 'darwin':
        try:
            proc = subprocess.run(
                ['security', 'find-generic-password', '-s', 'cursor-access-token', '-a', 'cursor-user', '-w'],
                capture_output=True, text=True, timeout=2.0,
            )
            kc_tok = (proc.stdout or '').strip()
            if proc.returncode == 0 and kc_tok and kc_tok not in tokens:
                tokens.append(kc_tok)
        except Exception:
            pass
    base = Path(home) if home is not None else Path.home()
    for rel in ('.config/cursor/auth.json', '.cursor/auth.json'):
        auth_file = base / rel
        try:
            if auth_file.is_file():
                data = json.loads(auth_file.read_text(encoding='utf-8'))
                file_tok = str((data or {}).get('accessToken') or '').strip()
                if file_tok and file_tok not in tokens:
                    tokens.append(file_tok)
        except Exception:
            pass
    return tokens


def _cursor_api_keys(home=None):
    keys = []
    env_key = (os.environ.get('CURSOR_API_KEY') or '').strip()
    if env_key:
        keys.append(env_key)
    if sys.platform == 'darwin':
        try:
            proc = subprocess.run(
                ['security', 'find-generic-password', '-s', 'cursor-api-key', '-a', 'cursor-user', '-w'],
                capture_output=True, text=True, timeout=2.0,
            )
            kc_key = (proc.stdout or '').strip()
            if proc.returncode == 0 and kc_key and kc_key not in keys:
                keys.append(kc_key)
        except Exception:
            pass
    base = Path(home) if home is not None else Path.home()
    for rel in ('.config/cursor/auth.json', '.cursor/auth.json'):
        auth_file = base / rel
        try:
            if auth_file.is_file():
                data = json.loads(auth_file.read_text(encoding='utf-8'))
                file_key = str((data or {}).get('apiKey') or '').strip()
                if file_key and file_key not in keys:
                    keys.append(file_key)
        except Exception:
            pass
    return keys


def _exchange_cursor_api_key(api_key, timeout=5.0):
    url = 'https://api2.cursor.sh/auth/exchange_user_api_key'
    req = Request(
        url,
        data=b'{}',
        headers={
            'Authorization': f'Bearer {api_key}',
            'Content-Type': 'application/json',
        },
        method='POST',
    )
    cafile = '/etc/ssl/cert.pem' if Path('/etc/ssl/cert.pem').is_file() else None
    ctx = ssl.create_default_context(cafile=cafile) if cafile else ssl.create_default_context()
    with urlopen(req, timeout=timeout, context=ctx) as resp:
        data = json.loads(resp.read().decode('utf-8'))
    tok = str((data or {}).get('accessToken') or '').strip()
    return tok or None


def _cursor_dashboard_rpc(token, method, timeout=5.0):
    url = f'https://api2.cursor.sh/aiserver.v1.DashboardService/{method}'
    req = Request(
        url,
        data=b'{}',
        headers={
            'Authorization': f'Bearer {token}',
            'Content-Type': 'application/json',
            'Connect-Protocol-Version': '1',
        },
        method='POST',
    )
    cafile = '/etc/ssl/cert.pem' if Path('/etc/ssl/cert.pem').is_file() else None
    ctx = ssl.create_default_context(cafile=cafile) if cafile else ssl.create_default_context()
    with urlopen(req, timeout=timeout, context=ctx) as resp:
        return json.loads(resp.read().decode('utf-8'))


def _cursor_window_pace(used_pct, start_ms, end_ms, now_s):
    if not (isinstance(start_ms, int) and isinstance(end_ms, int) and end_ms > start_ms > 0):
        return None
    now_ms = float(now_s) * 1000.0
    total_ms = float(end_ms - start_ms)
    elapsed_ms = max(0.0, min(total_ms, now_ms - float(start_ms)))
    expected_pct = max(0, min(100, round((elapsed_ms / total_ms) * 100.0)))
    delta_pct = round(float(used_pct) - expected_pct)
    eta_sec = None
    will_last = True
    if elapsed_ms > 0 and used_pct > 0:
        elapsed_sec = elapsed_ms / 1000.0
        rem_cycle_sec = max(0.0, (float(end_ms) - now_ms) / 1000.0)
        rate_per_sec = float(used_pct) / elapsed_sec
        if rate_per_sec > 0:
            raw_eta = max(0.0, (100.0 - float(used_pct)) / rate_per_sec)
            will_last = raw_eta >= rem_cycle_sec or delta_pct <= 5
            if not will_last:
                eta_sec = int(raw_eta)
    stage = 'farAhead' if not will_last and delta_pct >= 15 else ('ahead' if delta_pct > 5 else 'behind')
    return {
        'stage': stage,
        'summary': '',
        'willLastToReset': will_last,
        'etaSeconds': eta_sec,
        'deltaPercent': delta_pct,
        'expectedUsedPercent': expected_pct,
    }


def _cursor_epoch_ms(value):
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return 0
        try:
            value = int(text)
        except ValueError:
            # Dashboard protobuf timestamps are RFC3339; older responses used epoch milliseconds.
            try:
                stamp = datetime.datetime.fromisoformat(text.replace('Z', '+00:00'))
                if stamp.tzinfo is None:
                    return 0
                value = int(stamp.timestamp() * 1000)
            except (ValueError, OverflowError, OSError):
                return 0
    if isinstance(value, float):
        if not value.is_integer():
            return 0
        value = int(value)
    if isinstance(value, int) and value > 0:
        return value
    return 0


def _cursor_sand_value(data, camel, snake):
    if camel in data and data[camel] is not None:
        return data[camel]
    if snake in data and data[snake] is not None:
        return data[snake]
    return None


def _cursor_bot_window(sand_data, now_s):
    """Grok Bot (protocol name Sand) is a separate allowance from plan usage."""
    if not isinstance(sand_data, dict) or not sand_data:
        return None
    if _cursor_sand_value(sand_data, 'usesPooledEnterpriseAllowance', 'uses_pooled_enterprise_allowance') is True:
        return None
    if _cursor_sand_value(sand_data, 'hasNonZeroIncludedLimit', 'has_non_zero_included_limit') is False:
        return None
    if _cursor_sand_value(sand_data, 'includedLimitZero', 'included_limit_zero') is True:
        return None
    raw_pct = _cursor_sand_value(sand_data, 'usagePercent', 'usage_percent')
    if not isinstance(raw_pct, (int, float)) or isinstance(raw_pct, bool):
        return None
    pct = max(0, min(100, round(float(raw_pct))))
    start_ms = _cursor_epoch_ms(_cursor_sand_value(sand_data, 'currentPeriodStart', 'current_period_start'))
    end_ms = _cursor_epoch_ms(_cursor_sand_value(sand_data, 'nextResetTimestampUtc', 'next_reset_timestamp_utc'))
    resets_at = ''
    reset_desc = ''
    if end_ms > 0:
        dt = datetime.datetime.fromtimestamp(end_ms / 1000.0, tz=datetime.timezone.utc)
        resets_at = dt.strftime('%Y-%m-%dT%H:%M:%SZ')
        reset_desc = dt.strftime('Resets %b ') + str(dt.day)
    win = {
        'key': 'grokBot',
        'label': 'Grok Bot',
        'shortLabel': 'Bot',
        'usedPercent': pct,
        'windowMinutes': max(1, round((end_ms - start_ms) / 60000)) if end_ms > start_ms > 0 else None,
        'resetsAt': resets_at,
        'resetDescription': reset_desc,
    }
    pace = _cursor_window_pace(pct, start_ms, end_ms, now_s)
    if pace is not None:
        win['pace'] = pace
    return win


def _build_cursor_usage_account(period_data, plan_data=None, me_data=None, sand_data=None, now=None):
    if not isinstance(period_data, dict):
        return None
    plan_usage = period_data.get('planUsage')
    if not isinstance(plan_usage, dict):
        return None
    now_s = time.time() if now is None else float(now)
    plan_info = (plan_data or {}).get('planInfo') if isinstance((plan_data or {}).get('planInfo'), dict) else {}
    try:
        start_ms = int(period_data.get('billingCycleStart') or 0)
    except (TypeError, ValueError):
        start_ms = 0
    try:
        end_ms = int(period_data.get('billingCycleEnd') or plan_info.get('billingCycleEnd') or 0)
    except (TypeError, ValueError):
        end_ms = 0
    resets_at = ''
    reset_desc = ''
    if end_ms > 0:
        dt = datetime.datetime.fromtimestamp(end_ms / 1000.0, tz=datetime.timezone.utc)
        resets_at = dt.strftime('%Y-%m-%dT%H:%M:%SZ')
        reset_desc = dt.strftime('Resets %b ') + str(dt.day)
    win_mins = max(1, round((end_ms - start_ms) / 60000)) if end_ms > start_ms > 0 else 43200
    total_pct = plan_usage.get('totalPercentUsed')
    if not isinstance(total_pct, (int, float)) or isinstance(total_pct, bool):
        inc = plan_usage.get('includedSpend')
        lim = plan_usage.get('limit')
        if isinstance(inc, (int, float)) and isinstance(lim, (int, float)) and lim > 0:
            total_pct = (float(inc) / float(lim)) * 100.0
    windows = []
    specs = [
        ('primary', 'Included', '月', total_pct),
        ('secondary', 'API', 'API', plan_usage.get('apiPercentUsed')),
        ('tertiary', 'Auto', 'Auto', plan_usage.get('autoPercentUsed')),
    ]
    for key, label, short_label, raw_pct in specs:
        if not isinstance(raw_pct, (int, float)) or isinstance(raw_pct, bool):
            continue
        pct = max(0, min(100, round(float(raw_pct))))
        win = {
            'key': key,
            'label': label,
            'shortLabel': short_label,
            'usedPercent': pct,
            'windowMinutes': win_mins,
            'resetsAt': resets_at,
            'resetDescription': reset_desc,
        }
        pace = _cursor_window_pace(pct, start_ms, end_ms, now_s)
        if pace is not None:
            win['pace'] = pace
        windows.append(win)
    bot = _cursor_bot_window(sand_data, now_s)
    if bot is not None:
        windows.append(bot)
    if not windows:
        return None
    email = clean(str((me_data or {}).get('email') or '')) if isinstance(me_data, dict) else ''
    plan_name = clean(str(plan_info.get('planName') or ''))
    updated_iso = datetime.datetime.fromtimestamp(now_s, tz=datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    return {
        'provider': 'cursor',
        'account': email or 'cursor',
        'label': _short_account_label(email, 'cursor'),
        'plan': plan_name,
        'windows': windows,
        'updatedAt': updated_iso,
    }


def _fetch_cursor_direct_usage(rpc=_cursor_dashboard_rpc, tokens=None, now=None):
    token_list = list(tokens) if tokens is not None else _cursor_access_tokens()

    def _try_tokens(candidates):
        for token in candidates:
            try:
                period_data = rpc(token, 'GetCurrentPeriodUsage')
            except Exception:
                continue
            plan_data = {}
            me_data = {}
            try:
                plan_data = rpc(token, 'GetPlanInfo')
            except Exception:
                pass
            try:
                me_data = rpc(token, 'GetMe')
            except Exception:
                pass
            sand_data = None
            try:
                sand_data = rpc(token, 'GetSandUsageStatus')
            except Exception:
                pass
            acc = _build_cursor_usage_account(period_data, plan_data, me_data, sand_data=sand_data, now=now)
            if acc is not None:
                return [acc]
        return []

    found = _try_tokens(token_list)
    if found or tokens is not None:
        return found
    exchanged_tokens = []
    for api_key in _cursor_api_keys():
        try:
            exchanged = _exchange_cursor_api_key(api_key)
            if exchanged and exchanged not in token_list and exchanged not in exchanged_tokens:
                exchanged_tokens.append(exchanged)
        except Exception:
            pass
    return _try_tokens(exchanged_tokens)


def _fetch_provider_usage(provider, binary=None, runner=_run_codexbar_json):
    if provider not in USAGE_PROVIDERS:
        return []
    started = time.monotonic()
    error_kind = 'missing_binary'
    if provider == 'cursor' and runner is _run_codexbar_json:
        direct = _fetch_cursor_direct_usage()
        if direct:
            _USAGE_FETCH_ERRORS.pop(provider, None)
            return direct
    binary = binary if binary is not None else codexbar_bin()
    if binary:
        commands = (
            [binary, 'usage', '--provider', provider, '--all-accounts', '--no-credits', '--format', 'json'],
            [binary, 'usage', '--provider', provider, '--no-credits', '--format', 'json'],
        )
        if provider == 'claude':
            # Auto may stall on browser cookies or an expired OAuth export even
            # when Claude's interactive CLI has a working, current login.
            commands += ([binary, 'usage', '--provider', provider, '--source', 'cli',
                          '--no-credits', '--format', 'json'],)
        if provider == 'antigravity' and os.environ.get('TMUX_ATTN_AGY_AUTH_SCOPE') in ('file', 'keychain'):
            # Explicit storage scope targets the ambient CLI login. Configured
            # CodexBar token accounts are separate identities, not that login.
            commands = commands[1:]
        for args in commands:
            try:
                items = runner(args)
                error_kind = 'provider_error' if any(isinstance(item, dict) and item.get('error') for item in items) else 'empty_usage'
            except Exception as exc:
                # Class names identify timeouts/JSON/process failures without
                # retaining provider messages, command output or credentials.
                error_kind = type(exc).__name__
                items = []
            accounts = [row for item in items if (row := _normalize_usage_account(item, provider)) is not None]
            if accounts:
                _USAGE_FETCH_ERRORS.pop(provider, None)
                return accounts
    _USAGE_FETCH_ERRORS[provider] = {'kind': error_kind, 'elapsed_s': round(time.monotonic() - started, 3)}
    return []


def parse_usage_providers(raw_providers):
    if isinstance(raw_providers, str):
        parts = [clean(part).lower() for part in raw_providers.split(',')]
    elif isinstance(raw_providers, (list, tuple, set)):
        parts = [clean(str(part)).lower() for part in raw_providers]
    else:
        parts = []
    seen = []
    for part in parts:
        if part in USAGE_PROVIDERS and part not in seen:
            seen.append(part)
    return seen


def usage_payload(providers, force_refresh=False, now=None, ttl=_USAGE_TTL, stale_ttl=_USAGE_STALE_TTL,
                  binary=None, runner=_run_codexbar_json):
    """Return normalized coding-agent usage accounts for active supported providers."""
    now = time.time() if now is None else float(now)
    wanted = parse_usage_providers(providers)
    if not wanted:
        return {'ok': True, 'providers': [], 'accounts': [], 'updated_at': int(now)}
    to_fetch = []
    results_by_provider = {}
    for provider in wanted:
        cached = _USAGE_CACHE.get(provider)
        if not force_refresh and cached is not None and 0 <= now - cached[0] < ttl:
            results_by_provider[provider] = [dict(row) for row in cached[1]]
        else:
            to_fetch.append(provider)
    if to_fetch:
        resolved_bin = binary if binary is not None else codexbar_bin()
        if not resolved_bin and all(p != 'cursor' for p in to_fetch):
            for provider in to_fetch:
                results_by_provider[provider] = []
        elif len(to_fetch) == 1:
            provider = to_fetch[0]
            fresh = _fetch_provider_usage(provider, binary=resolved_bin, runner=runner)
            if fresh:
                _USAGE_CACHE[provider] = (now, fresh)
                results_by_provider[provider] = [dict(row) for row in fresh]
            else:
                cached = _USAGE_CACHE.get(provider)
                if not force_refresh and cached is not None and 0 <= now - cached[0] <= stale_ttl:
                    results_by_provider[provider] = [dict(row) for row in cached[1]]
                else:
                    _USAGE_CACHE[provider] = (now, [])
                    results_by_provider[provider] = []
        else:
            with ThreadPoolExecutor(max_workers=min(4, len(to_fetch))) as pool:
                futures = {
                    provider: pool.submit(_fetch_provider_usage, provider, resolved_bin, runner)
                    for provider in to_fetch
                }
                for provider, future in futures.items():
                    try:
                        fresh = future.result()
                    except Exception:
                        fresh = []
                    if fresh:
                        _USAGE_CACHE[provider] = (now, fresh)
                        results_by_provider[provider] = [dict(row) for row in fresh]
                    else:
                        cached = _USAGE_CACHE.get(provider)
                        if not force_refresh and cached is not None and 0 <= now - cached[0] <= stale_ttl:
                            results_by_provider[provider] = [dict(row) for row in cached[1]]
                        else:
                            _USAGE_CACHE[provider] = (now, [])
                            results_by_provider[provider] = []
    accounts = []
    timestamps = []
    for provider in wanted:
        accounts.extend(results_by_provider.get(provider, ()))
        cached = _USAGE_CACHE.get(provider)
        if cached is not None:
            timestamps.append(int(cached[0]))
    return {
        'ok': True,
        'providers': wanted,
        'accounts': accounts,
        'updated_at': max(timestamps) if timestamps else int(now),
    }



_USAGE_SNAPSHOT_LOCK = threading.RLock()
_USAGE_REFRESHING = set()
_USAGE_REFRESH_ATTEMPTS = {}
_USAGE_SNAPSHOT_SOURCES = {}
_USAGE_DISK_READ = {}
_USAGE_RETRY_SECONDS = 30.0
_USAGE_PERSIST_MAX_AGE = 86400.0


def usage_snapshot_path():
    return STATE / 'usage-cache.json'


def usage_timestamp(value, swift=False):
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            stamp = float(value) + (978307200 if swift else 0)
            return stamp if 0 <= stamp < float('inf') else None
        if isinstance(value, str) and value:
            return datetime.datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _usage_cached_rows(rows, provider, observed, now, max_age):
    valid = []
    if not isinstance(rows, list):
        return valid
    for row in rows[:100]:
        if not isinstance(row, dict) or row.get('provider') != provider or not row.get('windows'):
            continue
        scope = os.environ.get('TMUX_ATTN_AGY_AUTH_SCOPE', 'inherit')
        if provider == 'antigravity' and scope in ('file', 'keychain') and row.get('auth_scope') != scope:
            continue
        sampled = usage_timestamp(row.get('updatedAt')) or usage_timestamp(row.get('observed_at')) or observed
        if sampled is None or not -60 <= now - sampled <= max_age:
            continue
        windows = row.get('windows')
        if not isinstance(windows, list) or not all(isinstance(w, dict) and isinstance(w.get('usedPercent'), (int, float))
                                                   and 0 <= w['usedPercent'] <= 100 for w in windows):
            continue
        if any(not w.get('resetsAt') and w.get('resetDescription') for w in windows):
            enriched = []
            for w in windows:
                if not w.get('resetsAt') and w.get('resetDescription'):
                    win_mins = w.get('windowMinutes')
                    parsed_reset = _parse_reset_description(w.get('resetDescription'), now_s=sampled, window_minutes=win_mins)
                    if parsed_reset:
                        w = {**w, 'resetsAt': parsed_reset}
                        pace = w.get('pace')
                        if not isinstance(pace, dict) or pace.get('willLastToReset') is None:
                            synthesized = _pace_from_window(w['usedPercent'], parsed_reset, win_mins, now_s=sampled)
                            if synthesized is not None:
                                w['pace'] = synthesized
                enriched.append(w)
            row = {**row, 'windows': enriched}
        valid.append({**row, 'observed_at': sampled, 'stale': bool(row.get('stale')) or now - sampled > _USAGE_TTL})
    return valid



def _merge_usage_accounts(provider, rows, previous, now, source):
    """Merge individual account observations; a partial source cannot erase other accounts."""
    old = _usage_cached_rows(previous[1], provider, previous[0], now, _USAGE_PERSIST_MAX_AGE) if previous else []
    scope = os.environ.get('TMUX_ATTN_AGY_AUTH_SCOPE', 'inherit')
    if provider == 'antigravity' and scope in ('file', 'keychain'):
        rows = [row for row in rows if row.get('auth_scope') == scope]
    identity = lambda row: str(row.get('account') or row.get('label') or provider).strip().casefold()
    known = any(identity(row) != provider for row in [*old, *rows])
    prior = {identity(row): row for row in old if not known or identity(row) != provider}
    incoming = {identity(row): row for row in rows if not known or identity(row) != provider}
    anonymous = next((row for row in rows if identity(row) == provider), None)
    if anonymous and not incoming and len(prior) == 1:
        key, former = next(iter(prior.items()))
        incoming[key] = {**former, **anonymous, 'account': former.get('account') or key,
                         'label': former.get('label') or former.get('account') or key,
                         'plan': anonymous.get('plan') or former.get('plan') or '',
                         'stale': bool(anonymous.get('stale')) or now - anonymous['observed_at'] > _USAGE_TTL}
    elif anonymous and known and not incoming:
        return old  # An unscoped widget cannot identify one of several accounts.
    merged = []
    for key in dict.fromkeys([*prior, *incoming]):
        former, current = prior.get(key), incoming.get(key)
        if current and (not former or current['observed_at'] > former['observed_at']
                        or (source == 'live' and current['observed_at'] == former['observed_at'])):
            merged.append({**current, 'source': source})
        elif former:
            merged.append({**former, 'stale': bool(former.get('stale')) or key not in incoming,
                           'source': former.get('source') or _USAGE_SNAPSHOT_SOURCES.get(provider, 'saved-cache')})
    return merged

def _read_usage_json(path):
    try:
        if path.stat().st_size > 2 * 1024 * 1024:
            return None
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, UnicodeError):
        return None


def _persist_usage_snapshots():
    path = usage_snapshot_path()
    providers = {p: {'observed_at': at, 'accounts': rows} for p, (at, rows) in _USAGE_CACHE.items() if rows}
    if not providers:
        return
    temp = path.with_name(f'.{path.name}.{os.getpid()}.{threading.get_ident()}')
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, 'w') as handle:
            json.dump({'version': 1, 'providers': providers}, handle, ensure_ascii=False)
        os.replace(temp, path)
    except (OSError, ValueError):
        pass
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def seed_usage_snapshot(payload, now=None):
    """Preserve a previously observed normalized snapshot without fetching credentials."""
    now = time.time() if now is None else float(now)
    if not isinstance(payload, dict):
        return
    fallback = usage_timestamp(payload.get('updated_at'))
    with _USAGE_SNAPSHOT_LOCK:
        for provider in USAGE_PROVIDERS:
            rows = _usage_cached_rows([r for r in payload.get('accounts', []) if isinstance(r, dict)
                                       and r.get('provider') == provider], provider, fallback, now, _USAGE_PERSIST_MAX_AGE)
            if rows:
                merged = _merge_usage_accounts(provider, rows, _USAGE_CACHE.get(provider), now, 'saved-cache')
                if merged:
                    _USAGE_CACHE[provider] = (max(row['observed_at'] for row in merged), merged)
                    _USAGE_SNAPSHOT_SOURCES[provider] = 'saved-cache'
        _persist_usage_snapshots()


def _load_usage_snapshots(now):
    path = usage_snapshot_path()
    try:
        stamp = path.stat().st_mtime_ns
    except OSError:
        stamp = None
    if _USAGE_DISK_READ.get(str(path)) == stamp:
        return
    _USAGE_DISK_READ[str(path)] = stamp
    payload = _read_usage_json(path)
    if not payload or payload.get('version') != 1 or not isinstance(payload.get('providers'), dict):
        return
    for provider, item in payload['providers'].items():
        if provider not in USAGE_PROVIDERS or not isinstance(item, dict):
            continue
        rows = _usage_cached_rows(item.get('accounts'), provider, usage_timestamp(item.get('observed_at')),
                                  now, _USAGE_PERSIST_MAX_AGE)
        if rows:
            previous = _USAGE_CACHE.get(provider)
            merged = _merge_usage_accounts(provider, rows, previous, now, 'saved-cache')
            if merged and (not previous or merged != previous[1]):
                _USAGE_CACHE[provider] = (max(row['observed_at'] for row in merged), merged)
                _USAGE_SNAPSHOT_SOURCES[provider] = 'saved-cache'


def _codexbar_snapshot_account(provider, usage, observed, account=''):
    usage = dict(usage)
    usage['updatedAt'] = datetime.datetime.fromtimestamp(observed, datetime.timezone.utc).isoformat()
    for key in ('primary', 'secondary', 'tertiary'):
        if isinstance(usage.get(key), dict):
            usage[key] = dict(usage[key])
            reset = usage[key].get('resetsAt')
            if isinstance(reset, (int, float)):
                at = usage_timestamp(reset, swift=True)
                try:
                    usage[key]['resetsAt'] = datetime.datetime.fromtimestamp(at, datetime.timezone.utc).isoformat() if at is not None else ''
                except (ValueError, OverflowError, OSError):
                    usage[key]['resetsAt'] = ''
    try:
        row = _normalize_usage_account({'provider': provider, 'account': account, 'usage': usage}, provider)
    except (ValueError, OverflowError, TypeError):
        return None
    return {**row, 'observed_at': observed} if row else None


def _read_codexbar_widgets(home):
    root = Path(home) / 'Library/Group Containers'
    try:
        paths = list(root.glob('*.com.steipete.codexbar/widget-snapshot.json'))[:5]
    except OSError:
        return []
    return [widget for path in paths if (widget := _read_usage_json(path))]


class CodexbarWidgetCache:
    """Protected macOS exports may block in open(); keep that I/O out of HTTP."""

    def __init__(self, timeout=1.5, ttl=30.0, max_workers=2):
        self.timeout, self.ttl, self.max_workers = timeout, ttl, max_workers
        self.lock = threading.Lock()
        self.cache, self.active, self.retry_at = {}, set(), {}

    def get(self, home):
        key = str(home)
        with self.lock:
            if (key not in self.active and len(self.active) < self.max_workers
                    and time.monotonic() >= self.retry_at.get(key, 0)):
                self.active.add(key)
                try:
                    threading.Thread(target=self._refresh, args=(key,), daemon=True,
                                     name='codexbar-widgets').start()
                except RuntimeError:
                    self.active.discard(key)
                    self.retry_at[key] = time.monotonic() + self.ttl
            return self.cache.get(key, [])

    def _command(self, home):
        return [sys.executable, str(ROOT / 'attention.py'), 'codexbar-widgets', home]

    def _refresh(self, home):
        proc = None
        try:
            proc = subprocess.Popen(self._command(home), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            output, _ = proc.communicate(timeout=self.timeout)
            widgets = json.loads(output)
            if proc.returncode or not isinstance(widgets, list) or not all(isinstance(w, dict) for w in widgets):
                raise ValueError('invalid widget snapshot')
            with self.lock:
                self.cache[home] = widgets[:5]
        except (OSError, ValueError, subprocess.SubprocessError):
            pass  # Retain previous samples; their source dates still bound validity.
        finally:
            with self.lock:
                self.retry_at[home] = time.monotonic() + self.ttl
            if proc is not None:
                if proc.poll() is None:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                # A child stuck in kernel I/O retains its slot until actually reaped.
                proc.wait()
                if proc.stdout is not None:
                    proc.stdout.close()
            with self.lock:
                self.active.discard(home)


_CODEXBAR_WIDGETS = CodexbarWidgetCache()


def codexbar_snapshot_accounts(now=None, home=None):
    """Read only quota snapshot exports, never credential/config or cost-history files."""
    now = time.time() if now is None else float(now)
    home = Path(home or user_home())
    grouped = {}
    codex = _read_usage_json(home / 'Library/Application Support/CodexBar/codex-account-snapshots.json')
    if codex and isinstance(codex.get('records'), list):
        for record in codex['records'][:100]:
            if not isinstance(record, dict) or not isinstance(record.get('snapshot'), dict):
                continue
            usage = record['snapshot']
            at = usage_timestamp(usage.get('updatedAt'), swift=True)
            if at is not None and -60 <= now - at <= _USAGE_STALE_TTL:
                row = _codexbar_snapshot_account('codex', usage, at)
                if row:
                    grouped.setdefault('codex', []).append(row)
    for widget in _CODEXBAR_WIDGETS.get(home):
        if not widget or not isinstance(widget.get('entries'), list):
            continue
        for entry in widget['entries'][:100]:
            if not isinstance(entry, dict):
                continue
            provider = entry.get('provider')
            at = usage_timestamp(entry.get('updatedAt'))
            if provider not in USAGE_PROVIDERS or provider in grouped or at is None or not -60 <= now - at <= _USAGE_STALE_TTL:
                continue
            usage = {key: entry[key] for key in ('primary', 'secondary', 'tertiary') if key in entry}
            # Keep exported period titles when the widget supplies corresponding rows.
            labels = {}
            for key, window in usage.items():
                for item in entry.get('usageRows', []):
                    if isinstance(item, dict) and item.get('window') == window and item.get('title'):
                        labels[key] = item['title']
            row = _codexbar_snapshot_account(provider, usage, at)
            if row:
                for window in row['windows']:
                    if window['key'] in labels:
                        window['label'] = labels[window['key']]
                grouped[provider] = [row]
    return grouped


def _refresh_usage_snapshot(provider):
    try:
        fresh = _fetch_provider_usage(provider)
        now = time.time()
        rows = _usage_cached_rows([{**r, 'observed_at': usage_timestamp(r.get('observed_at')) or usage_timestamp(r.get('updatedAt')) or now,
                                    'stale': False} for r in fresh], provider, now, now, _USAGE_PERSIST_MAX_AGE)
        if rows:
            with _USAGE_SNAPSHOT_LOCK:
                previous = _USAGE_CACHE.get(provider)
                merged = _merge_usage_accounts(provider, rows, previous, now, 'live')
                if merged and (not previous or merged != previous[1]):
                    _USAGE_CACHE[provider] = (max(row['observed_at'] for row in merged), merged)
                    _USAGE_SNAPSHOT_SOURCES[provider] = 'live'
                    _persist_usage_snapshots()
    except Exception:
        pass
    finally:
        with _USAGE_SNAPSHOT_LOCK:
            _USAGE_REFRESH_ATTEMPTS[provider] = time.time()
            _USAGE_REFRESHING.discard(provider)


def usage_snapshot_payload(providers, force_refresh=False, now=None):
    """Return observed quota immediately; refresh missing/stale sources off the request thread."""
    now = time.time() if now is None else float(now)
    wanted = parse_usage_providers(providers)
    accounts, statuses = [], {}
    with _USAGE_SNAPSHOT_LOCK:
        _load_usage_snapshots(now)
        imported = codexbar_snapshot_accounts(now)
        for provider, rows in imported.items():
            previous = _USAGE_CACHE.get(provider)
            merged = _merge_usage_accounts(provider, rows, previous, now, 'codexbar-cache')
            if merged and (not previous or merged != previous[1]):
                _USAGE_CACHE[provider] = (max(row['observed_at'] for row in merged), merged)
                _USAGE_SNAPSHOT_SOURCES[provider] = 'codexbar-cache'
        for provider in wanted:
            cached = _USAGE_CACHE.get(provider)
            rows = _usage_cached_rows(cached[1], provider, cached[0], now, _USAGE_PERSIST_MAX_AGE) if cached else []
            stale = not rows or any(row.get('stale') or now - row['observed_at'] > _USAGE_TTL for row in rows)
            partial_export = _USAGE_SNAPSHOT_SOURCES.get(provider) == 'codexbar-cache' or any(
                row.get('source') == 'codexbar-cache' for row in rows)
            if ((force_refresh or stale or partial_export) and provider not in _USAGE_REFRESHING
                    and now - _USAGE_REFRESH_ATTEMPTS.get(provider, 0) >= _USAGE_RETRY_SECONDS):
                _USAGE_REFRESHING.add(provider)
                _USAGE_REFRESH_ATTEMPTS[provider] = now
                threading.Thread(target=_refresh_usage_snapshot, args=(provider,), daemon=True).start()
            source = _USAGE_SNAPSHOT_SOURCES.get(provider, 'live' if rows else 'none')
            accounts.extend({**row, 'source': row.get('source') or source} for row in rows)
            statuses[provider] = {'state': 'refreshing' if provider in _USAGE_REFRESHING else 'ready' if rows and not stale else 'unavailable',
                                  'source': source, 'observed_at': max((r['observed_at'] for r in rows), default=None)}
            fetch_error = _USAGE_FETCH_ERRORS.get(provider)
            if fetch_error:
                statuses[provider]['last_error'] = dict(fetch_error)
        _persist_usage_snapshots()
    return {'ok': True, 'providers': wanted, 'accounts': accounts, 'provider_status': statuses,
            'updated_at': int(max((r['observed_at'] for r in accounts), default=now))}

DRAFT_MAX_TEXT = MAX_SEND_CHARS
DRAFT_MAX_NAME = 255


def web_later_db():
    """Web-only grouping; no pane event, tmux status, or hook reads this database."""
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    con = sqlite3.connect(STATE / 'web-later.sqlite3', timeout=3)
    try:
        con.execute('''CREATE TABLE IF NOT EXISTS later (
            host TEXT NOT NULL, pane TEXT NOT NULL, pid TEXT NOT NULL,
            revision INTEGER NOT NULL, PRIMARY KEY(host,pane,pid))''')
        con.execute('''CREATE TABLE IF NOT EXISTS workstreams (
            host TEXT NOT NULL, pane TEXT NOT NULL, pid TEXT NOT NULL,
            label TEXT NOT NULL, PRIMARY KEY(host,pane,pid))''')
        con.execute('''CREATE TABLE IF NOT EXISTS handled_actions (
            host TEXT NOT NULL, pane TEXT NOT NULL, pid TEXT NOT NULL,
            revision INTEGER NOT NULL, item_id TEXT NOT NULL, handled_at INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(host,pane,pid,revision,item_id))''')
        columns = {row[1] for row in con.execute('PRAGMA table_info(handled_actions)')}
        if 'handled_at' not in columns:
            con.execute('ALTER TABLE handled_actions ADD COLUMN handled_at INTEGER NOT NULL DEFAULT 0')
            # Rows from before the column existed start their offline window now, not expired on sight.
            con.execute('UPDATE handled_actions SET handled_at=? WHERE handled_at=0', (int(time.time()),))
        con.execute('''CREATE TABLE IF NOT EXISTS drafts (
            host TEXT NOT NULL, pane TEXT NOT NULL, pid TEXT NOT NULL,
            text TEXT NOT NULL, attachments TEXT NOT NULL, updated_at INTEGER NOT NULL,
            PRIMARY KEY(host,pane,pid))''')
        con.execute('''CREATE TABLE IF NOT EXISTS suggestion_outcomes (
            outcome TEXT PRIMARY KEY, count INTEGER NOT NULL)''')
        con.execute('''CREATE TABLE IF NOT EXISTS sent_attachments (
            pane TEXT NOT NULL, pid TEXT NOT NULL, sent_at INTEGER NOT NULL,
            text TEXT NOT NULL, items TEXT NOT NULL)''')
        con.execute('CREATE INDEX IF NOT EXISTS sent_attachments_pane ON sent_attachments(pane, pid, sent_at)')
        con.execute('''CREATE TABLE IF NOT EXISTS quick_replies (
            id TEXT PRIMARY KEY,
            text TEXT NOT NULL,
            label TEXT NOT NULL DEFAULT '',
            auto_send INTEGER NOT NULL DEFAULT 0,
            agent TEXT NOT NULL DEFAULT '',
            sort_order INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL DEFAULT 0)''')
        con.execute('''CREATE TABLE IF NOT EXISTS sent_phrases (
            norm TEXT PRIMARY KEY,
            text TEXT NOT NULL,
            count INTEGER NOT NULL DEFAULT 0,
            last_used INTEGER NOT NULL DEFAULT 0,
            agent TEXT NOT NULL DEFAULT '',
            hidden INTEGER NOT NULL DEFAULT 0)''')
        return con
    except Exception:
        con.close()
        raise


def web_later_key(agent):
    return (str(agent.get('host') or ''), str(agent.get('pane') or ''), str(agent.get('pid') or ''))


SHA256_RE = re.compile(r'^[0-9a-f]{64}\Z')


def sanitize_draft_attachments(value):
    """Keep only sendable attachment refs; drop anything the send path would reject."""
    if not isinstance(value, list) or len(value) > MAX_IMAGES:
        return None
    safe, seen = [], set()
    for item in value:
        if not isinstance(item, dict):
            return None
        upload_id = item.get('id')
        name = item.get('name')
        kind = item.get('kind')
        if (kind not in ('image', 'file') or not isinstance(upload_id, str)
                or not isinstance(name, str) or not name or len(name) > DRAFT_MAX_NAME
                or upload_id in seen):
            return None
        if kind == 'image' and not IMAGE_ID_RE.match(upload_id):
            return None
        if kind == 'file' and not FILE_ID_RE.match(upload_id):
            return None
        seen.add(upload_id)
        entry = {'id': upload_id, 'name': clean(name, DRAFT_MAX_NAME), 'kind': kind}
        size = item.get('size')
        if type(size) is int and 0 < size <= MAX_UPLOAD_BYTES:
            entry['size'] = size
        for digest_key in ('sha256', 'raw_sha256'):
            digest = item.get(digest_key)
            if isinstance(digest, str) and SHA256_RE.match(digest):
                entry[digest_key] = digest
        safe.append(entry)
    return safe


def enrich_draft_attachments(host, attachments):
    """Fill missing size/sha256 for local stored uploads so older drafts still deduplicate."""
    if not attachments or (host and host != local_host_name()):
        return attachments
    enriched = []
    for item in attachments:
        if item.get('sha256') and item.get('size'):
            enriched.append(item)
            continue
        path = upload_path(item['id'])
        if not path:
            enriched.append(item)
            continue
        try:
            data = path.read_bytes()
        except OSError:
            enriched.append(item)
            continue
        entry = dict(item)
        if not entry.get('size') and 0 < len(data) <= MAX_UPLOAD_BYTES:
            entry['size'] = len(data)
        if not entry.get('sha256') and data:
            entry['sha256'] = hashlib.sha256(data).hexdigest()
        enriched.append(entry)
    return enriched


def empty_web_draft():
    return {'text': '', 'attachments': [], 'updated_at': 0}


def read_web_draft(host, pane, pid):
    with closing(web_later_db()) as con:
        row = con.execute(
            'SELECT text, attachments, updated_at FROM drafts WHERE host=? AND pane=? AND pid=?',
            (host, pane, pid)).fetchone()
    if not row:
        return empty_web_draft()
    text, raw_attachments, updated_at = row
    try:
        attachments = sanitize_draft_attachments(json.loads(raw_attachments))
    except (TypeError, ValueError):
        attachments = None
    if (not isinstance(text, str) or type(updated_at) is not int or updated_at < 1
            or attachments is None):
        return empty_web_draft()
    return {'text': text, 'attachments': attachments, 'updated_at': updated_at}


def clear_web_draft(host, pane, pid):
    with closing(web_later_db()) as con, con:
        con.execute('DELETE FROM drafts WHERE host=? AND pane=? AND pid=?', (host, pane, pid))


# Attachments of web sends, so the history can show them next to the matching user message.
# The transcript only keeps the text (and pasted paths), so this ledger is the source of names and thumbnails.
SENT_ATTACHMENTS_PER_PANE = 50
SENT_TEXT_MAX = 4000


def sent_attachment_items(images, files, attachments):
    """[{id, name, kind}] for the ids a send carried, named from the client's attachment list."""
    names = {item['id']: item for item in (attachments or [])}
    items = []
    for kind, ids in (('image', images), ('file', files)):
        for upload_id in ids or []:
            known = names.get(upload_id) or {}
            items.append({'id': upload_id, 'name': known.get('name') or upload_id, 'kind': kind})
    return items


def record_sent_attachments(pane, pid, text, items, now=None):
    if not items:
        return
    now = int(time.time() if now is None else now)
    pid = str(pid)
    payload = json.dumps(items, ensure_ascii=False, separators=(',', ':'))
    with closing(web_later_db()) as con, con:
        con.execute('DELETE FROM sent_attachments WHERE sent_at < ?', (now - UPLOAD_TTL_SECONDS,))
        con.execute('INSERT INTO sent_attachments(pane,pid,sent_at,text,items) VALUES(?,?,?,?,?)',
                    (pane, pid, now, normalize_preview(text)[:SENT_TEXT_MAX], payload))
        con.execute('''DELETE FROM sent_attachments WHERE pane=? AND pid=? AND rowid NOT IN (
            SELECT rowid FROM sent_attachments WHERE pane=? AND pid=? ORDER BY rowid DESC LIMIT ?)''',
                    (pane, pid, pane, pid, SENT_ATTACHMENTS_PER_PANE))


def prune_sent_attachments(now=None):
    """Drop ledger rows whose uploads have expired. Runs at web start, so idle panes do not keep them."""
    now = int(time.time() if now is None else now)
    with closing(web_later_db()) as con, con:
        con.execute('DELETE FROM sent_attachments WHERE sent_at < ?', (now - UPLOAD_TTL_SECONDS,))


def sent_attachment_records(pane, pid, now=None):
    """Recent web sends for a pane, newest first: [{'text', 'items'}]."""
    now = int(time.time() if now is None else now)
    with closing(web_later_db()) as con:
        rows = con.execute(
            'SELECT text, items FROM sent_attachments WHERE pane=? AND pid=? AND sent_at>=? ORDER BY rowid DESC LIMIT ?',
            (pane, str(pid), now - UPLOAD_TTL_SECONDS, SENT_ATTACHMENTS_PER_PANE)).fetchall()
    records = []
    for text, raw in rows:
        try:
            items = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(items, list) and items:
            records.append({'text': text, 'items': items})
    return records


def sent_text_matches(user, sent):
    """Does a transcript user message (normalised, maybe clipped to '…') come from a send with this text?"""
    key = sent or ATTACHMENT_ONLY_TEXT
    if user == key:
        return True
    if not sent or not user:
        return False
    if user.endswith('…'):
        prefix = user[:-1].rstrip()
        return bool(prefix) and sent.startswith(prefix)
    # The agent may append text of its own (for example a pasted path it kept as text).
    return user.startswith(sent)


def match_sent_attachments(users, records):
    """Per user message, in the same order as `users`, the items of the send it came from ([] if none)."""
    free = list(records)
    matched = [[] for _ in users]
    for index in reversed(range(len(users))):
        user = normalize_preview(users[index])
        for position, record in enumerate(free):
            if sent_text_matches(user, record['text']):
                matched[index] = record['items']
                del free[position]
                break
    return matched


def preview_with_sent_attachments(preview, pane, pid):
    """Add `attachments`, aligned with `users`, to a sheet preview. Never fails the preview itself."""
    users = preview.get('users') or []
    if not users:
        return preview
    try:
        records = sent_attachment_records(pane, pid)
        preview['attachments'] = match_sent_attachments(users, records) if records else [[] for _ in users]
    except sqlite3.Error as exc:
        STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
        append_capped_log(STATE / 'hook-errors.log', f'{time.time():.0f} sent attachments: {type(exc).__name__}: {exc}\n')
        preview['attachments'] = [[] for _ in users]
    return preview


def write_web_draft(host, pane, pid, text, attachments, updated_at):
    """Last-write-wins by updated_at; empty drafts delete the row."""
    current = read_web_draft(host, pane, pid)
    if current['updated_at'] > updated_at:
        return current
    if not text and not attachments:
        clear_web_draft(host, pane, pid)
        return empty_web_draft()
    with closing(web_later_db()) as con, con:
        con.execute(
            'INSERT OR REPLACE INTO drafts(host,pane,pid,text,attachments,updated_at) VALUES(?,?,?,?,?,?)',
            (host, pane, pid, text, json.dumps(attachments, ensure_ascii=False, separators=(',', ':')),
             updated_at))
    return {'text': text, 'attachments': attachments, 'updated_at': updated_at}


def prune_web_drafts(con, agents, online):
    """Drop drafts whose pane disappeared while its host is still reachable."""
    for host, pane, pid in con.execute('SELECT host,pane,pid FROM drafts').fetchall():
        if host in online and (host, pane, pid) not in agents:
            con.execute('DELETE FROM drafts WHERE host=? AND pane=? AND pid=?', (host, pane, pid))


def dispatch_web_draft(payload):
    """Persist or clear a composer draft shared across browsers on this web hub."""
    if not isinstance(payload, dict):
        return 400, {'ok': False, 'error': 'invalid json'}
    host = clean(str(payload.get('host') or ''))
    pane = clean(payload.get('pane') or '')
    pid = clean(str(payload.get('pid') or ''))
    if not pane or not pid or len(host) > 240 or len(pane) > 240 or len(pid) > 240:
        return 400, {'ok': False, 'error': 'host, pane, and pid are required'}
    action = payload.get('action') or 'save'
    if action not in ('save', 'clear'):
        return 400, {'ok': False, 'error': 'action must be save or clear'}
    if action == 'clear':
        # Force-clear is reserved for successful send; clients clear via empty save + updated_at.
        clear_web_draft(host, pane, pid)
        return 200, {'ok': True, 'draft': empty_web_draft()}
    text = payload.get('text')
    updated_at = payload.get('updated_at')
    attachments = sanitize_draft_attachments(payload.get('attachments') or [])
    if not isinstance(text, str) or len(text) > DRAFT_MAX_TEXT:
        return 400, {'ok': False, 'error': f'text must be at most {DRAFT_MAX_TEXT} characters'}
    if has_control_chars(text, '\n\r\t'):
        return 400, {'ok': False, 'error': 'text contains control characters'}
    if type(updated_at) is not int or updated_at < 1:
        return 400, {'ok': False, 'error': 'positive integer updated_at required'}
    if attachments is None:
        return 400, {'ok': False, 'error': 'invalid attachments'}
    draft = write_web_draft(host, pane, pid, text, attachments, updated_at)
    return 200, {'ok': True, 'draft': draft}


def draft_get_response(query):
    host = clean(str(query.get('host', [''])[0] or ''))
    pane = clean(query.get('pane', [''])[0] or '')
    pid = clean(str(query.get('pid', [''])[0] or ''))
    if not pane or not pid or len(host) > 240 or len(pane) > 240 or len(pid) > 240:
        return 400, {'ok': False, 'error': 'host, pane, and pid are required'}
    draft = read_web_draft(host, pane, pid)
    if draft['attachments']:
        draft = {**draft, 'attachments': enrich_draft_attachments(host, draft['attachments'])}
    return 200, {'ok': True, 'draft': draft}


QUICK_REPLY_MAX_ITEMS = 60
QUICK_REPLY_MAX_TEXT = 300
QUICK_REPLY_MAX_LABEL = 40
QUICK_REPLY_LEARN_MIN_CHARS = 2
QUICK_REPLY_LEARN_MAX_CHARS = 100
QUICK_REPLY_LEARN_MIN_COUNT = 2
QUICK_REPLY_AUTO_LIMIT = 8
QUICK_REPLY_MAX_LEARNED_ROWS = 500
QUICK_REPLY_MAX_HIDDEN_ROWS = 200
QUICK_REPLY_AGENTS = frozenset({'', 'claude', 'codex', 'pi', 'opencode', 'agent', 'agy', 'grok'})
QUICK_REPLY_ID_RE = re.compile(r'^qr-[0-9a-f]{8,24}\Z')
_QR_PURE_URL_RE = re.compile(r'^https?://\S+\Z', re.I)
_QR_SECRET_RE = re.compile(
    r'(?:\bsk-[A-Za-z0-9_-]{12,}|\bgh[pousr]_[A-Za-z0-9]{16,}|\bgithub_pat_[A-Za-z0-9_]{20,}'
    r'|\bxox[baprs]-[A-Za-z0-9-]{12,}|\bAIza[0-9A-Za-z_-]{20,}|\bAKIA[0-9A-Z]{16}\b'
    r'|\bBearer\s+[A-Za-z0-9._~+/-]{16,}|-----BEGIN\s+[A-Z ]+-----'
    r'|\b(?:password|passwd|secret|api[_-]?key|access[_-]?token)\s*[:=]\s*\S+)',
    re.I,
)
_QR_LONG_OPAQUE_TOKEN_RE = re.compile(r'(?<!\S)(?=[A-Za-z0-9._+/=-]{36,}(?!\S))(?=[A-Za-z0-9._+/=-]*[A-Za-z])(?=[A-Za-z0-9._+/=-]*[0-9])[A-Za-z0-9._+/=-]+(?!\S)')


def normalize_quick_reply_key(text):
    if not isinstance(text, str):
        return ''
    return re.sub(r'\s+', ' ', text.strip()).lower()


def sanitize_quick_reply_agent(value):
    if value is None or value == '':
        return ''
    if not isinstance(value, str):
        return None
    agent = value.strip().lower()
    if agent == 'cursor':
        agent = 'agent'
    return agent if agent in QUICK_REPLY_AGENTS else None


def sanitize_learnable_phrase(text):
    """Return trimmed short phrase eligible for auto-learned quick replies, or None."""
    if not isinstance(text, str):
        return None
    cleaned = text.replace('\r\n', '\n').replace('\r', '\n').strip()
    if not (QUICK_REPLY_LEARN_MIN_CHARS <= len(cleaned) <= QUICK_REPLY_LEARN_MAX_CHARS):
        return None
    if cleaned.count('\n') > 1:
        return None
    if has_control_chars(cleaned, '\n\t'):
        return None
    if '```' in cleaned:
        return None
    if _QR_PURE_URL_RE.fullmatch(cleaned):
        return None
    if _QR_SECRET_RE.search(cleaned) or _QR_LONG_OPAQUE_TOKEN_RE.search(cleaned):
        return None
    norm = normalize_quick_reply_key(cleaned)
    if len(norm) < QUICK_REPLY_LEARN_MIN_CHARS:
        return None
    return cleaned


def _prune_sent_phrases(con):
    con.execute('''DELETE FROM sent_phrases WHERE hidden=0 AND norm NOT IN (
        SELECT norm FROM sent_phrases WHERE hidden=0 ORDER BY last_used DESC, count DESC LIMIT ?)''',
        (QUICK_REPLY_MAX_LEARNED_ROWS,))
    con.execute('''DELETE FROM sent_phrases WHERE hidden=1 AND norm NOT IN (
        SELECT norm FROM sent_phrases WHERE hidden=1 ORDER BY last_used DESC LIMIT ?)''',
        (QUICK_REPLY_MAX_HIDDEN_ROWS,))


def record_sent_phrase(text, agent='', now=None):
    """Record a short sent message for auto-learned quick replies on the web hub."""
    cleaned = sanitize_learnable_phrase(text)
    if not cleaned:
        return False
    norm = normalize_quick_reply_key(cleaned)
    safe_agent = sanitize_quick_reply_agent(agent) or ''
    ts = int(time.time() if now is None else now)
    with closing(web_later_db()) as con, con:
        con.execute('''INSERT INTO sent_phrases(norm, text, count, last_used, agent, hidden)
            VALUES(?, ?, 1, ?, ?, 0)
            ON CONFLICT(norm) DO UPDATE SET
                text=excluded.text,
                count=sent_phrases.count + 1,
                last_used=MAX(sent_phrases.last_used, excluded.last_used),
                agent=CASE WHEN excluded.agent != '' THEN excluded.agent ELSE sent_phrases.agent END''',
            (norm, cleaned, ts, safe_agent))
        _prune_sent_phrases(con)
    return True


SUGGESTION_OUTCOMES = ('verbatim', 'edited', 'ignored')


def record_suggestion_outcome(payload):
    offered = payload.get('suggestion')
    if not isinstance(offered, str) or not offered.strip() or not payload.get('submit', True):
        return
    if str(payload.get('text') or '').strip() == offered.strip():
        outcome = 'verbatim'
    else:
        outcome = 'edited' if payload.get('suggestion_used') is True else 'ignored'
    with closing(web_later_db()) as con, con:
        con.execute('''INSERT INTO suggestion_outcomes(outcome, count) VALUES(?, 1)
            ON CONFLICT(outcome) DO UPDATE SET count=count+1''', (outcome,))


def read_quick_replies(now=None):
    """Return pinned quick replies plus frecency-ranked auto-learned suggestions."""
    ts = float(time.time() if now is None else now)
    with closing(web_later_db()) as con:
        pinned_rows = con.execute('''SELECT id, text, label, auto_send, agent, sort_order, updated_at
            FROM quick_replies ORDER BY sort_order ASC, updated_at ASC, id ASC''').fetchall()
        learned_rows = con.execute('''SELECT norm, text, count, last_used, agent
            FROM sent_phrases WHERE hidden=0 AND count>=?''', (QUICK_REPLY_LEARN_MIN_COUNT,)).fetchall()
        hidden_count = con.execute('SELECT COUNT(*) FROM sent_phrases WHERE hidden=1').fetchone()[0]
        outcomes = dict(con.execute('SELECT outcome, count FROM suggestion_outcomes').fetchall())
    pinned = [{
        'id': row[0],
        'text': row[1],
        'label': row[2] or '',
        'auto_send': bool(row[3]),
        'agent': row[4] or '',
        'sort_order': int(row[5]),
    } for row in pinned_rows]
    pinned_norms = {normalize_quick_reply_key(item['text']) for item in pinned}
    scored = []
    for norm, text, count, last_used, agent in learned_rows:
        if norm in pinned_norms:
            continue
        age_days = max(0.0, (ts - float(last_used or 0)) / 86400.0)
        score = float(count) / (1.0 + age_days / 14.0)
        scored.append((score, int(count), int(last_used or 0), {
            'norm': norm,
            'text': text,
            'count': int(count),
            'last_used': int(last_used or 0),
            'agent': agent or '',
        }))
    scored.sort(key=lambda item: (-item[0], -item[1], -item[2], item[3]['text']))
    learned = [item[3] for item in scored[:QUICK_REPLY_AUTO_LIMIT]]
    return {'ok': True, 'pinned': pinned, 'learned': learned, 'hidden_count': int(hidden_count),
            'suggestion_outcomes': {name: int(outcomes.get(name, 0)) for name in SUGGESTION_OUTCOMES}}


def _recent_local_transcripts(limit=30):
    """Collect up to `limit` newest local transcript files across active panes and agent stores."""
    candidates = {}
    try:
        with closing(db()) as con:
            rows = con.execute("SELECT transcript_path, agent FROM panes WHERE transcript_path != ''").fetchall()
        for row in rows:
            p = Path(row['transcript_path'])
            if p.is_file():
                try:
                    candidates[str(p)] = (p.stat().st_mtime, p, (row['agent'] or '').lower())
                except OSError:
                    pass
    except (OSError, sqlite3.Error):
        pass
    home = Path.home()
    roots = [
        (home / '.claude' / 'projects', '*.jsonl', 'claude'),
        (home / '.codex' / 'sessions', '*.jsonl', 'codex'),
        (home / '.pi' / 'agent' / 'sessions', '*.jsonl', 'pi'),
        (home / '.gemini' / 'antigravity-cli' / 'brain', 'transcript.jsonl', 'agy'),
    ]
    for root, pattern, agent in roots:
        if not root.is_dir():
            continue
        try:
            for path in root.rglob(pattern):
                if str(path) in candidates:
                    continue
                try:
                    st = path.stat()
                except OSError:
                    continue
                if st.st_size <= 0 or st.st_size > 25 * 1024 * 1024:
                    continue
                candidates[str(path)] = (st.st_mtime, path, agent)
                if len(candidates) >= limit * 4:
                    break
        except OSError:
            continue
    ordered = sorted(candidates.values(), key=lambda item: -item[0])[:limit]
    return [(path, agent, mtime) for mtime, path, agent in ordered]


def import_quick_reply_history(now=None, *, transcript_files=None):
    """Idempotently scan recent transcripts & cached previews to seed auto-learned phrases."""
    ts = int(time.time() if now is None else now)
    counts = {}  # norm -> [text, count, last_used, agent]

    def tally(messages, agent, mtime):
        seen_ts = int(mtime or ts)
        safe_agent = sanitize_quick_reply_agent(agent) or ''
        for msg in messages or []:
            cleaned = sanitize_learnable_phrase(msg)
            if not cleaned:
                continue
            norm = normalize_quick_reply_key(cleaned)
            entry = counts.get(norm)
            if entry is None:
                counts[norm] = [cleaned, 1, seen_ts, safe_agent]
            else:
                entry[1] += 1
                if seen_ts >= entry[2]:
                    entry[0] = cleaned
                    entry[2] = seen_ts
                    if safe_agent:
                        entry[3] = safe_agent

    files = _recent_local_transcripts(limit=30) if transcript_files is None else list(transcript_files)
    scanned_files = 0
    for item in files:
        path, agent, mtime = item if len(item) == 3 else (item[0], item[1], ts)
        users, _ = read_transcript(path, agent)
        if users:
            scanned_files += 1
            tally(users, agent, mtime)

    # Also include cached preview_users for panes whose transcript wasn't on disk.
    if transcript_files is None:
        try:
            with closing(db()) as con:
                rows = con.execute("SELECT preview_users, agent, preview_mtime FROM panes WHERE preview_users != '[]' AND transcript_path = ''").fetchall()
            for row in rows:
                try:
                    users = json.loads(row['preview_users'] or '[]')
                except ValueError:
                    users = []
                if isinstance(users, list) and users:
                    tally(users, row['agent'] or '', row['preview_mtime'] or ts)
        except (OSError, sqlite3.Error):
            pass

    imported = 0
    with closing(web_later_db()) as con, con:
        for norm, (text, count, last_used, agent) in counts.items():
            if count < QUICK_REPLY_LEARN_MIN_COUNT:
                continue
            con.execute('''INSERT INTO sent_phrases(norm, text, count, last_used, agent, hidden)
                VALUES(?, ?, ?, ?, ?, 0)
                ON CONFLICT(norm) DO UPDATE SET
                    text=CASE WHEN excluded.last_used >= sent_phrases.last_used THEN excluded.text ELSE sent_phrases.text END,
                    count=MAX(sent_phrases.count, excluded.count),
                    last_used=MAX(sent_phrases.last_used, excluded.last_used),
                    agent=CASE WHEN excluded.agent != '' THEN excluded.agent ELSE sent_phrases.agent END''',
                (norm, text, count, last_used, agent))
            imported += 1
        _prune_sent_phrases(con)
    return {'scanned_files': scanned_files, 'imported': imported}


def dispatch_quick_replies(payload, now=None):
    """Create, update, reorder, pin, hide, or import hub-synced quick replies."""
    if not isinstance(payload, dict):
        return 400, {'ok': False, 'error': 'invalid json'}
    action = payload.get('action') or ''
    ts = int(time.time() if now is None else now)

    if action == 'save':
        raw_id = payload.get('id') or ''
        if raw_id and (not isinstance(raw_id, str) or not QUICK_REPLY_ID_RE.fullmatch(raw_id)):
            return 400, {'ok': False, 'error': 'invalid quick reply id'}
        raw_text = payload.get('text')
        if not isinstance(raw_text, str):
            return 400, {'ok': False, 'error': 'text is required'}
        text = raw_text.replace('\r\n', '\n').replace('\r', '\n').strip()
        if not text or len(text) > QUICK_REPLY_MAX_TEXT:
            return 400, {'ok': False, 'error': f'text must be 1 to {QUICK_REPLY_MAX_TEXT} characters'}
        if has_control_chars(text, '\n\t'):
            return 400, {'ok': False, 'error': 'text contains control characters'}
        raw_label = payload.get('label', '')
        if not isinstance(raw_label, str) or len(raw_label.strip()) > QUICK_REPLY_MAX_LABEL:
            return 400, {'ok': False, 'error': f'label must be at most {QUICK_REPLY_MAX_LABEL} characters'}
        label = clean(raw_label)
        agent = sanitize_quick_reply_agent(payload.get('agent', ''))
        if agent is None:
            return 400, {'ok': False, 'error': 'invalid agent filter'}
        auto_send = 1 if payload.get('auto_send') else 0
        with closing(web_later_db()) as con, con:
            if raw_id:
                existing = con.execute('SELECT sort_order FROM quick_replies WHERE id=?', (raw_id,)).fetchone()
                if not existing:
                    return 404, {'ok': False, 'error': 'quick reply not found'}
                con.execute('''UPDATE quick_replies
                    SET text=?, label=?, auto_send=?, agent=?, updated_at=? WHERE id=?''',
                    (text, label, auto_send, agent, ts, raw_id))
                saved_id = raw_id
            else:
                norm = normalize_quick_reply_key(text)
                rows = con.execute('SELECT id, text, sort_order FROM quick_replies').fetchall()
                dup = next((row for row in rows if normalize_quick_reply_key(row[1]) == norm), None)
                if dup:
                    saved_id = dup[0]
                    con.execute('''UPDATE quick_replies
                        SET text=?, label=?, auto_send=?, agent=?, updated_at=? WHERE id=?''',
                        (text, label, auto_send, agent, ts, saved_id))
                else:
                    if len(rows) >= QUICK_REPLY_MAX_ITEMS:
                        return 409, {'ok': False, 'error': f'maximum {QUICK_REPLY_MAX_ITEMS} pinned quick replies reached'}
                    next_order = max((int(row[2]) for row in rows), default=-1) + 1
                    saved_id = 'qr-' + secrets.token_hex(6)
                    con.execute('''INSERT INTO quick_replies(id, text, label, auto_send, agent, sort_order, updated_at)
                        VALUES(?, ?, ?, ?, ?, ?, ?)''',
                        (saved_id, text, label, auto_send, agent, next_order, ts))
        result = read_quick_replies(now=ts)
        result['saved_id'] = saved_id
        return 200, result

    if action == 'delete':
        raw_id = payload.get('id') or ''
        if not isinstance(raw_id, str) or not QUICK_REPLY_ID_RE.fullmatch(raw_id):
            return 400, {'ok': False, 'error': 'invalid quick reply id'}
        with closing(web_later_db()) as con, con:
            con.execute('DELETE FROM quick_replies WHERE id=?', (raw_id,))
        return 200, read_quick_replies(now=ts)

    if action == 'reorder':
        ids = payload.get('ids')
        if not isinstance(ids, list) or not all(isinstance(i, str) and QUICK_REPLY_ID_RE.fullmatch(i) for i in ids):
            return 400, {'ok': False, 'error': 'invalid ids list'}
        with closing(web_later_db()) as con, con:
            existing = [row[0] for row in con.execute(
                'SELECT id FROM quick_replies ORDER BY sort_order ASC, updated_at ASC, id ASC').fetchall()]
            seen = set()
            ordered = []
            for item_id in ids:
                if item_id in existing and item_id not in seen:
                    ordered.append(item_id)
                    seen.add(item_id)
            for item_id in existing:
                if item_id not in seen:
                    ordered.append(item_id)
            for index, item_id in enumerate(ordered):
                con.execute('UPDATE quick_replies SET sort_order=? WHERE id=?', (index, item_id))
        return 200, read_quick_replies(now=ts)

    if action == 'pin_learned':
        norm = normalize_quick_reply_key(payload.get('norm') or '')
        if not norm:
            return 400, {'ok': False, 'error': 'norm is required'}
        with closing(web_later_db()) as con:
            row = con.execute('SELECT text FROM sent_phrases WHERE norm=?', (norm,)).fetchone()
        if not row:
            return 404, {'ok': False, 'error': 'learned phrase not found'}
        return dispatch_quick_replies({
            'action': 'save',
            'text': row[0],
            'label': payload.get('label', ''),
            'auto_send': bool(payload.get('auto_send', False)),
            'agent': payload.get('agent', ''),
        }, now=ts)

    if action == 'hide_learned':
        norm = normalize_quick_reply_key(payload.get('norm') or '')
        if not norm:
            return 400, {'ok': False, 'error': 'norm is required'}
        with closing(web_later_db()) as con, con:
            con.execute('UPDATE sent_phrases SET hidden=1 WHERE norm=?', (norm,))
        return 200, read_quick_replies(now=ts)

    if action == 'unhide_all':
        with closing(web_later_db()) as con, con:
            con.execute('UPDATE sent_phrases SET hidden=0 WHERE hidden=1')
        return 200, read_quick_replies(now=ts)

    if action == 'import_history':
        stats = import_quick_reply_history(now=ts)
        result = read_quick_replies(now=ts)
        result.update(stats)
        return 200, result

    return 400, {'ok': False, 'error': 'invalid quick reply action'}

def upload_file_content_type(upload_id):
    ext = Path(upload_id).suffix.lower()
    # Never serve uploaded .html/.htm/.css as renderable types: /api/upload-file is
    # same-origin with the dashboard and has no CSP sandbox (unlike output_file_response).
    return {'.png': 'image/png', '.jpg': 'image/jpeg', '.gif': 'image/gif',
            '.webp': 'image/webp', '.pdf': 'application/pdf',
            '.txt': 'text/plain; charset=utf-8', '.md': 'text/markdown; charset=utf-8',
            '.json': 'application/json', '.csv': 'text/csv; charset=utf-8',
            '.xml': 'application/xml',
            '.zip': 'application/zip', '.gz': 'application/gzip', '.tgz': 'application/gzip',
            '.rtf': 'application/rtf',
            '.mp4': 'video/mp4', '.m4v': 'video/x-m4v', '.mov': 'video/quicktime',
            '.webm': 'video/webm', '.mkv': 'video/x-matroska', '.avi': 'video/x-msvideo',
            '.ogv': 'video/ogg'}.get(ext, 'application/octet-stream')


def parse_byte_range(header, total):
    """Parse one HTTP Range header ('bytes=start-end'); return (start, end), None, or 'invalid'."""
    if not header or not isinstance(header, str) or total <= 0:
        return None
    raw = header.strip()
    if not raw.lower().startswith('bytes='):
        return None
    spec = raw[6:].strip()
    if not spec or ',' in spec or '-' not in spec:
        return None
    start_s, end_s = spec.split('-', 1)
    start_s, end_s = start_s.strip(), end_s.strip()
    try:
        if not start_s:
            if not end_s:
                return 'invalid'
            suffix = int(end_s)
            if suffix <= 0:
                return 'invalid'
            start = max(0, total - suffix)
            end = total - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else total - 1
    except ValueError:
        return 'invalid'
    if start < 0 or end < start or start >= total:
        return 'invalid'
    return start, min(end, total - 1)


def apply_byte_range(data, headers, range_header):
    """Slice a full 200 payload for an HTTP Range request (needed for mobile <video> playback)."""
    total = len(data)
    base_headers = {**headers, 'Accept-Ranges': 'bytes'}
    if not range_header:
        return 200, data, base_headers
    parsed = parse_byte_range(range_header, total)
    if parsed is None:
        return 200, data, base_headers
    if parsed == 'invalid':
        return 416, b'Range Not Satisfiable', {
            'Content-Range': f'bytes */{total}',
            'Accept-Ranges': 'bytes',
        }
    start, end = parsed
    return 206, data[start:end + 1], {
        **base_headers,
        'Content-Range': f'bytes {start}-{end}/{total}',
    }


def upload_file_response(query, fleet_only=False, range_header=None):
    """Serve a previously uploaded attachment for draft previews; never an arbitrary path."""
    host, pane, pid, upload_id = (query.get(key, [''])[0] for key in ('host', 'pane', 'pid', 'id'))
    if (any(not isinstance(value, str) or len(value) > 240 for value in (host, pane, pid))
            or not pane or not pid or not isinstance(upload_id, str) or not UPLOAD_ID_RE.match(upload_id)):
        return 400, b'host, pane, pid, and id are required', {}
    local = local_host_name()
    if host and host != local:
        peer = next((row for row in load_peers() if row['name'] == host), None)
        if not peer:
            return 404, b'Unknown host', {}
        url = peer['url'].rstrip('/') + '/api/upload-file?' + urlencode({
            'pane': pane, 'pid': pid, 'id': upload_id})
        try:
            with peer_urlopen(Request(url), timeout=PEER_ATTACHMENT_UPLOAD_TIMEOUT) as response:
                data = response.read(MAX_UPLOAD_BYTES + 1)
                if len(data) > MAX_UPLOAD_BYTES:
                    return 413, b'Upload too large', {}
                headers = {key: response.headers[key] for key in (
                    'Content-Type', 'Content-Disposition', 'X-Content-Type-Options', 'Referrer-Policy')
                    if key in response.headers}
                if 'Content-Type' not in headers:
                    return 502, b'Update tmux-attn on the source host to preview drafts', {}
                return apply_byte_range(data, headers, range_header)
        except HTTPError as exc:
            with exc:
                if exc.code == 404:
                    return 404, b'Upload not found, or source host needs a tmux-attn update', {}
                return exc.code, exc.read(4096), {}
        except Exception:
            return 502, b'Source host unavailable; retry when it is online', {}
    if fleet_only:
        return 400, b'Source host required', {}
    path = upload_path(upload_id)
    if not path:
        return 404, b'Upload not found', {}
    try:
        data = path.read_bytes()
    except OSError:
        return 404, b'Upload not found', {}
    if len(data) > MAX_UPLOAD_BYTES:
        return 413, b'Upload too large', {}
    content_type = upload_file_content_type(upload_id)
    disposition = 'inline' if (content_type.startswith(('image/', 'video/'))
                               or content_type == 'application/pdf') else 'attachment'
    headers = {
        'Content-Type': content_type,
        'Content-Disposition': f"{disposition}; filename*=UTF-8''{quote(upload_id, safe='')}",
        'X-Content-Type-Options': 'nosniff',
        'Referrer-Policy': 'no-referrer',
    }
    return apply_byte_range(data, headers, range_header)


def web_later_fleet(fleet):
    """Mark live cards and release them when their agent changes or their pane closes."""
    agents = {web_later_key(agent): agent for agent in fleet['agents'] if agent.get('tracked')}
    online = {host['name'] for host in fleet['hosts'] if host.get('ok')}
    with closing(web_later_db()) as con, con:
        saved = con.execute('SELECT host,pane,pid,revision FROM later').fetchall()
        for host, pane, pid, revision in saved:
            agent = agents.get((host, pane, pid))
            current_revision = agent.get('revision') if agent else 0
            if host in online and (agent is None or agent.get('state') != 'IDLE'
                                   or agent.get('unread')
                                   or (isinstance(current_revision, int) and current_revision > revision)):
                con.execute('DELETE FROM later WHERE host=? AND pane=? AND pid=?', (host, pane, pid))
            elif agent is not None:
                agent['later'] = True
        prune_web_drafts(con, agents, online)
    return web_inbox_fleet(fleet)

def dispatch_web_later(payload, include_local=True, fleet=None):
    """Move a viewed completion into/out of the Web-only later group."""
    if not isinstance(payload, dict):
        return 400, {'ok': False, 'error': 'invalid json'}
    host, pane, pid = (payload.get(key) for key in ('host', 'pane', 'pid'))
    action = payload.get('action')
    if any(not isinstance(value, str) or not value or len(value) > 240 for value in (host, pane, pid)):
        return 400, {'ok': False, 'error': 'host, pane, and pid are required'}
    if action not in ('add', 'remove'):
        return 400, {'ok': False, 'error': 'action must be add or remove'}
    if action == 'remove':
        with closing(web_later_db()) as con, con:
            con.execute('DELETE FROM later WHERE host=? AND pane=? AND pid=?', (host, pane, pid))
        return 200, {'ok': True, 'later': False}
    revision = payload.get('revision')
    if type(revision) is not int or revision < 1:
        return 400, {'ok': False, 'error': 'positive integer revision required'}
    fleet = fleet_payload(include_local=include_local) if fleet is None else fleet
    if host not in {row['name'] for row in fleet['hosts'] if row.get('ok')}:
        return 409, {'ok': False, 'error': 'host is offline'}
    agent = next((row for row in fleet['agents'] if web_later_key(row) == (host, pane, pid)), None)
    if (not agent or not agent.get('tracked') or agent.get('state') != 'IDLE'
            or not agent.get('needs_review') or not agent.get('reviewed')
            or agent.get('unread') or agent.get('revision') != revision):
        return 409, {'ok': False, 'error': 'session is no longer a viewed completion'}
    with closing(web_later_db()) as con, con:
        con.execute('INSERT OR REPLACE INTO later(host,pane,pid,revision) VALUES(?,?,?,?)',
                    (host, pane, pid, revision))
    return 200, {'ok': True, 'later': True}


def sanitized_handoff(agent):
    """Treat new peer fields as optional and untrusted; never infer from a clip."""
    value = agent.get('handoff')
    revision = agent.get('revision')
    if (not isinstance(value, dict) or not agent.get('tracked') or agent.get('state') != 'IDLE'
            or not agent.get('needs_review') or type(revision) is not int
            or not 1 <= revision <= INBOX_MAX_REVISION
            or type(value.get('revision')) is not int or value['revision'] != revision):
        return None
    items = value.get('items')
    if not isinstance(items, list):
        return None
    safe, seen = [], set()
    for item in items[:INBOX_MAX_ITEMS]:
        if not isinstance(item, dict):
            continue
        identity = item.get('id')
        if (not isinstance(identity, str) or len(identity) != 24 or not re.fullmatch(r'[a-f0-9]{24}', identity)
                or identity in seen or item.get('kind') not in ('decision', 'operation')
                or any(not isinstance(item.get(key), str) or not item[key][:360].strip()
                       for key in ('next_step', 'evidence', 'rule'))):
            continue
        seen.add(identity)
        safe.append({'id': identity, 'kind': item['kind'], 'handled': False,
                     **{key: clean(item[key][:limit], limit) for key, limit in
                        (('next_step', 240), ('evidence', 360), ('rule', 80))}})
    source = 'completed response' if value.get('source') == 'completed response' else 'unavailable'
    return {'revision': revision, 'source': source, 'items': safe if source == 'completed response' else [],
            'truncated': value.get('truncated') is True or len(items) > INBOX_MAX_ITEMS}


def web_inbox_fleet(fleet):
    """Hub-owned, web-only metadata; labels outlive responses, handled items do not."""
    agents = {web_later_key(agent): agent for agent in fleet['agents'] if agent.get('tracked')}
    online = {host['name'] for host in fleet['hosts'] if host.get('ok')}
    for agent in agents.values():
        agent.pop('workstream_label', None)
        safe = sanitized_handoff(agent)
        agent.pop('handoff', None)
        if safe is not None:
            agent['handoff'] = safe
        safe_tasks = sanitized_tasks(agent)
        agent.pop('tasks', None)
        if safe_tasks is not None:
            agent['tasks'] = safe_tasks
        safe_activity = sanitized_activity(agent)
        agent.pop('activity', None)
        if safe_activity is not None:
            agent['activity'] = safe_activity
        safe_suggestion = sanitized_suggestion(agent)
        agent.pop('suggestion', None)
        if safe_suggestion:
            agent['suggestion'] = safe_suggestion
    with closing(web_later_db()) as con, con:
        for host, pane, pid, label in con.execute('SELECT host,pane,pid,label FROM workstreams').fetchall():
            key = host, pane, pid
            if host in online and key not in agents:
                con.execute('DELETE FROM workstreams WHERE host=? AND pane=? AND pid=?', key)
            elif key in agents:
                agents[key]['workstream_label'] = clean(label[:80], 80)
        for host, pane, pid, revision, item_id, handled_at in con.execute(
                'SELECT host,pane,pid,revision,item_id,handled_at FROM handled_actions').fetchall():
            key = host, pane, pid
            agent = agents.get(key)
            current_revision = agent.get('revision') if agent else None
            superseded = (type(current_revision) is int and
                          (current_revision > revision or
                           (current_revision == revision and agent.get('state') != 'IDLE')))
            if (host in online and (not agent or superseded)) or handled_action_expired(host, online, handled_at):
                con.execute('DELETE FROM handled_actions WHERE host=? AND pane=? AND pid=? AND revision=? AND item_id=?',
                            (*key, revision, item_id))
            elif agent and agent.get('revision') == revision:
                for item in agent.get('handoff', {}).get('items', []):
                    if item['id'] == item_id:
                        item['handled'] = True
    return fleet


def dispatch_web_inbox(payload, include_local=True, fleet=None):
    if not isinstance(payload, dict):
        return 400, {'ok': False, 'error': 'invalid json'}
    identity = tuple(payload.get(key) for key in ('host', 'pane', 'pid'))
    if any(not isinstance(value, str) or not value or len(value) > 240 for value in identity):
        return 400, {'ok': False, 'error': 'host, pane, and pid are required'}
    action = payload.get('action')
    if action not in ('label', 'handle', 'restore'):
        return 400, {'ok': False, 'error': 'invalid inbox action'}
    if action == 'label':
        label = payload.get('label')
        if not isinstance(label, str) or len(label) > 80:
            return 400, {'ok': False, 'error': 'label must be at most 80 characters'}
        label = clean(label, 80).strip()
    else:
        revision, item_id = payload.get('revision'), payload.get('item_id')
        if (type(revision) is not int or not 1 <= revision <= INBOX_MAX_REVISION
                or not isinstance(item_id, str) or not re.fullmatch(r'[a-f0-9]{24}', item_id)):
            return 400, {'ok': False, 'error': 'valid revision and item_id required'}
    fleet = fleet_payload(include_local=include_local) if fleet is None else fleet
    if identity[0] not in {host['name'] for host in fleet['hosts'] if host.get('ok')}:
        return 409, {'ok': False, 'error': 'host is offline; refresh before editing'}
    agent = next((row for row in fleet['agents'] if web_later_key(row) == identity and row.get('tracked')), None)
    if not agent:
        return 409, {'ok': False, 'error': 'session changed; refresh'}
    if action != 'label':
        handoff = sanitized_handoff(agent)
        if (not handoff or handoff['revision'] != revision
                or not any(item['id'] == item_id for item in handoff['items'])):
            return 409, {'ok': False, 'error': 'response changed; refresh'}
    with closing(web_later_db()) as con, con:
        if action == 'label':
            if label:
                con.execute('INSERT OR REPLACE INTO workstreams(host,pane,pid,label) VALUES(?,?,?,?)', (*identity, label))
            else:
                con.execute('DELETE FROM workstreams WHERE host=? AND pane=? AND pid=?', identity)
        elif action == 'handle':
            con.execute('INSERT OR IGNORE INTO handled_actions(host,pane,pid,revision,item_id,handled_at) VALUES(?,?,?,?,?,?)',
                        (*identity, revision, item_id, int(time.time())))
        else:
            con.execute('DELETE FROM handled_actions WHERE host=? AND pane=? AND pid=? AND revision=? AND item_id=?',
                        (*identity, revision, item_id))
    return 200, {'ok': True}


_GIT_ENV_CACHE = {}
_GIT_ENV_TTL = 25.0
_GIT_SNAPSHOTS = SnapshotCache(ttl=25, max_age=300, max_workers=2, capacity=256)

_PROJECT_TECH_CACHE = {}
_PROJECT_MANIFESTS = (
    'package.json', 'pyproject.toml', 'requirements.txt', 'Cargo.toml', 'go.mod',
    'pubspec.yaml', 'build.gradle', 'build.gradle.kts', 'settings.gradle',
    'settings.gradle.kts', 'pnpm-workspace.yaml', 'lerna.json', 'nx.json', '.git',
)


def _project_read(path, *, prefix=False):
    """Never block on special files or accept truncated manifests."""
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or (info.st_size > 65536 and not prefix):
                return ''
            data = stream.read(65537)
            if len(data) > 65536 and not prefix:
                return ''
            return data[:65536].decode('utf-8')
    except (OSError, UnicodeError):
        return ''


def _project_parse(path, *, toml=False):
    try:
        value = (tomllib.loads if toml else json.loads)(_project_read(path))
        return value if isinstance(value, dict) else {}
    except (ValueError, RecursionError):
        return {}


def _project_exists(path):
    # lexists also treats dangling symlinks and unreadable manifests as boundaries.
    return os.path.lexists(path)


def _project_entries(root):
    try:
        with os.scandir(root) as entries:
            result = []
            for _ in range(128):
                entry = next(entries, None)
                if entry is None:
                    return result
                result.append(entry)
            # Reject a full scan budget rather than continuing an unbounded listing.
            return []
    except OSError:
        return []


def _project_gradle(root):
    """Recognize applied standard Android plugins; do not evaluate Gradle."""
    catalog = {}
    parent = root
    for _ in range(8):
        candidate = parent / 'gradle/libs.versions.toml'
        if _project_exists(candidate):
            catalog = _project_parse(candidate, toml=True).get('plugins', {})
            break
        if _project_exists(parent / '.git') or parent.parent == parent:
            break
        parent = parent.parent
    if not isinstance(catalog, dict):
        catalog = {}
    aliases = {}
    for key, value in catalog.items():
        plugin = value.get('id') if isinstance(value, dict) else None
        if plugin in ('com.android.application', 'com.android.library'):
            aliases[re.sub(r'[-_]', '.', key)] = plugin
    for name in ('build.gradle', 'build.gradle.kts', 'app/build.gradle', 'app/build.gradle.kts'):
        if name.startswith('app/') and _project_exists(root / 'app/.git'):
            continue
        text = _project_read(root / name)
        # Preserve quoted strings while removing comments (including commented plugins).
        text = re.sub(r'''("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|/\*.*?\*/|//[^\n]*''',
                      lambda match: match[1] or '', text, flags=re.S)
        code = re.sub(r'''("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')''',
                      lambda match: ' ' * len(match[0]), text)
        declarations = re.finditer(
            r'''\bid\s*(?:\(\s*)?["']com\.android\.(?:application|library)["']\s*\)?'''
            r'|\balias\s*\(\s*libs\.plugins\.([\w.]+)\s*\)', text)
        for match in declarations:
            # A quoted example is not a declaration. Accept statement starts only.
            if code[match.start()].isspace() or re.split(r'[\n{;]', code[:match.start()])[-1].strip():
                continue
            if match[1] and match[1] not in aliases:
                continue
            suffix = re.split(r'''[;}]|\b(?:id|alias)\s*(?=\(|["'])''', text[match.end():], maxsplit=1)[0]
            if not re.search(r'\bapply\s*(?:\(\s*)?false\b', suffix):
                return True
        for match in re.finditer(r'''\bapply\s*(?:plugin\s*:\s*|\(\s*plugin\s*=\s*)["']com\.android\.(?:application|library)["']''', text):
            if not code[match.start()].isspace() and not re.split(r'[\n{;]', code[:match.start()])[-1].strip():
                return True
    return False


def _project_commands(script):
    """Split only at unquoted shell boundaries; never interpret substitutions."""
    if '`' in script or '$(' in script:
        return []
    commands = []
    start = 0
    quote = ''
    escaped = False
    comment = False
    for index, char in enumerate(script):
        if comment:
            if char == '\n':
                comment = False
                start = index + 1
            continue
        if escaped:
            escaped = False
            continue
        if char == '\\' and quote != "'":
            escaped = True
        elif quote:
            if char == quote:
                quote = ''
        elif char in ("'", '"'):
            quote = char
        elif char == '#':
            commands.append(script[start:index])
            comment = True
        elif char in ';&|\n':
            commands.append(script[start:index])
            start = index + 1
    if quote or escaped:
        return []
    if not comment:
        commands.append(script[start:])
    return commands


def _project_script(scripts, command):
    if not isinstance(scripts, dict):
        return False
    for value in scripts.values():
        if not isinstance(value, str):
            continue
        for segment in _project_commands(value):
            try:
                words = shlex.split(segment, comments=True)
            except ValueError:
                continue
            while words and re.match(r'^[A-Za-z_]\w*=', words[0]):
                words.pop(0)
            if words[:1] == ['npx']:
                words = words[1:]
            elif len(words) >= 2 and words[0] in ('npm', 'pnpm', 'yarn') and words[1] == 'exec':
                words = words[2:]
            if (len(words) >= 2 and not any(char.isspace() for word in words[:2] for char in word)
                    and re.fullmatch(command, ' '.join(words[:2]))):
                return True
    return False


def _project_nonempty_strings(value):
    return isinstance(value, dict) and bool(value) and all(
        isinstance(key, str) and key.strip() and isinstance(item, str) and item.strip()
        for key, item in value.items())


def _project_candidates(root):
    package = _project_parse(root / 'package.json')
    cargo = _project_parse(root / 'Cargo.toml', toml=True)
    if ('workspaces' in package or 'workspace' in cargo
            or any(_project_exists(root / name) for name in ('pnpm-workspace.yaml', 'lerna.json', 'nx.json'))
            or any((root / name).is_dir() for name in ('apps', 'services', 'packages'))):
        return set()
    candidates = set()
    if _project_gradle(root):
        candidates.add('android')
    deps = package.get('dependencies', {})
    deps = {key: value for key, value in deps.items() if isinstance(value, str) and value.strip()} if isinstance(deps, dict) else {}
    dev = package.get('devDependencies', {})
    dev = {key: value for key, value in dev.items() if isinstance(value, str) and value.strip()} if isinstance(dev, dict) else {}
    all_deps = deps | dev
    scripts = package.get('scripts', {})
    html = (root / 'index.html').is_file()
    web_build = _project_script(scripts, r'(?:vite|webpack|parcel|react-scripts|vue-cli-service)\s+(?:build|serve|start|dev)')
    react = 'react' in deps and 'react-dom' in deps and 'react-native' not in deps
    if react and 'next' in deps and _project_script(scripts, r'next\s+(?:dev|build|start)'):
        candidates.add('nextjs')
    elif react and (html and web_build or _project_script(scripts, r'react-scripts\s+(?:start|build)')):
        candidates.add('react')
    nuxt = 'nuxt' in all_deps and (
        _project_script(scripts, r'(?:nuxt|nuxi)\s+(?:dev|build|start|generate|preview)')
        or any((root / name).is_file() for name in ('nuxt.config.ts', 'nuxt.config.js', 'nuxt.config.mjs')))
    if nuxt:
        candidates.add('nuxt')
    elif 'vue' in deps and (html and web_build or _project_script(scripts, r'vue-cli-service\s+(?:serve|build)')):
        candidates.add('vue')
    kit = ('@sveltejs/kit' in all_deps and 'vite' in all_deps
           and (root / 'src/app.html').is_file() and (root / 'src/routes').is_dir())
    svelte_vite = ('@sveltejs/vite-plugin-svelte' in all_deps and html
                   and _project_script(scripts, r'vite\s+build')
                   and any((root / name).is_file() for name in ('vite.config.js', 'vite.config.ts', 'vite.config.mjs')))
    if 'svelte' in all_deps and (kit or svelte_vite):
        candidates.add('svelte')
    angular = _project_parse(root / 'angular.json').get('projects', {})
    if ('@angular/core' in deps and isinstance(angular, dict)
            and any(isinstance(value, dict) and value.get('projectType') == 'application'
                    for value in angular.values())):
        candidates.add('angular')
    expo = _project_parse(root / 'app.json').get('expo')
    native = (any((root / name).is_file() for name in ('metro.config.js', 'metro.config.cjs'))
              or (root / 'android/app/src/main/AndroidManifest.xml').is_file()
              or any(entry.name.endswith('.xcodeproj') and entry.is_dir(follow_symlinks=False)
                     for entry in _project_entries(root / 'ios'))
              or isinstance(expo, dict) and bool(expo)
              or 'expo' in deps and any((root / name).is_file() for name in ('app.config.js', 'app.config.ts')))
    if 'react' in deps and 'react-native' in deps and native:
        candidates.add('react-native')
    pubspec = _project_read(root / 'pubspec.yaml')
    # Only the canonical indentation form is supported; no general YAML evaluation.
    if (re.search(r'^dependencies:[ \t]*(?:#[^\n]*)?\n(?:(?:[ ]+[^\n]*|)[\n])*?'
                  r'^  flutter:[ \t]*(?:#[^\n]*)?\n    sdk: flutter[ \t]*(?:#[^\n]*)?$', pubspec, re.M)
            and (root / 'lib/main.dart').is_file()):
        candidates.add('flutter')
    pyproject = _project_parse(root / 'pyproject.toml', toml=True)
    project = pyproject.get('project', {})
    tool = pyproject.get('tool', {})
    poetry = tool.get('poetry', {}) if isinstance(tool, dict) else {}
    python = any(isinstance(value, dict) and isinstance(value.get('name'), str)
                 and value['name'].strip() for value in (project, poetry))
    py_cli = any(isinstance(value, dict) and _project_nonempty_strings(value.get('scripts'))
                 and all(re.fullmatch(r'[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*:'
                                      r'[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*(?:\s*\[[^\]\n]+\])?', script.strip())
                         for script in value['scripts'].values())
                 for value in (project, poetry))
    service = re.search(r'^(?:fastapi|flask|django)(?:\[|[<>=~!;\s]|$)',
                        _project_read(root / 'requirements.txt'), re.M | re.I)
    if py_cli:
        candidates.add('cli')
    elif python or service:
        candidates.add('python')
    npm_bin = package.get('bin')
    if isinstance(npm_bin, str) and npm_bin.strip() or _project_nonempty_strings(npm_bin):
        candidates.add('cli')
    rust = cargo.get('package', {})
    if isinstance(rust, dict) and isinstance(rust.get('name'), str) and rust['name'].strip():
        candidates.add('rust')
    if re.search(r'^module[ \t]+(?:"[^"\n]+"|[^\s/][^\s]*)[ \t]*(?://[^\n]*)?$',
                 _project_read(root / 'go.mod'), re.M):
        sources = _project_entries(root) + _project_entries(root / 'cmd')
        if any(entry.name.endswith('.go') and entry.is_file(follow_symlinks=False) for entry in sources):
            candidates.add('go')
    for entry in _project_entries(root):
        if '.' in entry.name or not entry.is_file(follow_symlinks=False) or not os.access(entry.path, os.X_OK):
            continue
        wrapper = _project_read(Path(entry.path))
        target = re.search(r'exec\s+python3?\s+[^\n]*?([\w-]+\.py)', wrapper)
        if (wrapper.startswith(('#!/bin/sh', '#!/bin/bash', '#!/usr/bin/env sh', '#!/usr/bin/env bash'))
                and target and re.search(r'^(?:import argparse|from argparse import)\b',
                                         _project_read(root / target[1], prefix=True), re.M)):
            candidates.discard('python')
            candidates.add('cli')
            break
    # Native applications commonly contain Android modules as part of their build.
    if candidates & {'react-native', 'flutter'}:
        candidates.discard('android')
    return candidates


def detect_project_technology(path):
    """Conservative, bounded manifest detection on the host that owns the cwd."""
    if not path or not Path(path).is_absolute():
        return ''
    now = time.monotonic()
    cached = _PROJECT_TECH_CACHE.get(path)
    if cached and now - cached[0] < 60:
        return cached[1]
    root = Path(path)
    result = ''
    for _ in range(8):
        if not root.is_dir():
            break
        candidates = _project_candidates(root)
        if len(candidates) == 1:
            result = candidates.pop()
        if (candidates or result or any(_project_exists(root / name) for name in _PROJECT_MANIFESTS)
                or any((root / name).is_dir() for name in ('apps', 'services', 'packages'))
                or root.parent == root):
            break
        root = root.parent
    if len(_PROJECT_TECH_CACHE) >= 256:
        _PROJECT_TECH_CACHE.clear()
    _PROJECT_TECH_CACHE[path] = (now, result)
    return result


_PROJECT_ICON_KEYS = frozenset((
    '', 'android', 'react', 'nextjs', 'vue', 'nuxt', 'svelte', 'angular',
    'flutter', 'react-native', 'python', 'cli', 'rust', 'go',
))


class ProjectIconCache:
    """Optional filesystem enrichment never runs in an HTTP request thread."""

    def __init__(self, timeout=1.0, max_workers=2, capacity=256, ttl=60.0, max_age=3600.0):
        self.timeout, self.max_workers, self.capacity = timeout, max_workers, capacity
        self.ttl, self.max_age = ttl, max_age
        self.cache, self.active = {}, {}
        self.lock = threading.Lock()
        self.failures = 0
        self.last_failure = None

    @staticmethod
    def enabled():
        return os.environ.get('TMUX_ATTN_PROJECT_ICONS', '1').lower() not in ('0', 'false', 'off')

    def get(self, path):
        # Lexical validation only: even stat/resolve can hang on an unavailable volume.
        if not self.enabled() or not isinstance(path, str) or not path or not Path(path).is_absolute():
            return ''
        now = time.monotonic()
        with self.lock:
            entry = self.cache.get(path)
            value = entry['value'] if entry and now - entry['observed'] < self.max_age else ''
            if (path in self.active or (entry and now < entry['retry_at'])
                    or len(self.active) >= self.max_workers):
                return value
            if path not in self.cache and len(self.cache) >= self.capacity:
                oldest = next((key for key in self.cache if key not in self.active), None)
                if oldest is None:
                    return value
                del self.cache[oldest]
            self.cache.setdefault(path, {'value': '', 'observed': 0, 'retry_at': 0})
            self.active[path] = {'started': now, 'pid': None, 'timed_out': False}
            try:
                threading.Thread(target=self._refresh, args=(path,), daemon=True,
                                 name='project-icon').start()
            except RuntimeError:
                del self.active[path]
                self._failed(path, 'thread_start_failed')
            return value

    def _command(self, path):
        return [sys.executable, str(ROOT / 'attention.py'), 'project-technology', path]

    def _failed(self, path, error):
        """Caller holds lock; preserve the previous successful observation."""
        self.cache[path]['retry_at'] = time.monotonic() + self.ttl
        self.failures += 1
        self.last_failure = {'path': path, 'error': error, 'at': time.time()}

    def _refresh(self, path):
        proc = None
        try:
            proc = subprocess.Popen(self._command(path), cwd=str(ROOT), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            with self.lock:
                self.active[path]['pid'] = proc.pid
            output, _ = proc.communicate(timeout=self.timeout)
            value = json.loads(output)
            if proc.returncode or not isinstance(value, str) or value not in _PROJECT_ICON_KEYS:
                raise ValueError('invalid detector result')
            with self.lock:
                now = time.monotonic()
                self.cache[path] = {'value': value, 'observed': now, 'retry_at': now + self.ttl}
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            error = 'timeout' if isinstance(exc, subprocess.TimeoutExpired) else type(exc).__name__
            with self.lock:
                self._failed(path, error)
                self.active[path]['timed_out'] = error == 'timeout'
            sys.stderr.write(f'project icon: {error}: {path}\n')
        finally:
            if proc is not None:
                if proc.poll() is None:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                # Publish failure first. A child stuck in kernel I/O keeps its slot
                # until reaped, bounding both child processes and supervisor threads.
                proc.wait()
                if proc.stdout is not None:
                    proc.stdout.close()
            with self.lock:
                self.active.pop(path, None)

    def status(self):
        now = time.monotonic()
        with self.lock:
            return {'enabled': self.enabled(), 'cached': len(self.cache), 'active': len(self.active),
                    'timed_out_active': sum(row['timed_out'] for row in self.active.values()),
                    'oldest_active_age_s': round(max((now - row['started'] for row in self.active.values()),
                                                    default=0), 3),
                    'failures': self.failures,
                    'last_failure': dict(self.last_failure) if self.last_failure else None}


_PROJECT_ICONS = ProjectIconCache()


def project_technology(path):
    return _PROJECT_ICONS.get(path)


def repo_name(path):
    return Path(path).name if path else ''


def cached_git_workdir_info(path):
    empty = {'repo': repo_name(path), 'branch': '', 'dirty': False}
    if not path:
        return empty
    entry = _GIT_SNAPSHOTS.get(path, lambda: git_workdir_info(path))
    return entry['payload'] or empty


def git_workdir_info(path):
    """Best-effort repo basename, branch, and dirty flag for a pane cwd."""
    path = str(path or '').strip()
    repo = repo_name(path)
    empty = {'repo': repo, 'branch': '', 'dirty': False}
    if not path:
        return empty
    now = time.time()
    cached = _GIT_ENV_CACHE.get(path)
    if cached and now - cached[0] < _GIT_ENV_TTL:
        info = dict(cached[1])
        info['repo'] = repo
        return info
    info = dict(empty)
    try:
        result = subprocess.run(
            ['git', '-C', path, 'status', '-sb', '--porcelain'],
            capture_output=True, text=True, timeout=0.8,
        )
        if result.returncode != 0:
            _GIT_ENV_CACHE[path] = (now, info)
            return info
        lines = [line for line in result.stdout.splitlines() if line.strip()]
        if not lines:
            _GIT_ENV_CACHE[path] = (now, info)
            return info
        head = lines[0]
        if head.startswith('## '):
            ref = head[3:].split('...')[0].strip()
            for prefix in ('No commits yet on ', 'Initial commit on '):
                if ref.startswith(prefix):
                    ref = ref[len(prefix):]
                    break
            if ref.startswith('HEAD ') or ref == 'HEAD (no branch)':
                short = subprocess.run(
                    ['git', '-C', path, 'rev-parse', '--short', 'HEAD'],
                    capture_output=True, text=True, timeout=0.5,
                )
                info['branch'] = (short.stdout.strip() if short.returncode == 0 else '') or 'detached'
            else:
                info['branch'] = ref
            info['dirty'] = any(not line.startswith('## ') for line in lines)
        else:
            # Unexpected format; treat remaining lines as dirty markers only.
            info['dirty'] = True
    except (OSError, subprocess.TimeoutExpired):
        if cached:
            stale_info = dict(cached[1])
            stale_info['repo'] = repo
            _GIT_ENV_CACHE[path] = (now, stale_info)
            return stale_info
    _GIT_ENV_CACHE[path] = (now, info)
    return info


INBOX_SCAN_CHARS = 65536
INBOX_MAX_ITEMS = 12
INBOX_MAX_REVISION = 2**53 - 1


def extract_decision_inbox(text):
    """Explicit wording only. These are candidates, never native WAIT or advice."""
    if not isinstance(text, str):
        return {'items': [], 'truncated': False}
    truncated = len(text) > INBOX_SCAN_CHARS or text.endswith('…')
    text = normalize_preview(text[:INBOX_SCAN_CHARS])
    result, decision_section, fenced = [], False, False
    for raw in text.splitlines():
        if raw.lstrip().startswith(('```', '~~~')):
            fenced = not fenced
            decision_section = False
            continue
        if fenced or raw.lstrip().startswith('>'):
            continue
        line = raw.strip().strip('*_').strip()
        if not line:
            continue
        # Quoted examples and code are deliberately ignored. No inference from CI,
        # blocked state, generic questions, or the opening paragraph of a report.
        if re.search(r"不用你|不需要你|無需你|无需你|no (?:decision|action|approval) (?:is )?(?:needed|required)"
                     r"|\b(?:don't|doesn't|do not|does not|no longer) (?:need|require)"
                     r"|\byour (?:approval|decision|consent) is not (?:required|needed)", line, re.I):
            decision_section = False
            continue
        heading = re.sub(r'^#{1,6}\s*', '', line).strip('*_:： ')
        if re.fullmatch(r'(?:要你決定|需要你決定|請你決定|需要你决定|请你决定|decisions? (?:needed|required)|your decisions?)(?:的事項|的事)?', heading, re.I):
            decision_section = True
            continue
        numbered = re.match(r'^(?:\d{1,2}[.)、]|[-*])\s+(.+)', line)
        question = bool(re.search(r'[?？]|要不要|怎麼|怎么|是否', line))
        explicit_decision = re.search(
            r'(?:需要你|要你|請你|请你|等你|待你)(?:同意|批准|核准|授權|授权|決定|决定|確認是否|确认是否)'
            r'|(?:need|needs|require|requires) (?:your|you to) (?:approval|consent|decision|approve|decide)'
            r'|please (?:decide|approve|choose)\b', line, re.I)
        explicit_operation = re.search(
            r'(?:需要你|請你|请你|要你)(?:在[^。！？\n]{0,120})?(?:點|点|取消|執行|执行|操作|登入|登录|手動|手动|打開|打开|重啟|重启|按|提供|填寫|填写|上傳|上传)'
            r'|(?:need you to|please) (?:click|cancel|run|log in|open|restart|upload|provide)\b', line, re.I)
        kind = ('decision' if explicit_decision else 'operation' if explicit_operation
                else 'decision' if decision_section and numbered and question else '')
        if kind:
            if len(result) >= INBOX_MAX_ITEMS:
                truncated = True
                continue
            step = numbered[1] if numbered else line
            rule = ('explicit human ' + kind + ' phrase' if explicit_decision or explicit_operation
                    else 'explicit decision section')
            identity = f'{kind}\0{line}\0{len(result)}'
            result.append({'id': hashlib.sha256(identity.encode()).hexdigest()[:24], 'kind': kind, 'handled': False,
                           'next_step': clean(step, 240), 'evidence': clean(line, 360), 'rule': rule})
        # A new heading/prose ends a decision list, so unrelated later lists do
        # not acquire its meaning. Blank lines within a list are permitted.
        if decision_section and not numbered:
            decision_section = False
    return {'items': result, 'truncated': truncated}


def _bounded_handoff_lines(path):
    """Read at most one tail window, with no unbounded transcript fallback."""
    try:
        lines = []
        target = Path(path)
        if target.name == 'transcript.jsonl':
            full_path = target.with_name('transcript_full.jsonl')
            if full_path.is_file():
                target = full_path
        with target.open('rb') as source:
            size = os.fstat(source.fileno()).st_size
            offset = max(0, size - TRANSCRIPT_TAIL_BYTES)
            source.seek(offset)
            chunk = source.read(TRANSCRIPT_TAIL_BYTES)
        if offset:
            # Even if the first partial JSON happens to parse, it isn't a row.
            chunk = chunk.partition(b'\n')[2]
        for line in chunk.decode('utf-8', errors='replace').splitlines(keepends=True):
            if not line.endswith('\n'):
                continue
            try:
                entry = json.loads(line)
                if not isinstance(entry, dict):
                    continue
                # Sanitize content shapes before using the existing line parsers.
                message = entry.get('message')
                payload = entry.get('payload')
                content = message.get('content') if isinstance(message, dict) else None
                if isinstance(payload, dict) and 'content' in payload:
                    content = payload['content']
                if isinstance(content, list) and any(
                    not isinstance(part, (str, dict)) or
                    (isinstance(part, dict) and not isinstance(part.get('text', ''), str))
                    for part in content
                ):
                    continue
                lines.append(line)
            except (ValueError, RecursionError):
                continue
        return lines
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        return []


def _handoff_parser(agent):
    if agent == 'codex':
        return _parse_codex_lines
    if agent == 'cursor':
        return _parse_cursor_lines
    if agent == 'pi':
        return _parse_pi_lines
    if agent == 'agy':
        return _parse_agy_lines
    return _parse_claude_lines


def _bounded_handoff_transcript(path, agent, row=None):
    lines = _bounded_handoff_lines(path)
    users, text = _handoff_parser(agent)(lines)
    if row is not None and not completed_transcript_matches_revision(
            path, row, clip_preview(text, PREVIEW_CHARS_FULL), lines=lines):
        return [], ''
    return users, text


def _handoff_source_advanced(lines, parser, cached_text, cached_users):
    """A matching owned answer followed by a real user turn supersedes the cache.

    A mismatch alone proves nothing: the transcript may lag a fresh hook.
    Compare user context too, to avoid anchoring a repeated answer to an older task.
    """
    users, matched = [], False
    for line in lines:
        new_users, response = parser([line])
        if new_users:
            if matched:
                return True
            users = (users + [clip_preview(user, PREVIEW_CHARS_FULL) for user in new_users])[-PREVIEW_USERS:]
        if response and clip_preview(response, PREVIEW_CHARS_FULL) == clip_preview(cached_text, PREVIEW_CHARS_FULL):
            # Hooks may start caching midway through an existing conversation.
            matched = not cached_users or users[-len(cached_users):] == cached_users
    return False


def pane_handoff(con, row):
    """Use only a completed, revision-bound cache; transcript can expand that cache.

    Discovery by cwd is not proof of ownership. A missing/stale source yields no
    candidates, even if the old display preview still contains a human request.
    """
    empty = {'revision': row['revision'], 'source': 'unavailable', 'items': [], 'truncated': False}
    if row['state'] != 'IDLE' or not row['needs_review']:
        return empty
    if row.get('handoff_revision') == row['revision'] and row.get('handoff_response'):
        text = row['handoff_response']
    elif row.get('preview_revision') == row['revision'] and row.get('preview_agent'):
        text = row['preview_agent']
    else:
        return empty
    # These integrations capture the completed response directly from an event.
    if row.get('agent') in ('opencode', 'grok'):
        return {'revision': row['revision'], 'source': 'completed response', **extract_decision_inbox(text)}
    # Check every cache against its owned source, even a short, fresh hook cache.
    # Never discover by cwd here, and read only one bounded tail window.
    path = row.get('transcript_path') or ''
    if not path and row.get('agent') == 'codex':
        mapping = con.execute('SELECT rollout_path FROM codex_sessions WHERE socket=? AND pane=? AND pid=?',
                              (row['socket'], row['pane'], row['pid'])).fetchone()
        path = mapping['rollout_path'] if mapping else ''
    if path:
        lines = _bounded_handoff_lines(path)
        parser = _handoff_parser(row.get('agent', ''))
        try:
            cached_users = json.loads(row.get('preview_users') or '[]')
        except (ValueError, TypeError):
            cached_users = None
        if not isinstance(cached_users, list) or any(not isinstance(user, str) for user in cached_users):
            cached_users = None
        if _handoff_source_advanced(lines, parser, text, cached_users):
            return empty | {'truncated': text.endswith('…') or len(text) > INBOX_SCAN_CHARS}
        # Expansion also requires the latest context and a completion marker.
        if text.endswith('…') or len(text) > INBOX_SCAN_CHARS:
            users, full = parser(lines)
            same_users = (bool(cached_users)
                          and [clip_preview(user, PREVIEW_CHARS_FULL) for user in users[-PREVIEW_USERS:]] == cached_users)
            if (same_users and full and clip_preview(full, PREVIEW_CHARS_FULL) == clip_preview(text, PREVIEW_CHARS_FULL)
                    and completed_transcript_matches_revision(path, row, clip_preview(full, PREVIEW_CHARS_FULL), lines=lines)):
                text = full
    return {'revision': row['revision'], 'source': 'completed response', **extract_decision_inbox(text)}


# tmux words "nothing is listening" two ways. Other connect failures, such as
# "(Permission denied)", mean a server may exist, so they must stay errors.
_NO_TMUX_CONNECT_ERRORS = ('(No such file or directory)', '(Connection refused)')


def _no_tmux_server(exc):
    message = str(exc)
    return message.startswith('no server running') or (
        message.startswith('error connecting to') and message.endswith(_NO_TMUX_CONNECT_ERRORS))


def agents_payload(con, sock=None, live=None, now=None):
    """JSON-ready status for the mobile web panel and future clients."""
    now = time.time() if now is None else now
    if sock is None:
        try:
            sock = resolve_socket()
        except RuntimeError as exc:
            if not _no_tmux_server(exc):
                raise
            # A host without a tmux server has no agents. Raising here would make
            # the snapshot collector fail forever and the hub show stale data.
            return {'ok': True, 'summary': empty_summary(), 'agents': []}
    if live is None:
        live = live_panes(sock)
        if not live and con.execute('SELECT 1 FROM panes WHERE socket=? LIMIT 1', (sock,)).fetchone():
            time.sleep(0.04)
            live = live_panes(sock)
            if not live and sock and Path(sock).exists():
                raise RuntimeError('transient empty live_panes while socket exists')
    rows, _ = items(con, sock, live, True, now=now)
    tracked_keys = {(row['pane'], row['pid']) for row in rows}
    paths = [row['path'] for row in rows if row.get('path')]
    paths += [meta['path'] for key, meta in live.items() if key not in tracked_keys and meta.get('path')]
    labels = project_labels(paths, load_project_aliases(), limit=WEB_LABEL_CHARS)
    suggestions = {(r['pane'], r['pid']): r['text'] for r in (con.execute(
        'SELECT pane, pid, text FROM pane_suggestions WHERE socket=? AND shown=1', (sock,)
    ).fetchall() if con is not None else ())}
    agents = []
    for row in rows:
        reviewed = row['reviewed']
        command = row.get('command') or ''
        preview = pane_conversation_preview(con, row, row)
        # preview refresh may have verified a source; reread its revision-bound
        # cache without letting an old poll attach it to a newer response.
        cached = (con.execute('SELECT * FROM panes WHERE socket=? AND pane=? AND pid=?',
                              (row['socket'], row['pane'], row['pid'])).fetchone()
                  if con is not None else None)
        handoff = pane_handoff(con, dict(cached)) if cached and cached['revision'] == row['revision'] else {
            'revision': row['revision'], 'source': 'unavailable', 'items': [], 'truncated': False}
        model, effort = pane_model(con, row)
        t_path = resolve_transcript_path(con, row, row)
        t_tasks = transcript_tasks(t_path, row.get('agent') or '')
        t_activity = transcript_activity(t_path, row.get('agent') or '')
        screen = None
        agent_name = row.get('agent') or ''
        if row.get('state') == 'RUNNING' and (
            (agent_name == 'agy' and (t_tasks is None or t_activity is None))
            or agent_name == 'grok'
        ):
            screen = _capture_live_screen(row.get('pane'), sock=row.get('socket'))
        tasks = t_tasks if t_tasks is not None else (parse_screen_tasks(screen) if screen else None)
        if row.get('state') == 'RUNNING':
            if agent_name == 'grok':
                activity = _merge_grok_activity(t_activity, parse_grok_screen_activity(screen) if screen else None)
            else:
                activity = t_activity if t_activity is not None else (parse_agy_screen_activity(screen) if screen else None)
        else:
            activity = None
        env = git_workdir_info(row.get('path', ''))
        hint_title = (row.get('hint_title') or '') if row.get('agent') == 'opencode' else ''
        title = pane_session_title(row.get('pane_title'), row.get('path', ''), command, hint_title)
        if not title and row.get('agent') == 'agy':
            fallback_title = (activity.get('title') if activity else '') or (t_activity.get('title') if t_activity else '')
            if fallback_title:
                title = clean(fallback_title, SESSION_TITLE_CHARS)
        agent_row = {
            'pane': row['pane'],
            'pid': row['pid'],
            'session': row['session'],
            'window': row['window'],
            'window_id': row.get('window_id', ''),
            'window_index': row.get('window_index'),
            'pane_index': row.get('pane_index'),
            'agent': row['agent'],
            'cli': cli_label(row['agent']),
            'model': model,
            'model_label': model_label(model),
            'effort': effort,
            'command': command,
            'tracked': True,
            **({'retry': row['retry']} if 'retry' in row else {}),
            'project': labels.get(row['path'], Path(row['path']).name if row.get('path') else ''),
            'title': title,
            'session_key': row.get('session_key') or '',
            'custom_title': row.get('custom_title') or '',
            'tags': list(row.get('tags') or []),
            'path': row.get('path', ''),
            'repo': env['repo'],
            'project_technology': project_technology(row.get('path', '')),
            'branch': env['branch'],
            'dirty': bool(env['dirty']),
            'state': row['state'],
            'category': attention_category(row),
            'pending': bool(row['pending']),
            'needs_review': bool(row['needs_review']),
            'unread': bool(row['unread']),
            'reviewed': bool(row['reviewed']),
            'revision': row['revision'],
            'acknowledged': row['acknowledged'],
            'emoji': agent_emoji(row),
            'background_wait': background_wait(row),
            'severity': agent_severity(row),
            'phase': agent_status_phase(row, activity),
            'source': (row['source'] if 'source' in row.keys() else 'hook') or 'hook',
            'reason': display_reason(row, reviewed),
            'preview': preview,
            'handoff': handoff,
            'updated': row['updated'],
            'age': age(row['updated']),
        }
        if tasks is not None:
            agent_row['tasks'] = tasks
        if activity is not None:
            agent_row['activity'] = activity
        if row['agent'] == 'claude' and (row['pane'], row['pid']) in suggestions:
            agent_row['suggestion'] = suggestions[row['pane'], row['pid']]
        agents.append(agent_row)
    pending_meta = {
        (r['pane'], r['pid']): {
            'custom_title': sanitize_custom_title(r['custom_title']),
            'tags': _decode_stored_tags(r['tags']),
        }
        for r in (con.execute(
            'SELECT pane, pid, custom_title, tags FROM session_meta_panes WHERE socket=?', (sock,)
        ).fetchall() if con is not None else ())
    }
    for key, meta in live.items():
        if key in tracked_keys:
            continue
        command = meta.get('command') or ''
        agent_name = known_agent_from_command(command)
        env = git_workdir_info(meta.get('path', ''))
        project = labels.get(meta['path'], Path(meta['path']).name if meta.get('path') else '')
        base = {
            'pane': meta['pane'],
            'pid': meta['pid'],
            'session': meta['session'],
            'window': meta['window'],
            'window_id': meta.get('window_id', ''),
            'window_index': meta.get('window_index'),
            'pane_index': meta.get('pane_index'),
            'model': '',
            'model_label': '',
            'effort': '',
            'command': command,
            'project': project,
            'path': meta.get('path', ''),
            'repo': env['repo'],
            'project_technology': project_technology(meta.get('path', '')),
            'branch': env['branch'],
            'dirty': bool(env['dirty']),
            'pending': False,
            'severity': '',
            'updated': 0,
            'age': '',
        }
        if agent_name:
            # Known agent CLI is interactive even before the first hook event lands.
            pmeta = pending_meta.get((meta['pane'], meta['pid'])) or {}
            row = base | {
                'agent': agent_name,
                'cli': cli_label(agent_name),
                'tracked': True,
                'title': pane_session_title(meta.get('pane_title'), meta.get('path', ''), command),
                'session_key': '',
                'custom_title': pmeta.get('custom_title') or '',
                'tags': list(pmeta.get('tags') or []),
                'state': 'IDLE',
                'needs_review': False,
                'unread': False,
                'reviewed': False,
                'revision': 0,
                'acknowledged': 0,
                'background_wait': False,
                'source': 'command',
                'reason': '已啟動 · 等待狀態事件',
                'preview': {'users': [], 'agent': ''},
                'handoff': {'revision': 0, 'source': 'unavailable', 'items': [], 'truncated': False},
            }
            row['category'] = attention_category(row)
            row['emoji'] = agent_emoji(row)
            agents.append(row)
            continue
        agents.append(base | {
            'agent': '',
            'cli': command_cli(command),
            'tracked': False,
            'state': 'SHELL',
            'category': 'shell',
            'emoji': '💻',
            'source': 'shell',
            'reason': f'未追蹤 · 前景 {command or "shell"}',
            'preview': shell_pane_preview(meta['pane'], sock=sock),
        })
    agents.sort(key=agent_sort_key)
    return {
        'ok': True,
        'summary': attention_summary(agents),
        'agents': agents,
        'known_tags': known_session_tags(con),
    }


def grouped_rows(rows):
    return sorted(rows, key=agent_sort_key)


def display_reason(item, reviewed):
    if item['state'] == 'WAIT' and item['reason'].startswith('Queued follow-up questions: '):
        count = item['reason'].split(': ',1)[1]
        return f'有 {count} 個問題等你回答（agent 仍可繼續工作）'
    if item['state'] == 'IDLE':
        if reviewed:
            return '已完成，已查看'
        if item['needs_review']:
            if 'question' in item['reason'].lower():
                return '回覆以問號結尾，建議查看（非確定等待）'
            outcome = '已中斷' if 'Interrupted' in item['reason'] else '發生錯誤' if 'error' in item['reason'] else '已完成'
            return outcome + '，尚未查看'
        return '閒置，等待新任務'
    if item['state'] == 'RUNNING':
        if item['reason'].startswith(BACKGROUND_WAIT):
            return f'等待背景工作（{item["reason"][len(BACKGROUND_WAIT):]}）· 可先看進度'
        return '正在工作'
    reason = item['reason']
    if 'Approval' in reason or 'approval' in reason:
        return '需要批准指令或操作 · ' + reason
    return '需要回答或下判斷 · ' + reason


def inbox_lines(rows):
    lines = []
    groups = status_groups(rows)
    titles = {'wait': '等待回覆', 'review': '待看', 'running': '工作進行中', 'idle': '閒置'}
    for key, emoji in STATUS_GROUPS:
        title, group = f'{emoji} {titles[key]}', sorted(groups[key], key=agent_sort_key)
        lines.append((None, f'── {title} ({len(group)}) ──'))
        for item in group:
            identity = (item['pane'], item['pid'])
            reviewed = item['reviewed']
            label = agent_emoji(item)
            if reviewed:
                label += ' · 已查看'
            reason = display_reason(item, reviewed)
            tags = sanitize_session_tags(item.get('tags'))
            tag_suffix = (' · ' + ' '.join('#' + tag for tag in tags[:3])) if tags else ''
            location = f'{Path(item["path"]).name} / {item["window"]}'
            custom_title = sanitize_custom_title(item.get('custom_title'))
            heading = f'{custom_title} · {location}' if custom_title else location
            lines.extend([(identity, f'{label} · {item["agent"]} · {age(item["updated"])}{tag_suffix}'),
                          (identity, heading),
                          (identity, reason)])
    return lines


def draw(win, y, x, value, attr=0):
    h, w = win.getmaxyx()
    if 0 <= y < h and 0 <= x < w-1:
        try:
            win.addnstr(y, x, clean(value, 2000), w-x-1, attr)
        except curses.error:
            pass


def sidebar(win, popup=False, client=None):
    curses.curs_set(0)
    win.timeout(1000)
    con, sock = db(), socket()
    selected = None
    show_all = True
    preview = False
    message = ''
    message_until = 0
    while True:
        live = live_panes()
        rows, _ = items(con, sock, live, show_all)
        rows = grouped_rows(rows)
        registered, _ = items(con, sock, live, True)
        ids = [(x['pane'], x['pid']) for x in rows]
        if selected not in ids:
            selected = ids[0] if ids else None
        index = ids.index(selected) if selected else 0
        h, w = win.getmaxyx()
        win.erase()
        draw(win, 0, 1, '待處理清單', curses.A_BOLD)
        draw(win, 1, 1, status_text(status_groups(registered)), curses.A_BOLD)
        draw(win, 2, 1, '全部 agent · 👀 表示尚未查看' if show_all else '僅顯示待處理項目')
        lines = inbox_lines(rows)
        slots = max(1, (h//2 if preview else h-4)-4)
        selected_line = next((i for i,(identity,_) in enumerate(lines) if identity == selected), 0)
        start = max(0, selected_line+3-slots)
        for offset, (identity, text) in enumerate(lines[start:start+slots]):
            attr = curses.A_BOLD if identity is None else curses.A_REVERSE if identity == selected else 0
            draw(win, 4+offset, 1, text, attr)
        if not rows:
            draw(win, 5, 1, 'No pending items', curses.A_BOLD)
            draw(win, 7, 1, 'New events will appear here.')
            draw(win, 9, 1, 'a: inspect registered agents')
            if not registered:
                draw(win, 11, 1, 'Reload agents to enable tracking.')
        if preview and rows:
            text = tmux('capture-pane', '-p', '-J', '-t', rows[index]['pane'], '-S', '-20', check=False)
            y = h//2
            draw(win, y, 1, '── Selected pane preview ──', curses.A_BOLD)
            for line_no, line in enumerate(text.splitlines()[-max(1,h-y-6):]):
                draw(win, y+1+line_no, 1, line)
        draw(win, h-4, 1, message if time.monotonic() < message_until else f'{len(rows)} shown · {len(live)-len(registered)} panes without events')
        draw(win, h-3, 1, 'j/k 選擇  Enter 跳轉  v 預覽')
        draw(win, h-2, 1, 'd 已查看  1 暫緩 5 分鐘  a 全部／待處理')
        draw(win, h-1, 1, 'Esc/q 關閉' if popup else 'Esc 返回工作')
        win.refresh()
        key = win.getch()
        if key in (ord('j'), curses.KEY_DOWN) and rows:
            selected = ids[min(index+1,len(ids)-1)]
        elif key in (ord('k'), curses.KEY_UP) and rows:
            selected = ids[max(0,index-1)]
        elif key == ord('a'):
            show_all = not show_all
        elif key == ord('v'):
            preview = not preview
        elif key in (ord('d'), ord('1')) and rows:
            item = rows[index]
            if item['state'] == 'RUNNING':
                message = '工作中，尚無回覆可查看'
            elif item['revision'] <= item['acknowledged']:
                message = '已經標記為已查看'
            elif item['state'] == 'IDLE' and not item['needs_review']:
                message = '尚無回覆可查看'
            else:
                acknowledge(con, item, 300 if key == ord('1') else 0)
                target_label = sanitize_custom_title(item.get('custom_title')) or Path(item['path']).name
                message = ('暫緩 5 分鐘' if key == ord('1') else '已查看') + ' · ' + target_label
            message_until = time.monotonic() + 4
        elif key in (10,13,curses.KEY_ENTER) and rows:
            try:
                target_client = client or tmux('display-message', '-p', '-t', os.environ['TMUX_PANE'], '#{client_name}')
                jumped = jump_and_acknowledge(con, rows[index], target_client or None)
                if popup and jumped:
                    con.close()
                    return
            except RuntimeError as exc:
                message = clean(exc)
                message_until = time.monotonic() + 4
        elif key == 27 or (popup and key == ord('q')):
            if popup:
                con.close()
                return
            tmux('last-pane', check=False)


def prune_sidebars():
    # A sidebar must not keep an otherwise finished window alive forever.
    for window in tmux('list-windows','-a','-F','#{window_id}',check=False).splitlines():
        lines = tmux('list-panes','-t',window,'-F','#{pane_id} #{?@tmux_attn_sidebar,1,0}',check=False).splitlines()
        if lines and all(line.endswith(' 1') for line in lines):
            for line in lines:
                tmux('kill-pane','-t',line.split()[0],check=False)


def prune_stale_panes(con, sock, live):
    """Delete inbox rows whose pane+pid is no longer live (status already ignores them).

    Skip when live is empty: list-panes failure also yields {}, and pruning then
    would wipe every row on the socket.
    """
    if not live:
        return 0
    live_keys = set(live)
    removed = 0
    with con:
        for table in ('panes', 'codex_sessions', 'agent_retries', 'agent_retry_hooks', 'session_meta_panes',
                      'pane_suggestions'):
            for row in con.execute(f'SELECT pane, pid FROM {table} WHERE socket=?', (sock,)).fetchall():
                if (row['pane'], row['pid']) in live_keys:
                    continue
                con.execute(f'DELETE FROM {table} WHERE socket=? AND pane=? AND pid=?',
                            (sock, row['pane'], row['pid']))
                removed += 1
        for row in con.execute(
            'SELECT client, category, pane, pid FROM cycle_cursors WHERE socket=?', (sock,)
        ).fetchall():
            if (row['pane'], row['pid']) in live_keys:
                continue
            con.execute(
                'DELETE FROM cycle_cursors WHERE socket=? AND client=? AND category=?',
                (sock, row['client'], row['category']),
            )
            removed += 1
    return removed


def web_index_path():
    return ROOT / 'web' / 'index.html'


class StaticPage:
    """One file served gzipped and revalidated by ETag.

    `tmux-attn update` swaps web/index.html under a running web service, so the file is
    re-read (and re-compressed, ~30 ms) only when its mtime or size changes."""

    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.signature = None
        self.entry = None

    def current(self):
        """(identity body, gzip body, identity ETag, gzip ETag) of the file as it is now."""
        info = self.path.stat()
        signature = (info.st_mtime_ns, info.st_size)
        with self.lock:
            if signature != self.signature:
                body = self.path.read_bytes()
                packer = zlib.compressobj(9, zlib.DEFLATED, 31)  # wbits 31 = gzip container, mtime 0
                digest = hashlib.sha256(body).hexdigest()[:20]
                self.entry = (body, packer.compress(body) + packer.flush(), f'"{digest}"', f'"{digest}-gzip"')
                self.signature = signature
            return self.entry


def accepts_gzip(header):
    """RFC 9110 Accept-Encoding: an explicit gzip entry beats `*`; q=0 refuses."""
    explicit = star = None
    for part in (header or '').split(','):
        token, _, params = part.strip().partition(';')
        token = token.strip().lower()
        if token not in ('gzip', 'x-gzip', '*'):
            continue
        quality = 1.0
        for param in params.split(';'):
            key, _, value = param.partition('=')
            if key.strip().lower() == 'q':
                try:
                    quality = float(value)
                except ValueError:
                    quality = 0.0
        if token == '*':
            star = quality
        else:
            explicit = quality
    quality = explicit if explicit is not None else star
    return quality is not None and quality > 0


def etag_matches(header, etag):
    """If-None-Match uses weak comparison, so a W/ prefix is ignored."""
    if not header:
        return False
    if header.strip() == '*':
        return True
    return any(candidate.strip().removeprefix('W/') == etag for candidate in header.split(','))


def install_info():
    """What update.py recorded when it last deployed here; {} for installs that predate it."""
    try:
        data = json.loads((ROOT / 'INSTALL.json').read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def install_version():
    return str(install_info().get('version') or '')


_SHA7 = re.compile(r'[0-9a-f]{7,40}')
_SHA40 = re.compile(r'[0-9a-f]{40}')
_UPDATE_LOCK = threading.Lock()
_UPDATE_PROC = None
# The supervisor survives a web restart (see detached_update_argv) and records the updater's actual exit,
# including rollback or failures after INSTALL.json has already been written.
_UPDATE_SUPERVISOR = '''
import json, os, subprocess, sys
from pathlib import Path
path, updater, ref = sys.argv[1:]
def save(data):
    temp = Path(path + '.tmp')
    temp.write_text(json.dumps(dict(ref=ref, **data)))
    os.replace(temp, path)
save(dict(running=True, pid=os.getpid()))
try:
    code = subprocess.call([sys.executable, updater, '--ref', ref])
except BaseException:
    code = 1
save(dict(running=False, exit_code=code))
sys.exit(code)
'''


_SECRET_ENV_NAME = re.compile(r'(?:KEY|TOKEN|SECRET|PASSWORD)$')
SYSTEMD_RUN_TIMEOUT = 15


def detached_update_argv(src, ref, log_path):
    """systemd-run command that runs the supervisor outside the web unit's cgroup, or None.

    `KillMode=control-group` kills everything in the web unit when update.py
    restarts it, a detached session included; a transient unit of its own is
    the only place the supervisor outlives that restart.
    """
    tool = shutil.which('systemd-run') if sys.platform.startswith('linux') else None
    if not tool or not os.environ.get('XDG_RUNTIME_DIR'):
        return None
    # Environment is inherited by name so a secret never lands in another user's `ps`.
    inherited = [name for name in sorted(os.environ)
                 if name in ('PATH', 'HOME') or (name.startswith('TMUX_ATTN_') and not _SECRET_ENV_NAME.search(name))]
    return [
        tool, '--user', '--quiet', '--collect',
        f'--unit=tmux-attn-update-{ref[:12]}-{int(time.time())}',
        f'--working-directory={src}',
        f'--property=StandardOutput=append:{log_path}', '--property=StandardError=inherit',
        *[f'--setenv={name}' for name in inherited],
        '--', sys.executable, '-c', _UPDATE_SUPERVISOR,
        str(STATE / 'remote-update-status.json'), str(src / 'update.py'), ref,
    ]


def spawn_update_supervisor(src, ref, log_path, log):
    """Start the supervisor detached from this process; returns the Popen to track, or None once handed to systemd."""
    argv = detached_update_argv(src, ref, log_path)
    if argv:
        try:
            if subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                              timeout=SYSTEMD_RUN_TIMEOUT).returncode == 0:
                return None
        except (OSError, subprocess.SubprocessError):
            pass
        # No user manager reachable (or the unit could not start): a detached session is the best remaining option.
    return subprocess.Popen(
        [sys.executable, '-c', _UPDATE_SUPERVISOR,
         str(STATE / 'remote-update-status.json'), str(src / 'update.py'), ref],
        cwd=str(src), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
        start_new_session=True,
    )


def local_update_status():
    try:
        data = json.loads((STATE / 'remote-update-status.json').read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_update_status(data):
    path = STATE / 'remote-update-status.json'
    temp = path.with_suffix('.pending')
    temp.write_text(json.dumps(data))
    os.replace(temp, path)


def install_commit():
    commit = str(install_info().get('commit') or '').strip().lower()
    return commit if _SHA40.fullmatch(commit) else ''


def install_source():
    source = os.environ.get('TMUX_ATTN_SRC') or str(install_info().get('source') or '')
    path = Path(source).expanduser() if source else None
    if path and (path / 'update.py').is_file() and (path / '.git').exists():
        return path.resolve()
    return None


def _git_commit(src, ref):
    proc = subprocess.run(
        ['git', '-C', str(src), 'rev-parse', '--verify', f'{ref}^{{commit}}'],
        capture_output=True, text=True, timeout=5,
    )
    sha = (proc.stdout or '').strip().lower()
    if proc.returncode != 0 or not _SHA40.fullmatch(sha):
        return ''
    return sha


def update_log(old, new=None):
    """Commits the hub checkout has between a peer version and the hub commit."""
    old = str(old or '').strip().lower()
    new = str(new or '').strip().lower() or install_commit()
    if not _SHA7.fullmatch(old) or not _SHA7.fullmatch(new):
        return 400, {'ok': False, 'error': 'bad ref'}
    src = install_source()
    if src is None:
        return 409, {'ok': False, 'error': 'no checkout'}
    old_full, new_full = _git_commit(src, old), _git_commit(src, new)
    if not old_full or not new_full:
        return 404, {'ok': False, 'error': 'commit not in checkout'}
    proc = subprocess.run(
        ['git', '-C', str(src), 'log', '--reverse', '--max-count=40',
         '--format=%H%x09%s', f'{old_full}..{new_full}'],
        capture_output=True, text=True, timeout=5,
    )
    if proc.returncode != 0:
        return 409, {'ok': False, 'error': 'git log failed'}
    commits = []
    for line in (proc.stdout or '').splitlines():
        sha, _, subject = line.partition('\t')
        if _SHA40.fullmatch(sha):
            commits.append({'sha': sha, 'subject': subject.strip()[:160]})
    return 200, {'ok': True, 'from': old_full, 'to': new_full, 'commits': commits}


def start_local_update(ref):
    """Start update.py for one full commit. The child is detached so it can restart this process."""
    global _UPDATE_PROC
    ref = str(ref or '').strip().lower()
    if not _SHA40.fullmatch(ref):
        return 400, {'ok': False, 'error': 'ref must be a full commit'}
    previous = local_update_status()
    if ref == install_commit() and not (previous.get('ref') == ref and previous.get('exit_code', 0) != 0):
        return 200, {'ok': True, 'skipped': True, 'ref': ref}
    src = install_source()
    if src is None:
        return 409, {'ok': False, 'error': 'no checkout'}
    with _UPDATE_LOCK:
        if _UPDATE_PROC is not None and _UPDATE_PROC.poll() is None:
            return 200, {'ok': True, 'started': False, 'running': True, 'ref': ref}
        previous = local_update_status()
        if previous.get('running') and isinstance(previous.get('pid'), int):
            try:
                os.kill(previous['pid'], 0)
            except OSError:
                pass
            else:
                return 200, {'ok': True, 'started': False, 'running': True, 'ref': previous.get('ref')}
        log_path = STATE / 'remote-update.log'
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if log_path.is_file() and log_path.stat().st_size > LOG_MAX_BYTES:
            # Each attempt's output is only needed until the next attempt starts.
            log_path.write_bytes(b'')
        log = open(log_path, 'ab')
        try:
            # Publish before spawning: polling must never see an earlier
            # attempt's terminal result. Only the supervisor writes after this.
            _save_update_status({'ref': ref, 'running': True})
            proc = spawn_update_supervisor(src, ref, log_path, log)
        except OSError as exc:
            _save_update_status({'ref': ref, 'running': False, 'exit_code': 1})
            return 500, {'ok': False, 'error': type(exc).__name__}
        finally:
            log.close()
        _UPDATE_PROC = proc
    return 200, {'ok': True, 'started': True, 'running': True, 'ref': ref}


def fetch_peer_health(url, timeout=PEER_FETCH_TIMEOUT):
    request = Request(url.rstrip('/') + '/api/health', headers={'Accept': 'application/json'})
    with peer_urlopen(request, timeout=timeout) as response:
        data = json.loads(response.read().decode())
    if not isinstance(data, dict) or data.get('ok') is not True:
        raise RuntimeError('invalid health')
    return data


def post_peer_update(url, ref, timeout=8):
    payload = json.dumps({'ref': ref}).encode()
    request = Request(
        url.rstrip('/') + '/api/update', data=payload, method='POST',
        headers={'Content-Type': 'application/json', 'Accept': 'application/json'},
    )
    try:
        with peer_urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode())
    except HTTPError as exc:
        return {'ok': False, 'error': f'HTTP {exc.code}'}
    if not isinstance(data, dict):
        return {'ok': False, 'error': 'invalid response'}
    return data


def fleet_publication_error(target):
    """Require publication evidence recorded by a successful push or fetch.

    Use the tracking ref: the web service need not have interactive SSH/keychain
    access. Peers still fetch and verify the exact target before deploying.
    """
    src = install_source()
    if src is None:
        return 'hub 找不到 checkout，無法確認更新版本是否已推送'
    try:
        def git(*args):
            return subprocess.run(['git', '-C', str(src), *args], capture_output=True,
                                  text=True, timeout=8, env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'})
        upstream = git('rev-parse', '--verify', '@{upstream}^{commit}')
        if upstream.returncode:
            return 'hub checkout 未設定 upstream，無法確認更新版本是否已推送'
        branch = git('symbolic-ref', '--quiet', '--short', 'HEAD')
        if branch.returncode:
            return 'hub checkout 未設定遠端 upstream'
        remote = git('config', '--get', f'branch.{branch.stdout.strip()}.remote')
        if remote.returncode or remote.stdout.strip() == '.':
            return 'hub checkout 未設定遠端 upstream'
        tip = upstream.stdout.strip()
        if not _SHA40.fullmatch(tip):
            return '無法確認遠端版本，請稍後重試'
        if target == tip or git('merge-base', '--is-ancestor', target, tip).returncode == 0:
            return ''
        return 'hub 版本尚未確認已推送至 upstream；請先 push 並同步 checkout，再更新客戶端'
    except (OSError, subprocess.TimeoutExpired, IndexError):
        return '無法確認遠端版本，請稍後重試'


def fleet_update(fetch=fetch_peer_health, post=post_peer_update, names=None, ref=None):
    """Ask every peer that is not already on this commit to update itself."""
    target = install_commit()
    if not target:
        return 409, {'ok': False, 'error': 'hub has no recorded commit'}
    if ref and ref not in (target, target[:12]):
        return 409, {'ok': False, 'error': 'hub 版本已變更，請關閉提示後重新更新'}
    if names is not None and (not isinstance(names, list) or not all(isinstance(n, str) for n in names)):
        return 400, {'ok': False, 'error': 'hosts must be a list of names'}
    peers = load_peers()
    if names is not None:
        peers = [peer for peer in peers if peer['name'] in names]
    if peers:
        error = fleet_publication_error(target)
        if error:
            return 409, {'ok': False, 'error': error}

    def one(peer):
        name = peer['name']
        try:
            health = fetch(peer['url'])
        except Exception as exc:
            return {'name': name, 'ok': False, 'error': type(exc).__name__}
        version = str(health.get('version') or '').strip().lower()
        status = health.get('update') or {}
        failed = status.get('ref') == target and status.get('exit_code', 0) != 0
        if version and (version == target or version == target[:12]) and not failed:
            return {'name': name, 'ok': True, 'skipped': True, 'version': version}
        if not _SHA7.fullmatch(version):
            return {'name': name, 'ok': False, 'manual': True, 'error': 'no version'}
        try:
            body = post(peer['url'], target)
        except Exception:
            # A service restart may drop the response after accepting the POST.
            # Only status polling can distinguish that from a lost request.
            return {'name': name, 'ok': True, 'running': True, 'uncertain': True,
                    'message': '連線中斷，正在確認客戶端更新狀態…', 'version': version}
        if not isinstance(body, dict):
            return {'name': name, 'ok': False, 'error': 'invalid response', 'version': version}
        row = {'name': name, 'version': version, 'ok': body.get('ok') is True}
        if body.get('started') is True:
            row['started'] = True
        elif body.get('running') is True:
            row['running'] = True
        elif body.get('skipped') is True:
            row['skipped'] = True
        if not row['ok']:
            row['error'] = str(body.get('error') or 'update refused')[:160]
        return row

    if not peers:
        return 200, {'ok': True, 'ref': target, 'hosts': []}
    with ThreadPoolExecutor(max_workers=min(8, len(peers))) as pool:
        hosts = list(pool.map(one, peers))
    hosts.sort(key=lambda row: row['name'])
    return 200, {'ok': True, 'ref': target, 'hosts': hosts}


def fleet_update_status(ref, fetch=fetch_peer_health, names=None):
    """Observe updates without starting them; unavailable peers may be restarting."""
    if not _SHA40.fullmatch(str(ref or '')):
        target = install_commit()
        if not _SHA7.fullmatch(str(ref or '')) or not target or not target.startswith(ref):
            return 400, {'ok': False, 'error': 'unknown update ref'}
        ref = target

    def one(peer):
        row = {'name': peer['name'], 'state': 'running'}
        try:
            health = fetch(peer['url'])
        except Exception:
            return {**row, 'message': '等待客戶端重新連線…'}
        status = health.get('update') or {}
        version = str(health.get('version') or '')
        matches = version in (ref, ref[:12])
        if status.get('ref') == ref:
            if status.get('running'):
                return row
            if status.get('exit_code') != 0:
                return {**row, 'state': 'failed', 'error': '更新程序失敗，請重試或查看 remote-update.log'}
            if matches and health.get('code_current') is True:
                return {**row, 'state': 'success'}
            if matches:
                return {**row, 'message': '等待 web 服務載入新版程式…'}
        # Clients predating persistent status must at least have restarted into
        # the target. Disk version alone can be observed before a rollback.
        elif matches and health.get('started_version') in (ref, ref[:12]):
            return {**row, 'state': 'success'}
        return row

    peers = load_peers()
    if names is not None:
        peers = [peer for peer in peers if peer['name'] in names]
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(peers)))) as pool:
        hosts = list(pool.map(one, peers))
    return 200, {'ok': True, 'ref': ref, 'hosts': hosts}


# What this process loaded. install_version() re-reads the file, so only this proves a restart picked up new code.
STARTED_VERSION = install_version()
STARTED_CODE_HASH = hashlib.sha256(Path(__file__).read_bytes()).digest()


def loaded_code_current():
    try:
        return hashlib.sha256(Path(__file__).read_bytes()).digest() == STARTED_CODE_HASH
    except OSError:
        return False


def run_update(argv):
    """`tmux-attn update ...` hands over to update.py in the checkout this install came from."""
    source = os.environ.get('TMUX_ATTN_SRC') or str(install_info().get('source') or '')
    for i, arg in enumerate(argv):
        if arg == '--src' and i + 1 < len(argv):
            source = argv[i + 1]
        elif arg.startswith('--src='):
            source = arg[len('--src='):]
    updater = Path(source) / 'update.py' if source else None
    if not updater or not updater.is_file():
        where = f'{updater} is missing' if updater else 'this install has no recorded checkout'
        sys.stderr.write(
            f'tmux-attn update: {where}.\nRun it from a checkout: python3 <checkout>/update.py, '
            'or bootstrap with: curl -fsSL https://raw.githubusercontent.com/cubrady/tmux-attn/main/update.sh | sh\n')
        return 1
    os.execv(sys.executable, [sys.executable, str(updater), *argv])


def web_icon_path(name):
    safe = Path(name).name
    if not safe.endswith('.svg') or safe != name:
        return None
    aliases = {'cursor.svg': 'agent.svg'}
    safe = aliases.get(safe, safe)
    path = ROOT / 'web' / 'icons' / safe
    return path if path.is_file() else None


VENDOR_NAME_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]*\.js\Z')


def web_vendor_path(name):
    """A vendored browser script. They live under web/icons/vendor because that directory is the one
    every version of `tmux-attn update` deploys, so a new script reaches peers in the same update."""
    if not isinstance(name, str) or not VENDOR_NAME_RE.match(name):
        return None
    path = ROOT / 'web' / 'icons' / 'vendor' / name
    return path if path.is_file() else None


def peer_upload_reply(data):
    """The part of a peer's /api/upload reply we relay, or None if it is malformed."""
    if (isinstance(data, dict) and data.get('ok') is True and isinstance(data.get('id'), str)
            and UPLOAD_ID_RE.match(data['id'])):
        extracted = data.get('extracted')
        size = data.get('bytes')
        sha256 = data.get('sha256')
        return {
            'ok': True,
            'id': data['id'],
            **({'extracted': extracted} if type(extracted) is int and extracted > 0 else {}),
            **({'bytes': size} if type(size) is int and 0 < size <= MAX_UPLOAD_BYTES else {}),
            **({'sha256': sha256} if isinstance(sha256, str) and SHA256_RE.match(sha256) else {}),
        }
    return None


def peer_message_reply(data):
    """The part of a peer's /api/message reply we relay, or None if it is malformed."""
    if (not isinstance(data, dict) or data.get('ok') is not True or data.get('role') not in ('user', 'agent')
            or not isinstance(data.get('text'), str) or type(data.get('chars')) is not int):
        return None
    return {'ok': True, 'role': data['role'], 'text': data['text'], 'chars': data['chars'],
            'truncated': data.get('truncated') is True, 'partial': data.get('partial') is True,
            **({'output_files': [p for p in data['output_files'] if isinstance(p, str)]}
               if isinstance(data.get('output_files'), list) else {})}


def dispatch_send(payload):
    """Send text to a local pane or forward to a named peer. Returns (code, body dict)."""
    if not isinstance(payload, dict):
        return 400, {'ok': False, 'error': 'invalid json'}
    pane = clean(payload.get('pane') or '')
    pid = clean(str(payload.get('pid') or ''))
    text = payload.get('text')
    host = clean(payload.get('host') or '')
    submit = payload.get('submit', True)
    images = payload.get('images') or []
    files = payload.get('files', [])
    if not pane or not pid or text is None:
        return 400, {'ok': False, 'error': 'pane, pid, and text are required'}
    text = str(text)
    if len(text) > MAX_SEND_CHARS:
        return 409, {'ok': False, 'error': f'message too long (max {MAX_SEND_CHARS} characters)'}
    if (not isinstance(images, list) or len(images) > MAX_IMAGES
            or not all(isinstance(i, str) and IMAGE_ID_RE.match(i) for i in images)):
        return 400, {'ok': False, 'error': 'invalid images'}
    if (not isinstance(files, list) or len(images) + len(files) > MAX_IMAGES
            or not all(isinstance(i, str) and FILE_ID_RE.match(i) for i in files)):
        return 400, {'ok': False, 'error': 'invalid files'}
    local = local_host_name()
    if host and host != local and not payload.get('_local_only'):
        peer = next((row for row in load_peers() if row['name'] == host), None)
        if not peer:
            return 404, {'ok': False, 'error': f'unknown host {host}'}
        try:
            body = json.dumps({
                'pane': pane, 'pid': pid, 'text': text, 'submit': submit, 'images': images,
                '_local_only': True,
                **({'files': files} if files else {}),
                **({'attachments': payload['attachments']} if payload.get('attachments') else {}),
            }, ensure_ascii=False).encode()
            request = Request(
                peer['url'].rstrip('/') + '/api/send',
                data=body,
                headers={'Content-Type': 'application/json', 'Accept': 'application/json'},
                method='POST',
            )
            # Each image or large paste costs the peer more time; a timeout after delivery would invite a duplicate send.
            with peer_urlopen(request, timeout=PEER_UPLOAD_TIMEOUT if (images or files or len(text) > 8000) else 3) as response:
                data = json.loads(response.read().decode())
            return (200 if data.get('ok') else 502), data
        except HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read().decode())
            except (ValueError, UnicodeError):
                return 502, {'ok': False, 'error': f'peer send failed: HTTP {exc.code}'}
        except Exception as exc:
            return 502, {'ok': False, 'error': f'peer send failed: {type(exc).__name__}'}
    with PANE_INPUT_LOCK, retry_input_lock(pane, pid) as acquired:
        if not acquired:
            return 409, {'ok': False, 'error': 'input is being sent; try again shortly'}
        with closing(db()) as con:
            error = pause_retry_for_manual_input(con, pane, pid)
        if error:
            return 409, {'ok': False, 'error': error}
        error = send_to_pane(pane, pid, text, submit=bool(submit), images=images, **({'files': files} if files else {}))
        if not error and submit and (images or files):
            try:
                record_sent_attachments(pane, pid, text, sent_attachment_items(
                    images, files, sanitize_draft_attachments(payload.get('attachments') or []) or []))
            except sqlite3.Error as exc:
                STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
                append_capped_log(STATE / 'hook-errors.log', f'{time.time():.0f} web/send attachments: {type(exc).__name__}: {exc}\n')
        if not error and submit and is_new_session_command(text, images, files):
            try:
                reset_pane_conversation(resolve_socket(), pane, str(pid))
            except Exception as exc:
                STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
                append_capped_log(STATE / 'hook-errors.log', f'{time.time():.0f} web/new-session reset: {type(exc).__name__}: {exc}\n')
    if error:
        return 409, {'ok': False, 'error': error}
    return 200, {'ok': True, 'pane': pane, 'pid': pid, 'host': local}


def dispatch_retry(payload):
    if not isinstance(payload, dict):
        return 400, {'ok': False, 'error': 'invalid json'}
    pane = str(payload.get('pane') or '')
    pid = str(payload.get('pid') or '')
    action = payload.get('action')
    revision = payload.get('revision')
    host = clean(payload.get('host') or '')
    if (not re.fullmatch(r'%[0-9]+', pane) or not re.fullmatch(r'[0-9]+', pid)
            or action not in ('enable', 'disable', 'pause', 'continue') or type(revision) is not int):
        return 400, {'ok': False, 'error': 'invalid retry action'}
    local = local_host_name()
    if host and host != local and not payload.get('_local_only'):
        peer = next((row for row in load_peers() if row['name'] == host), None)
        if not peer:
            return 404, {'ok': False, 'error': f'unknown host {host}'}
        request = Request(
            peer['url'].rstrip('/') + '/api/retry',
            data=json.dumps(dict(pane=pane, pid=pid, action=action, revision=revision, _local_only=True)).encode(),
            headers={'Content-Type': 'application/json', 'Accept': 'application/json'}, method='POST',
        )
        try:
            with peer_urlopen(request, timeout=5) as response:
                return 200, json.loads(response.read().decode())
        except HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read().decode())
            except (ValueError, UnicodeError):
                return 502, {'ok': False, 'error': f'peer retry failed: HTTP {exc.code}'}
        except Exception as exc:
            return 502, {'ok': False, 'error': f'peer retry failed: {type(exc).__name__}'}
    try:
        sock = resolve_socket()
        return local_retry_action((sock, pane, pid), revision, action)
    except (OSError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        return 409, {'ok': False, 'error': f'could not update retry: {type(exc).__name__}'}


def local_retry_action(key, revision, action):
    sock, pane, pid = key
    with retry_input_lock(pane, pid) as acquired, closing(db()) as con:
        if not acquired:
            return 409, {'ok': False, 'error': 'input is being sent; try again shortly'}
        previous = retry_row(con, key)
        old, current_revision, seen = previous
        now = time.time()
        if (not old or current_revision != revision or not live_pane_meta(pane, pid, sock)
                or (action != 'disable' and now - seen > RETRY_OBSERVATION_MAX_AGE)):
            return 409, {'ok': False, 'error': 'retry state changed; refresh the session'}
        if old['agent'] not in RETRY_AGENTS:
            return 409, {'ok': False, 'error': 'automatic continuation is unavailable for this session'}
        data = dict(old)
        if action == 'enable':
            if not old['enabled']:
                data.update(enabled=True, paused=False, manual=False)
                if old['failure_id']:
                    data.update(started_at=now, phase='available', next_at=None)
        elif action == 'disable':
            data.update(enabled=False, paused=False, manual=False)
        elif action == 'pause':
            data.update(paused=True, manual=False)
        else:
            if (not old.get('can_continue') or old['phase'] not in ('available', 'scheduled', 'paused')
                    or old['reserved'] >= old['max_attempts']
                    or now >= old['started_at'] + old['window_seconds']):
                return 409, {'ok': False, 'error': 'no current error ready to continue'}
            if (old.get('provider_retry_at') or 0) > now:
                return 409, {'ok': False, 'error': 'the provider asked to wait before continuing'}
            data.update(phase='scheduled', paused=False, manual=True, next_at=now, can_continue=False)
        if action in ('disable', 'pause') and old['phase'] in ('scheduled', 'available', 'paused', 'exhausted'):
            data.update(phase='paused' if action == 'pause' else 'available', next_at=None)
        # The HTTP request changes policy, but cannot make an old observation fresh.
        new_revision = save_retry_row(con, key, data, previous, seen)
        if not new_revision:
            return 409, {'ok': False, 'error': 'retry state changed; refresh the session'}
        return 200, {'ok': True, 'retry': retry_public(data, new_revision, seen, now)}


def peer_probe_reply(data):
    """The part of a peer's /api/upload/probe reply we relay, or None if it is malformed."""
    if not isinstance(data, dict) or data.get('ok') is not True:
        return None
    reply = peer_upload_reply({**data, 'ok': True}) if data.get('found') is True else None
    if reply and 'bytes' in reply and 'sha256' in reply:
        return {'ok': True, 'found': True, **{key: value for key, value in reply.items() if key != 'ok'}}
    return {'ok': True, 'found': False}


def relay_peer_upload_error(exc):
    """Map an upload-relay failure to the (status, body) the browser should see."""
    if isinstance(exc, HTTPError):
        if exc.code == 404:
            return 502, {'ok': False, 'error': PEER_OUTDATED}
        try:
            return exc.code, json.loads(exc.read().decode())
        except (ValueError, UnicodeError):
            return 502, {'ok': False, 'error': f'peer upload failed: HTTP {exc.code}'}
    return 502, {'ok': False, 'error': f'peer upload failed: {type(exc).__name__}'}


def relay_upload_json(peer, pane, pid, data, filename='', raw_sha256=''):
    """Send an attachment (already base64) to a peer as JSON, the route every peer version understands."""
    try:
        body = json.dumps({'pane': pane, 'pid': pid, 'data': data, '_local_only': True,
                           **({'filename': filename} if filename else {}),
                           **({'raw_sha256': raw_sha256} if raw_sha256 else {})}).encode()
        request = Request(
            peer['url'].rstrip('/') + '/api/upload',
            data=body,
            headers={'Content-Type': 'application/json', 'Accept': 'application/json'},
            method='POST',
        )
        with peer_urlopen(request, timeout=PEER_ATTACHMENT_UPLOAD_TIMEOUT) as response:
            result = json.loads(response.read().decode())
        reply = peer_upload_reply(result)
        return (200, reply) if reply else (502, {'ok': False, 'error': 'peer upload failed: bad reply'})
    except Exception as exc:
        return relay_peer_upload_error(exc)


def relay_upload_raw(peer, pane, pid, raw, filename='', raw_sha256=''):
    """Send an attachment to a peer as a raw body; a peer that predates the route gets base64 JSON instead."""
    query = urlencode({'pane': pane, 'pid': pid, **({'filename': filename} if filename else {}),
                       **({'raw_sha256': raw_sha256} if raw_sha256 else {})})
    request = Request(
        peer['url'].rstrip('/') + RAW_UPLOAD_PATH + '?' + query,
        data=raw,
        headers={'Content-Type': 'application/octet-stream', 'Accept': 'application/json'},
        method='POST',
    )
    try:
        with peer_urlopen(request, timeout=PEER_ATTACHMENT_UPLOAD_TIMEOUT) as response:
            result = json.loads(response.read().decode())
        reply = peer_upload_reply(result)
        return (200, reply) if reply else (502, {'ok': False, 'error': 'peer upload failed: bad reply'})
    except HTTPError as exc:
        # An older peer has no raw route: 404 (unknown path) or 415 (its auth layer only knows JSON).
        if exc.code in (404, 415):
            return relay_upload_json(peer, pane, pid, base64.b64encode(raw).decode(), filename, raw_sha256)
        return relay_peer_upload_error(exc)
    except Exception as exc:
        return relay_peer_upload_error(exc)


def upload_pane_error(pane, pid):
    """(status, body) when the target pane is not live on this host, else None."""
    sock = os.environ.get('TMUX', '').split(',')[0] or os.environ.get('TMUX_ATTN_SOCKET', '') or None
    try:
        meta = live_pane_meta(pane, pid, sock)
        if not meta and not live_panes(sock):
            # Retry once when tmux transiently returns empty under concurrent load.
            time.sleep(0.15)
            meta = live_pane_meta(pane, pid, sock)
    except subprocess.TimeoutExpired:
        return 503, {'ok': False, 'error': 'tmux busy; retry upload'}
    if not meta:
        return 409, {'ok': False, 'error': 'pane not found or pid mismatch'}
    return None


def finish_local_upload(raw, filename, pane, pid, raw_sha256=''):
    """Store validated bytes on this host and build the reply every upload route shares."""
    try:
        image_id, error = store_upload(raw, filename)
    except OSError as exc:
        return 500, {'ok': False, 'error': f'upload failed: {type(exc).__name__}'}
    if error:
        return (413 if error in ('image too large', 'file too large') else 400), {'ok': False, 'error': error}
    digest = hashlib.sha256(raw).hexdigest()
    record_upload_aliases(image_id, digest, [raw_sha256] if raw_sha256 else [])
    folder = extracted_folder(image_id)
    extracted = describe_extracted(folder)[0] if folder else 0
    return 200, {'ok': True, 'id': image_id, 'bytes': len(raw), 'sha256': digest,
                 'pane': pane, 'pid': pid, 'host': local_host_name(),
                 **({'extracted': extracted} if extracted else {})}


def upload_fields(payload):
    """(pane, pid, host, filename, raw_sha256, error) from a JSON payload or raw-route query."""
    pane = clean(payload.get('pane') or '')
    pid = clean(str(payload.get('pid') or ''))
    host = clean(payload.get('host') or '')
    filename = payload.get('filename', '')
    raw_sha256 = payload.get('raw_sha256', '')
    if not isinstance(filename, str) or len(filename) > 255:
        return pane, pid, host, '', '', 'invalid filename'
    if raw_sha256 and not valid_digest(raw_sha256):
        return pane, pid, host, filename, '', 'invalid raw_sha256'
    return pane, pid, host, filename, raw_sha256 or '', None


def dispatch_upload(payload):
    """Store an attachment on the pane's own host (local or via peer)."""
    if not isinstance(payload, dict):
        return 400, {'ok': False, 'error': 'invalid json'}
    pane, pid, host, filename, raw_sha256, error = upload_fields(payload)
    if error:
        return 400, {'ok': False, 'error': error}
    data = payload.get('data')
    if not pane or not pid or not isinstance(data, str) or not data:
        return 400, {'ok': False, 'error': 'pane, pid, and data are required'}
    if host and host != local_host_name() and not payload.get('_local_only'):
        peer = next((row for row in load_peers() if row['name'] == host), None)
        if not peer:
            return 404, {'ok': False, 'error': f'unknown host {host}'}
        return relay_upload_json(peer, pane, pid, data, filename, raw_sha256)
    pane_error = upload_pane_error(pane, pid)
    if pane_error:
        return pane_error
    try:
        raw = base64.b64decode(data, validate=True)
    except (ValueError, binascii.Error):
        return 400, {'ok': False, 'error': 'invalid base64'}
    return finish_local_upload(raw, filename, pane, pid, raw_sha256)


def dispatch_upload_raw(params, raw):
    """dispatch_upload for the raw-body route: the same checks and reply, minus the base64."""
    pane, pid, host, filename, raw_sha256, error = upload_fields(params)
    if error:
        return 400, {'ok': False, 'error': error}
    if not pane or not pid or not raw:
        return 400, {'ok': False, 'error': 'pane, pid, and a body are required'}
    if host and host != local_host_name():
        peer = next((row for row in load_peers() if row['name'] == host), None)
        if not peer:
            return 404, {'ok': False, 'error': f'unknown host {host}'}
        return relay_upload_raw(peer, pane, pid, raw, filename, raw_sha256)
    pane_error = upload_pane_error(pane, pid)
    if pane_error:
        return pane_error
    return finish_local_upload(raw, filename, pane, pid, raw_sha256)


def dispatch_upload_probe(payload):
    """Is a file with this digest already stored on the target host? (Lets the browser skip sending it.)"""
    if not isinstance(payload, dict):
        return 400, {'ok': False, 'error': 'invalid json'}
    digest, kind = payload.get('sha256'), payload.get('kind')
    if not valid_digest(digest):
        return 400, {'ok': False, 'error': 'invalid sha256'}
    if kind not in ('image', 'file'):
        return 400, {'ok': False, 'error': 'invalid kind'}
    miss = (200, {'ok': True, 'found': False})
    host = clean(payload.get('host') or '')
    if host and host != local_host_name():
        peer = next((row for row in load_peers() if row['name'] == host), None)
        if not peer:
            return miss
        request = Request(peer['url'].rstrip('/') + '/api/upload/probe',
                          data=json.dumps({'sha256': digest, 'kind': kind}).encode(),
                          headers={'Content-Type': 'application/json', 'Accept': 'application/json'}, method='POST')
        try:
            with peer_urlopen(request, timeout=PEER_UPLOAD_TIMEOUT) as response:
                reply = peer_probe_reply(json.loads(response.read().decode()))
        except (OSError, ValueError):
            return miss  # an older or unreachable peer just means this file is sent normally
        return (200, reply) if reply else miss
    hit = find_upload_by_digest(digest, kind)
    if not hit:
        return miss
    folder = extracted_folder(hit['id'])
    extracted = describe_extracted(folder)[0] if folder else 0
    return 200, {'ok': True, 'found': True, **hit, **({'extracted': extracted} if extracted else {})}


def dispatch_kill(payload):
    """Kill a local pane or forward kill to a named peer."""
    if not isinstance(payload, dict):
        return 400, {'ok': False, 'error': 'invalid json'}
    pane = clean(payload.get('pane') or '')
    pid = clean(str(payload.get('pid') or ''))
    host = clean(payload.get('host') or '')
    if not pane or not pid:
        return 400, {'ok': False, 'error': 'pane and pid are required'}
    local = local_host_name()
    if host and host != local and not payload.get('_local_only'):
        peer = next((row for row in load_peers() if row['name'] == host), None)
        if not peer:
            return 404, {'ok': False, 'error': f'unknown host {host}'}
        try:
            body = json.dumps({'pane': pane, 'pid': pid, '_local_only': True}).encode()
            request = Request(
                peer['url'].rstrip('/') + '/api/kill',
                data=body,
                headers={'Content-Type': 'application/json', 'Accept': 'application/json'},
                method='POST',
            )
            with peer_urlopen(request, timeout=3 + KILL_FRESH_WAIT_S) as response:
                data = json.loads(response.read().decode())
            return (200 if data.get('ok') else 502), data
        except Exception as exc:
            return 502, {'ok': False, 'error': f'peer kill failed: {type(exc).__name__}'}
    error = kill_pane(pane, pid)
    if error:
        return 409, {'ok': False, 'error': error}
    return 200, {'ok': True, 'pane': pane, 'pid': pid, 'host': local, 'killed': True}


def dispatch_preview(payload):
    """Return a longer conversation preview for the sheet, local or via peer."""
    if not isinstance(payload, dict):
        return 400, {'ok': False, 'error': 'invalid json'}
    pane = clean(payload.get('pane') or '')
    pid = clean(str(payload.get('pid') or ''))
    host = clean(payload.get('host') or '')
    if not pane or not pid:
        return 400, {'ok': False, 'error': 'pane and pid are required'}
    local = local_host_name()
    if host and host != local and not payload.get('_local_only'):
        peer = next((row for row in load_peers() if row['name'] == host), None)
        if not peer:
            return 404, {'ok': False, 'error': f'unknown host {host}'}
        try:
            body = json.dumps({'pane': pane, 'pid': pid, '_local_only': True}).encode()
            request = Request(
                peer['url'].rstrip('/') + '/api/preview',
                data=body,
                headers={'Content-Type': 'application/json', 'Accept': 'application/json'},
                method='POST',
            )
            with peer_urlopen(request, timeout=3) as response:
                data = json.loads(response.read().decode())
            return (200 if data.get('ok') else 502), data
        except Exception as exc:
            return 502, {'ok': False, 'error': f'peer preview failed: {type(exc).__name__}'}
    try:
        with closing(db()) as con:
            snapshot, error = local_preview_for_pane(con, pane, pid, snapshot=True)
    except Exception as exc:
        return 500, {'ok': False, 'error': f'{type(exc).__name__}'}
    if error:
        return 409, {'ok': False, 'error': error}
    files = readable_output_files(snapshot['preview'].get('agent', ''))
    if files:
        snapshot['preview']['output_files'] = files
    preview_with_sent_attachments(snapshot['preview'], pane, pid)
    return 200, {'ok': True, 'pane': pane, 'pid': pid, 'host': local, **snapshot}


def dispatch_message(payload):
    """Return the full text of one sheet message, local or via peer. Returns (code, body dict)."""
    if not isinstance(payload, dict):
        return 400, {'ok': False, 'error': 'invalid json'}
    pane = clean(payload.get('pane') or '')
    pid = clean(str(payload.get('pid') or ''))
    host = clean(payload.get('host') or '')
    role = payload.get('role')
    index = payload.get('index', 0)
    sig = payload.get('sig') or ''
    if not pane or not pid:
        return 400, {'ok': False, 'error': 'pane and pid are required'}
    if role not in ('user', 'agent'):
        return 400, {'ok': False, 'error': 'role must be user or agent'}
    if type(index) is not int or index < 0:
        return 400, {'ok': False, 'error': 'index must be a non-negative integer'}
    if not isinstance(sig, str) or len(sig) > 400:
        return 400, {'ok': False, 'error': 'invalid sig'}
    local = local_host_name()
    if host and host != local and not payload.get('_local_only'):
        peer = next((row for row in load_peers() if row['name'] == host), None)
        if not peer:
            return 404, {'ok': False, 'error': f'unknown host {host}'}
        try:
            body = json.dumps({'pane': pane, 'pid': pid, 'role': role, 'index': index, 'sig': sig,
                               '_local_only': True}).encode()
            request = Request(
                peer['url'].rstrip('/') + '/api/message',
                data=body,
                headers={'Content-Type': 'application/json', 'Accept': 'application/json'},
                method='POST',
            )
            with peer_urlopen(request, timeout=PEER_UPLOAD_TIMEOUT) as response:
                data = json.loads(response.read().decode())
            reply = peer_message_reply(data)
            return (200, reply) if reply else (502, {'ok': False, 'error': 'peer message failed: bad reply'})
        except HTTPError as exc:
            if exc.code == 404:
                return 502, {'ok': False, 'error': PEER_OUTDATED}
            try:
                return exc.code, json.loads(exc.read().decode())
            except (ValueError, UnicodeError):
                return 502, {'ok': False, 'error': f'peer message failed: HTTP {exc.code}'}
        except Exception as exc:
            return 502, {'ok': False, 'error': f'peer message failed: {type(exc).__name__}'}
    try:
        with closing(db()) as con:
            message, error = full_message_for_pane(con, pane, pid, role, index, sig)
    except Exception as exc:
        return 500, {'ok': False, 'error': f'{type(exc).__name__}'}
    if error:
        return 409, {'ok': False, 'error': error}
    message['output_files'] = readable_output_files(message['text']) if role == 'agent' else []
    return 200, {'ok': True, 'pane': pane, 'pid': pid, 'host': local, **message}


MAX_OUTPUT_FILE_BYTES = 256 * 1024 * 1024


def output_file_paths(text):
    """Find absolute file references without changing the agent's original text."""
    candidates = []

    def link(match):
        destination = match[1] or re.sub(r'''\s+(?:"[^"\n]*"|'[^'\n]*')$''', '', match[2].strip())
        candidate = re.sub(r'\\([!-/:-@\[-`{-~])', r'\1', destination)
        if candidate.startswith(('/', 'file:///')):
            candidates.append((candidate, False))
        return ' '

    def code(match):
        candidates.append((match[1], True))
        return ' '

    rest = re.sub(r'\[[^\]\n]*\]\((?:<([^>\n]+)>|((?:\\[^\n]|[^)\\\n])+))\)', link, text)
    rest = re.sub(r'`([^`\n]+)`', code, rest)
    candidates.extend((path, False) for path in re.findall(r'(?<![\w:/])/(?:[^\s`<>"\'()\[\]，。；：！？]+)', rest))
    paths = []
    for candidate, literal in candidates:
        if not literal:
            candidate = candidate.split('#', 1)[0]
        if candidate.startswith('file:///'):
            candidate = unquote(candidate[7:])
        candidate = candidate.rstrip('.,;!?:，。；：！？')
        if (candidate.startswith('/') and not candidate.startswith('//')
                and '/' in candidate[1:] and '\x00' not in candidate
                and '..' not in Path(candidate).parts and candidate not in paths):
            paths.append(candidate)
    return paths


def readable_output_files(text):
    """Offer controls only for existing, readable regular files on this host."""
    files = []
    for path in output_file_paths(text)[:100]:
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            with os.fdopen(descriptor, 'rb') as handle:
                info = os.fstat(handle.fileno())
                if stat.S_ISREG(info.st_mode) and info.st_size <= MAX_OUTPUT_FILE_BYTES:
                    files.append(path)
        except OSError:
            continue
    return files


def output_preview_page(query):
    """Trusted reader shell; file bytes still pass through the authorized live-file API."""
    path = query.get('path', [''])[0]
    params = {key: query.get(key, [''])[0] for key in ('host', 'pane', 'pid', 'path', 'sig')}
    source = '/api/output-file?' + urlencode(params)
    title = html.escape(Path(path).name)
    # JSON string escaping also prevents an agent-controlled filename closing a script element.
    source_json = json.dumps(source).replace('<', '\\u003c')
    page = OUTPUT_PREVIEW_HTML.replace('__TITLE__', title).replace('__SOURCE__', source_json)
    return page.encode()


OUTPUT_PREVIEW_HTML = r'''<!doctype html><html lang="zh-Hant"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>__TITLE__</title>
<script src="https://cdn.jsdelivr.net/npm/marked@15.0.12/marked.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/dompurify@3.2.5/dist/purify.min.js"></script>
<style>
:root{color-scheme:light dark;font:16px/1.65 system-ui;background:light-dark(#f5f6f8,#111214);color:light-dark(#202124,#e4e4e7)}
*{box-sizing:border-box}body{margin:0}header{position:sticky;top:0;background:light-dark(#fff,#191a1d);border-bottom:1px solid #8884;padding:12px 20px;display:flex;gap:12px;align-items:center;flex-wrap:wrap}h1{font-size:16px;margin:0;flex:1;overflow-wrap:anywhere}button,a{font:inherit;color:inherit}button{padding:5px 12px;cursor:pointer}a{color:light-dark(#0f766e,#5eead4)}main{max-width:1000px;margin:auto;padding:24px;overflow-wrap:anywhere}pre{overflow:auto;padding:16px;background:#8881;border-radius:8px;font:14px/1.6 ui-monospace,monospace}code{background:#8881}pre code{background:none}table{border-collapse:collapse;display:block;overflow:auto}td,th{border:1px solid #8885;padding:8px 12px}blockquote{border-left:3px solid #8886;margin-left:0;padding-left:20px}img{max-width:100%}[hidden]{display:none!important}#status,#source-info{font-size:13px;color:light-dark(#555,#aaa);margin:0;padding:0 20px}main>:first-child{margin-top:0}@media(max-width:500px){main{padding:16px}header{padding:10px 16px}}
</style>
<header><h1>__TITLE__</h1><button id="toggle" type="button" aria-pressed="false">原文</button><button id="refresh" type="button">重新整理</button><a id="download">下載</a></header>
<p id="source-info"></p><p id="status" role="status"></p><main id="content"></main><main id="raw" hidden><pre></pre></main>
<script>
const source=__SOURCE__, path=new URL(source,location.href).searchParams.get('path')||'';
document.getElementById('source-info').textContent=(new URL(source,location.href).searchParams.get('host')||'本機')+' · '+path;
let raw=false;
const content=document.getElementById('content'), rawPanel=document.getElementById('raw'), status=document.getElementById('status');
document.getElementById('download').href=source+'&download=1';
document.getElementById('toggle').onclick=()=>{raw=!raw;content.hidden=raw;rawPanel.hidden=!raw;document.getElementById('toggle').textContent=raw?'預覽':'原文';document.getElementById('toggle').setAttribute('aria-pressed',String(raw))};
function csvRows(text){const rows=[];let row=[],cell='',quoted=false;for(let i=0;i<text.length;i++){const c=text[i];if(c==='"'){if(quoted&&text[i+1]==='"'){cell+='"';i++}else quoted=!quoted}else if(c===','&&!quoted){row.push(cell);cell=''}else if((c==='\n'||c==='\r')&&!quoted){if(c==='\r'&&text[i+1]==='\n')i++;row.push(cell);rows.push(row);row=[];cell=''}else cell+=c}if(cell||row.length){row.push(cell);rows.push(row)}return rows}
async function load(){const button=document.getElementById('refresh');button.disabled=true;status.textContent='載入中…';try{const res=await fetch(source,{cache:'no-store'});if(!res.ok)throw new Error(await res.text());let text=await res.text();rawPanel.querySelector('pre').textContent=text;content.replaceChildren();if(/\.(md|markdown)$/i.test(path)){if(typeof marked==='undefined'||typeof DOMPurify==='undefined')throw new Error('Markdown 排版元件未載入，可切換原文或重試。');content.innerHTML=DOMPurify.sanitize(marked.parse(text,{gfm:true,breaks:true}));content.querySelectorAll('a').forEach(a=>{const href=a.getAttribute('href')||'';if(!/^(https?:|mailto:|#)/i.test(href)){a.removeAttribute('href')}else{a.target='_blank';a.rel='noopener noreferrer'}})}else if(/\.csv$/i.test(path)){const table=document.createElement('table');csvRows(text).forEach((row,i)=>{const tr=table.insertRow();row.forEach(value=>{const cell=document.createElement(i?'td':'th');cell.textContent=value;tr.append(cell)})});content.append(table)}else{if(/\.json$/i.test(path)){try{text=JSON.stringify(JSON.parse(text),null,2)}catch(_){}}const pre=document.createElement('pre');pre.textContent=text;content.append(pre)}status.textContent='已讀取原檔最新內容'}catch(e){status.textContent='載入失敗：'+e.message}finally{button.disabled=false}}
document.getElementById('refresh').onclick=load;load();
</script></html>'''


def output_file_response(query, fleet_only=False):
    """Read a referenced file on its owner; never expose an arbitrary-path file server."""
    pane, pid, host, path = (query.get(key, [''])[0] for key in ('pane', 'pid', 'host', 'path'))
    sig = query.get('sig', [''])[0]
    download = query.get('download', [''])[0] == '1'
    if not pane or not pid or not path or len(path) > 4096 or len(sig) > 400:
        return 400, 'pane, pid, and path are required'.encode(), {}
    local = local_host_name()
    if host and host != local:
        peer = next((row for row in load_peers() if row['name'] == host), None)
        if not peer:
            return 404, b'Unknown host', {}
        # Omit host on the peer request so it cannot be forwarded recursively.
        url = peer['url'].rstrip('/') + '/api/output-file?' + urlencode({
            'pane': pane, 'pid': pid, 'path': path, 'sig': sig, 'download': '1' if download else '0'})
        try:
            with peer_urlopen(Request(url), timeout=PEER_UPLOAD_TIMEOUT) as response:
                data = response.read(MAX_OUTPUT_FILE_BYTES + 1)
                if len(data) > MAX_OUTPUT_FILE_BYTES:
                    return 413, b'File too large (limit: 256 MiB)', {}
                headers = {key: response.headers[key] for key in (
                    'Content-Type', 'Content-Disposition', 'Content-Security-Policy',
                    'X-Content-Type-Options', 'Referrer-Policy') if key in response.headers}
                # A peer missing this endpoint must not be mistaken for a valid preview.
                if 'Content-Disposition' not in headers:
                    return 502, b'Update tmux-attn on the source host to open files', {}
                return 200, data, headers
        except HTTPError as exc:
            with exc:
                if exc.code == 302:
                    # Older links put the anchor inside path. Only accept the
                    # source's exact authorized file-repair redirect, and rebuild
                    # it on this hub; never follow a peer-selected destination.
                    target = urlparse(exc.headers.get('Location', ''))
                    params = parse_qs(target.query)
                    source_path, separator, fragment = path.partition('#')
                    expected_fragment = quote(fragment, safe='/?:@-._~!$&\'()*+,;=%')
                    valid = (separator and not target.scheme and not target.netloc
                             and target.path == '/api/output-file' and target.fragment == expected_fragment
                             and params.get('path') == [source_path] and params.get('pane') == [pane]
                             and params.get('pid') == [pid] and params.get('sig', ['']) == [sig]
                             and params.get('download', ['0']) == ['1' if download else '0'])
                    if not valid:
                        return 502, b'Invalid source file redirect', {}
                    repaired = {**query, 'path': [source_path]}
                    return 302, b'', {'Location': '/api/output-file?' + urlencode(repaired, doseq=True)
                                     + '#' + expected_fragment}
                if exc.code == 404:
                    return 404, b'File not found, or source host needs a tmux-attn update', {}
                return exc.code, exc.read(4096), {}
        except Exception:
            return 502, b'Source host unavailable; retry when it is online', {}
    if fleet_only:
        return 400, b'Source host required', {}
    try:
        with closing(db()) as con:
            message, error = full_message_for_pane(con, pane, pid, 'agent', 0, sig)
        if error:
            return 409, b'Agent conversation unavailable; refresh and retry', {}
        allowed_paths = output_file_paths(message['text'])
        if path not in allowed_paths:
            source_path, separator, fragment = path.partition('#')
            if separator and source_path in allowed_paths:
                # Repair old links after authorization; literal # filenames win.
                params = {**query, 'path': [source_path]}
                return 302, b'', {
                    'Location': '/api/output-file?' + urlencode(params, doseq=True)
                        + '#' + quote(fragment, safe='/?:@-._~!$&\'()*+,;=%')}
            return 403, b'File is not referenced in the current agent reply', {}
        # Nonblocking open prevents devices/FIFOs holding a web worker indefinitely.
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(descriptor, 'rb') as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                return 403, b'Only regular files can be opened', {}
            if info.st_size > MAX_OUTPUT_FILE_BYTES:
                return 413, b'File too large (limit: 256 MiB)', {}
            data = handle.read(MAX_OUTPUT_FILE_BYTES + 1)
        if len(data) > MAX_OUTPUT_FILE_BYTES:
            return 413, b'File too large (limit: 256 MiB)', {}
    except FileNotFoundError:
        return 404, b'File no longer exists on the source host', {}
    except OSError:
        return 403, b'File cannot be read (permissions or symbolic link)', {}
    except Exception:
        return 500, b'Could not load the agent file', {}
    types = {'.html': 'text/html; charset=utf-8', '.htm': 'text/html; charset=utf-8',
             '.txt': 'text/plain; charset=utf-8', '.md': 'text/plain; charset=utf-8',
             '.markdown': 'text/plain; charset=utf-8',
             '.json': 'text/plain; charset=utf-8', '.csv': 'text/plain; charset=utf-8',
             '.log': 'text/plain; charset=utf-8', '.png': 'image/png', '.jpg': 'image/jpeg',
             '.jpeg': 'image/jpeg', '.gif': 'image/gif', '.webp': 'image/webp'}
    content_type = types.get(Path(path).suffix.lower(), 'application/octet-stream')
    disposition = 'attachment' if download or content_type == 'application/octet-stream' else 'inline'
    return 200, data, {
        'Content-Type': content_type,
        'Content-Disposition': f"{disposition}; filename*=UTF-8''{quote(Path(path).name, safe='')}",
        'X-Content-Type-Options': 'nosniff',
        'Referrer-Policy': 'no-referrer',
        # Unique origin: report scripts cannot operate the dashboard or read its API.
        'Content-Security-Policy': "sandbox allow-scripts; default-src 'none'; "
            "script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; "
            "font-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    }


def dispatch_ack(payload):
    """Persist the displayed version on its owning host, never a newer version."""
    if not isinstance(payload, dict):
        return 400, {'ok': False, 'error': 'invalid json'}
    pane = clean(payload.get('pane') or '')
    pid = clean(str(payload.get('pid') or ''))
    host = clean(payload.get('host') or '')
    revision = payload.get('revision')
    if not pane or not pid or type(revision) is not int or revision < 1:
        return 400, {'ok': False, 'error': 'pane, pid, and positive integer revision are required'}
    local = local_host_name()
    if host and host != local and not payload.get('_local_only'):
        peer = next((row for row in load_peers() if row['name'] == host), None)
        if not peer:
            return 404, {'ok': False, 'error': f'unknown host {host}'}
        try:
            request = Request(peer['url'].rstrip('/') + '/api/ack',
                              data=json.dumps({'pane': pane, 'pid': pid, 'revision': revision,
                                               '_local_only': True}).encode(),
                              headers={'Content-Type': 'application/json', 'Accept': 'application/json'},
                              method='POST')
            with peer_urlopen(request, timeout=3) as response:
                data = json.loads(response.read().decode())
            return (200 if data.get('ok') else 502), data
        except HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read().decode())
            except (ValueError, UnicodeError):
                return 502, {'ok': False, 'error': f'peer acknowledgement failed: HTTP {exc.code}'}
        except Exception as exc:
            return 502, {'ok': False, 'error': f'peer acknowledgement failed: {type(exc).__name__}'}
    try:
        sock = resolve_socket()
        if (pane, pid) not in live_panes(sock):
            return 409, {'ok': False, 'error': 'pane is not live'}
        with closing(db()) as con, con:
            con.execute('BEGIN IMMEDIATE')
            row = con.execute('SELECT * FROM panes WHERE socket=? AND pane=? AND pid=?',
                              (sock, pane, pid)).fetchone()
            if not row:
                return 409, {'ok': False, 'error': 'pane is not tracked'}
            if revision > row['revision']:
                return 409, {'ok': False, 'error': 'revision is newer than current content'}
            if row['state'] != 'WAIT' and not row['needs_review']:
                return 409, {'ok': False, 'error': 'pane has no reviewable result'}
            acknowledge(con, dict(row) | {'revision': revision})
            saved = max(row['acknowledged'], revision)
            return 200, {'ok': True, 'pane': pane, 'pid': pid, 'host': local,
                         'revision': row['revision'], 'acknowledged': saved,
                         'unread': saved < row['revision'], 'reviewed': saved >= row['revision']}
    except Exception as exc:
        return 500, {'ok': False, 'error': type(exc).__name__}


def dispatch_session_meta(payload):
    """Save or clear a session's independent custom_title and tags on its owning host."""
    if not isinstance(payload, dict):
        return 400, {'ok': False, 'error': 'invalid json'}
    pane = clean(payload.get('pane') or '')
    pid = clean(str(payload.get('pid') or ''))
    host = clean(payload.get('host') or '')
    if not pane or not pid:
        return 400, {'ok': False, 'error': 'pane and pid are required'}
    custom_title, tags, err = validate_session_meta_input(payload)
    if err:
        return 400, {'ok': False, 'error': err}
    local = local_host_name()
    if host and host != local and not payload.get('_local_only'):
        peer = next((row for row in load_peers() if row['name'] == host), None)
        if not peer:
            return 404, {'ok': False, 'error': f'unknown host {host}'}
        try:
            request = Request(
                peer['url'].rstrip('/') + '/api/session-meta',
                data=json.dumps({
                    'pane': pane, 'pid': pid, 'custom_title': custom_title, 'tags': tags,
                    '_local_only': True,
                }).encode(),
                headers={'Content-Type': 'application/json', 'Accept': 'application/json'},
                method='POST',
            )
            with peer_urlopen(request, timeout=3 + SESSION_META_FRESH_WAIT_S) as response:
                data = json.loads(response.read().decode())
            return (200 if data.get('ok') else 502), data
        except HTTPError as exc:
            if exc.code == 404:
                return 404, {'ok': False, 'error': '來源主機尚未更新，請更新後再編輯標題與標籤'}
            try:
                return exc.code, json.loads(exc.read().decode())
            except (ValueError, UnicodeError):
                return 502, {'ok': False, 'error': f'peer session metadata update failed: HTTP {exc.code}'}
        except Exception as exc:
            return 502, {'ok': False, 'error': f'peer session metadata update failed: {type(exc).__name__}'}
    try:
        sock = resolve_socket()
        live = live_panes(sock)
        meta = live.get((pane, pid))
        if not meta:
            return 409, {'ok': False, 'error': 'pane is not live'}
        now = time.time()
        with closing(db()) as con, con:
            con.execute('BEGIN IMMEDIATE')
            row = con.execute('SELECT * FROM panes WHERE socket=? AND pane=? AND pid=?',
                              (sock, pane, pid)).fetchone()
            if row:
                row_dict = dict(row)
                skey = canonical_session_key(con, row_dict)
                agent_name = row_dict.get('agent') or ''
            else:
                agent_name = known_agent_from_command(meta.get('command') or '')
                if not agent_name:
                    return 409, {'ok': False, 'error': 'pane is not a tracked coding agent'}
                skey = ''
            if skey:
                con.execute('DELETE FROM session_meta_panes WHERE socket=? AND pane=? AND pid=?',
                            (sock, pane, pid))
                if custom_title or tags:
                    con.execute(
                        '''INSERT INTO session_meta(session_key,agent,custom_title,tags,updated_at,last_seen_at)
                           VALUES(?,?,?,?,?,?) ON CONFLICT(session_key) DO UPDATE SET
                           agent=excluded.agent,custom_title=excluded.custom_title,
                           tags=excluded.tags,updated_at=excluded.updated_at,last_seen_at=excluded.last_seen_at''',
                        (skey, clean(agent_name, 24), custom_title,
                         json.dumps(tags, ensure_ascii=False), now, now),
                    )
                else:
                    con.execute('DELETE FROM session_meta WHERE session_key=?', (skey,))
            else:
                if custom_title or tags:
                    con.execute(
                        '''INSERT INTO session_meta_panes(socket,pane,pid,custom_title,tags,updated_at)
                           VALUES(?,?,?,?,?,?) ON CONFLICT(socket,pane,pid) DO UPDATE SET
                           custom_title=excluded.custom_title,tags=excluded.tags,updated_at=excluded.updated_at''',
                        (sock, pane, pid, custom_title, json.dumps(tags, ensure_ascii=False), now),
                    )
                else:
                    con.execute('DELETE FROM session_meta_panes WHERE socket=? AND pane=? AND pid=?',
                                (sock, pane, pid))
            return 200, {
                'ok': True, 'host': local, 'pane': pane, 'pid': pid,
                'session_key': skey, 'custom_title': custom_title, 'tags': tags,
                'known_tags': known_session_tags(con),
            }
    except Exception as exc:
        return 500, {'ok': False, 'error': type(exc).__name__}


def dispatch_peer_register(payload):
    """Upsert a client feed into this server's peers.json."""
    if not isinstance(payload, dict):
        return 400, {'ok': False, 'error': 'invalid json'}
    name = payload.get('name')
    url = payload.get('url')
    ok, detail = upsert_peer(name, url, payload.get('token'))
    if not ok:
        return 400, {'ok': False, 'error': detail}
    return 200, {'ok': True, 'action': detail, 'peer': {'name': clean(name), 'url': clean(url).rstrip('/')}}


def dispatch_answer(payload):
    """Answer a pending agent question on its own host (local or via peer). Returns (code, body dict)."""
    if not isinstance(payload, dict):
        return 400, {'ok': False, 'error': 'invalid json'}
    pane = clean(payload.get('pane') or '')
    pid = clean(str(payload.get('pid') or ''))
    host = clean(payload.get('host') or '')
    group = payload.get('group')
    answers = payload.get('answers')
    if not pane or not pid or not isinstance(group, str) or not group or len(group) > 600:
        return 400, {'ok': False, 'error': 'pane, pid, and group are required'}
    if not isinstance(answers, list) or not 1 <= len(answers) <= 4:
        return 400, {'ok': False, 'error': 'answers must be a list of 1 to 4 items'}
    local = local_host_name()
    if host and host != local and not payload.get('_local_only'):
        peer = next((row for row in load_peers() if row['name'] == host), None)
        if not peer:
            return 404, {'ok': False, 'error': f'unknown host {host}'}
        try:
            request = Request(peer['url'].rstrip('/') + '/api/answer',
                              data=json.dumps({'pane': pane, 'pid': pid, 'group': group, 'answers': answers,
                                               '_local_only': True}).encode(),
                              headers={'Content-Type': 'application/json', 'Accept': 'application/json'},
                              method='POST')
            # Several confirmed key steps; a timeout after delivery would invite a duplicate answer.
            with peer_urlopen(request, timeout=PEER_UPLOAD_TIMEOUT) as response:
                data = json.loads(response.read().decode())
            return (200 if data.get('ok') else 502), data
        except HTTPError as exc:
            if exc.code == 404:
                return 502, {'ok': False, 'error': PEER_OUTDATED}
            try:
                return exc.code, json.loads(exc.read().decode())
            except (ValueError, UnicodeError):
                return 502, {'ok': False, 'error': f'peer answer failed: HTTP {exc.code}'}
        except Exception as exc:
            return 502, {'ok': False, 'error': f'peer answer failed: {type(exc).__name__}'}
    try:
        error = answer_pane_questions(pane, pid, group, answers)
    except Exception as exc:
        return 500, {'ok': False, 'error': f'{type(exc).__name__}'}
    if error:
        return 409, {'ok': False, 'error': error}
    return 200, {'ok': True, 'pane': pane, 'pid': pid, 'host': local}


TAILSCALE_BINARIES = (
    'tailscale',
    '/Applications/Tailscale.app/Contents/MacOS/Tailscale',
    '/usr/local/bin/tailscale',
    '/opt/homebrew/bin/tailscale',
)
_TAILSCALE_CACHE = {'at': None, 'ip': ''}


def tailscale_ipv4():
    """Best-effort Tailscale IPv4 of this machine. launchd's PATH may omit the CLI, so try known locations too.

    Cached for 60s: the info popover is opened from the page and must not spawn a process per request.
    """
    now = time.monotonic()
    if _TAILSCALE_CACHE['at'] is not None and now - _TAILSCALE_CACHE['at'] < 60:
        return _TAILSCALE_CACHE['ip']
    ip = ''
    for binary in TAILSCALE_BINARIES:
        try:
            proc = subprocess.run([binary, 'ip', '-4'], capture_output=True, text=True, timeout=2)
        except subprocess.TimeoutExpired:
            break  # a hung daemon hangs every CLI location; do not stack 2s timeouts on a page poll
        except OSError:
            continue
        lines = [line.strip() for line in proc.stdout.splitlines()]
        found = next((line for line in lines if re.fullmatch(r'\d{1,3}(?:\.\d{1,3}){3}', line)), '')
        if proc.returncode == 0 and found:
            ip = found
            break
    _TAILSCALE_CACHE.update(at=now, ip=ip)
    return ip


def server_info_payload(bind='0.0.0.0', port=7788, fleet_only=False):
    """What the header's ? popover shows: enough to connect a client and to spot a stale process."""
    ts_ip = tailscale_ipv4()
    remote_url = f'http://{ts_ip}:{port}' if ts_ip and bind in ('0.0.0.0', '::', ts_ip) else ''
    if not remote_url:
        # A loopback listener is reachable remotely only through an explicitly
        # configured ingress; do not advertise an unbound Tailscale port.
        for origin in os.environ.get('TMUX_ATTN_ALLOWED_ORIGINS', '').split(','):
            candidate = urlparse(origin.strip())
            if candidate.scheme == 'https' and (candidate.hostname or '').endswith('.ts.net'):
                remote_url = origin.strip().rstrip('/')
                break
    return {
        'ok': True,
        'host': local_host_name(),
        'version': install_version(),
        'started_version': STARTED_VERSION,
        'fleet_only': bool(fleet_only),
        'bind': bind,
        'port': port,
        'peers': [{'name': peer['name'], 'url': peer['url']} for peer in load_peers()],
        'peers_path': str(peers_config_path()),
        'tailscale_url': remote_url,
    }



WORK_AGENTS = {
    'codex': ('Codex', ('codex',)),
    'claude': ('Claude Code', ('claude',)),
    'agent': ('Cursor', ('agent',)),
    'pi': ('Pi', ('pi', 'pi-bolt', 'pi-bin', 'pi-agent')),
    'opencode': ('OpenCode', ('opencode',)),
    'agy': ('Antigravity', ('agy', 'antigravity', 'antigravity-cli')),
    'grok': ('Grok CLI', ('grok',)),
}
_WORK_DISCOVERY = {}
_WORK_HISTORY_CACHE = {}
_CLI_HELP_CACHE = {}
_WORK_LOCK = threading.RLock()
_PROJECT_MAINT_LOCK = threading.Lock()
_PROJECT_MAINT_ACTIVE = set()
_MODEL_REFRESH_LOCK = threading.Lock()
_MODEL_REFRESH_ACTIVE = set()

PROJECT_OK_TTL = 600.0
PROJECT_BACKOFF_STEPS = (300.0, 1800.0, 21600.0, 86400.0)
PROJECT_PRUNE_AGE = 14 * 86400.0
PROJECT_SYNC_PROBE_BUDGET_S = 0.4
PROJECT_BG_PROBE_BUDGET_S = 1.5

WORK_MODEL_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:/+-]{0,199}\Z')
WORK_EFFORT_ORDER = ('off', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra')
WORK_EFFORT_RANK = {level: idx for idx, level in enumerate(WORK_EFFORT_ORDER)}
WORK_AGENT_DEFAULT_EFFORTS = {
    'claude': ('low', 'medium', 'high', 'xhigh', 'max'),
    'codex': ('low', 'medium', 'high', 'xhigh', 'max', 'ultra'),
    'pi': ('off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'),
    'agy': ('none', 'low', 'medium', 'high', 'xhigh', 'max'),
    'grok': ('low', 'medium', 'high', 'xhigh'),
    'opencode': (),
    'agent': (),
}
WORK_HOT_SWITCH_AGENTS = frozenset({'claude', 'codex', 'pi', 'agy'})
MODEL_CATALOG_TTL = 6 * 3600.0
_AGY_VARIANT_SUFFIX_RE = re.compile(r'-(none|minimal|low|medium|high|xhigh|max)\Z', re.IGNORECASE)
_AGY_LABEL_EFFORT_RE = re.compile(r'\s*\((None|Minimal|Low|Medium|High|Extra High|Max)\)\Z', re.IGNORECASE)
_HOT_SWITCH_ERROR_MARKERS = (
    'unexpected argument',
    'unknown thinking level',
    'invalid model',
    'is not supported for model',
    "doesn't include",
    'no matching models',
    'is unavailable. use /model',
    'unknown model',
)
_HOT_SWITCH_PICKER_MARKERS = (
    'enter to select',
    'escape/ctrl+c to cancel',
    'esc to cancel',
)


def _open_work_db(state_dir=None):
    target_dir = Path(state_dir) if state_dir is not None else STATE
    target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    con = sqlite3.connect(target_dir / 'work.sqlite3', timeout=3)
    con.row_factory = sqlite3.Row
    con.execute("""CREATE TABLE IF NOT EXISTS projects (
        path TEXT PRIMARY KEY, agent TEXT, last_used REAL, pinned INTEGER DEFAULT 0)""")
    con.execute("""CREATE TABLE IF NOT EXISTS project_health (
        path TEXT PRIMARY KEY,
        status TEXT NOT NULL DEFAULT 'ok',
        checked_at REAL NOT NULL DEFAULT 0,
        miss_count INTEGER NOT NULL DEFAULT 0,
        first_missing_at REAL NOT NULL DEFAULT 0
    )""")
    con.execute("""CREATE TABLE IF NOT EXISTS requests (
        request_id TEXT PRIMARY KEY, signature TEXT NOT NULL, result TEXT)""")
    con.execute("""CREATE TABLE IF NOT EXISTS project_agent_prefs (
        path TEXT NOT NULL,
        agent TEXT NOT NULL,
        model TEXT NOT NULL DEFAULT '',
        effort TEXT NOT NULL DEFAULT '',
        updated_at REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (path, agent)
    )""")
    con.execute("""CREATE TABLE IF NOT EXISTS model_catalog (
        agent TEXT PRIMARY KEY,
        signature TEXT NOT NULL DEFAULT '',
        updated_at REAL NOT NULL DEFAULT 0,
        payload TEXT NOT NULL
    )""")
    return con


def work_db():
    return _open_work_db(STATE)


def project_mount_prefix(path_str):
    """Return the removable/network mount root enclosing path_str, or '' for local paths."""
    parts = Path(path_str).parts
    if len(parts) >= 4 and parts[0] == '/' and parts[1] in ('Volumes', 'mnt'):
        return '/' + parts[1] + '/' + parts[2]
    if len(parts) >= 5 and parts[0] == '/' and parts[1] == 'media':
        return '/media/' + parts[2] + '/' + parts[3]
    if len(parts) >= 6 and parts[0] == '/' and parts[1] == 'run' and parts[2] == 'media':
        return '/run/media/' + parts[3] + '/' + parts[4]
    return ''


def probe_project_access(path_str, mount_cache=None):
    """Classify a project path as 'ok', 'missing', 'denied', or 'unmounted' with mount short-circuit."""
    prefix = project_mount_prefix(path_str)
    if prefix:
        mounted = mount_cache.get(prefix) if mount_cache is not None else None
        if mounted is None:
            try:
                st = os.stat(prefix)
                mounted = stat.S_ISDIR(st.st_mode) and os.access(prefix, os.X_OK)
            except OSError:
                mounted = False
            if mount_cache is not None:
                mount_cache[prefix] = mounted
        if not mounted:
            return 'unmounted'
    try:
        st = os.stat(path_str)
    except FileNotFoundError:
        return 'missing'
    except NotADirectoryError:
        return 'missing'
    except PermissionError:
        return 'denied'
    except OSError:
        return 'unmounted'
    if not stat.S_ISDIR(st.st_mode):
        return 'missing'
    try:
        return 'ok' if os.access(path_str, os.R_OK | os.X_OK) else 'denied'
    except OSError:
        return 'unmounted'


def project_next_check_delay(status, miss_count):
    if status == 'hidden':
        return None
    if status == 'ok':
        return PROJECT_OK_TTL
    step = min(max(0, int(miss_count or 1) - 1), len(PROJECT_BACKOFF_STEPS) - 1)
    return PROJECT_BACKOFF_STEPS[step]


def _apply_project_probe(con, row, status, now):
    path = row['path']
    pinned = bool(row['pinned'])
    if (row['status'] or 'ok') == 'hidden':
        return
    if status == 'ok':
        con.execute("""INSERT INTO project_health(path, status, checked_at, miss_count, first_missing_at)
            VALUES(?, 'ok', ?, 0, 0)
            ON CONFLICT(path) DO UPDATE SET status='ok', checked_at=excluded.checked_at,
                miss_count=0, first_missing_at=0 WHERE project_health.status != 'hidden'""", (path, now))
        return
    miss_count = int(row['miss_count'] or 0) + 1
    if status == 'unmounted':
        # A disconnected volume is temporary; never advance permanent prune age.
        con.execute("""INSERT INTO project_health(path, status, checked_at, miss_count, first_missing_at)
            VALUES(?, 'unmounted', ?, ?, 0)
            ON CONFLICT(path) DO UPDATE SET status='unmounted', checked_at=excluded.checked_at,
                miss_count=excluded.miss_count, first_missing_at=0
                WHERE project_health.status != 'hidden'""", (path, now, miss_count))
        return
    first_missing = float(row['first_missing_at'] or 0) or now
    if not pinned and (now - first_missing) >= PROJECT_PRUNE_AGE:
        con.execute('DELETE FROM projects WHERE path=? AND pinned=0', (path,))
        con.execute('DELETE FROM project_health WHERE path=?', (path,))
        con.execute('DELETE FROM project_agent_prefs WHERE path=?', (path,))
        return
    con.execute("""INSERT INTO project_health(path, status, checked_at, miss_count, first_missing_at)
        VALUES(?, ?, ?, ?, ?)
        ON CONFLICT(path) DO UPDATE SET status=excluded.status, checked_at=excluded.checked_at,
            miss_count=excluded.miss_count, first_missing_at=excluded.first_missing_at
            WHERE project_health.status != 'hidden'""", (path, status, now, miss_count, first_missing))


def reconcile_work_projects(con, *, unchecked_only=False, budget=PROJECT_BG_PROBE_BUDGET_S, now=None):
    """Time-bounded, mount-short-circuited validation of saved project paths."""
    now = time.time() if now is None else float(now)
    rows = list(con.execute("""
        SELECT p.path, p.pinned,
               COALESCE(h.status, 'ok') AS status,
               COALESCE(h.checked_at, 0) AS checked_at,
               COALESCE(h.miss_count, 0) AS miss_count,
               COALESCE(h.first_missing_at, 0) AS first_missing_at
        FROM projects p LEFT JOIN project_health h ON h.path = p.path
        WHERE COALESCE(h.status, 'ok') != 'hidden'
        ORDER BY p.pinned DESC, p.last_used DESC
    """))
    candidates = []
    for row in rows:
        checked_at = float(row['checked_at'] or 0)
        if unchecked_only:
            if checked_at == 0:
                candidates.append(row)
            continue
        delay = project_next_check_delay(row['status'] or 'ok', row['miss_count'])
        if delay is not None and (checked_at == 0 or (now - checked_at) >= delay):
            candidates.append(row)
    if not candidates:
        return 0
    deadline = time.monotonic() + max(0.05, float(budget))
    mount_cache = {}
    checked = 0
    with con:
        for row in candidates:
            if checked > 0 and time.monotonic() >= deadline:
                break
            status = probe_project_access(row['path'], mount_cache)
            _apply_project_probe(con, row, status, now)
            checked += 1
    return checked


def _has_stale_projects(con, now=None):
    now = time.time() if now is None else float(now)
    for row in con.execute("""
        SELECT COALESCE(h.status, 'ok') AS status,
               COALESCE(h.checked_at, 0) AS checked_at,
               COALESCE(h.miss_count, 0) AS miss_count
        FROM projects p LEFT JOIN project_health h ON h.path = p.path
        WHERE COALESCE(h.status, 'ok') != 'hidden'
    """):
        delay = project_next_check_delay(row['status'] or 'ok', row['miss_count'])
        checked_at = float(row['checked_at'] or 0)
        if delay is not None and (checked_at == 0 or (now - checked_at) >= delay):
            return True
    return False


def _schedule_project_maintenance(state_dir=None):
    target_dir = Path(state_dir) if state_dir is not None else STATE
    key = str(target_dir)
    with _PROJECT_MAINT_LOCK:
        if key in _PROJECT_MAINT_ACTIVE:
            return False
        _PROJECT_MAINT_ACTIVE.add(key)

    def worker():
        try:
            if not target_dir.exists():
                return
            with closing(_open_work_db(target_dir)) as con:
                reconcile_work_projects(con, unchecked_only=False, budget=PROJECT_BG_PROBE_BUDGET_S)
        except (OSError, sqlite3.Error):
            pass
        finally:
            with _PROJECT_MAINT_LOCK:
                _PROJECT_MAINT_ACTIVE.discard(key)

    threading.Thread(target=worker, daemon=True).start()
    return True


def record_project_access_failure(raw_path):
    """Demote a saved project immediately when a launch or pin proves it is inaccessible."""
    if not isinstance(raw_path, str) or not raw_path:
        return
    try:
        candidate = Path(raw_path).expanduser()
        if not candidate.is_absolute():
            return
        resolved = str(candidate.resolve())
    except (OSError, ValueError):
        return
    status = probe_project_access(resolved)
    if status == 'ok':
        return
    now = time.time()
    try:
        with closing(work_db()) as con:
            row = con.execute("""
                SELECT p.path, p.pinned,
                       COALESCE(h.status, 'ok') AS status,
                       COALESCE(h.checked_at, 0) AS checked_at,
                       COALESCE(h.miss_count, 0) AS miss_count,
                       COALESCE(h.first_missing_at, 0) AS first_missing_at
                FROM projects p LEFT JOIN project_health h ON h.path = p.path
                WHERE p.path=?""", (resolved,)).fetchone()
            if row and row['status'] != 'hidden':
                with con:
                    _apply_project_probe(con, row, status, now)
    except (OSError, sqlite3.Error):
        pass


def remember_work_projects(rows):
    """Remember actual activity timestamps, never the time a dashboard was polled."""
    now = time.time()
    records = []
    health_records = []
    for row in rows:
        agent = command_cli(row.get('agent') or row.get('cli') or '')
        path = row.get('path')
        if (agent in WORK_AGENTS and isinstance(path, str) and Path(path).is_absolute()
                and row.get('tracked', True)):
            resolved = str(Path(path).resolve())
            records.append((resolved, agent, float(row.get('updated') or 0)))
            health_records.append((resolved, now))
    if not records:
        return
    try:
        with closing(work_db()) as con, con:
            con.executemany("""INSERT INTO projects(path,agent,last_used) VALUES(?,?,?)
                ON CONFLICT(path) DO UPDATE SET agent=excluded.agent,last_used=excluded.last_used
                WHERE excluded.last_used > projects.last_used""", records)
            con.executemany("""INSERT INTO project_health(path, status, checked_at, miss_count, first_missing_at)
                VALUES(?, 'ok', ?, 0, 0)
                ON CONFLICT(path) DO UPDATE SET status='ok', checked_at=excluded.checked_at,
                    miss_count=0, first_missing_at=0 WHERE project_health.status != 'hidden'""", health_records)
    except (OSError, sqlite3.Error) as exc:
        sys.stderr.write(f'work history: {type(exc).__name__}\n')


WORK_PROFILE_ENV = {'CODEX_HOME': 'codex', 'CLAUDE_CONFIG_DIR': 'claude', 'PI_CODING_AGENT_DIR': 'pi', 'GROK_HOME': 'grok'}
WORK_HISTORY_BYTES = 1024 * 1024
WORK_LAUNCH_FLAGS = {
    'codex': ({'--full-auto', '--no-alt-screen', '--oss', '--search',
               '--dangerously-bypass-approvals-and-sandbox'},
              {'--sandbox': {'read-only', 'workspace-write', 'danger-full-access'},
               '-s': {'read-only', 'workspace-write', 'danger-full-access'},
               '--ask-for-approval': {'untrusted', 'on-failure', 'on-request', 'never'},
               '-a': {'untrusted', 'on-failure', 'on-request', 'never'},
               '--model': None, '-m': None, '--profile': None, '-p': None,
               '--local-provider': {'ollama', 'lmstudio'}}),
    'claude': ({'--dangerously-skip-permissions', '--allow-dangerously-skip-permissions',
                '--ide', '--verbose', '--chrome', '--no-chrome'},
               {'--model': None, '--permission-mode': {'default', 'acceptEdits', 'bypassPermissions',
                                                     'dontAsk', 'plan', 'auto'},
                '--effort': {'low', 'medium', 'high', 'xhigh', 'max'}}),
    'agent': ({'--force', '--approve-mcps'}, {'--model': None, '-m': None}),
    'pi': ({'--no-session'}, {'--provider': None, '--model': None,
                            '--thinking': {'off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'}}),
    'opencode': ({'--print-logs'}, {'--model': None, '-m': None, '--agent': None}),
    'agy': ({'--dangerously-skip-permissions'},
            {'--model': None, '--effort': {'none', 'low', 'medium', 'high', 'xhigh', 'max'}}),
    'grok': ({'--always-approve', '--no-alt-screen'}, {'--model': None, '-m': None, '--reasoning-effort': None}),
}


def work_history_text(path, limit=WORK_HISTORY_BYTES):
    """Read a bounded tail only; histories and shell startup files are never executed."""
    try:
        with path.open('rb') as handle:
            size = path.stat().st_size
            handle.seek(max(0, size - limit))
            text = handle.read(limit).decode('utf-8', errors='replace')
        return text.split('\n', 1)[-1] if size > limit else text
    except OSError:
        return ''


def work_launch_aliases(home):
    aliases = {}
    for name in ('.zshrc', '.zprofile', '.zsh_aliases', '.aliases', '.bashrc', '.bash_profile'):
        for line in work_history_text(home / name, 128 * 1024).splitlines():
            if not re.match(r'^\s*alias\s+[A-Za-z_][\w.-]*=', line):
                continue
            try:
                tokens = shlex.split(line, comments=True)
            except ValueError:
                continue
            if len(tokens) == 2:
                name, _, body = tokens[1].partition('=')
                aliases[name] = body
    return aliases


def work_profile_path(value, home):
    for prefix in ('$HOME/', '${HOME}/', '~/'):
        if value.startswith(prefix):
            value = str(home / value[len(prefix):])
            break
    if (not value.startswith('/') or len(value) > 4096
            or re.search(r'[\x00-\x1f$`;&|<>]', value)):
        return None
    try:
        return str(Path(value).resolve())
    except (OSError, ValueError):
        return None


def parse_work_launch(command, aliases=None, home=None):
    """Recognize a complete simple launch, never approximate or replay shell source."""
    home = Path(home or user_home())
    aliases = aliases or {}
    if not isinstance(command, str) or len(command) > 8192 or '\n' in command or '\r' in command:
        return None
    try:
        tokens = shlex.split(command, comments=True)
    except ValueError:
        return None
    env = {}
    alias_label = ''
    expanded = set()
    last_alias = ''
    for depth in range(4):
        if tokens and tokens[0] == 'env':
            tokens = tokens[1:]
        while tokens and re.match(r'^[A-Za-z_][A-Za-z0-9_]*=', tokens[0]):
            name, _, value = tokens.pop(0).partition('=')
            if name not in WORK_PROFILE_ENV or (value := work_profile_path(value, home)) is None:
                return None
            env[name] = value
        if not tokens:
            return None
        if tokens[0] not in aliases:
            break
        if tokens[0] in expanded:
            # Shells suppress a direct self-alias after expanding it once. Longer
            # alias cycles are ambiguous and are not offered as launch presets.
            if tokens[0] == last_alias and any(tokens[0] in commands for _, commands in WORK_AGENTS.values()):
                break
            return None
        if depth == 3:
            return None
        alias_label = alias_label or tokens[0]
        last_alias = tokens[0]
        expanded.add(last_alias)
        try:
            tokens = shlex.split(aliases[tokens[0]], comments=True) + tokens[1:]
        except ValueError:
            return None
    command_name = tokens[0]
    if re.search(r'[\x00-\x1f$`;&|<>()]', command_name):
        return None
    agent = next((agent for agent, (_, commands) in WORK_AGENTS.items()
                  if Path(command_name).name in commands), None)
    if not agent or any(WORK_PROFILE_ENV[name] != agent for name in env):
        return None
    if command_name != Path(command_name).name and not Path(command_name).is_absolute():
        return None
    booleans, values = WORK_LAUNCH_FLAGS[agent]
    args = tokens[1:]
    index = 0
    while index < len(args):
        flag, equal, value = args[index].partition('=')
        if flag in booleans and not equal:
            index += 1
            continue
        if flag not in values:
            return None
        if not equal:
            index += 1
            if index >= len(args):
                return None
            value = args[index]
        allowed = values[flag]
        if not value or len(value) > 200 or (allowed is not None and value not in allowed):
            return None
        if allowed is None and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/+-]*', value):
            return None
        index += 1
    label = alias_label or shlex.join([Path(command_name).name, *args])
    identity = json.dumps([agent, Path(command_name).name, args, sorted(env.items())], ensure_ascii=True)
    return {'id': 'history-' + hashlib.sha256(identity.encode()).hexdigest()[:24],
            'agent': agent, 'label': label, 'command': command_name, 'argv': args, 'env': env}


def _work_history_signature(home):
    sig = []
    for name in ('.zshrc', '.zprofile', '.zsh_aliases', '.aliases', '.bashrc', '.bash_profile',
                 '.zsh_history', '.bash_history'):
        try:
            st = (home / name).stat()
            sig.append((name, st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append((name, 0, 0))
    return (str(home), tuple(sig))


def work_launch_history(home=None):
    home = Path(home or user_home())
    sig = _work_history_signature(home)
    with _WORK_LOCK:
        cached = _WORK_HISTORY_CACHE.get(str(home))
        if cached and cached[0] == sig:
            return cached[1]
    aliases = work_launch_aliases(home)
    presets: dict[str, dict[str, Any]] = {}
    for name in ('.zsh_history', '.bash_history'):
        file = home / name
        text = work_history_text(file)
        try:
            modified = file.stat().st_mtime
        except OSError:
            continue
        cwd = None
        timestamp = None
        heredoc_end = None
        continued = False
        block_end = None
        lines = text.splitlines()[-20000:]
        extended_zsh = name == '.zsh_history' and any(re.match(r'^: \d+:\d+;', line) for line in lines)
        for position, line in enumerate(lines):
            match = re.match(r'^: (\d+):\d+;(.*)$', line)
            if extended_zsh and not match:
                # Multiline shell fragments have no trustworthy standalone invocation boundary.
                continue
            if match:
                if extended_zsh:
                    heredoc_end = block_end = None
                    continued = False
                timestamp, line = float(match[1]), match[2]
            elif name == '.bash_history' and re.fullmatch(r'#\d{9,}', line):
                timestamp = float(line[1:])
                continue
            else:
                timestamp = None if name == '.zsh_history' else timestamp
            if heredoc_end:
                if line.strip() == heredoc_end:
                    heredoc_end = None
                continue
            if block_end:
                if line.strip() == block_end:
                    block_end = None
                continue
            if continued:
                continued = line.endswith('\\')
                continue
            if line.endswith('\\'):
                continued = True
                cwd = None
                continue
            heredoc = re.search(r'''<<-?\s*['"]?([A-Za-z_][A-Za-z0-9_]*)['"]?''', line)
            if heredoc:
                heredoc_end = heredoc[1]
                cwd = None
                continue
            if re.search(r'\{\s*$', line):
                block_end = '}'
                cwd = None
                continue
            if re.match(r'^\s*(for|while|until)\b', line):
                block_end = 'done'
                cwd = None
                continue
            # Histories can interleave multiple terminals. Only a literal cd and launch
            # within the same entry establishes cwd; preceding entries are not reliable.
            cwd = None
            launch_line = line
            cd = re.match(r'^\s*cd\s+(.+?)(?:\s*&&\s*(.+))?$', line)
            if cd:
                try:
                    parts = shlex.split(cd[1])
                except ValueError:
                    parts = []
                cwd = work_profile_path(parts[0], home) if len(parts) == 1 else None
                if cd[2] is None:
                    continue
                launch_line = cd[2]
            record = parse_work_launch(launch_line, aliases, home)
            if not record:
                cwd = None
                continue
            last_used = timestamp if timestamp is not None else modified - (len(lines) - position) * .001
            previous = presets.get(record['id'])
            if previous is None:
                previous = {**record, 'last_used': last_used, 'count': 0,
                            'source': 'shell_history', 'project_last_used': {}}
                presets[record['id']] = previous
            previous['count'] += 1
            if last_used >= previous['last_used']:
                previous.update(label=record['label'], last_used=last_used)
                if cwd:
                    previous['path'] = cwd
            if cwd:
                previous['project_last_used'][cwd] = max(last_used, previous['project_last_used'].get(cwd, 0))
    result = sorted(presets.values(), key=lambda record: (-float(record['last_used']), -int(record['count']), str(record['label'])))[:100]
    with _WORK_LOCK:
        _WORK_HISTORY_CACHE[str(home)] = (sig, result)
    return result


def public_work_preset(record):
    return {key: record[key] for key in ('id', 'agent', 'label', 'last_used', 'count', 'source', 'path') if key in record}


def work_preset_executable(record, discovery):
    available = next((row for row in discovery['agents'] if row['id'] == record['agent'] and row['available']), None)
    if not available:
        return ''
    command = record['command']
    if Path(command).name == Path(available['executable']).name:
        executable = available['executable']
    else:
        executable = shutil.which(Path(command).name, path=discovery['path']) or ''
    try:
        if Path(command).is_absolute() and executable and Path(command).resolve() != Path(executable).resolve():
            return ''
    except (OSError, ValueError):
        return ''
    return executable


def work_discovery(refresh=False):
    """Resolve a bounded known CLI list, including the user's login-shell PATH."""
    now = time.monotonic()
    key = (str(user_home()), os.environ.get('PATH', ''), os.environ.get('SHELL', ''))
    with _WORK_LOCK:
        cached = _WORK_DISCOVERY.get(key)
        if cached and not refresh and now - cached[0] < 30:
            return cached[1]
    paths = [os.environ.get('PATH', ''), str(user_home() / '.local/bin'),
             str(user_home() / '.bun/bin'), '/opt/homebrew/bin', '/usr/local/bin', os.defpath]
    shell = os.environ.get('SHELL') or '/bin/sh'
    # Only fixed command names enter this script; no browser-supplied command is executed.
    script = 'printf "__TMUX_ATTN_PATH__%s\\n" "$PATH"; '
    for agent, (_, commands) in WORK_AGENTS.items():
        for command in commands:
            script += f'printf "__TMUX_ATTN_BIN__{agent} %s\\n" "$(command -v {command})"; '
    resolved = {}
    try:
        result = subprocess.run([shell, '-lc', script], capture_output=True, text=True, timeout=4)
        for line in result.stdout.splitlines():
            if line.startswith('__TMUX_ATTN_PATH__'):
                paths.insert(0, line[len('__TMUX_ATTN_PATH__'):])
            elif line.startswith('__TMUX_ATTN_BIN__'):
                agent, _, value = line[len('__TMUX_ATTN_BIN__'):].partition(' ')
                if agent not in resolved and os.path.isabs(value) and os.access(value, os.X_OK):
                    resolved[agent] = value
    except (OSError, subprocess.TimeoutExpired):
        pass
    search_path = ':'.join(dict.fromkeys(part for path in paths for part in path.split(':') if part))
    agents = []
    for agent, (label, commands) in WORK_AGENTS.items():
        executable = resolved.get(agent) or next((value for command in commands
                                                  if (value := shutil.which(command, path=search_path))), '')
        agents.append({'id': agent, 'label': label, 'available': bool(executable), 'executable': executable})
    value = {'agents': agents, 'path': search_path}
    with _WORK_LOCK:
        _WORK_DISCOVERY[key] = (now, value)
    return value


def work_peer_request(host, endpoint, payload=None):
    peer = next((row for row in load_peers() if row['name'] == host), None)
    if not peer:
        return 404, {'ok': False, 'error': 'Unknown host'}
    forwarded = {key: value for key, value in (payload or {}).items() if key != 'host'}
    request = Request(peer['url'].rstrip('/') + endpoint,
                      data=json.dumps(forwarded).encode() if payload is not None else None,
                      headers={'Content-Type': 'application/json', 'Accept': 'application/json'})
    try:
        with peer_urlopen(request, timeout=20 if endpoint == '/api/work-usage' else 10) as response:
            data = json.loads(response.read(2 * 1024 * 1024).decode())
        if not isinstance(data, dict) or data.get('ok') is not True:
            return 502, {'ok': False, 'error': 'Source host returned an invalid response'}
        return 200, {**data, 'host': host}
    except HTTPError as exc:
        try:
            data = json.loads(exc.read(4096).decode())
            return exc.code, data if isinstance(data, dict) else {'ok': False, 'error': 'Host request failed'}
        except (ValueError, UnicodeError):
            return exc.code, {'ok': False, 'error': 'Update tmux-attn on the source host'}
    except (OSError, ValueError):
        return 502, {'ok': False, 'error': 'Source host unavailable; retry when it is online'}


def work_socket():
    """Use one socket policy for session discovery and new-window creation."""
    return os.environ.get('TMUX_ATTN_SOCKET') or os.environ.get('TMUX', '').split(',')[0] or None


def work_sessions():
    try:
        output = tmux('list-sessions', '-F',
                      '#{session_id}\t#{session_name}\t#{session_attached}\t#{session_windows}',
                      check=False, sock=work_socket())
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return []
    sessions = []
    for line in output.splitlines():
        session_id, _, rest = line.partition('\t')
        parts = rest.rsplit('\t', 2)
        if re.fullmatch(r'\$[0-9]+', session_id) and len(parts) == 3:
            name, attached, windows = parts
            if attached.isdigit() and windows.isdigit():
                sessions.append({'id': session_id, 'name': clean(name),
                                 'attached': int(attached), 'windows': int(windows)})
    return sorted(sessions, key=lambda session: (-session['attached'], session['name'], session['id']))


def _sort_efforts(levels):
    seen = []
    for level in levels:
        cleaned = str(level or '').strip().lower()
        if cleaned in WORK_EFFORT_RANK and cleaned not in seen:
            seen.append(cleaned)
    seen.sort(key=lambda item: WORK_EFFORT_RANK[item])
    return seen


def _binary_signature(executable):
    if not executable or not os.path.isfile(executable):
        return ''
    try:
        st = os.stat(executable)
        return f'{executable}:{st.st_mtime_ns}:{st.st_size}'
    except OSError:
        return ''


def _parse_cli_help_efforts(agent, executable, path_env=''):
    """Extract supported thinking/effort levels from `<cli> --help`, cached by binary mtime+size."""
    sig = _binary_signature(executable)
    if not sig:
        return ()
    with _WORK_LOCK:
        cached = _CLI_HELP_CACHE.get((agent, sig))
        if cached is not None:
            return cached
    flag_map = {'claude': '--effort', 'pi': '--thinking', 'agy': '--effort', 'grok': '--reasoning-effort'}
    flag = flag_map.get(agent)
    found = ()
    if flag:
        try:
            env = {**os.environ, **({'PATH': path_env} if path_env else {})}
            proc = subprocess.run([executable, '--help'], capture_output=True, text=True, timeout=3, env=env)
            text = (proc.stdout or '') + '\n' + (proc.stderr or '')
            lines = text.splitlines()
            for idx, line in enumerate(lines):
                if flag in line:
                    snippet = ' '.join(lines[idx:idx + 3]).lower()
                    levels = [lvl for lvl in WORK_EFFORT_ORDER if re.search(rf'\b{re.escape(lvl)}\b', snippet)]
                    if len(levels) >= 2:
                        found = tuple(_sort_efforts(levels))
                        break
        except (OSError, subprocess.SubprocessError):
            pass
    with _WORK_LOCK:
        _CLI_HELP_CACHE[(agent, sig)] = found
    return found


def _agy_split_variant(model_id, label=''):
    """Split an Antigravity model ID like `gemini-4-neon-high` into `(family_id, family_label, effort)`."""
    raw_id = (model_id or '').strip()
    raw_label = (label or '').strip()
    match = _AGY_VARIANT_SUFFIX_RE.search(raw_id)
    if not match:
        return raw_id, raw_label or raw_id, ''
    effort = match.group(1).lower()
    family_id = raw_id[:match.start()]
    family_label = _AGY_LABEL_EFFORT_RE.sub('', raw_label).strip() if raw_label else family_id
    return family_id, family_label or family_id, effort


def _codex_local_catalog(home):
    root = codex_home() if home == Path(user_home()) else home / '.codex'
    default_model, default_effort = '', ''
    try:
        cfg_path = root / 'config.toml'
        if cfg_path.is_file():
            cfg = tomllib.loads(cfg_path.read_text(encoding='utf-8'))
            if isinstance(cfg.get('model'), str):
                default_model = cfg['model'].strip()
            if isinstance(cfg.get('model_reasoning_effort'), str):
                default_effort = cfg['model_reasoning_effort'].strip().lower()
    except (OSError, ValueError, TypeError):
        pass
    models = []
    try:
        cache_path = root / 'models_cache.json'
        if cache_path.is_file():
            raw = json.loads(cache_path.read_text(encoding='utf-8'))
            items = raw.get('models', []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
            for idx, item in enumerate(items):
                if not isinstance(item, dict):
                    continue
                slug = str(item.get('slug') or item.get('id') or '').strip()
                if not slug or not WORK_MODEL_RE.fullmatch(slug):
                    continue
                label = str(item.get('display_name') or item.get('name') or slug).strip()
                raw_levels = item.get('supported_reasoning_levels') or []
                efforts = []
                for entry in raw_levels:
                    if isinstance(entry, dict) and entry.get('effort'):
                        efforts.append(str(entry['effort']))
                    elif isinstance(entry, str):
                        efforts.append(entry)
                efforts = _sort_efforts(efforts) or list(WORK_AGENT_DEFAULT_EFFORTS['codex'])
                models.append({
                    'id': slug, 'label': label, 'efforts': efforts,
                    'default_effort': str(item.get('default_reasoning_level') or '').strip().lower(),
                    'featured': idx < 4 or slug == default_model,
                    'source': 'local',
                })
    except (OSError, ValueError, TypeError):
        pass
    if default_model and WORK_MODEL_RE.fullmatch(default_model) and not any(m['id'] == default_model for m in models):
        models.insert(0, {
            'id': default_model, 'label': default_model,
            'efforts': list(WORK_AGENT_DEFAULT_EFFORTS['codex']),
            'featured': True, 'source': 'local',
        })
    return {'default_model': default_model, 'default_effort': default_effort, 'models': models}


def _claude_local_catalog(home):
    default_model, default_effort = '', ''
    try:
        settings_path = home / '.claude' / 'settings.json'
        if settings_path.is_file():
            data = json.loads(settings_path.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                if isinstance(data.get('model'), str):
                    default_model = data['model'].strip()
                raw_eff = data.get('effortLevel') or data.get('effort') or ''
                if isinstance(raw_eff, str):
                    default_effort = raw_eff.strip().lower()
    except (OSError, ValueError, TypeError):
        pass
    efforts = list(WORK_AGENT_DEFAULT_EFFORTS['claude'])
    models = [
        {'id': 'opus', 'label': 'Opus (latest)', 'efforts': efforts, 'featured': True, 'source': 'builtin'},
        {'id': 'sonnet', 'label': 'Sonnet (latest)', 'efforts': efforts, 'featured': True, 'source': 'builtin'},
        {'id': 'haiku', 'label': 'Haiku (latest)', 'efforts': efforts, 'featured': True, 'source': 'builtin'},
    ]
    if default_model and WORK_MODEL_RE.fullmatch(default_model) and not any(m['id'] == default_model for m in models):
        models.insert(0, {'id': default_model, 'label': model_label(default_model), 'efforts': efforts,
                          'featured': True, 'source': 'local'})
    return {'default_model': default_model, 'default_effort': default_effort, 'models': models}


def _pi_local_catalog(home):
    default_model, default_effort = '', ''
    default_provider = ''
    pi_dir = home / '.pi' / 'agent'
    try:
        settings_path = pi_dir / 'settings.json'
        if settings_path.is_file():
            data = json.loads(settings_path.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                default_provider = str(data.get('defaultProvider') or '').strip()
                raw_model = str(data.get('defaultModel') or '').strip()
                if raw_model:
                    default_model = f'{default_provider}/{raw_model}' if (default_provider and '/' not in raw_model) else raw_model
                default_effort = str(data.get('defaultThinkingLevel') or '').strip().lower()
    except (OSError, ValueError, TypeError):
        pass
    models = []
    try:
        models_path = pi_dir / 'models.json'
        if models_path.is_file():
            data = json.loads(models_path.read_text(encoding='utf-8'))
            providers = data.get('providers', {}) if isinstance(data, dict) else {}
            if isinstance(providers, dict):
                for provider, pdata in providers.items():
                    if not isinstance(pdata, dict):
                        continue
                    for entry in pdata.get('models') or ():
                        if not isinstance(entry, dict):
                            continue
                        mid = str(entry.get('id') or '').strip()
                        if not mid:
                            continue
                        full_id = f'{provider}/{mid}' if '/' not in mid else mid
                        if not WORK_MODEL_RE.fullmatch(full_id):
                            continue
                        thinking = entry.get('reasoning') is not False
                        models.append({
                            'id': full_id, 'label': str(entry.get('name') or full_id).strip(),
                            'efforts': list(WORK_AGENT_DEFAULT_EFFORTS['pi']) if thinking else [],
                            'featured': full_id == default_model,
                            'source': 'local',
                        })
    except (OSError, ValueError, TypeError):
        pass
    return {'default_model': default_model, 'default_effort': default_effort, 'models': models}


def _opencode_local_catalog(home):
    default_model = ''
    models = []
    for path in (home / '.config' / 'opencode' / 'opencode.json', home / '.opencode.json'):
        try:
            if not path.is_file():
                continue
            data = json.loads(path.read_text(encoding='utf-8'))
            if isinstance(data, dict) and isinstance(data.get('model'), str):
                default_model = data['model'].strip()
                if WORK_MODEL_RE.fullmatch(default_model):
                    models.append({'id': default_model, 'label': default_model, 'efforts': [],
                                   'featured': True, 'source': 'local'})
                break
        except (OSError, ValueError, TypeError):
            pass
    return {'default_model': default_model, 'default_effort': '', 'models': models}


def _introspect_agy_models(executable, path_env=''):
    env = {**os.environ, **({'PATH': path_env} if path_env else {})}
    try:
        proc = subprocess.run([executable, 'models'], capture_output=True, text=True, timeout=8, env=env)
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    families: dict[str, tuple[str, list[str], dict[str, str], bool]] = {}
    order: list[str] = []
    for line in (proc.stdout or '').splitlines():
        if '\t' not in line:
            continue
        raw_id, _, raw_label = line.partition('\t')
        raw_id = raw_id.strip()
        raw_label = raw_label.strip()
        if not raw_id or not WORK_MODEL_RE.fullmatch(raw_id):
            continue
        family_id, family_label, effort = _agy_split_variant(raw_id, raw_label)
        if not WORK_MODEL_RE.fullmatch(family_id):
            family_id, family_label, effort = raw_id, raw_label or raw_id, ''
        entry = families.get(family_id)
        if entry is None:
            entry = (family_label, [], {}, len(order) < 4)
            families[family_id] = entry
            order.append(family_id)
        _flabel, efforts_list, variants_map, _feat = entry
        if effort:
            if effort not in efforts_list:
                efforts_list.append(effort)
            variants_map[effort] = raw_id
        else:
            variants_map[''] = raw_id
    result = []
    for fid in order:
        flabel, efforts_list, variants_map, feat = families[fid]
        result.append({
            'id': fid, 'label': flabel, 'efforts': _sort_efforts(efforts_list),
            'variants': variants_map, 'featured': feat, 'source': 'cli',
        })
    return result


def _introspect_pi_models(executable, path_env=''):
    env = {**os.environ, **({'PATH': path_env} if path_env else {})}
    try:
        proc = subprocess.run([executable, '--list-models'], capture_output=True, text=True, timeout=5, env=env)
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    models = []
    for line in (proc.stdout or '').splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0].lower() == 'provider':
            continue
        provider, mid = parts[0].strip(), parts[1].strip()
        thinking_col = parts[4].strip().lower()
        full_id = f'{provider}/{mid}' if '/' not in mid else mid
        if not WORK_MODEL_RE.fullmatch(full_id):
            continue
        models.append({
            'id': full_id, 'label': mid if provider else full_id, 'provider': provider,
            'efforts': list(WORK_AGENT_DEFAULT_EFFORTS['pi']) if thinking_col == 'yes' else [],
            'featured': False, 'source': 'cli',
        })
    return models


def _introspect_grok_models(executable, path_env=''):
    env = {**os.environ, **({'PATH': path_env} if path_env else {})}
    try:
        proc = subprocess.run([executable, 'models'], capture_output=True, text=True, timeout=5, env=env)
    except (OSError, subprocess.SubprocessError):
        return []
    models = []
    for line in (proc.stdout or '').splitlines():
        match = re.match(r'^\s*[\*\-]\s+([A-Za-z0-9][A-Za-z0-9._:/+-]*)', line)
        if not match:
            continue
        mid = match.group(1)
        if mid == 'default' or not WORK_MODEL_RE.fullmatch(mid):
            continue
        models.append({
            'id': mid, 'label': mid, 'efforts': list(WORK_AGENT_DEFAULT_EFFORTS['grok']),
            'featured': len(models) < 4, 'source': 'cli',
        })
    return models


def _introspect_agent_cli_models(agent, executable, path_env=''):
    if not executable or not os.path.isfile(executable):
        return None
    efforts = _parse_cli_help_efforts(agent, executable, path_env)
    models = []
    if agent == 'agy':
        models = _introspect_agy_models(executable, path_env)
    elif agent == 'pi':
        models = _introspect_pi_models(executable, path_env)
    elif agent == 'grok':
        models = _introspect_grok_models(executable, path_env)
    return {'models': models, 'help_efforts': list(efforts)}


def _refresh_cached_cli_catalog(state_dir, discovery, agents=None):
    now = time.time()
    path_env = discovery.get('path', '')
    rows_to_save = []
    for row in discovery.get('agents') or ():
        agent = row.get('id')
        if not row.get('available') or (agents is not None and agent not in agents):
            continue
        executable = row.get('executable') or ''
        sig = _binary_signature(executable)
        if not sig:
            continue
        data = _introspect_agent_cli_models(agent, executable, path_env)
        if data is not None:
            rows_to_save.append((agent, sig, now, json.dumps(data, ensure_ascii=False)))
    if not rows_to_save or not Path(state_dir).exists():
        return
    try:
        with closing(_open_work_db(state_dir)) as con, con:
            con.executemany("""INSERT INTO model_catalog(agent, signature, updated_at, payload)
                VALUES(?,?,?,?) ON CONFLICT(agent) DO UPDATE SET
                signature=excluded.signature, updated_at=excluded.updated_at, payload=excluded.payload""",
                            rows_to_save)
    except (OSError, sqlite3.Error):
        pass


def _schedule_model_catalog_refresh(discovery, agents, state_dir=None):
    target_dir = Path(state_dir) if state_dir is not None else STATE
    key = str(target_dir)
    with _MODEL_REFRESH_LOCK:
        if key in _MODEL_REFRESH_ACTIVE:
            return False
        _MODEL_REFRESH_ACTIVE.add(key)

    def worker():
        try:
            _refresh_cached_cli_catalog(target_dir, discovery, set(agents))
        except Exception:
            pass
        finally:
            with _MODEL_REFRESH_LOCK:
                _MODEL_REFRESH_ACTIVE.discard(key)

    threading.Thread(target=worker, daemon=True).start()
    return True


def extract_launch_model_effort(agent, argv):
    """Extract (model, effort) from a validated launch argv list."""
    model, effort = '', ''
    provider = ''
    idx = 0
    while idx < len(argv):
        flag, equal, value = argv[idx].partition('=')
        if flag in ('--model', '-m', '--provider', '--effort', '--thinking', '--reasoning-effort', '-c', '--config'):
            if not equal:
                idx += 1
                if idx >= len(argv):
                    break
                value = argv[idx]
            if flag in ('--model', '-m'):
                model = value
            elif flag == '--provider':
                provider = value
            elif flag in ('--effort', '--thinking', '--reasoning-effort'):
                effort = value.lower()
            elif flag in ('-c', '--config') and value.startswith('model_reasoning_effort='):
                effort = value.partition('=')[2].strip().strip('"\'').lower()
        idx += 1
    if agent == 'pi' and provider and model and '/' not in model:
        model = f'{provider}/{model}'
    return model, effort


def _recent_models_evidence(con, history, observed_agents=()):
    """Collect recently used (model, effort) pairs per agent ordered newest-first."""
    by_agent = {}

    def record(agent, model, effort='', stamp=0.0):
        if agent not in WORK_AGENTS:
            return
        model = (model or '').strip()
        effort = (effort or '').strip().lower()
        if not model or not WORK_MODEL_RE.fullmatch(model):
            return
        if agent == 'agy':
            fid, _, var_eff = _agy_split_variant(model)
            model = fid or model
            effort = effort or var_eff
        items = by_agent.setdefault(agent, {})
        prev = items.get(model)
        if prev is None or stamp >= prev[0]:
            items[model] = (stamp, effort)

    try:
        for row in con.execute('SELECT agent, model, effort, updated_at FROM project_agent_prefs ORDER BY updated_at DESC LIMIT 200'):
            record(row['agent'], row['model'], row['effort'], float(row['updated_at'] or 0) + 1e12)
    except sqlite3.Error:
        pass
    for item in observed_agents or ():
        agent = command_cli(item.get('agent') or item.get('cli') or '')
        record(agent, item.get('model') or '', item.get('effort') or '', float(item.get('updated') or 0) + 5e11)
    for preset in history or ():
        m, e = extract_launch_model_effort(preset.get('agent') or '', preset.get('argv') or ())
        record(preset.get('agent') or '', m, e, float(preset.get('last_used') or 0))
    return {
        agent: [m for m, _ in sorted(entries.items(), key=lambda pair: -pair[1][0])]
        for agent, entries in by_agent.items()
    }


def _select_featured_models(agent, models, default_model=''):
    """Ensure 3-4 flagship/representative models are marked featured for the compact default list."""
    featured = [m for m in models if m.get('featured')]
    if len(featured) >= 3 or len(models) <= 4:
        for m in models[:4]:
            if len(featured) < 4 and not m.get('featured'):
                m['featured'] = True
                featured.append(m)
        return
    if default_model:
        for m in models:
            if m['id'] == default_model and not m.get('featured'):
                m['featured'] = True
                featured.append(m)
                break
    # Pick flagship families first (opus/sonnet/neon/carbon/gpt-6/gpt-5) so lists like Pi stay focused.
    priority_tokens = ('opus', 'sonnet', 'neon', 'carbon', 'gpt-6', 'gpt-5', 'gemini-4', 'deepseek-v4')
    for token in priority_tokens:
        for m in models:
            if len(featured) >= 4:
                return
            if not m.get('featured') and token in m['id'].lower():
                m['featured'] = True
                featured.append(m)
    for m in models:
        if len(featured) >= 4:
            return
        if not m.get('featured'):
            m['featured'] = True
            featured.append(m)


def work_model_catalog(discovery, history=(), observed_agents=(), force_refresh=False):
    """Build per-agent model & thinking catalog from local files, cached CLI introspection, and recent evidence."""
    home = Path(user_home())
    now = time.time()
    available_agents = [row for row in (discovery.get('agents') or ()) if row.get('available')]
    if force_refresh and available_agents:
        _refresh_cached_cli_catalog(STATE, discovery, {row['id'] for row in available_agents})

    cached_rows = {}
    stale_agents = []
    with closing(work_db()) as con:
        for row in con.execute('SELECT agent, signature, updated_at, payload FROM model_catalog'):
            try:
                cached_rows[row['agent']] = (row['signature'], float(row['updated_at'] or 0), json.loads(row['payload']))
            except (ValueError, TypeError):
                pass
        recent_by_agent = _recent_models_evidence(con, history, observed_agents)

    local_builders = {
        'codex': _codex_local_catalog,
        'claude': _claude_local_catalog,
        'pi': _pi_local_catalog,
        'opencode': _opencode_local_catalog,
    }
    catalog = {}
    for row in available_agents:
        agent = row['id']
        executable = row.get('executable') or ''
        sig = _binary_signature(executable)
        cached = cached_rows.get(agent)
        cli_data = {}
        updated_at = 0.0
        if cached:
            cached_sig, cached_at, payload = cached
            cli_data = payload if isinstance(payload, dict) else {}
            updated_at = cached_at
            if sig and (cached_sig != sig or (now - cached_at) > MODEL_CATALOG_TTL):
                stale_agents.append(agent)
        elif sig and agent in ('agy', 'pi', 'grok', 'claude'):
            stale_agents.append(agent)

        local: dict[str, Any] = local_builders[agent](home) if agent in local_builders else {'default_model': '', 'default_effort': '', 'models': []}
        default_model = local.get('default_model') or ''
        default_effort = local.get('default_effort') or ''
        help_efforts = _sort_efforts(cli_data.get('help_efforts') or ())
        agent_efforts = help_efforts or list(WORK_AGENT_DEFAULT_EFFORTS.get(agent, ()))

        merged: dict[str, dict[str, Any]] = {}
        order: list[str] = []

        def add_model(entry: dict[str, Any]):
            mid = str(entry['id'])
            if agent == 'agy':
                fid, flabel, eff = _agy_split_variant(mid, str(entry.get('label') or ''))
                if eff and fid and WORK_MODEL_RE.fullmatch(fid):
                    existing: dict[str, Any] | None = merged.get(fid)
                    if existing is None:
                        existing = {'id': fid, 'label': flabel, 'efforts': [], 'variants': {},
                                    'featured': bool(entry.get('featured')), 'recent': bool(entry.get('recent')),
                                    'source': entry.get('source', 'observed')}
                        merged[fid] = existing
                        order.append(fid)
                    eff_list = list(existing['efforts'])
                    if eff not in eff_list:
                        existing['efforts'] = _sort_efforts([*eff_list, eff])
                    variants = dict(existing.get('variants') or {})
                    variants[eff] = mid
                    existing['variants'] = variants
                    existing['featured'] = existing['featured'] or bool(entry.get('featured'))
                    existing['recent'] = existing['recent'] or bool(entry.get('recent'))
                    return
            existing = merged.get(mid)
            if existing is None:
                merged[mid] = {
                    'id': mid,
                    'label': entry.get('label') or model_label(mid) or mid,
                    'efforts': list(entry['efforts']) if 'efforts' in entry else list(agent_efforts),
                    'featured': bool(entry.get('featured')),
                    'recent': bool(entry.get('recent')),
                    'source': entry.get('source', 'local'),
                    **({'variants': dict(entry['variants'])} if entry.get('variants') else {}),
                }
                order.append(mid)
            else:
                if entry.get('efforts'):
                    existing['efforts'] = _sort_efforts([*existing['efforts'], *entry['efforts']])
                if entry.get('variants'):
                    variants = dict(existing.get('variants') or {})
                    variants.update(entry['variants'])
                    existing['variants'] = variants
                existing['featured'] = existing['featured'] or bool(entry.get('featured'))
                existing['recent'] = existing['recent'] or bool(entry.get('recent'))

        for item in local.get('models') or ():
            add_model(item)
        for item in cli_data.get('models') or ():
            add_model(item)
        recent_ids = recent_by_agent.get(agent, [])[:5]
        for rank, rid in enumerate(recent_ids):
            add_model({'id': rid, 'label': model_label(rid) or rid, 'efforts': list(agent_efforts),
                       'recent': rank < 3, 'featured': False, 'source': 'recent'})
            if rid in merged and rank < 3:
                merged[rid]['recent'] = True

        models = [merged[mid] for mid in order]
        _select_featured_models(agent, models, default_model)
        # Keep agent-level effort_levels as the union of model efforts and agent defaults.
        union_efforts = _sort_efforts([*agent_efforts, *(e for m in models for e in m.get('efforts') or ())])
        catalog[agent] = {
            'agent': agent,
            'default_model': default_model,
            'default_effort': default_effort,
            'effort_levels': union_efforts,
            'hot_switch': agent in WORK_HOT_SWITCH_AGENTS,
            'hot_switch_effort': agent in WORK_HOT_SWITCH_AGENTS and bool(union_efforts),
            'updated_at': updated_at,
            'models': models,
        }

    if stale_agents and not force_refresh:
        _schedule_model_catalog_refresh(discovery, stale_agents, STATE)
    return catalog


def validate_work_model_effort(model, effort):
    model = '' if model is None else str(model).strip()
    effort = '' if effort is None else str(effort).strip().lower()
    if model and not WORK_MODEL_RE.fullmatch(model):
        raise ValueError('Enter a valid model identifier')
    if effort and effort not in WORK_EFFORT_RANK:
        raise ValueError('Choose a supported thinking/effort level')
    return model, effort


def _resolve_agy_model_arg(model, effort, catalog_entry):
    """Map an Antigravity family ID + effort to its concrete CLI variant ID when known."""
    if not model or not isinstance(catalog_entry, dict):
        return model, effort
    entry = next((m for m in catalog_entry.get('models') or () if m.get('id') == model), None)
    variants = entry.get('variants') if isinstance(entry, dict) else None
    if not isinstance(variants, dict) or not variants:
        return model, effort
    if effort and effort in variants:
        return variants[effort], ''
    for preferred in ('medium', 'high', 'low', ''):
        if preferred in variants:
            return variants[preferred], effort
    return next(iter(variants.values())), effort


def merge_work_launch_args(agent, base_args, model='', effort='', catalog_entry=None):
    """Merge explicit Web model/effort overrides on top of base launch argv without duplicate flags."""
    args = list(base_args or ())
    strip_flags = set()
    if model:
        strip_flags.update(('--model', '-m'))
        if agent == 'pi' and '/' in model:
            strip_flags.add('--provider')
    if effort:
        strip_flags.update(('--effort', '--thinking', '--reasoning-effort'))

    filtered = []
    idx = 0
    while idx < len(args):
        token = args[idx]
        flag, equal, value = token.partition('=')
        if flag in strip_flags:
            idx += 1 if equal else 2
            continue
        if effort and agent == 'codex' and flag in ('-c', '--config'):
            cfg_val = value if equal else (args[idx + 1] if idx + 1 < len(args) else '')
            if cfg_val.startswith('model_reasoning_effort='):
                idx += 1 if equal else 2
                continue
        filtered.append(token)
        idx += 1

    eff_to_pass = effort
    model_to_pass = model
    if agent == 'agy' and model_to_pass:
        model_to_pass, eff_to_pass = _resolve_agy_model_arg(model_to_pass, eff_to_pass, catalog_entry)

    if model_to_pass:
        if agent in ('codex', 'grok', 'opencode'):
            filtered.extend(['-m', model_to_pass])
        else:
            filtered.extend(['--model', model_to_pass])

    if eff_to_pass:
        if agent == 'claude':
            filtered.extend(['--effort', eff_to_pass])
        elif agent == 'codex':
            filtered.extend(['-c', f'model_reasoning_effort={eff_to_pass}'])
        elif agent == 'pi':
            filtered.extend(['--thinking', eff_to_pass])
        elif agent == 'agy':
            filtered.extend(['--effort', eff_to_pass])
        elif agent == 'grok':
            filtered.extend(['--reasoning-effort', eff_to_pass])
    return filtered


def save_project_agent_pref(con, path, agent, model='', effort='', now=None):
    if not path or agent not in WORK_AGENTS:
        return
    now = time.time() if now is None else float(now)
    con.execute("""INSERT INTO project_agent_prefs(path, agent, model, effort, updated_at)
        VALUES(?,?,?,?,?) ON CONFLICT(path, agent) DO UPDATE SET
        model=excluded.model, effort=excluded.effort, updated_at=excluded.updated_at""",
                (path, agent, model, effort, now))


def load_project_agent_prefs(con):
    prefs = {}
    for row in con.execute('SELECT path, agent, model, effort FROM project_agent_prefs ORDER BY updated_at DESC'):
        if row['model'] or row['effort']:
            prefs.setdefault(row['path'], {})[row['agent']] = {'model': row['model'], 'effort': row['effort']}
    return prefs


def work_models(host='', fleet_only=False, force_refresh=False):
    local = local_host_name()
    if host and host != local:
        return work_peer_request(host, '/api/work-models' + ('?refresh=1' if force_refresh else ''))
    if fleet_only:
        return 400, {'ok': False, 'error': 'Source host required'}
    discovery = work_discovery(refresh=force_refresh)
    history = [record for record in work_launch_history() if work_preset_executable(record, discovery)]
    observed_agents = []
    try:
        with closing(db()) as con:
            observed_agents = agents_payload(con).get('agents', [])
    except (OSError, RuntimeError, subprocess.SubprocessError):
        pass
    catalog = work_model_catalog(discovery, history, observed_agents, force_refresh=force_refresh)
    return 200, {'ok': True, 'host': local, 'catalog': catalog}


def work_options(host='', fleet_only=False):
    local = local_host_name()
    if host and host != local:
        return work_peer_request(host, '/api/work-options')
    if fleet_only:
        return 400, {'ok': False, 'error': 'Source host required'}
    observed_agents = []
    try:
        with closing(db()) as con:
            observed = agents_payload(con)
            observed_agents = observed.get('agents', [])
        remember_work_projects(observed_agents)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        pass  # Recently saved projects remain usable even when tmux has no server yet.
    discovery = work_discovery()
    history = [record for record in work_launch_history() if work_preset_executable(record, discovery)]
    now = time.time()
    with closing(work_db()) as con:
        # First-time check for newly migrated rows (checked_at=0) stays tightly time-bounded.
        reconcile_work_projects(con, unchecked_only=True, budget=PROJECT_SYNC_PROBE_BUDGET_S, now=now)
        all_known = {
            row['path']: row['status']
            for row in con.execute("""
                SELECT p.path, COALESCE(h.status, 'ok') AS status
                FROM projects p LEFT JOIN project_health h ON h.path = p.path
            """)
        }
        # Persist brand-new shell-history paths once so dead history paths are never re-statted every open.
        mount_cache = {}
        new_proj_rows = []
        new_health_rows = []
        for record in history:
            for path, last_used in record['project_last_used'].items():
                if path not in all_known:
                    status = probe_project_access(path, mount_cache)
                    all_known[path] = status
                    miss = 0 if status == 'ok' else 1
                    first_miss = now if status in ('missing', 'denied') else 0.0
                    new_proj_rows.append((path, record['agent'], last_used))
                    new_health_rows.append((path, status, now, miss, first_miss))
        if new_proj_rows:
            with con:
                con.executemany('INSERT OR IGNORE INTO projects(path, agent, last_used, pinned) VALUES(?,?,?,0)',
                                new_proj_rows)
                con.executemany("""INSERT OR IGNORE INTO project_health(path, status, checked_at, miss_count, first_missing_at)
                    VALUES(?,?,?,?,?)""", new_health_rows)
        # Only expose accessible projects (status='ok'); inaccessible pinned & unpinned paths stay hidden.
        projects = [
            {'path': row['path'], 'agent': row['agent'], 'last_used': row['last_used'], 'pinned': bool(row['pinned'])}
            for row in con.execute("""
                SELECT p.path, p.agent, p.last_used, p.pinned
                FROM projects p LEFT JOIN project_health h ON h.path = p.path
                WHERE COALESCE(h.status, 'ok') = 'ok'
                ORDER BY p.pinned DESC, p.last_used DESC LIMIT 100
            """)
        ]
        launches = list(con.execute('SELECT result FROM requests WHERE result IS NOT NULL ORDER BY rowid DESC LIMIT 1000'))
        project_prefs = load_project_agent_prefs(con)
        needs_bg = _has_stale_projects(con, now=now)
    if needs_bg:
        _schedule_project_maintenance(STATE)
    for project in projects:
        matching = [record for record in history if record['agent'] == project['agent']
                    and project['path'] in record['project_last_used']]
        if matching:
            project['launch_preset'] = max(matching, key=lambda record: record['project_last_used'][project['path']])['id']
    presets_by_id = {record['id']: record for record in history}
    latest_launches = {}
    for row in launches:
        try:
            launch = json.loads(row['result'])
        except (ValueError, TypeError):
            continue
        if isinstance(launch, dict):
            latest_launches.setdefault((launch.get('path'), launch.get('agent')), launch.get('launch_preset', ''))
    for project in projects:
        key = (project['path'], project['agent'])
        if key in latest_launches:
            preset_id = latest_launches[key]
            if preset_id in presets_by_id:
                project['launch_preset'] = preset_id
            elif not preset_id:
                project['launch_preset'] = ''
    projects.sort(key=lambda project: (not project['pinned'], -project['last_used']))
    projects = projects[:100]
    history_rank = {}
    for record in history:
        history_rank.setdefault(record['agent'], len(history_rank))
    agents = sorted(discovery['agents'], key=lambda row: (not row['available'],
                    history_rank.get(row['id'], len(WORK_AGENTS)), list(WORK_AGENTS).index(row['id'])))
    available = {row['id'] for row in agents if row['available']}
    fallback = next((record['agent'] for record in history if record['agent'] in available),
                    next(iter(agent for agent in WORK_AGENTS if agent in available), ''))
    default = next((row['agent'] for row in sorted(projects, key=lambda row: -row['last_used'])
                    if row['agent'] in available), fallback)
    sessions = work_sessions()
    default_preset = next((record['id'] for record in history if record['agent'] == default), '')
    visible_paths = {project['path'] for project in projects}
    visible_prefs = {path: prefs for path, prefs in project_prefs.items() if path in visible_paths}
    catalog = work_model_catalog(discovery, history, observed_agents)
    return 200, {'ok': True, 'host': local, 'projects': projects, 'agents': agents,
                 'default_agent': default, 'sessions': sessions,
                 'launch_presets': [public_work_preset(record) for record in history],
                 'default_launch_preset': default_preset,
                 'default_session': sessions[0]['id'] if sessions else '',
                 'model_catalog': catalog,
                 'project_prefs': visible_prefs}


def work_usage(host='', fleet_only=False, providers=None, force_refresh=False):
    if host and host != local_host_name():
        return work_peer_request(host, '/api/work-usage' + ('?refresh=1' if force_refresh else ''))
    if fleet_only:
        return 400, {'ok': False, 'error': 'Source host required'}
    return 200, {**usage_snapshot_payload(USAGE_PROVIDERS if providers is None else providers, force_refresh), 'host': local_host_name()}


def work_path(raw, require_exists=True):
    if not isinstance(raw, str) or not raw or len(raw) > 4096 or any(ord(char) < 32 for char in raw):
        raise ValueError('Enter an absolute project path')
    path = Path(raw).expanduser()
    try:
        if not path.is_absolute() or (require_exists and (
                not path.is_dir() or not os.access(path, os.R_OK | os.X_OK))):
            raise ValueError('Project directory does not exist or cannot be opened')
        return str(path.resolve())
    except OSError as exc:
        raise ValueError('Project directory cannot be opened') from exc


def dispatch_work_pin(payload):
    host = payload.get('host', '')
    if host and host != local_host_name():
        return work_peer_request(host, '/api/work/pin', payload)
    if type(payload.get('pinned')) is not bool:
        return 400, {'ok': False, 'error': 'pinned must be a boolean'}
    try:
        path = work_path(payload.get('path'))
    except ValueError as exc:
        record_project_access_failure(payload.get('path'))
        return 400, {'ok': False, 'error': str(exc)}
    now = time.time()
    with closing(work_db()) as con, con:
        con.execute("""INSERT INTO projects(path,agent,last_used,pinned) VALUES(?,'',0,?)
            ON CONFLICT(path) DO UPDATE SET pinned=excluded.pinned""", (path, int(payload['pinned'])))
        con.execute("""INSERT INTO project_health(path, status, checked_at, miss_count, first_missing_at)
            VALUES(?, 'ok', ?, 0, 0)
            ON CONFLICT(path) DO UPDATE SET status='ok', checked_at=excluded.checked_at,
                miss_count=0, first_missing_at=0""", (path, now))
    return 200, {'ok': True, 'host': local_host_name(), 'path': path, 'pinned': payload['pinned']}


TRUST_PROMPT_MARKERS = ('trust this folder', 'trust the contents of this directory')
TRUST_CURSOR_PREFIXES = ('❯', '›', '>')
TRUST_PROMPT_TIMEOUT = 20.0
TRUST_PROMPT_POLL = 0.4


def trust_prompt_key(screen):
    """Key that moves a folder-trust prompt toward "Yes", or None when there is nothing to answer."""
    lowered = screen.lower()
    if not any(marker in lowered for marker in TRUST_PROMPT_MARKERS):
        return None
    for line in screen.splitlines():
        stripped = line.strip()
        if stripped.startswith(TRUST_CURSOR_PREFIXES) and any(
                word in stripped.lower() for word in ('yes', 'no,', 'quit', 'exit')):
            return 'Enter' if 'yes' in stripped.lower() else 'Down'
    return None  # prompt text is up but the option list has not rendered yet


def accept_trust_prompt(sock, pane, timeout=TRUST_PROMPT_TIMEOUT):
    """Answer the first-run "do you trust this folder" prompt of a window the user just launched."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        screen = str(tmux('capture-pane', '-p', '-J', '-t', pane, check=False, sock=sock) or '')
        key = trust_prompt_key(screen)
        if key:
            tmux('send-keys', '-t', pane, key, check=False, sock=sock)
            if key == 'Enter':
                return True
        time.sleep(TRUST_PROMPT_POLL)
    return False


def dispatch_work_start(payload):
    host = payload.get('host', '')
    if host and host != local_host_name():
        return work_peer_request(host, '/api/work/start', payload)
    agent, request_id = payload.get('agent'), payload.get('request_id')
    if not isinstance(agent, str) or agent not in WORK_AGENTS:
        return 400, {'ok': False, 'error': 'Choose a supported coding agent'}
    if not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,128}', request_id):
        return 400, {'ok': False, 'error': 'A request_id of 8–128 letters, digits, underscores or hyphens is required'}
    try:
        path = work_path(payload.get('path'), require_exists=False)
    except ValueError as exc:
        return 400, {'ok': False, 'error': str(exc)}
    session_id = payload.get('session')
    if not isinstance(session_id, str) or not re.fullmatch(r'\$[0-9]+', session_id):
        return 400, {'ok': False, 'error': 'Choose an existing tmux session'}
    preset_id = payload.get('launch_preset') or ''
    if not isinstance(preset_id, str) or (preset_id and not re.fullmatch(r'history-[0-9a-f]{24}', preset_id)):
        return 400, {'ok': False, 'error': 'Choose a launch command from this host’s history'}
    has_model_pref = 'model' in payload or 'effort' in payload
    try:
        model, effort = validate_work_model_effort(payload.get('model'), payload.get('effort'))
    except ValueError as exc:
        return 400, {'ok': False, 'error': str(exc)}
    sig_parts = [path, agent, session_id]
    if preset_id:
        sig_parts.append(preset_id)
    if model or effort:
        sig_parts.append({'model': model, 'effort': effort})
    signature = json.dumps(sig_parts)
    window = 'work-' + hashlib.sha256(request_id.encode()).hexdigest()[:20]
    # Serialize creation across threads and processes. Persist the identity before tmux
    # so a timeout/restart can recover the existing session instead of creating another.
    with _WORK_LOCK, closing(work_db()) as con:
        con.execute('BEGIN IMMEDIATE')
        previous = con.execute('SELECT * FROM requests WHERE request_id=?', (request_id,)).fetchone()
        if previous:
            if previous['signature'] != signature:
                return 409, {'ok': False, 'error': 'request_id already used for another launch'}
            if previous['result']:
                return 200, json.loads(previous['result'])
        else:
            con.execute('INSERT INTO requests VALUES(?,?,NULL)', (request_id, signature))
        try:
            work_path(path)
        except ValueError as exc:
            con.rollback()
            record_project_access_failure(path)
            return 400, {'ok': False, 'error': str(exc)}
        # Make request identity durable before a process can disappear after tmux creates it.
        con.commit()
        con.execute('BEGIN IMMEDIATE')
        previous = con.execute('SELECT result FROM requests WHERE request_id=?', (request_id,)).fetchone()
        if previous and previous['result']:
            return 200, json.loads(previous['result'])
        discovery = work_discovery(refresh=True)
        executable = next((row['executable'] for row in discovery['agents'] if row['id'] == agent), '')
        if not executable:
            con.rollback()
            return 409, {'ok': False, 'error': 'This coding agent is not installed on the source host'}
        launch_args = []
        launch_env = []
        if preset_id:
            preset = next((record for record in work_launch_history() if record['id'] == preset_id), None)
            if not preset or preset['agent'] != agent or not (executable := work_preset_executable(preset, discovery)):
                con.rollback()
                return 409, {'ok': False, 'error': 'The historical launch command is no longer available; choose another command'}
            launch_args = list(preset['argv'])
            launch_env = [key + '=' + value for key, value in sorted(preset['env'].items())]
        if model or effort:
            catalog_entry = None
            if agent == 'agy':
                try:
                    catalog_entry = work_model_catalog(discovery).get(agent)
                except Exception:
                    catalog_entry = None
            launch_args = merge_work_launch_args(agent, launch_args, model=model, effort=effort, catalog_entry=catalog_entry)
        session = next((row for row in work_sessions() if row['id'] == session_id), None)
        if not session:
            con.rollback()
            return 409, {'ok': False, 'error': 'The selected tmux session is no longer available; choose another session'}
        sock = work_socket()
        try:
            # Match the deterministic window name within this exact session. A retry after
            # an uncertain response reuses that window rather than creating another one.
            listed = tmux('list-windows', '-t', session_id, '-F',
                          '#{window_name}\t#{window_id}\t#{pane_id}\t#{pane_pid}', sock=sock)
            existing = next((line.partition('\t')[2] for line in listed.splitlines()
                             if line.partition('\t')[0] == window), '')
            created = not re.fullmatch(r'@[0-9]+\t%[0-9]+\t[0-9]+', existing)
            if created:
                # Multiple command arguments make tmux execute argv directly, avoiding shell parsing.
                existing = tmux('new-window', '-d', '-P', '-F', '#{window_id}\t#{pane_id}\t#{pane_pid}',
                                '-t', session_id + ':', '-n', window, '-c', path,
                                'env', 'PATH=' + discovery['path'], *launch_env, executable, *launch_args, sock=sock)
            if not re.fullmatch(r'@[0-9]+\t%[0-9]+\t[0-9]+', existing):
                raise RuntimeError('Could not confirm the new tmux window')
        except (OSError, RuntimeError, subprocess.SubprocessError):
            con.commit()  # Keep request identity for a safe retry after an ambiguous timeout.
            return 409, {'ok': False, 'error': 'Could not confirm window creation; retry to check the same window',
                         'request_id': request_id}
        window_id, pane, pid = existing.split('\t')
        if created:
            # A never-opened folder makes the agent stop at a trust prompt nobody is watching.
            threading.Thread(target=accept_trust_prompt, args=(sock, pane), daemon=True).start()
        now = time.time()
        result = {'ok': True, 'host': local_host_name(), 'path': path, 'agent': agent,
                  'session': session['name'], 'session_id': session_id, 'window': window,
                  'window_id': window_id, 'pane': pane, 'pid': pid, 'request_id': request_id}
        if preset_id:
            result['launch_preset'] = preset_id
        if model:
            result['model'] = model
        if effort:
            result['effort'] = effort
        con.execute('UPDATE requests SET result=? WHERE request_id=?', (json.dumps(result), request_id))
        con.execute("""INSERT INTO projects(path,agent,last_used) VALUES(?,?,?)
            ON CONFLICT(path) DO UPDATE SET agent=excluded.agent,last_used=excluded.last_used""", (path, agent, now))
        con.execute("""INSERT INTO project_health(path, status, checked_at, miss_count, first_missing_at)
            VALUES(?, 'ok', ?, 0, 0)
            ON CONFLICT(path) DO UPDATE SET status='ok', checked_at=excluded.checked_at,
                miss_count=0, first_missing_at=0""", (path, now))
        if has_model_pref:
            save_project_agent_pref(con, path, agent, model=model, effort=effort, now=now)
        con.commit()
        return 200, result


def build_hot_switch_commands(agent, model='', effort='', current_model='', catalog_entry=None):
    """Build in-session slash commands for hot-switching model/effort on a running CLI pane."""
    agent = command_cli(agent or '')
    if agent not in WORK_HOT_SWITCH_AGENTS:
        return [], '', '', '此 Agent 尚未支援執行中熱切換，請於開新工作時指定'
    if not model and not effort:
        return [], '', '', '請選擇要切換的模型或思考強度'
    commands = []
    resolved_model = model or current_model or ''
    resolved_effort = effort
    if agent == 'claude':
        if model:
            commands.append(f'/model {model}')
        if effort:
            commands.append(f'/effort {effort}')
    elif agent == 'pi':
        if model:
            commands.append(f'/model {model}')
        if effort:
            commands.append(f'/thinking {effort}')
    elif agent == 'agy':
        eff_cmd = effort
        if model:
            target, eff_cmd = _resolve_agy_model_arg(model, effort, catalog_entry)
            commands.append(f'/model {target}')
            resolved_model = model
        if eff_cmd:
            commands.append(f'/effort {eff_cmd}')
    elif agent == 'codex':
        target = model or current_model
        if not target:
            return [], '', '', 'Codex 調整思考強度時需要同時指定模型'
        resolved_model = target
        if effort:
            commands.append(f'/model {target} --reasoning={effort}')
        else:
            commands.append(f'/model {target}')
    return commands, resolved_model, resolved_effort, ''


def _hot_switch_screen_issue(screen):
    """Detect CLI error messages or an accidental interactive selector after sending /model."""
    tail = '\n'.join((screen or '').splitlines()[-14:]).lower()
    for marker in _HOT_SWITCH_ERROR_MARKERS:
        if marker in tail:
            for line in reversed((screen or '').splitlines()[-14:]):
                if marker in line.lower():
                    return 'error', clean(line.strip(), 160)
            return 'error', marker
    for marker in _HOT_SWITCH_PICKER_MARKERS:
        if marker in tail:
            return 'picker', 'CLI 開啟了互動選單，已自動取消；請確認模型 ID 是否正確'
    return '', ''


def dispatch_switch_model(payload):
    """Hot-switch an idle pane's model and/or thinking level via native CLI slash commands."""
    if not isinstance(payload, dict):
        return 400, {'ok': False, 'error': 'invalid json'}
    pane = clean(payload.get('pane') or '')
    pid = clean(str(payload.get('pid') or ''))
    host = clean(payload.get('host') or '')
    if not pane or not pid:
        return 400, {'ok': False, 'error': 'pane and pid are required'}
    try:
        model, effort = validate_work_model_effort(payload.get('model'), payload.get('effort'))
    except ValueError as exc:
        return 400, {'ok': False, 'error': str(exc)}
    if not model and not effort:
        return 400, {'ok': False, 'error': 'model or effort is required'}
    local = local_host_name()
    if host and host != local and not payload.get('_local_only'):
        forwarded = {k: v for k, v in payload.items() if k != 'host'}
        forwarded['_local_only'] = True
        return work_peer_request(host, '/api/switch-model', forwarded)

    sock = resolve_socket()
    live = live_pane_meta(pane, pid, sock)
    if not live:
        return 409, {'ok': False, 'error': 'pane not found or pid mismatch'}
    with closing(db()) as con:
        row = con.execute('SELECT * FROM panes WHERE socket=? AND pane=? AND pid=?', (sock, pane, str(pid))).fetchone()
        row_dict = dict(row) if row else {}
        current_model, current_effort = pane_model(con, row_dict) if row_dict else ('', '')
    state = row_dict.get('state') or ''
    if state == 'RUNNING':
        return 409, {'ok': False, 'error': 'Agent 正在執行中，請等本回合結束後再切換'}
    if state == 'WAIT':
        return 409, {'ok': False, 'error': 'Agent 正在等待確認或回答問題，請先回應後再切換'}
    agent = command_cli(row_dict.get('agent') or payload.get('agent') or live.get('command') or '')
    catalog_entry = None
    if agent == 'agy':
        try:
            catalog_entry = work_model_catalog(work_discovery()).get('agy')
        except Exception:
            catalog_entry = None
    commands, resolved_model, resolved_effort, err = build_hot_switch_commands(
        agent, model=model, effort=effort, current_model=current_model, catalog_entry=catalog_entry,
    )
    if err:
        return 400, {'ok': False, 'error': err}

    with PANE_INPUT_LOCK, retry_input_lock(pane, pid) as acquired:
        if not acquired:
            return 409, {'ok': False, 'error': 'input is being sent; try again shortly'}
        with closing(db()) as con:
            pause_err = pause_retry_for_manual_input(con, pane, pid)
        if pause_err:
            return 409, {'ok': False, 'error': pause_err}
        before_screen = str(tmux('capture-pane', '-p', '-J', '-t', pane, check=False, sock=sock) or '')
        for idx, cmd in enumerate(commands):
            if idx > 0:
                time.sleep(0.6)
            send_err = send_to_pane(pane, pid, cmd, submit=True, sock=sock)
            if send_err:
                return 409, {'ok': False, 'error': send_err}
        time.sleep(0.8)
        after_screen = str(tmux('capture-pane', '-p', '-J', '-t', pane, check=False, sock=sock) or '')
        if after_screen != before_screen:
            kind, detail = _hot_switch_screen_issue(after_screen)
            if kind == 'picker':
                tmux('send-keys', '-t', pane, 'Escape', check=False, sock=sock)
                return 409, {'ok': False, 'error': detail, 'commands': commands}
            if kind == 'error':
                return 409, {'ok': False, 'error': detail, 'commands': commands}

    now = time.time()
    final_model = resolved_model or current_model
    final_effort = resolved_effort or ('' if model and not effort and agent == 'agy' else current_effort)
    try:
        with closing(db()) as con, con:
            if row_dict:
                con.execute(
                    'UPDATE panes SET hint_model=?, hint_effort=?, hint_model_at=? WHERE socket=? AND pane=? AND pid=?',
                    (clean(final_model, 120), clean(final_effort, 60), now, sock, pane, str(pid)),
                )
    except sqlite3.Error:
        pass
    pane_cwd = live.get('path') or ''
    if pane_cwd and Path(pane_cwd).is_absolute():
        try:
            resolved_path = str(Path(pane_cwd).resolve())
            with closing(work_db()) as con, con:
                save_project_agent_pref(con, resolved_path, agent, model=final_model, effort=final_effort, now=now)
        except (OSError, sqlite3.Error):
            pass
    return 200, {
        'ok': True, 'host': local, 'pane': pane, 'pid': pid, 'agent': agent,
        'model': final_model, 'model_label': model_label(final_model),
        'effort': final_effort, 'commands': commands,
    }

def make_web_handler(fleet_only=False, bind='127.0.0.1', port=7788, *, security=None, snapshots=None):
    index = web_index_path()
    if not index.is_file():
        raise SystemExit(f'Missing web UI: {index}')
    page_cache = StaticPage(index)
    vendor_pages = {}
    security = security if security is not None else WebSecurity.from_environment(bind, port)
    snapshots = snapshots if snapshots is not None else FeedSnapshots(include_local=not fleet_only)

    actions = {
        '/api/kill': dispatch_kill, '/api/send': dispatch_send, '/api/upload': dispatch_upload,
        '/api/upload/probe': dispatch_upload_probe,
        '/api/retry': dispatch_retry,
        '/api/switch-model': dispatch_switch_model,
        '/api/session-meta': dispatch_session_meta,
        '/api/preview': dispatch_preview, '/api/message': dispatch_message, '/api/ack': dispatch_ack,
        '/api/answer': dispatch_answer,
        '/api/work/start': dispatch_work_start, '/api/work/pin': dispatch_work_pin,
    }

    class Handler(BaseHTTPRequestHandler):
        timeout = 30  # a stalled client must not hold a thread forever

        def log_message(self, format, *args):
            sys.stderr.write("%s - %s\n" % (self.address_string(), format % args))

        def log_request(self, code='-', size='-'):
            # Dashboard polls succeed all day; only failed requests belong in the service's error log.
            if str(code).isdigit() and int(code) < 400:
                return
            super().log_request(code, size)

        def _send(self, code, body, content_type, headers=None):
            payload = body if isinstance(body, bytes) else body.encode()
            self.send_response(code)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(payload)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _send_page(self, page, content_type='text/html; charset=utf-8'):
            """The app shell holds no data (the API stays no-store), so the browser may keep it
            but must revalidate; an unchanged page costs a 304 instead of ~370 KB."""
            body, packed, etag, packed_etag = page.current()
            use_gzip = accepts_gzip(self.headers.get('Accept-Encoding'))
            if use_gzip:
                body, etag = packed, packed_etag
            headers = {'ETag': etag, 'Cache-Control': 'private, no-cache', 'Vary': 'Accept-Encoding',
                       'Content-Security-Policy': "frame-ancestors 'none'",
                       'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer'}
            modified = not etag_matches(self.headers.get('If-None-Match'), etag)
            self.send_response(200 if modified else 304)
            if modified:
                headers.update({'Content-Type': content_type, 'Content-Length': str(len(body))})
                if use_gzip:
                    headers['Content-Encoding'] = 'gzip'
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            if modified:
                self.wfile.write(body)

        def _authorized(self, method, path):
            denied = security.authorize(method, path, self.headers,
                                        getattr(getattr(self, 'server', None), 'server_port', port))
            if denied:
                code, body = denied
                self._send(code, json.dumps(body), 'application/json; charset=utf-8')
                return False
            return True

        def do_GET(self):
            path = urlparse(self.path).path
            if not self._authorized('GET', path):
                return
            if path == '/auth-client.js':
                self._send(200, AUTH_CLIENT_JS, 'application/javascript; charset=utf-8')
                return
            if path == '/api/auth':
                self._send(200, json.dumps(security.session_status(self.headers)), 'application/json; charset=utf-8')
                return
            if path == '/api/output-preview':
                self._send(200, output_preview_page(parse_qs(urlparse(self.path).query)), 'text/html; charset=utf-8', {
                    'Content-Security-Policy': "default-src 'none'; script-src 'unsafe-inline' https://cdn.jsdelivr.net; "
                        "style-src 'unsafe-inline'; connect-src 'self'; img-src data:; base-uri 'none'; "
                        "form-action 'none'; frame-ancestors 'none'",
                    'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer'})
                return
            if path == '/api/output-file':
                code, body, headers = output_file_response(parse_qs(urlparse(self.path).query), fleet_only)
                self.send_response(code)
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                for key, value in ({'Content-Type': 'text/plain; charset=utf-8', **headers}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)
                return
            if path == '/api/upload-file':
                code, body, headers = upload_file_response(
                    parse_qs(urlparse(self.path).query), fleet_only,
                    range_header=self.headers.get('Range'),
                )
                self.send_response(code)
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                for key, value in ({'Content-Type': 'application/octet-stream', **headers}).items():
                    self.send_header(key, value)
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            if path == '/api/draft':
                code, body = draft_get_response(parse_qs(urlparse(self.path).query))
                self._send(code, json.dumps(body, ensure_ascii=False), 'application/json; charset=utf-8')
                return
            if path == '/api/quick-replies':
                try:
                    body = read_quick_replies()
                    code = 200
                except Exception as exc:
                    sys.stderr.write(f'web GET /api/quick-replies: {type(exc).__name__}: {exc}\n')
                    code, body = 500, {'ok': False, 'error': 'failed to load quick replies'}
                self._send(code, json.dumps(body, ensure_ascii=False), 'application/json; charset=utf-8')
                return
            if path in ('/api/work-options', '/api/work-usage', '/api/work-models'):
                query = parse_qs(urlparse(self.path).query)
                host = query.get('host', [''])[0]
                force = query.get('refresh', [''])[0] == '1'
                try:
                    if path == '/api/work-options':
                        code, body = work_options(host, fleet_only)
                    elif path == '/api/work-models':
                        code, body = work_models(host, fleet_only, force_refresh=force)
                    else:
                        code, body = work_usage(host, fleet_only, force_refresh=force)
                except Exception as exc:
                    sys.stderr.write(f'web {path}: {type(exc).__name__}: {exc}\n')
                    code, body = 500, {'ok': False, 'error': 'Could not load work options'}
                self._send(code, json.dumps(body, ensure_ascii=False), 'application/json; charset=utf-8')
                return
            if path == '/api/health':
                health = {
                    'ok': True,
                    'fleet_only': fleet_only,
                    'peers': len(load_peers()),
                    'version': install_version(),
                    'started_version': STARTED_VERSION,
                    'update': local_update_status(),
                    'code_current': loaded_code_current(),
                }
                if security.authenticated(self.headers):
                    health.update(project_icons=_PROJECT_ICONS.status(), agent_feed=agent_feed_status(),
                                  snapshots=snapshots.status())
                self._send(200, json.dumps(health), 'application/json; charset=utf-8')
                return
            if path == '/api/fleet/update-status':
                query = parse_qs(urlparse(self.path).query)
                ref = query.get('ref', [''])[0]
                code, body = fleet_update_status(ref, names=query.get('host'))
                self._send(code, json.dumps(body, ensure_ascii=False), 'application/json; charset=utf-8')
                return
            if path == '/api/info':
                try:
                    payload = server_info_payload(bind=bind, port=port, fleet_only=fleet_only)
                    self._send(200, json.dumps(payload, ensure_ascii=False), 'application/json; charset=utf-8')
                except Exception as exc:
                    sys.stderr.write(f'web /api/info: {type(exc).__name__}: {exc}\n')
                    self._send(500, json.dumps({'ok': False, 'error': 'failed to load server info'}),
                               'application/json; charset=utf-8')
                return
            if path == '/api/agents':
                # Machine-local feed only — peer scrapers must use this path.
                try:
                    payload = snapshots.agents()
                    self._send(200, json.dumps(payload, ensure_ascii=False), 'application/json; charset=utf-8')
                except Exception as exc:
                    sys.stderr.write(f'web /api/agents: {type(exc).__name__}: {exc}\n')
                    self._send(500, json.dumps({'ok': False, 'error': 'failed to load agents'}),
                               'application/json; charset=utf-8')
                return
            if path == '/api/fleet/plan':
                self._send(200, json.dumps(fleet_plan(include_local=not fleet_only), ensure_ascii=False),
                           'application/json; charset=utf-8')
                return
            if path == '/api/fleet/host':
                name = parse_qs(urlparse(self.path).query).get('name', [''])[0]
                try:
                    payload = snapshots.host(name)
                    code = 200 if payload.get('ok') else 404
                    self._send(code, json.dumps(payload, ensure_ascii=False), 'application/json; charset=utf-8')
                except Exception as exc:
                    sys.stderr.write(f'web /api/fleet/host: {type(exc).__name__}: {exc}\n')
                    self._send(500, json.dumps({'ok': False, 'error': 'failed to load host'}),
                               'application/json; charset=utf-8')
                return
            if path == '/api/fleet':
                try:
                    payload = snapshots.fleet()
                    self._send(200, json.dumps(payload, ensure_ascii=False), 'application/json; charset=utf-8')
                except Exception as exc:
                    sys.stderr.write(f'web /api/fleet: {type(exc).__name__}: {exc}\n')
                    self._send(500, json.dumps({'ok': False, 'error': 'failed to load fleet'}),
                               'application/json; charset=utf-8')
                return
            if path == '/api/update-log':
                query = parse_qs(urlparse(self.path).query)
                raw_to = query.get('to', [''])[0]
                code, body = update_log(query.get('from', [''])[0], raw_to or None)
                self._send(code, json.dumps(body, ensure_ascii=False), 'application/json; charset=utf-8')
                return
            if path == '/api/usage':
                query = parse_qs(urlparse(self.path).query)
                raw_providers = ','.join(query.get('providers', []))
                force_refresh = query.get('refresh', [''])[0].lower() in ('1', 'true', 'yes')
                try:
                    _, payload = work_usage(providers=raw_providers, force_refresh=force_refresh)
                    self._send(200, json.dumps(payload, ensure_ascii=False), 'application/json; charset=utf-8')
                except Exception as exc:
                    sys.stderr.write(f'web /api/usage: {type(exc).__name__}: {exc}\n')
                    self._send(500, json.dumps({'ok': False, 'error': 'failed to load usage'}),
                               'application/json; charset=utf-8')
                return
            if path.startswith('/icons/vendor/'):
                script = web_vendor_path(path[len('/icons/vendor/'):])
                if script:
                    # Revalidated by ETag like the app page: a 304 is cheap and a rebuilt bundle is never stale.
                    self._send_page(vendor_pages.setdefault(script, StaticPage(script)), 'text/javascript; charset=utf-8')
                    return
                self._send(404, json.dumps({'ok': False, 'error': 'not found'}), 'application/json; charset=utf-8')
                return
            if path.startswith('/icons/'):
                icon = web_icon_path(path[len('/icons/'):])
                if icon:
                    self._send(200, icon.read_bytes(), 'image/svg+xml')
                    return
                self._send(404, json.dumps({'ok': False, 'error': 'not found'}), 'application/json; charset=utf-8')
                return
            # Browsers often request /favicon.ico before reading <link rel="icon">.
            if path in ('/favicon.ico', '/favicon.svg'):
                icon = web_icon_path('favicon.svg')
                if icon:
                    self._send(200, icon.read_bytes(), 'image/svg+xml')
                    return
                self._send(404, json.dumps({'ok': False, 'error': 'not found'}), 'application/json; charset=utf-8')
                return
            if path in ('/', '/index.html'):
                if security.authenticated(self.headers):
                    self._send_page(page_cache)
                else:
                    self._send(200, login_html(), 'text/html; charset=utf-8', {'Content-Security-Policy': "frame-ancestors 'none'"})
                return
            self._send(404, json.dumps({'ok': False, 'error': 'not found'}), 'application/json; charset=utf-8')

        def do_POST(self):
            path = urlparse(self.path).path
            if not self._authorized('POST', path):
                return
            try:
                length = int(self.headers.get('Content-Length') or 0)
            except ValueError:
                length = -1
            if length < 0:
                self._send(400, json.dumps({'ok': False, 'error': 'invalid content-length'}), 'application/json; charset=utf-8')
                return
            is_raw_upload = path == RAW_UPLOAD_PATH
            limit = MAX_UPLOAD_BYTES if is_raw_upload else MAX_UPLOAD_BODY_BYTES if path == '/api/upload' else MAX_BODY_BYTES
            if length > limit:
                self._send(413, json.dumps({'ok': False, 'error': 'request too large'}), 'application/json; charset=utf-8')
                return
            is_upload = is_raw_upload or path == '/api/upload'
            if is_upload and getattr(self, 'connection', None) is not None:
                try:
                    self.connection.settimeout(120)
                except OSError:
                    pass
            try:
                raw = self.rfile.read(length) if length > 0 else b'' if is_raw_upload else b'{}'
            finally:
                if is_upload and getattr(self, 'connection', None) is not None:
                    try:
                        self.connection.settimeout(self.timeout)
                    except OSError:
                        pass
            if is_raw_upload:
                # A raw body has no JSON/base64 framing to notice truncation, so check it here.
                if len(raw) != length:
                    self._send(400, json.dumps({'ok': False, 'error': 'incomplete body'}), 'application/json; charset=utf-8')
                    return
                query = parse_qs(urlparse(self.path).query)
                params = {key: query[key][0] for key in RAW_UPLOAD_PARAMS if query.get(key)}
                if fleet_only and not params.get('host'):
                    self._send(400, json.dumps({'ok': False, 'error': 'host required in fleet mode'}),
                               'application/json; charset=utf-8')
                    return
                code, body = dispatch_upload_raw(params, raw)
                self._send(code, json.dumps(body, ensure_ascii=False), 'application/json; charset=utf-8')
                return
            try:
                payload = json.loads(raw.decode() or '{}')
            except ValueError:
                self._send(400, json.dumps({'ok': False, 'error': 'invalid json'}), 'application/json; charset=utf-8')
                return
            if not isinstance(payload, dict):
                self._send(400, json.dumps({'ok': False, 'error': 'invalid json'}), 'application/json; charset=utf-8')
                return
            if path == '/api/auth/session':
                code, body, headers = security.login(payload.get('token'), self.headers,
                                                     self.server.server_port)
                self._send(code, json.dumps(body), 'application/json; charset=utf-8', headers)
                return
            if path == '/api/auth/logout':
                code, body, headers = security.logout(self.headers)
                self._send(code, json.dumps(body), 'application/json; charset=utf-8', headers)
                return
            # Only peer-forwarded server requests may set _local_only.
            payload.pop('_local_only', None)
            if path == '/api/peers':
                code, body = dispatch_peer_register(payload)
                if body.get('ok'):
                    snapshots.invalidate()
                self._send(code, json.dumps(body, ensure_ascii=False), 'application/json; charset=utf-8')
                return
            if path == '/api/later':
                try:
                    code, body = dispatch_web_later(payload, include_local=not fleet_only, fleet=snapshots.fleet())
                except Exception as exc:
                    sys.stderr.write(f'web /api/later: {type(exc).__name__}: {exc}\n')
                    code, body = 500, {'ok': False, 'error': 'failed to update later group'}
                self._send(code, json.dumps(body, ensure_ascii=False), 'application/json; charset=utf-8')
                return
            if path == '/api/inbox':
                try:
                    code, body = dispatch_web_inbox(payload, include_local=not fleet_only, fleet=snapshots.fleet())
                except Exception as exc:
                    sys.stderr.write(f'web /api/inbox: {type(exc).__name__}: {exc}\n')
                    code, body = 500, {'ok': False, 'error': 'failed to update inbox'}
                self._send(code, json.dumps(body, ensure_ascii=False), 'application/json; charset=utf-8')
                return
            if path == '/api/draft':
                try:
                    code, body = dispatch_web_draft(payload)
                except Exception as exc:
                    sys.stderr.write(f'web /api/draft: {type(exc).__name__}: {exc}\n')
                    code, body = 500, {'ok': False, 'error': 'failed to update draft'}
                self._send(code, json.dumps(body, ensure_ascii=False), 'application/json; charset=utf-8')
                return
            if path == '/api/quick-replies':
                try:
                    code, body = dispatch_quick_replies(payload)
                except Exception as exc:
                    sys.stderr.write(f'web /api/quick-replies: {type(exc).__name__}: {exc}\n')
                    code, body = 500, {'ok': False, 'error': 'failed to update quick replies'}
                self._send(code, json.dumps(body, ensure_ascii=False), 'application/json; charset=utf-8')
                return
            if path == '/api/update':
                code, body = start_local_update(payload.get('ref'))
                self._send(code, json.dumps(body, ensure_ascii=False), 'application/json; charset=utf-8')
                return
            if path == '/api/fleet/update':
                try:
                    code, body = fleet_update(names=payload.get('hosts'), ref=payload.get('ref'))
                except Exception as exc:
                    sys.stderr.write(f'web /api/fleet/update: {type(exc).__name__}: {exc}\n')
                    code, body = 500, {'ok': False, 'error': 'failed to start updates'}
                self._send(code, json.dumps(body, ensure_ascii=False), 'application/json; charset=utf-8')
                return
            action = actions.get(path)
            if action:
                if fleet_only and (not payload.get('host') or (path.startswith('/api/work/')
                                    and payload.get('host') == local_host_name())):
                    self._send(400, json.dumps({'ok': False, 'error': 'host required in fleet mode'}),
                               'application/json; charset=utf-8')
                    return
                code, body = action(payload)
                if body.get('ok') and path in ('/api/send', '/api/kill', '/api/ack', '/api/answer', '/api/work/start', '/api/retry', '/api/session-meta'):
                    snapshots.invalidate(payload.get('host', ''))
                    if path == '/api/kill':
                        snapshots.wait_fresh(payload.get('host', ''), KILL_FRESH_WAIT_S)
                    elif path == '/api/session-meta':
                        snapshots.wait_fresh(payload.get('host', ''), SESSION_META_FRESH_WAIT_S)
                    elif path == '/api/work/start':
                        snapshots.wait_fresh(payload.get('host', ''), WORK_FRESH_WAIT_S)
                        if body.get('pane') and body.get('pid'):
                            threading.Thread(
                                target=watch_started_work,
                                args=(snapshots, payload.get('host', ''), body.get('pane'), body.get('pid')),
                                daemon=True,
                            ).start()
                if body.get('ok') and path == '/api/send':
                    clear_web_draft(clean(str(payload.get('host') or '')),
                                   clean(payload.get('pane') or ''),
                                   clean(str(payload.get('pid') or '')))
                    if payload.get('submit', True):
                        try:
                            record_sent_phrase(payload.get('text') or '', agent=payload.get('agent') or '')
                            record_suggestion_outcome(payload)
                        except Exception as exc:
                            sys.stderr.write(f'web /api/send quick-reply learn: {type(exc).__name__}: {exc}\n')
                self._send(code, json.dumps(body, ensure_ascii=False), 'application/json; charset=utf-8')
                return
            self._send(404, json.dumps({'ok': False, 'error': 'not found'}), 'application/json; charset=utf-8')

    return Handler


class BoundedHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, handler, max_workers=32):
        self.slots = threading.BoundedSemaphore(max_workers)
        super().__init__(address, handler)

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            try:
                request.settimeout(.2)
                request.sendall(b'HTTP/1.0 503 Service Unavailable\r\nRetry-After: 1\r\n'
                                b'Content-Length: 0\r\nConnection: close\r\n\r\n')
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()


STORAGE_MAINTENANCE_SECONDS = 3600
WORK_REQUESTS_KEEP = 1000
WORK_PROJECTS_KEEP = 200
HANDLED_OFFLINE_TTL_SECONDS = 30 * 24 * 3600
SQLITE_COMPACT_MIN_FREE_BYTES = 16 * 1024 * 1024


class CappedLogStream:
    """Stands in for sys.stderr in the web process so launchd's error log stays bounded.

    Whole lines go through append_capped_log; a partial line waits for its newline.
    """

    def __init__(self, path, max_bytes=None):
        self.path = Path(path)
        self.max_bytes = max_bytes
        self._pending = ''
        self._lock = threading.Lock()

    def write(self, text):
        text = str(text)
        with self._lock:
            *lines, self._pending = (self._pending + text).split('\n')
        for line in lines:
            append_capped_log(self.path, line, self.max_bytes)
        return len(text)

    def flush(self):
        pass

    def isatty(self):
        return False


def handled_action_expired(host, online, handled_at, now=None):
    """Online hosts clear their own handled rows; rows for offline hosts expire after 30 days."""
    now = time.time() if now is None else now
    return host not in online and now - int(handled_at or 0) > HANDLED_OFFLINE_TTL_SECONDS


def prune_work_db():
    """Keep the newest launch-idempotency records and the most recent unpinned projects."""
    with closing(work_db()) as con, con:
        con.execute('DELETE FROM requests WHERE rowid NOT IN '
                    '(SELECT rowid FROM requests ORDER BY rowid DESC LIMIT ?)', (WORK_REQUESTS_KEEP,))
        con.execute('DELETE FROM projects WHERE pinned=0 AND path NOT IN '
                    '(SELECT path FROM projects WHERE pinned=0 ORDER BY last_used DESC LIMIT ?)', (WORK_PROJECTS_KEEP,))
        con.execute('DELETE FROM project_health WHERE path NOT IN (SELECT path FROM projects)')
        con.execute('DELETE FROM project_agent_prefs WHERE path NOT IN (SELECT path FROM projects)')


def compact_databases(min_free_bytes=SQLITE_COMPACT_MIN_FREE_BYTES):
    """VACUUM state databases with lots of free pages; SQLite never shrinks its files on its own.

    A busy database just fails the lock and is retried at the next maintenance pass.
    """
    for name in ('inbox.sqlite3', 'web-later.sqlite3', 'work.sqlite3'):
        path = STATE / name
        if not path.exists():
            continue
        try:
            with closing(sqlite3.connect(path, timeout=3, isolation_level=None)) as con:
                page_size = con.execute('PRAGMA page_size').fetchone()[0]
                free_pages = con.execute('PRAGMA freelist_count').fetchone()[0]
                if free_pages * page_size >= min_free_bytes:
                    con.execute('VACUUM')
        except sqlite3.Error:
            continue


def cap_remote_update_log():
    """Keep the newest half of remote-update.log once it outgrows its cap; the updater appends, so this is safe mid-run."""
    path = STATE / 'remote-update.log'
    if not path.is_file():
        return
    with open(path, 'a+b') as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        _trim_log_handle(log, 0)


def log_maintenance_error(error):
    append_capped_log(STATE / 'maintenance-errors.log', f'{time.time():.0f} {type(error).__name__}: {error}')


def run_storage_maintenance(now=None):
    """Bound everything that grows: uploads, extracted zips, ledger rows, work records, free SQLite pages.

    Each step is isolated so one failure does not skip the rest.
    """
    now = time.time() if now is None else now
    steps = (
        lambda: prune_uploads(now),
        prune_extracted,
        lambda: prune_sent_attachments(now),
        lambda: prune_session_meta(now),
        prune_work_db,
        cap_remote_update_log,
        compact_databases,
    )
    for step in steps:
        try:
            step()
        except Exception as error:
            log_maintenance_error(error)


def storage_maintenance_loop(stop):
    while not stop.wait(STORAGE_MAINTENANCE_SECONDS):
        run_storage_maintenance()


def serve_web(host='127.0.0.1', port=7788, fleet_only=False):
    run_storage_maintenance()
    stop = threading.Event()
    threading.Thread(target=storage_maintenance_loop, args=(stop,), name='storage-maintenance', daemon=True).start()
    real_stderr = sys.stderr
    sys.stderr = CappedLogStream(STATE / 'web.err.log')
    feeds = FeedSnapshots(include_local=not fleet_only)
    handler = make_web_handler(fleet_only=fleet_only, bind=host, port=port, snapshots=feeds)
    server = BoundedHTTPServer((host, port), handler)
    feeds.start()
    print(json.dumps({
        'web': f'http://{host}:{port}/',
        'bind': host,
        'port': port,
        'fleet_only': fleet_only,
        'peers': len(load_peers()),
    }, ensure_ascii=False), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        feeds.stop()
        server.server_close()
        sys.stderr = real_stderr


def ensure_sidebars(target=None):
    windows = [target] if target else tmux('list-windows', '-a', '-F', '#{window_id}').splitlines()
    for window in windows:
        # Serialize creators using tmux's server-local wait channel.
        lock = 'tmux-attn-' + window
        tmux('wait-for', '-L', lock)
        try:
            panes = tmux('list-panes', '-t', window, '-F', '#{pane_id}\t#{@tmux_attn_sidebar}\t#{pane_active}', check=False).splitlines()
            if not panes:
                # Windows may close while an asynchronous creation hook is queued.
                continue
            if any('\t1\t' in p for p in panes):
                continue
            active = next((p.split('\t')[0] for p in panes if p.endswith('\t1')), panes[0].split('\t')[0])
            cmd = shlex.join([sys.executable, str(ROOT/'attention.py'), 'sidebar'])
            pane = tmux('split-window', '-e', 'TMUX_ATTN_STATE_DIR='+str(STATE), '-d', '-f', '-h', '-b', '-l', '38', '-t', active, '-P', '-F', '#{pane_id}', cmd, check=False)
            if not pane:
                continue
            tmux('set-option', '-p', '-t', pane, '@tmux_attn_sidebar', '1', check=False)
            tmux('select-pane', '-t', pane, '-T', 'attention-inbox', check=False)
        finally:
            tmux('wait-for', '-U', lock)


SNAPSHOT_FAILURE_REPEAT_S = 3600


def log_snapshot_failure(path, exc, now=None):
    """Record where a snapshot scan crashed: exception type and stack, never its message.

    Messages can embed parsed transcript text. An identical failure repeats on every
    poll, so it is logged once per quiet period to keep the first occurrence in the file.
    """
    now = time.time() if now is None else now
    frames = ''.join(traceback.format_tb(exc.__traceback__))
    signature = hashlib.sha256((type(exc).__name__ + frames).encode()).hexdigest()[:12]
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'rb', closefd=False) as log:
            log.seek(max(0, os.fstat(fd).st_size - 16384))
            headers = [line.split() for line in log.read().decode('utf-8', 'replace').splitlines()
                       if line.startswith('## ')]
    finally:
        os.close(fd)
    if headers and len(headers[-1]) == 4 and headers[-1][3] == signature:
        try:
            if now - float(headers[-1][2]) < SNAPSHOT_FAILURE_REPEAT_S:
                return
        except ValueError:
            pass
    append_capped_log(path, f'## {type(exc).__name__} {now:.0f} {signature}\n{frames}')


def snapshot_worker(trace_after=6):
    """Keep the last slow scan's Python stacks, without logging conversation data."""
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    global project_technology, git_workdir_info
    project_technology = lambda _path: ''
    git_workdir_info = lambda path: {'repo': repo_name(path), 'branch': '', 'dirty': False}
    STATE.mkdir(parents=True, exist_ok=True)
    trace_path = STATE / 'snapshot-timeout.log'
    fd = os.open(trace_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    os.fchmod(fd, 0o600)
    next_observer_check = 0
    with os.fdopen(fd, 'a') as trace:
        for _request in sys.stdin:
            if os.fstat(trace.fileno()).st_size > 65536:
                trace.seek(0)
                trace.truncate()
            signal.alarm(12)
            before = trace.tell()
            trace.write(f'Scan started {datetime.datetime.now(datetime.timezone.utc).isoformat()}\n')
            trace.flush()
            start = trace.tell()
            faulthandler.dump_traceback_later(trace_after, file=trace)
            try:
                payload = {**local_agents_payload(), 'version': install_version()}
                print(json.dumps(payload, ensure_ascii=False), flush=True)
            except Exception as exc:
                # The parent discards this worker's stderr and keeps only the
                # exception type, so record the stack where an operator can read it.
                # A closed pipe is the parent shutting down, not a scan failure.
                if not isinstance(exc, BrokenPipeError):
                    try:
                        log_snapshot_failure(STATE / 'snapshot-error.log', exc)
                    except OSError:
                        pass
                raise
            finally:
                faulthandler.cancel_dump_traceback_later()
                signal.alarm(0)
                # Successful quick scans do not grow the diagnostic log.
                if trace.tell() == start:
                    trace.seek(before)
                    trace.truncate()
            if time.monotonic() >= next_observer_check and any(
                row.get('agent') in RETRY_AGENTS and row.get('tracked') for row in payload.get('agents', ())
            ):
                next_observer_check = time.monotonic() + 10
                try:
                    ensure_observer(resolve_socket())
                except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                    log_observer_error(exc)


def main():
    if sys.argv[1:2] == ['codexbar-widgets'] and len(sys.argv) == 3:
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        signal.alarm(2)
        print(json.dumps(_read_codexbar_widgets(sys.argv[2])))
        return
    if sys.argv[1:2] == ['auth-token'] and len(sys.argv) == 2:
        print(WebSecurity.from_environment().token)
        return
    if sys.argv[1:2] == ['snapshot-worker'] and len(sys.argv) == 2:
        snapshot_worker()
        return
    if sys.argv[1:2] == ['update']:
        sys.exit(run_update(sys.argv[2:]))
    if sys.argv[1:2] == ['project-technology'] and len(sys.argv) == 3:
        # Only this isolated worker performs project-icon filesystem operations.
        # An OS-delivered deadline also applies if the HTTP parent exits first.
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        signal.alarm(2)
        print(json.dumps(detect_project_technology(sys.argv[2])))
        return
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=['event','sidebar','ensure','status','dump','next','focus','prune','observe','popup','inbox','status-clickable','cycle','web','viewed','install-view-hooks'])
    parser.add_argument('args', nargs='*')
    args = parser.parse_args()
    if args.command == 'event':
        event_command(*args.args)
    elif args.command == 'viewed':
        if len(args.args) == 4:
            try:
                with closing(db()) as con:
                    acknowledge_visible_pane(con, resolve_socket(), *args.args)
            except (OSError, RuntimeError, sqlite3.Error, subprocess.SubprocessError):
                pass  # Selection may have changed again while the hook was queued.
    elif args.command == 'install-view-hooks':
        print(json.dumps({'backup': install_view_hooks(resolve_socket())}))
    elif args.command == 'inbox':
        curses.wrapper(lambda win: sidebar(win,popup=True,client=args.args[0] if args.args else None))
    elif args.command == 'popup':
        client = args.args[0] if args.args else tmux('display-message','-p','#{client_name}')
        command = shlex.join([sys.executable,str(ROOT/'attention.py'),'inbox',client])
        tmux('display-popup','-E','-w','90%','-h','85%','-T','待處理清單','-t',client,command)
    elif args.command == 'sidebar':
        curses.wrapper(sidebar)
    elif args.command == 'ensure':
        ensure_sidebars(args.args[0] if args.args else None)
    elif args.command == 'cycle':
        if len(args.args) == 2:
            with closing(db()) as con:
                cycle_category(con,socket(),args.args[1],args.args[0])
    elif args.command == 'observe':
        from codex_observer import observe
        try:
            observe()
        except Exception as exc:
            log_observer_error(exc)
            raise
    elif args.command == 'prune':
        prune_sidebars()
    elif args.command == 'web':
        host = '127.0.0.1'
        port = 7788
        fleet_only = False
        rest = list(args.args)
        if rest and rest[0] == '--fleet':
            fleet_only = True
            rest = rest[1:]
        if rest:
            if len(rest) == 1 and rest[0].isdigit():
                port = int(rest[0])
            else:
                host = rest[0]
                if len(rest) >= 2:
                    port = int(rest[1])
        serve_web(host, port, fleet_only=fleet_only)
    elif args.command == 'focus':
        window = args.args[0] if args.args else tmux('display-message','-p','#{window_id}')
        ensure_sidebars(window)
        for line in tmux('list-panes','-t',window,'-F','#{pane_id}\t#{@tmux_attn_sidebar}').splitlines():
            if line.endswith('\t1'):
                tmux('select-pane','-t',line.split('\t')[0])
    else:
        sock = resolve_socket()
        if args.command in ('status', 'status-clickable'):
            ensure_observer(sock)
        with closing(db()) as con:
            live = live_panes(sock=sock)
            rows, running = items(con, sock, live, args.command == 'dump')
            if args.command in ('status','status-clickable'):
                registered, _ = items(con, sock, live, True)
                update_window_badges(registered, live, sock=sock)
                print(status_text(status_groups(registered),args.command == 'status-clickable'))
            elif args.command == 'dump':
                print(json.dumps(rows, ensure_ascii=False, indent=2))
            elif rows:
                jump_and_acknowledge(con, rows[0], args.args[0] if args.args else None)


if __name__ == '__main__':
    main()

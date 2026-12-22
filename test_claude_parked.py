import io
import json
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import attention as a
import codex_observer as o

PARENT = '1cd03056-bdc9-45df-b182-2007d2a596cf'  # the pane's own CLI, idle behind the job
JOB = '3de8025d-92fd-463e-89a0-0819d653b04e'     # the background job that pane shows
SPARE = '91a882fc-e4ff-4789-8c0e-f538dc9c7b33'   # a prespawned worker nobody ever displays
SOCK = '/tmp/parked-test.sock'
PANE = (SOCK, '%6', '456')


class ParkedJobTests(unittest.TestCase):
    """A Claude pane parked on a background job, and daemon workers that descend from that pane."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.title = 'Deploy the gateway'
        self.claude = root / '.claude'
        self.project = self.claude / 'projects' / '-proj'
        self.sessions = self.claude / 'sessions'
        for directory in (self.project, self.sessions):
            directory.mkdir(parents=True)
        for patcher in (patch.object(a, 'STATE', root / 'state'),
                        patch.object(a, 'publish_view_revision'),
                        patch.object(a, 'maybe_notify_wait'),
                        patch.object(a, 'tmux', lambda *args, **kwargs: self.title if args[0] == 'display-message' else ''),
                        # Every hook's process tree leads to the pane: the daemon is its child.
                        patch.object(a, 'hook_target', lambda origin_pid=None: PANE if origin_pid in (None, 456) else None)):
            patcher.start()
            self.addCleanup(patcher.stop)
        a.STATE.mkdir()
        self.transcript(PARENT, 'evaluate a rewrite', 'static review')
        self.transcript(JOB, 'deploy it', 'deployed e9cbdce')
        self.register(456, PARENT, 'interactive', parkedJobId='3de8025d')
        self.register(77166, JOB, 'bg', jobId='3de8025d', name='Deploy the gateway')

    def path(self, session):
        return self.project / f'{session}.jsonl'

    def transcript(self, session, user, agent):
        self.path(session).write_text(''.join(json.dumps(row) + '\n' for row in (
            {'type': 'user', 'message': {'content': user}},
            {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': agent}]}})))

    def register(self, pid, session, kind, **extra):
        (self.sessions / f'{pid}.json').write_text(json.dumps(
            {'pid': pid, 'sessionId': session, 'kind': kind} | extra))

    def hook(self, event, session, pid=77166, job=True, **data):
        """Run a hook with the environment Claude Code gives it (CLAUDE_PID, and CLAUDE_JOB_DIR in a job)."""
        payload = {'session_id': session, 'transcript_path': str(self.path(session)),
                   'hook_event_name': event} | data
        with patch.dict(os.environ, {'CLAUDE_PID': str(pid)}), patch('sys.stdin', io.StringIO(json.dumps(payload))), \
                patch('sys.stdout', io.StringIO()):
            os.environ.pop('CLAUDE_JOB_DIR', None)
            if job:
                os.environ['CLAUDE_JOB_DIR'] = str(self.claude / 'jobs' / session[:8])
            a.event_command('claude', event)

    def row(self):
        with closing(a.db()) as con:
            row = con.execute('SELECT * FROM panes WHERE socket=? AND pane=? AND pid=?', PANE).fetchone()
        return dict(row) if row else None

    def test_unparked_worker_cannot_take_over_the_pane_that_started_its_daemon(self):
        self.hook('Stop', PARENT, pid=456, job=False, last_assistant_message='static review')
        before = self.row()
        # Both a registered worker and one whose registry file is not written yet.
        for registered in (False, True):
            if registered:
                self.register(90959, SPARE, 'bg', jobId=SPARE[:8])
            for event in ('SessionStart', 'UserPromptSubmit', 'Stop', 'SessionEnd'):
                self.hook(event, SPARE, pid=90959, prompt='x', last_assistant_message='spare', source='startup')
        self.assertEqual(self.row(), before)

    def test_parked_job_hooks_drive_the_pane_that_shows_it(self):
        self.hook('UserPromptSubmit', JOB, prompt='deploy it')
        self.assertEqual(self.row()['state'], 'RUNNING')
        self.assertEqual(self.row()['session_id'], JOB)
        self.hook('Stop', JOB, last_assistant_message='deployed e9cbdce')
        row = self.row()
        self.assertEqual((row['state'], row['preview_agent'], row['transcript_path']),
                         ('IDLE', 'deployed e9cbdce', str(self.path(JOB))))

    def test_job_stopped_mid_turn_settles_the_pane_without_marking_its_agent_exited(self):
        self.hook('UserPromptSubmit', JOB, prompt='deploy it')
        # As observed on `claude stop`: the registry entry is gone before SessionEnd runs.
        (self.sessions / '77166.json').unlink()
        self.hook('SessionEnd', JOB, reason='other')
        row = self.row()
        self.assertEqual((row['state'], row['reason']), ('IDLE', 'Background job ended; review current work'))

    def test_job_session_end_leaves_an_idle_or_cleared_pane_alone(self):
        self.hook('UserPromptSubmit', JOB, prompt='deploy it')
        running = self.row()['state']
        self.hook('SessionEnd', JOB, reason='clear')
        self.assertEqual(self.row()['state'], running)
        self.hook('Stop', JOB, last_assistant_message='deployed e9cbdce')
        before = (self.row()['state'], self.row()['reason'], self.row()['revision'])
        self.hook('SessionEnd', JOB, reason='other')
        self.assertEqual((self.row()['state'], self.row()['reason'], self.row()['revision']), before)

    def test_parked_cli_finishing_note_does_not_replace_the_card(self):
        self.hook('UserPromptSubmit', JOB, prompt='deploy it')
        before = self.row()
        # As captured: the CLI behind the job announces each finished agent with its own transcript.
        self.hook('Notification', PARENT, pid=456, job=False, notification_type='agent_completed',
                  message='Release notes finished')
        self.assertEqual(self.row(), before)

    def test_parked_cli_exiting_is_still_the_pane_agent_exiting(self):
        self.hook('UserPromptSubmit', JOB, prompt='deploy it')
        self.hook('SessionEnd', PARENT, pid=456, job=False, reason='prompt_input_exit')
        row = self.row()
        self.assertEqual((row['state'], row['reason'], row['transcript_path']),
                         ('IDLE', 'Agent exited; review current work', str(self.path(JOB))))

    def test_terminal_cli_that_inherited_the_background_variable_keeps_its_pane(self):
        self.register(456, PARENT, 'interactive')
        self.hook('UserPromptSubmit', PARENT, pid=456, job=True, prompt='hello')
        self.assertEqual(self.row()['state'], 'RUNNING')

    def observe(self, title=None):
        with closing(a.db()) as con:
            row = con.execute('SELECT * FROM panes WHERE socket=? AND pane=? AND pid=?', PANE).fetchone()
            o.follow_parked_job(con, row, 456, self.title if title is None else title)
        return self.row()

    def hijacked_row(self):
        """What the pane held in the field: a spare's session whose transcript was never written."""
        with closing(a.db()) as con:
            a.record(con, *PANE, 'claude', 'IDLE', 'Response finished; review needed', True)
            with con:
                con.execute('UPDATE panes SET session_id=?, transcript_path=?', (SPARE, str(self.path(SPARE))))

    def test_parked_pane_reads_the_job_transcript(self):
        self.hijacked_row()
        row = self.observe()
        self.assertEqual((row['session_id'], row['transcript_path']), (JOB, str(self.path(JOB))))
        with closing(a.db()) as con:
            preview, revision = a.pane_conversation_preview(con, row, {'path': '/proj'}, snapshot=True)
        self.assertEqual(preview, {'users': ['deploy it'], 'agent': 'deployed e9cbdce'})
        self.assertEqual(revision, row['revision'], 'the response must count as viewable')

    def test_retired_job_is_found_through_its_saved_state(self):
        (self.sessions / '77166.json').unlink()
        state = self.claude / 'jobs' / '3de8025d'
        state.mkdir(parents=True)
        # After /clear, `sessionId` still names the first conversation; `resumeSessionId` moves on.
        (state / 'state.json').write_text(json.dumps({'sessionId': PARENT, 'resumeSessionId': JOB}))
        self.hijacked_row()
        self.assertEqual(self.observe()['transcript_path'], str(self.path(JOB)))

    def test_switching_to_a_job_takes_over_its_state(self):
        for before, status, expected in (('IDLE', 'waiting', 'WAIT'), ('IDLE', 'busy', 'RUNNING'),
                                         ('RUNNING', 'idle', 'IDLE'), ('WAIT', 'idle', 'IDLE'), ('WAIT', 'shell', 'IDLE')):
            with self.subTest(before=before, status=status):
                self.hijacked_row()
                with closing(a.db()) as con:
                    a.record(con, *PANE, 'claude', before, 'from the previous conversation')
                    with con:
                        con.execute('UPDATE panes SET transcript_path=?', (str(self.path(SPARE)),))
                self.register(77166, JOB, 'bg', jobId='3de8025d', name=self.title, status=status)
                self.assertEqual(self.observe()['state'], expected)

    def test_a_poll_that_read_the_old_conversation_cannot_write_it_back(self):
        self.hijacked_row()
        stale = self.row()
        self.observe()
        with closing(a.db()) as con:
            with con:
                # The guard pane_conversation_preview writes its parsed messages under.
                written = con.execute("UPDATE panes SET preview_agent='old' WHERE revision=? AND preview_revision=?",
                                      (self.row()['revision'], stale['preview_revision'])).rowcount
        self.assertEqual(written, 0)

    def open_other_job(self):
        """The agents view switched to another job; parkedJobId still names the first one."""
        self.transcript(SPARE, 'write release notes', 'notes drafted')
        self.register(90959, SPARE, 'bg', jobId=SPARE[:8], name='Release notes')
        self.title = '✳ Release notes'

    def test_pane_follows_the_job_its_title_names_not_the_one_it_parked_on(self):
        self.hook('Stop', JOB, last_assistant_message='deployed e9cbdce')
        self.open_other_job()
        self.assertEqual(self.observe()['session_id'], SPARE)
        self.hook('UserPromptSubmit', SPARE, pid=90959, prompt='write release notes')
        before = self.row()
        self.assertEqual(before['state'], 'RUNNING')
        self.hook('Stop', JOB, last_assistant_message='the job no longer on screen')
        self.assertEqual(self.row(), before)

    def test_agents_list_keeps_the_card_and_still_hears_the_job_it_shows(self):
        self.open_other_job()
        self.hijacked_row()
        self.observe()
        self.hook('UserPromptSubmit', SPARE, pid=90959, prompt='write release notes')
        self.title = '1 awaiting input · claude agents'
        before = self.row()
        self.assertEqual(self.observe(), before)
        self.hook('Stop', SPARE, pid=90959, last_assistant_message='notes drafted')
        self.assertEqual((self.row()['state'], self.row()['preview_agent']), ('IDLE', 'notes drafted'))

    def test_on_the_agents_list_the_first_job_cannot_take_a_card_showing_another(self):
        self.open_other_job()
        self.hijacked_row()
        self.observe()
        self.hook('UserPromptSubmit', SPARE, pid=90959, prompt='write release notes')
        self.title = '1 awaiting input · claude agents'
        before = self.row()
        self.hook('Stop', JOB, last_assistant_message='the first job, still running behind')
        self.assertEqual(self.row(), before)

    def test_pane_stays_put_without_a_parked_job_or_its_transcript(self):
        self.hijacked_row()
        before = self.row()
        self.register(456, PARENT, 'interactive')
        self.assertEqual(self.observe(), before)
        self.register(456, PARENT, 'interactive', parkedJobId='3de8025d')
        self.path(JOB).unlink()
        self.assertEqual(self.observe(), before)


if __name__ == '__main__':
    unittest.main()

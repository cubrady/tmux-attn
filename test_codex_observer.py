import json
import io
import os
from contextlib import closing
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from datetime import datetime, timezone
import attention as a
from codex_observer import approval_screen,read_lifecycle,startup_match,resumed_match,retire_mapping,repair_mapping,cursor_screen,native_cursor_pids,observe_cursor,discover,claude_screen,native_claude_pids,observe_claude,native_codex_pids,is_native_codex_cli,pi_screen,native_pi_pids,agy_screen,agy_welcome_screen,agy_screen_model,native_agy_pids,agy_transcript_for_pid,observe_agy
from codex_observer import queued_questions_screen,sync_attention_overlay,observe_codex_unmapped
from codex_observer import codex_terminal_footer,read_codex_terminals,parked_codex_terminals
from codex_observer import _darwin_procargs_environment, process_codex_home

class ObserverTests(unittest.TestCase):
 def test_native_codex_accepts_standalone_short_argv(self):
  table={123:(1,'zsh'),456:(123,'codex --sandbox danger-full-access resume'),789:(1,'/home/x/.codex/packages/app-server-daemon/releases/x/bin/codex app-server --managed-daemon')}
  with patch('codex_observer._process_exe', side_effect=lambda pid, args='': {
   456:'/home/x/.codex/packages/standalone/releases/0.1/bin/codex',
   789:'/home/x/.codex/packages/app-server-daemon/releases/x/bin/codex',
  }.get(pid, args.split()[0] if args else '')):
   self.assertTrue(is_native_codex_cli(456, table[456][1]))
   self.assertFalse(is_native_codex_cli(789, table[789][1]))
   self.assertEqual(native_codex_pids(123, table), [456])

 def test_standalone_discovery_routes_detached_hook_by_verified_session(self):
  with tempfile.TemporaryDirectory() as directory:
   home=Path(directory);(home/'.codex').mkdir()
   database=home/'.codex/state_5.sqlite';rollout=home/'root.jsonl'
   rollout.write_text(json.dumps({'type':'session_meta','payload':{'id':'root','originator':'codex-tui','cwd':'/project','source':'vscode'}})+'\n')
   with closing(sqlite3.connect(database)) as source,source:
    source.execute('CREATE TABLE threads(id,rollout_path,cwd,agent_path,name)')
    source.execute('INSERT INTO threads VALUES(?,?,?,?,?)',('root',str(rollout),'/project',None,'My task'))
   with patch.object(a,'STATE',home/'inbox'),closing(a.db()) as con:
    table={123:(1,'zsh'),456:(123,'codex --sandbox danger-full-access resume')}
    live={('%1','123'):{'path':'/project'}}
    screen='GPT medium · /project · My task\n← for agents'
    standalone=str(home/'.codex/packages/standalone/releases/version/bin/codex')
    executable=lambda pid,args='': standalone if pid == 456 else (args.split(None,1)[0] if args else '')
    with patch('codex_observer._process_environment',return_value=os.fsencode('HOME='+str(home))+b'\0'),patch('codex_observer.Path.home',return_value=home),patch('codex_observer.process_cwd',return_value='/project'),patch('codex_observer._process_exe',side_effect=executable),patch('codex_observer.tmux',return_value=screen):
     discover(con,'sock',live,table,{})
    mapping=con.execute('SELECT * FROM codex_sessions').fetchone()
    self.assertEqual((mapping['thread_id'],mapping['pane'],mapping['pid'],mapping['cli_pid'],mapping['origin']),('root','%1','123',456,'resume'))
    data={'session_id':'root','transcript_path':str(rollout)}
    with patch.object(a.sys,'stdin',io.StringIO(json.dumps(data))),patch.object(a.sys,'stdout',io.StringIO()),patch.object(a,'hook_target',return_value=None),patch.object(a,'tmux',return_value='%1 123'):
     a.event_command('codex','UserPromptSubmit')
    row=con.execute('SELECT * FROM panes').fetchone()
    self.assertEqual((row['socket'],row['pane'],row['pid'],row['state'],row['source']),('sock','%1','123','RUNNING','hook'))

 def test_queued_questions_override_running_and_clear_to_latest_lifecycle(self):
  screen='• Working (58m 18s • esc to interrupt)\n• Queued follow-up inputs\n  ? 1 question\n    ⇧← to answer\n\n› Ask Codex to do anything\nGPT high · /project · task\n← for agents'
  self.assertEqual(queued_questions_screen(screen),1)
  self.assertEqual(queued_questions_screen(screen.replace('1 question','2 questions')),2)
  self.assertEqual(queued_questions_screen('Explain Queued follow-up inputs and request_user_input_async'),0)
  self.assertEqual(queued_questions_screen(screen.replace('⇧← to answer','question text')),0)
  self.assertEqual(queued_questions_screen(screen.replace('• Queued follow-up inputs','Quoted: Queued follow-up inputs')),0)
  with tempfile.TemporaryDirectory() as directory:
   previous_state=a.STATE;a.STATE=Path(directory)
   try:
    with closing(a.db()) as con:
     key=('%1','123','root','path');overlays={}
     previous=(('RUNNING','Working',False),1,'turn')
     a.record(con,'sock','%1','123','codex',*previous[0])
     def scan(text,latest=previous):sync_attention_overlay(con,'sock','%1','123',key,text,latest,overlays)
     scan(screen)
     row=con.execute('SELECT * FROM panes').fetchone()
     self.assertEqual(row['state'],'WAIT')
     self.assertIn('1 個問題等你回答',a.display_reason(dict(row),False))
     a.acknowledge(con,row)
     acknowledged=dict(con.execute('SELECT * FROM panes').fetchone())
     scan(screen)
     current=dict(con.execute('SELECT * FROM panes').fetchone())
     self.assertEqual(current['revision'],acknowledged['revision'])
     self.assertEqual(current['acknowledged'],acknowledged['acknowledged'])
     scan(screen.replace('1 question','2 questions'))
     self.assertGreater(con.execute('SELECT revision FROM panes').fetchone()[0],current['revision'])
     overlays.clear()  # Observer restarted while the question was visible.
     scan('• Working (esc to interrupt)')
     self.assertEqual(con.execute('SELECT state FROM panes').fetchone()[0],'RUNNING')
     scan(screen)
     scan('',(('IDLE','Response finished; review needed',True),2,'turn'))
     self.assertEqual(con.execute('SELECT state FROM panes').fetchone()[0],'IDLE')
     # Removing the HUD must not erase a newer native approval/input event.
     scan(screen)
     a.record(con,'sock','%1','123','codex','WAIT','New native approval')
     scan('')
     self.assertEqual(con.execute('SELECT reason FROM panes').fetchone()[0],'New native approval')
   finally:a.STATE=previous_state

 def test_claude_stale_permission_recovers_without_overriding_dialog_or_ack(self):
  busy='✢ Scurrying… (running PostToolUse hooks… 3/8 · 7m 38s)\n────\n❯\n────\n⏵⏵ auto mode on · esc to interrupt'
  done='⏺ Finished the update.\n✻ Sautéed for 7m 58s · done 下午2:46\n────\n❯\n────\n⏵⏵ auto mode on'
  self.assertEqual(claude_screen(busy),('RUNNING','Working',False))
  waiting='✻ Waiting for 5 background agents to finish\n'+('\n'.join(['agents panel']*20))
  self.assertEqual(claude_screen(waiting),('RUNNING','Background work: waiting on 5 subagent',False))
  self.assertIsNone(claude_screen(waiting+'\n────\n❯\n────'))
  self.assertEqual(claude_screen(waiting+'\n'+done)[0],'IDLE')
  self.assertEqual(claude_screen(done)[0],'IDLE')
  for question in ('Which option?', 'Which option？'):
   self.assertEqual(claude_screen(done.replace('Finished the update.',question)),('IDLE','Response ends with a question; review suggested',True))
  for modal in ['Do you want to proceed?\n❯ 1. Yes\n2. No', 'Claude Code needs your approval for the plan', 'Enter to select · Esc to cancel','Submit answers','Press Enter to continue','Session paused']:
   self.assertIsNone(claude_screen(modal+'\n'+busy))
   self.assertIsNone(claude_screen(modal+'\n'+done))
  self.assertIsNone(claude_screen('Quoted: '+busy))
  self.assertIsNone(claude_screen('❯\n⏵⏵ auto mode on'))
  table={123:(1,'zsh'),456:(123,'claude --resume root'),500:(456,'claude daemon run'),501:(500,'claude bg-pty-host --bg-pty-host socket'),502:(501,'claude bg-spare --bg-spare socket'),600:(456,'claude -p child')}
  self.assertEqual(native_claude_pids('123',table),[456])
  self.assertEqual(native_claude_pids('502',table),[])
  with tempfile.TemporaryDirectory() as directory:
   previous=a.STATE;a.STATE=Path(directory)
   try:
    with closing(a.db()) as con:
     live={('%1','123'):{'path':'/project'}}
     a.record(con,'sock','%1','123','claude','WAIT','Claude needs your permission',event_time=1000000000)
     def scan(screen):
      with patch('codex_observer.tmux',return_value=screen):observe_claude(con,'sock',live,table)
     before=dict(con.execute('SELECT * FROM panes').fetchone())
     scan('Do you want to proceed?\n'+busy)
     self.assertEqual(dict(con.execute('SELECT * FROM panes').fetchone()),before)
     scan(busy)
     self.assertEqual(con.execute('SELECT state FROM panes').fetchone()[0],'RUNNING')
     with patch('codex_observer.time.time',return_value=2000000000):scan(done)
     row=con.execute('SELECT * FROM panes').fetchone()
     self.assertEqual((row['state'],row['needs_review']),('IDLE',1))
     a.acknowledge(con,row)
     before=dict(con.execute('SELECT * FROM panes').fetchone())
     scan(done)
     self.assertEqual(dict(con.execute('SELECT * FROM panes').fetchone()),before)
   finally:a.STATE=previous

 def test_claude_background_wait_clears_when_a_done_screen_appears(self):
  done='⏺ Waiting on the deploy.\n✻ Sautéed for 7m 58s · done 下午2:46\n────\n❯\n────\n⏵⏵ auto mode on'
  table={123:(1,'zsh'),456:(123,'claude --resume root')}
  with tempfile.TemporaryDirectory() as directory:
   previous=a.STATE;a.STATE=Path(directory)
   try:
    with closing(a.db()) as con:
     live={('%1','123'):{'path':'/project'}}
     a.record(con,'sock','%1','123','claude','RUNNING','Background work: waiting on 1 shell',event_time=1000000000)
     def scan():
      with patch('codex_observer.tmux',return_value=done),patch('codex_observer.time.time',return_value=2000000000):
       observe_claude(con,'sock',live,table)
     before=dict(con.execute('SELECT * FROM panes').fetchone())
     scan()
     row=con.execute('SELECT * FROM panes').fetchone()
     self.assertEqual((row['state'],row['needs_review']),('IDLE',1))
     self.assertGreater(row['revision'],before['revision'])
   finally:a.STATE=previous

 def test_claude_explicit_wait_overrides_working_then_clears_on_completion(self):
  waiting='✻ Waiting for 2 background agents to finish\n'+'\n'.join(['agents panel']*20)
  done='⏺ Finished.\n✻ Sautéed for 3m 12s · done 下午2:46\n────\n❯\n────\n⏵⏵ auto mode on'
  table={123:(1,'zsh'),456:(123,'claude --resume root')}
  with tempfile.TemporaryDirectory() as directory:
   previous=a.STATE;a.STATE=Path(directory)
   try:
    with closing(a.db()) as con:
     live={('%1','123'):{'path':'/project'}}
     a.record(con,'sock','%1','123','claude','RUNNING','Working',event_time=1000000000)
     def scan(screen,now):
      with patch('codex_observer.tmux',return_value=screen),patch('codex_observer.time.time',return_value=now):
       observe_claude(con,'sock',live,table)
     scan(waiting,2000000000)
     row=con.execute('SELECT * FROM panes').fetchone()
     self.assertEqual((row['state'],row['reason'],row['needs_review']),
                      ('RUNNING','Background work: waiting on 2 subagent',0))
     scan(done,2000000003)
     row=con.execute('SELECT * FROM panes').fetchone()
     self.assertEqual((row['state'],row['needs_review']),('IDLE',1))
   finally:a.STATE=previous

 def test_cursor_footer_lifecycle_and_acknowledgement(self):
  def screen(body,active=False):
   return body+'\n\n → Add a follow-up'+('    ctrl+c to stop' if active else '')+'\n\n Auto · 16.6%    Run Everything\n /project · main\n'
  self.assertEqual(cursor_screen(screen('Done.'),'/project'),('IDLE','Response finished; review needed',True))
  for question in ('Pick one?', 'Pick one？'):
   self.assertEqual(cursor_screen(screen(question),'/project'),('IDLE','Response ends with a question; review suggested',True))
  self.assertEqual(cursor_screen(screen('Done.',True),'/project')[0],'RUNNING')
  self.assertIsNone(cursor_screen(screen('Done.'),'/other'))
  self.assertIsNone(cursor_screen('Done.\nAdd a follow-up\n/project · main','/project'))
  approval=screen('Run this command?\nRun (once) (y)\nSkip & tell the agent what to do instead (esc or n)',True)
  self.assertEqual(cursor_screen(approval,'/project')[0],'WAIT')
  self.assertEqual(cursor_screen(screen('Delete this file?\nDelete (y)\nKeep (n)',True),'/project')[0],'WAIT')
  table={123:(1,'zsh'),456:(123,'/bin/agent --use-system-ca /home/.local/share/cursor-agent/versions/test/index.js'),789:(123,'node other.js')}
  self.assertEqual(native_cursor_pids('123',table),[456])
  self.assertEqual(native_cursor_pids('789',table),[])
  with tempfile.TemporaryDirectory() as directory:
   previous=a.STATE;a.STATE=Path(directory)
   try:
    with closing(a.db()) as con:
     live={('%1','123'):{'path':'/project'}}
     a.record(con,'sock','%1','123','claude','RUNNING','Working')
     def scan(text):
      with patch('codex_observer.tmux',return_value=text):observe_cursor(con,'sock',live,table)
     scan(screen('Done.'))
     row=con.execute('SELECT * FROM panes').fetchone()
     self.assertEqual((row['agent'],row['state']),('cursor','IDLE'))
     a.acknowledge(con,row)
     scan(screen('Done.'));scan(screen('Done.'))
     row2=con.execute('SELECT * FROM panes').fetchone()
     self.assertEqual(row2['revision'],row2['acknowledged'])
     scan(screen('Working',True));scan(screen('New completion.'))
     row3=con.execute('SELECT * FROM panes').fetchone()
     self.assertGreater(row3['revision'],row3['acknowledged'])
   finally:a.STATE=previous

 def test_resume_matching_requires_exact_footer_unique_name_and_root(self):
  with tempfile.TemporaryDirectory() as directory:
   root=Path(directory);database=root/'state.sqlite';path=root/'root.jsonl'
   header={'type':'session_meta','payload':{'id':'root','originator':'codex-tui','cwd':'/project','source':'vscode'}}
   path.write_text(json.dumps(header)+'\n')
   with closing(sqlite3.connect(database)) as con,con:
    con.execute('CREATE TABLE threads(id,rollout_path,cwd,agent_path,name)')
    con.execute('INSERT INTO threads VALUES(?,?,?,?,?)',('root',str(path),'/project',None,'My task'))
   screen='GPT medium · /project · My task\n← for agents · ? for shortcuts'
   self.assertEqual(resumed_match(database,'/project',screen),('root',str(path)))
   self.assertEqual(resumed_match(database,'/project','GPT medium · /project · My task        Goal achieved (1h 2m)\n← for agents'),('root',str(path)))
   with closing(sqlite3.connect(database)) as con,con:
    con.execute("UPDATE threads SET name='My  task'")
   self.assertEqual(resumed_match(database,'/project','GPT medium · /project · My  task        Goal achieved (1h 2m)'),('root',str(path)))
   with closing(sqlite3.connect(database)) as con,con:
    con.execute("UPDATE threads SET name='My task'")
   self.assertIsNone(resumed_match(database,'/other',screen))
   self.assertIsNone(resumed_match(database,'/project','My task\nGPT medium · /project · Other task'))
   other=root/'other.jsonl';header['payload']['id']='other';other.write_text(json.dumps(header)+'\n')
   with closing(sqlite3.connect(database)) as con,con:
    con.execute('INSERT INTO threads VALUES(?,?,?,?,?)',('other',str(other),'/project',None,'My task'))
   self.assertIsNone(resumed_match(database,'/project',screen))
   with closing(sqlite3.connect(database)) as con,con:
    con.execute('DELETE FROM threads WHERE id=?',('other',))
   header['payload']['id']='child';header['payload']['source']={'subagent':{}}
   path.write_text(json.dumps(header)+'\n')
   self.assertIsNone(resumed_match(database,'/project',screen))
 def test_unique_startup_match_rejects_newest_and_ambiguous_sessions(self):
  with tempfile.TemporaryDirectory() as directory:
   root=Path(directory);path=root/'rollout.jsonl';stamp=1700000000
   header={'type':'session_meta','payload':{'originator':'codex-tui','id':'session-1','cwd':'/project','timestamp':datetime.fromtimestamp(stamp+2,timezone.utc).isoformat()}}
   path.write_text(json.dumps(header)+'\n')
   database=root/'state.sqlite'
   with closing(sqlite3.connect(database)) as con, con:
    con.execute('CREATE TABLE threads(id,rollout_path,created_at,cwd,agent_path)')
    con.execute('INSERT INTO threads VALUES(?,?,?,?,?)',('session-1',str(path),stamp+2,'/project',None))
    # A newer session and a simultaneous child must not become the mapping.
    con.execute('INSERT INTO threads VALUES(?,?,?,?,?)',('newer','missing',stamp+90,'/project',None))
    con.execute('INSERT INTO threads VALUES(?,?,?,?,?)',('child','missing',stamp+2,'/project','/child'))
   self.assertEqual(startup_match(database,'/project',stamp),('session-1',str(path)))
   second=root/'second.jsonl';header['payload']['id']='session-2';second.write_text(json.dumps(header)+'\n')
   with closing(sqlite3.connect(database)) as con, con:
    con.execute('INSERT INTO threads VALUES(?,?,?,?,?)',('session-2',str(second),stamp+2,'/project',None))
   self.assertIsNone(startup_match(database,'/project',stamp))
 def test_incremental_rollout_handles_partial_line_and_completion(self):
  with tempfile.TemporaryDirectory() as directory:
   p=Path(directory)/'session.jsonl'
   start={'timestamp':'2026-10-03T07:00:00Z','type':'event_msg','payload':{'type':'task_started','turn_id':'turn1'}}
   done={'timestamp':'2026-10-03T07:01:00Z','type':'event_msg','payload':{'type':'task_complete','turn_id':'turn1','last_agent_message':'Finished.'}}
   p.write_text(json.dumps(start)+'\n'+json.dumps(done)[:20])
   offset,event=read_lifecycle(p)
   self.assertEqual(event[0][0],'RUNNING')
   with p.open('a') as f:f.write(json.dumps(done)[20:]+'\n')
   offset,event=read_lifecycle(p,offset)
   self.assertEqual(event[0],('IDLE','Response finished; review needed',True))
   self.assertIsNone(read_lifecycle(p,offset)[1])
 def test_pending_approval_requires_actual_dialog(self):
  self.assertFalse(approval_screen('sandbox_permissions: require_escalated'))
  self.assertFalse(approval_screen('Would you like to run tests?'))
  self.assertTrue(approval_screen('Would you like to run the following command?\n› 1. Yes, proceed\n  2. No, tell Codex what to do differently'))
 def test_stale_rollout_cannot_overwrite_hook_and_new_turn_realerts(self):
  with tempfile.TemporaryDirectory() as directory:
   previous=a.STATE;a.STATE=Path(directory)
   try:
    with closing(a.db()) as con:
     a.record(con,'socket','%1','123','codex','WAIT','Approve',event_time=200)
     a.record(con,'socket','%1','123','codex','RUNNING','Working',event_time=100)
     self.assertEqual(con.execute('SELECT state FROM panes').fetchone()[0],'WAIT')
     a.record(con,'socket','%1','123','codex','IDLE','Finished',True,event_time=300,event_key='turn1')
     item=dict(con.execute('SELECT * FROM panes').fetchone());a.acknowledge(con,item)
     a.record(con,'socket','%1','123','codex','IDLE','Finished',True,event_time=400,event_key='turn2')
     row=con.execute('SELECT revision,acknowledged FROM panes').fetchone()
     self.assertGreater(row[0],row[1])
   finally:a.STATE=previous
 def test_same_running_state_advances_freshness_without_extra_revision(self):
  with tempfile.TemporaryDirectory() as directory:
   previous=a.STATE;a.STATE=Path(directory)
   try:
    with closing(a.db()) as con:
     a.record(con,'socket','%1','123','codex','RUNNING','Working',event_time=100,event_key='old')
     a.record(con,'socket','%1','123','codex','RUNNING','Working',event_time=300,event_key='new')
     a.record(con,'socket','%1','123','codex','IDLE','Finished',True,event_time=200,event_key='old')
     row=con.execute('SELECT * FROM panes').fetchone()
     self.assertEqual((row['state'],row['revision'],row['event_key'],row['last_event_time']),('RUNNING',1,'new',300))
   finally:a.STATE=previous
 def test_legacy_cli_exit_becomes_idle_once_and_preserves_other_agent(self):
  with tempfile.TemporaryDirectory() as directory:
   previous=a.STATE;a.STATE=Path(directory)
   try:
    with closing(a.db()) as con:
     mapping={'socket':'socket','pane':'%1','pid':'123','cli_pid':999}
     a.record(con,'socket','%1','123','codex','RUNNING','Working')
     retire_mapping(con,mapping);retire_mapping(con,mapping)
     row=con.execute('SELECT * FROM panes').fetchone()
     self.assertEqual((row['state'],row['needs_review'],row['revision']),('IDLE',1,2))
     a.record(con,'socket','%1','123','pi','RUNNING','Working')
     retire_mapping(con,mapping)
     self.assertEqual(con.execute('SELECT agent,state FROM panes').fetchone()[:],('pi','RUNNING'))
   finally:a.STATE=previous
 def test_changed_thread_never_keeps_previous_rollout(self):
  with tempfile.TemporaryDirectory() as directory:
   previous=a.STATE;a.STATE=Path(directory)
   try:
    with closing(a.db()) as con:
     path=Path(directory)/'old.jsonl'
     path.write_text(json.dumps({'type':'session_meta','payload':{'id':'test-old-thread','source':'vscode'}})+'\n')
     a.register_codex_session(con,'socket','%1','123',{'session_id':'test-old-thread','transcript_path':str(path)})
     a.register_codex_session(con,'socket','%1','123',{'session_id':'test-old-thread'})
     self.assertEqual(con.execute('SELECT rollout_path FROM codex_sessions').fetchone()[0],str(path))
     con.execute('UPDATE codex_sessions SET cli_pid=999')
     a.register_codex_session(con,'socket','%1','123',{'session_id':'test-new-thread'})
     self.assertEqual(con.execute('SELECT thread_id,rollout_path FROM codex_sessions').fetchone()[:],('test-new-thread',''))
     self.assertEqual(con.execute('SELECT cli_pid FROM codex_sessions').fetchone()[0],0)
   finally:a.STATE=previous

class RepairTests(unittest.TestCase):
 def test_fresh_cli_in_reused_pane_clears_old_conversation_in_feed(self):
  self.assert_reused_pane_conversation(expected={'users':[],'agent':''})

 def test_same_process_codex_new_welcome_screen_clears_old_conversation(self):
  self.assert_reused_pane_conversation(case='same_process', expected={'users':[],'agent':''})

 def test_reused_pane_keeps_conversation_when_replacement_is_unproven(self):
  for case in ('conversation_visible', 'resume', 'active', 'native_registration'):
   with self.subTest(case=case):
    self.assert_reused_pane_conversation(case=case,expected={'users':['Old request'],'agent':'Old response'})

 def assert_reused_pane_conversation(self, *, expected, case='fresh'):
  with tempfile.TemporaryDirectory() as directory:
   home=Path(directory)
   rollout=home/'previous.jsonl'
   rollout.write_text('\n'.join(map(json.dumps, [
    {'type':'session_meta','payload':{'id':'old-thread','cwd':'/work/old-project'}},
    {'type':'event_msg','payload':{'type':'user_message','message':'Old request'}},
    {'type':'event_msg','payload':{'type':'agent_message','message':'Old response'}},
   ]))+'\n')
   live={('%1','123'):{'pane':'%1','pid':'123','session':'work','window':'shell',
                       'window_id':'@1','path':'/work/awesome-studio','command':'codex'}}
   table={123:(1,'zsh'),456:(123,'codex resume' if case == 'resume' else 'codex --sandbox workspace-write')}
   screen='  >_ OpenAI Codex (v0.173.0)\n  /work/awesome-studio\n\n  ⠠⠤⠤⠄\n  ⠈⠉⠁\n\n› Ask Codex to do anything\n\n  GPT-6.2-Sol high · /work/awesome-studio\n  ← for agents · ? for shortcuts              2 warnings'
   if case == 'active':
    screen=screen.replace('› Ask','• Working (2s • esc to interrupt)\n› Ask')
   elif case == 'conversation_visible':
    screen=screen.replace('› Ask','• Old response\n\n› Ask')
   with patch.object(a,'STATE',home/'inbox'),patch.object(a,'load_project_aliases',return_value={}),closing(a.db()) as con:
    a.register_codex_session(con,'sock','%1','123',{'session_id':'old-thread','transcript_path':str(rollout)})
    with con:
     con.execute('UPDATE codex_sessions SET cli_pid=?',(456 if case in ('same_process', 'conversation_visible') else 321,))
    a.record(con,'sock','%1','123','codex','IDLE','Agent exited')
    a.remember_preview(con,'sock','%1','123',user='Old request',agent='Old response',transcript_path=str(rollout))
    self.assertEqual(a.agents_payload(con,'sock',live)['agents'][0]['preview']['agent'],'Old response')
    def capture(*args, **kwargs):
     if case == 'native_registration':
      with closing(a.db()) as hook:
       a.register_codex_session(hook,'sock','%1','123',{'session_id':'new-thread'})
     return screen
    with patch('codex_observer.process_codex_environment',return_value={'HOME':str(home)}), \
         patch('codex_observer.process_cwd',return_value=live[('%1','123')]['path']), \
         patch('codex_observer.process_start',return_value=1), \
         patch('codex_observer.tmux',side_effect=capture):
     discover(con,'sock',live,table,{})
     observe_codex_unmapped(con,'sock',live,table)
     if case == 'same_process':
      # A subsequent startup_match must not re-attach the detached old rollout on the same PID.
      with patch('codex_observer.startup_match', return_value=('old-thread', str(rollout))):
       discover(con,'sock',live,table,{})
    card=a.agents_payload(con,'sock',live)['agents'][0]
    self.assertEqual(card['project'],'awesome-studio')
    self.assertEqual(card['preview'],expected)
    if case in ('fresh', 'same_process'):
     self.assertEqual((card['state'],card['reason'],card['needs_review']),('IDLE','閒置，等待新任務',False))
     self.assertIsNone(con.execute('SELECT * FROM codex_sessions').fetchone())
     self.assertEqual(con.execute('SELECT reset_path FROM panes').fetchone()[0], str(rollout))
    elif case == 'native_registration':
     self.assertEqual(con.execute('SELECT thread_id FROM codex_sessions').fetchone()[0],'new-thread')

 def test_resumed_foreground_repairs_same_pid_native_root_once(self):
  self.assert_foreground_repairs_same_pid('/vendor/bin/codex resume')

 def test_new_foreground_repairs_same_pid_native_root_once(self):
  self.assert_foreground_repairs_same_pid('/vendor/bin/codex')

 def assert_foreground_repairs_same_pid(self, cli_args):
  with tempfile.TemporaryDirectory() as directory:
   home=Path(directory);(home/'.codex').mkdir()
   database=home/'.codex/state_5.sqlite';rollout=home/'root.jsonl'
   rollout.write_text(json.dumps({'type':'session_meta','payload':{'id':'actual','originator':'codex-tui','cwd':'/project','source':'vscode'}})+'\n'+json.dumps({'type':'event_msg','timestamp':'2026-10-03T07:00:00Z','payload':{'type':'task_started','turn_id':'actual-turn'}})+'\n')
   with closing(sqlite3.connect(database)) as source,source:
    source.execute('CREATE TABLE threads(id,rollout_path,cwd,agent_path,name)')
    source.execute('INSERT INTO threads VALUES(?,?,?,?,?)',('actual',str(rollout),'/project',None,'My task'))
   previous=a.STATE;a.STATE=home/'inbox'
   try:
    with closing(a.db()) as con:
     con.execute("INSERT INTO codex_sessions(socket,pane,pid,cli_pid,thread_id,rollout_path,origin) VALUES('sock','%1','123',456,'wrong','wrong-path','native')")
     a.record(con,'sock','%1','123','codex','IDLE','Unrelated completed response',True,event_time=2000000000,event_key='wrong-turn')
     a.remember_preview(con,'sock','%1','123',user='Old request',agent='Old response',transcript_path='wrong-path')
     table={123:(1,'zsh'),456:(123,cli_args)}
     live={('%1','123'):{'path':'/project'}}
     screen='GPT medium · /project · My task        Goal achieved (1h 2m)\n← for agents'
     def scan():
      with patch('codex_observer._process_environment',return_value=os.fsencode('HOME='+str(home))+b'\0'),patch('codex_observer.Path.home',return_value=home),patch('codex_observer.process_cwd',return_value='/project'),patch('codex_observer.tmux',return_value=screen):
       discover(con,'sock',live,table,{456:float('inf')})
     scan()
     mapping=con.execute('SELECT * FROM codex_sessions').fetchone()
     self.assertEqual((mapping['thread_id'],mapping['rollout_path'],mapping['origin']),('actual',str(rollout),'resume'))
     row=dict(con.execute('SELECT * FROM panes').fetchone())
     self.assertEqual((row['state'],row['event_key'],row['needs_review']),('RUNNING','actual-turn',0))
     self.assertEqual((row['transcript_path'],row['preview_users'],row['preview_agent'],row['preview_revision']),
                      (str(rollout),'[]','',0))
     self.assertLess(row['last_event_time'],2000000000)
     a.acknowledge(con,row)
     row=dict(con.execute('SELECT * FROM panes').fetchone())
     scan()
     self.assertEqual(dict(con.execute('SELECT * FROM panes').fetchone()),row)
     # Missing/wrong-cwd footers must preserve the current mapping, without
     # falling back to the thread that happened to start this CLI process.
     for unmatched in ('GPT medium · /other · My task\n← for agents',
                       'No current footer'):
      screen=unmatched
      with patch('codex_observer.startup_match') as startup:
       scan()
       startup.assert_not_called()
      self.assertEqual(con.execute('SELECT thread_id FROM codex_sessions').fetchone()[0],'actual')
      self.assertEqual(dict(con.execute('SELECT * FROM panes').fetchone()),row)
     screen='GPT medium · /project · My task\n← for agents'
     # A duplicate exact title is ambiguous; never choose newest-by-cwd or
     # override the mapping using a startup guess.
     second=home/'second.jsonl'
     second.write_text(json.dumps({'type':'session_meta','payload':{'id':'second','originator':'codex-tui','cwd':'/project','source':'vscode'}})+'\n')
     with closing(sqlite3.connect(database)) as source,source:
      source.execute('INSERT INTO threads VALUES(?,?,?,?,?)',('second',str(second),'/project',None,'My task'))
     con.execute("UPDATE codex_sessions SET thread_id='wrong',rollout_path='wrong-path',origin='native'");con.commit()
     scan()
     self.assertEqual(con.execute('SELECT thread_id FROM codex_sessions').fetchone()[0],'wrong')
     self.assertEqual(dict(con.execute('SELECT * FROM panes').fetchone()),row)
   finally:a.STATE=previous

 def test_child_completion_cannot_block_root_recovery(self):
  with tempfile.TemporaryDirectory() as directory:
   previous=a.STATE;a.STATE=Path(directory)
   try:
    root=Path(directory)/'root.jsonl'
    child=Path(directory)/'child.jsonl'
    root.write_text(json.dumps({'type':'session_meta','payload':{'id':'test-root','source':'vscode'}})+'\n'+json.dumps({'type':'event_msg','timestamp':'2026-10-03T07:00:00Z','payload':{'type':'task_started','turn_id':'root-turn'}})+'\n')
    child.write_text(json.dumps({'type':'session_meta','payload':{'id':'child','session_id':'test-root','source':{'subagent':{}}}})+'\n')
    database=Path(directory)/'threads.sqlite'
    with closing(sqlite3.connect(database)) as source,source:
     source.execute('CREATE TABLE threads(id,rollout_path)')
     source.execute('INSERT INTO threads VALUES(?,?)',('test-root',str(root)))
    with closing(a.db()) as con:
     con.execute("INSERT INTO codex_sessions(socket,pane,pid,thread_id,rollout_path,origin) VALUES('socket','%1','123','test-root',?,'native')",(str(child),))
     a.record(con,'socket','%1','123','codex','IDLE','Child finished',True,event_key='child-turn')
     mapping=dict(con.execute('SELECT * FROM codex_sessions').fetchone())
     self.assertTrue(repair_mapping(con,mapping,database))
     row=con.execute('SELECT * FROM panes').fetchone()
     self.assertEqual((row['state'],row['event_key'],row['needs_review']),('RUNNING','root-turn',0))
     mapping=dict(con.execute('SELECT * FROM codex_sessions').fetchone())
     self.assertEqual(mapping['rollout_path'],str(root))
     self.assertFalse(repair_mapping(con,mapping,database))
   finally:a.STATE=previous

 def test_observe_codex_unmapped_idle_prompt(self):
  table={10:(1,'zsh'),20:(10,'codex')}
  live={('%1','10'):{'pane':'%1','pid':'10','session':'s','window':'w','window_id':'@1','path':'/'}}
  screen='› Ask Codex to do anything\nGPT high · /tmp · demo\n← for agents'
  with tempfile.TemporaryDirectory() as directory:
   previous=a.STATE;a.STATE=Path(directory)
   try:
    with closing(a.db()) as con:
     with patch('codex_observer.native_codex_pids', return_value=[20]), \
          patch('codex_observer.tmux', return_value=screen):
      observe_codex_unmapped(con,'sock',live,table)
     row=con.execute('SELECT agent,state,reason,source FROM panes').fetchone()
     self.assertEqual(tuple(row),('codex','IDLE','Waiting for next task','observer'))
   finally:a.STATE=previous


class PiObserverTests(unittest.TestCase):
 def test_pi_screen_detects_confirm_and_working(self):
  self.assertEqual(pi_screen('Confirm?\n(Y/n)')[0], 'WAIT')
  self.assertEqual(pi_screen('Thinking…\nStreaming tokens')[0], 'RUNNING')
  self.assertIsNone(pi_screen('pi> ready'))

 def test_native_pi_pids_finds_cli(self):
  table={
   1:(0,'zsh'),
   2:(1,'pi --offline'),
   3:(1,'node /x/pi-coding-agent/dist/cli.js'),
   4:(1,'pi-agent daemon'),
   5:(1,'pi-bolt --model example-provider/gemini-4-argon --thinking high'),
   6:(5,'pi-bolt --model example-provider/gemini-4-argon --thinking high'),
   7:(6,'pi-bolt -p "headless subagent" --mode json'),
  }
  self.assertEqual(sorted(native_pi_pids(1, table)), [2, 3, 5])


class CodexProfileTests(unittest.TestCase):
 def test_target_environment_preserves_spaces_and_distinguishes_missing_from_unreadable(self):
  raw = b'OTHER=CODEX_HOME=/wrong\0CODEX_HOME=/tmp/custom profile\0SECRET=not printed\0'
  with patch('codex_observer._process_environment', return_value=raw):
   self.assertEqual(process_codex_home(123), Path('/tmp/custom profile'))
  with patch.dict(os.environ, {'HOME': '/observer-user', 'CODEX_HOME': '/observer-profile'}), \
       patch('codex_observer._process_environment', return_value=b'HOME=/target-user\0'):
   self.assertEqual(process_codex_home(123), Path('/target-user/.codex'))
  with patch('codex_observer._process_environment', return_value=b'HOME=/target user\0CODEX_HOME=~/profile with spaces\0'):
   self.assertEqual(process_codex_home(123), Path('/target user/profile with spaces'))
  with patch('codex_observer._process_environment', side_effect=PermissionError('denied')):
   with self.assertRaises(PermissionError):
    process_codex_home(123)
  for invalid in (b'CODEX_HOME=\0', b'CODEX_HOME=relative\0',
                  b'CODEX_HOME=/one\0CODEX_HOME=/two\0'):
   with self.subTest(raw=invalid), patch('codex_observer._process_environment', return_value=invalid):
    with self.assertRaises(ValueError):
     process_codex_home(123)

 def test_darwin_process_arguments_are_not_confused_with_environment_entries(self):
  raw = (struct.pack('=i', 3) + b'/Applications/Codex CLI/codex\0\0\0'
         + b'codex\0CODEX_HOME=/argv-decoy\0a title with spaces\0'
         + b'OTHER=value with spaces\0CODEX_HOME=/Users/me/profile with spaces\0\0')
  environment = _darwin_procargs_environment(raw)
  with patch('codex_observer._process_environment', return_value=environment):
   self.assertEqual(process_codex_home(123), Path('/Users/me/profile with spaces'))
  for incomplete in (b'', struct.pack('=i', 2) + b'codex\0\0codex\0'):
   with self.assertRaises(ValueError):
    _darwin_procargs_environment(incomplete)

 def test_linux_reads_the_target_proc_environment(self):
  with patch('codex_observer.sys.platform', 'linux'), \
       patch('codex_observer.Path.read_bytes', autospec=True, return_value=b'CODEX_HOME=/tmp/linux profile\0') as read:
   self.assertEqual(process_codex_home(123), Path('/tmp/linux profile'))
   read.assert_called_once_with(Path('/proc/123/environ'))

 @unittest.skipUnless(sys.platform == 'darwin' or sys.platform.startswith('linux'), 'requires native process environment access')
 def test_live_process_profile_and_home_are_independent_of_observer_environment(self):
  with tempfile.TemporaryDirectory(prefix='codex profile ') as directory:
   home = Path(directory)
   for override in (None, str(home / 'selected profile')):
    environment = os.environ | {'HOME': str(home)}
    environment.pop('CODEX_HOME', None)
    if override is not None:
     environment['CODEX_HOME'] = override
    with subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], env=environment) as target:
     try:
      with patch.dict(os.environ, {'HOME': '/observer-user', 'CODEX_HOME': '/observer-profile'}):
       self.assertEqual(process_codex_home(target.pid), Path(override) if override else home / '.codex')
     finally:
      target.terminate()
      target.wait(timeout=5)

 def make_profile(self, profile, thread, started=1761413573, cwd='/project'):
  profile.mkdir(parents=True)
  rollout = profile / 'root.jsonl'
  meta = {'id': thread, 'originator': 'codex-tui', 'cwd': cwd, 'source': 'vscode',
          'timestamp': datetime.fromtimestamp(started + 6.431, timezone.utc).isoformat()}
  rollout.write_text('\n'.join(json.dumps(entry) for entry in [
   {'type': 'session_meta', 'payload': meta},
   {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Investigate preview'}},
   {'type': 'event_msg', 'payload': {'type': 'agent_message', 'message': thread + ' completed result'}},
  ]) + '\n')
  with closing(sqlite3.connect(profile / 'state_5.sqlite')) as source, source:
   source.execute('CREATE TABLE threads(id,rollout_path,cwd,agent_path,name,created_at)')
   source.execute('INSERT INTO threads VALUES(?,?,?,?,?,?)',
                  (thread, str(rollout), cwd, None, 'My task', started + 6))
  return rollout

 def test_delayed_discovery_expands_footer_with_target_home_outside_custom_profile(self):
  with tempfile.TemporaryDirectory() as directory:
   root = Path(directory)
   target_home = root / 'target user'
   observer_home = root / 'observer user'
   cwd = str(target_home / 'project')
   profile = root / 'separate configs' / 'selected profile'
   rollout = self.make_profile(profile, 'root', cwd=cwd)
   table = {123: (1, 'zsh'), 456: (123, '/vendor/bin/codex')}
   live = {('%1', '123'): {'path': cwd}}
   screen = 'GPT medium · ~/project · My task · Main [default]\n← for agents'
   environment = os.fsencode('HOME=' + str(target_home)) + b'\0' + os.fsencode('CODEX_HOME=' + str(profile)) + b'\0'
   with patch.object(a, 'STATE', root / 'inbox'), closing(a.db()) as con, \
        patch.dict(os.environ, {'HOME': str(observer_home), 'CODEX_HOME': '/observer-profile'}), \
        patch('codex_observer._process_environment', return_value=environment) as read_environment, \
        patch('codex_observer.process_cwd', return_value=cwd), \
        patch('codex_observer.process_start', return_value=1761413573), \
        patch('codex_observer.tmux', return_value=screen):
    self.assertIsNone(startup_match(profile / 'state_5.sqlite', cwd, 1761413573))
    self.assertIsNone(resumed_match(profile / 'state_5.sqlite', cwd, screen))
    a.record(con, 'sock', '%1', '123', 'codex', 'IDLE', 'Response finished', True, source='observer')
    discover(con, 'sock', live, table, {})
    read_environment.assert_called_once_with(456)
    mapping = con.execute('SELECT thread_id,rollout_path,origin FROM codex_sessions').fetchone()
    self.assertEqual(tuple(mapping), ('root', str(rollout), 'resume'))
    row = dict(con.execute('SELECT * FROM panes').fetchone())
    self.assertEqual(a.pane_conversation_preview(con, row, {'path': cwd}),
                     {'users': ['Investigate preview'], 'agent': 'root completed result'})

 def test_delayed_unmapped_clis_bind_their_own_profile_and_restore_preview(self):
  with tempfile.TemporaryDirectory() as directory:
   home = Path(directory)
   default = self.make_profile(home / '.codex', 'default-root')
   custom_home = home / 'custom profile'
   custom = self.make_profile(custom_home, 'custom-root')
   table = {123: (1, 'zsh'), 456: (123, '/vendor/bin/codex'),
            234: (1, 'zsh'), 789: (234, '/vendor/bin/codex')}
   live = {('%1', '123'): {'path': '/project'}, ('%2', '234'): {'path': '/project'}}
   environment = lambda pid: os.fsencode('CODEX_HOME=' + str(custom_home)) + b'\0' if pid == 456 else os.fsencode('HOME=' + str(home)) + b'\0'
   screen = 'GPT medium · /project · My task · Main [default]\n← for agents'
   with patch.object(a, 'STATE', home / 'inbox'), closing(a.db()) as con, \
        patch('codex_observer.Path.home', return_value=home), \
        patch('codex_observer.process_cwd', return_value='/project'), \
        patch('codex_observer.process_start', return_value=1761413573), \
        patch('codex_observer.tmux', return_value=screen):
    for pane, pid in live:
     a.record(con, 'sock', pane, pid, 'codex', 'IDLE', 'Response finished', True, source='observer')
    with patch('codex_observer._process_environment', side_effect=PermissionError('denied')):
     discover(con, 'sock', live, table, {})
    self.assertEqual(con.execute('SELECT count(*) FROM codex_sessions').fetchone()[0], 0)
    with patch.dict(os.environ, {'CODEX_HOME': '/observer-must-not-control-targets'}), \
         patch('codex_observer._process_environment', side_effect=environment):
     discover(con, 'sock', live, table, {})
    mappings = con.execute('SELECT pane,thread_id,rollout_path,origin FROM codex_sessions ORDER BY pane').fetchall()
    self.assertEqual([tuple(row) for row in mappings], [
     ('%1', 'custom-root', str(custom), 'resume'), ('%2', 'default-root', str(default), 'resume')])
    for row in con.execute('SELECT * FROM panes').fetchall():
     preview = a.pane_conversation_preview(con, dict(row), {'path': '/project'})
     root = 'custom-root' if row['pane'] == '%1' else 'default-root'
     self.assertEqual(preview, {'users': ['Investigate preview'], 'agent': root + ' completed result'})

 def test_native_registration_and_repair_use_the_selected_profile(self):
  with tempfile.TemporaryDirectory() as directory:
   home = Path(directory)
   self.make_profile(home / '.codex', 'same-root')
   custom_home = home / 'custom profile'
   root = self.make_profile(custom_home, 'same-root')
   child = home / 'child.jsonl'
   child.write_text(json.dumps({'type': 'session_meta', 'payload': {
    'id': 'child', 'source': {'subagent': {'parent_thread_id': 'same-root'}}}}) + '\n')
   with patch.object(a, 'STATE', home / 'inbox'), closing(a.db()) as con, \
        patch('attention.Path.home', return_value=home), \
        patch.dict(os.environ, {'CODEX_HOME': str(custom_home)}):
    a.register_codex_session(con, 'sock', '%1', '123', {'session_id': 'same-root'})
    self.assertEqual(con.execute('SELECT rollout_path FROM codex_sessions').fetchone()[0], str(root))
    con.execute('UPDATE codex_sessions SET rollout_path=?,cli_pid=456', (str(child),))
    con.commit()
    mapping = dict(con.execute('SELECT * FROM codex_sessions').fetchone())
    with patch('codex_observer._process_environment', side_effect=PermissionError('denied')):
     self.assertFalse(repair_mapping(con, mapping))
    self.assertEqual(con.execute('SELECT rollout_path FROM codex_sessions').fetchone()[0], str(child))
    with patch('codex_observer._process_environment', return_value=os.fsencode('CODEX_HOME=' + str(custom_home)) + b'\0'):
     self.assertTrue(repair_mapping(con, mapping))
    self.assertEqual(con.execute('SELECT rollout_path FROM codex_sessions').fetchone()[0], str(root))
    with patch.dict(os.environ, {'CODEX_HOME': ''}):
     a.register_codex_session(con, 'sock', '%2', '234', {'session_id': 'same-root'})
    self.assertEqual(con.execute("SELECT rollout_path FROM codex_sessions WHERE pane='%2'").fetchone()[0], '')

 def test_codex_background_terminals_hold_wait_and_retire_to_review(self):
  footer_2 = (
   '• Handed off Phase A to pi-gemini-argon.\n\n'
   '  Worked for 2h 33m 38s • 11:20 AM\n\n'
   '  2 background terminals running · /ps to view · /stop to close\n\n\n'
   '› Ask Codex to do anything\n\n'
   '  GPT-6.1-Sol high · ~/proj/example · Task · Main [default]\n'
   '  ← for agents · ? for shortcuts\n'
  )
  footer_1_ps = (
   '/ps\n\nBackground terminals\n\n'
   '  • python3 mount_models.py\n\n'
   '  1 background terminal running · /ps to view · /stop to close\n\n\n'
   '› Ask Codex to do anything\n\n'
   '  GPT-6.1-Sol high · ~/proj/example · Task · Main [default]\n'
   '  ← for agents · ? for shortcuts\n'
  )
  self.assertEqual(codex_terminal_footer(footer_2), 2)
  self.assertEqual(codex_terminal_footer(footer_1_ps), 1)
  # Quoted text above Worked for must not match.
  quoted = (
   '• Quoted:\n  2 background terminals running · /ps to view · /stop to close\n'
   '  Worked for 1m 10s • 11:20 AM\n\n'
   '› Ask Codex to do anything\n  GPT high · /project · task\n  ← for agents\n'
  )
  self.assertEqual(codex_terminal_footer(quoted), 0)
  # A real terminal footer still counts when Working appears on another line;
  # turn_settled (not the footer parser) decides whether parking applies.
  self.assertEqual(codex_terminal_footer('• Working (12s • esc to interrupt)\n' + footer_2), 2)
  # New Codex HUD merges Working + background terminals onto one status line.
  combined = (
   '• Completed `/root/type2`\n\n'
   '• Working (31m 17s • esc to interrupt) · 1 background terminal running · /ps to view · /stop to close\n'
   '  └ Tip: Start a fresh idea with /new; the previous session stays in history.\n\n\n'
   '› Ask Codex to do anything\n\n'
   '  GPT-6.2-Astra high · /Volumes/vms/proj/example · Task · Main [default]\n'
   '  ← for agents · ? for shortcuts\n'
  )
  self.assertEqual(codex_terminal_footer(combined), 1)
  bare_working = (
   '• Working (12s • esc to interrupt)\n\n'
   '› Ask Codex to do anything\n'
   '  GPT high · /project · task\n'
   '  ← for agents · ? for shortcuts\n'
  )
  self.assertEqual(codex_terminal_footer(bare_working), 0)

  with tempfile.TemporaryDirectory() as directory:
   root = Path(directory)
   rollout = root / 'rollout.jsonl'
   rows = [
    {'timestamp': '2026-10-27T00:46:45Z', 'type': 'event_msg',
     'payload': {'type': 'task_started', 'turn_id': 'turn-1'}},
    # Persistent helper launched >2h earlier in the same turn (daemon).
    {'timestamp': '2026-10-27T00:57:28Z', 'type': 'response_item',
     'payload': {'type': 'custom_tool_call_output', 'output': [
      {'type': 'input_text', 'text': json.dumps({
       'chunk_id': '016d90', 'wall_time_seconds': 1.0,
       'session_id': 83341, 'original_token_count': 0, 'output': '',
      })},
     ], 'internal_chat_message_metadata_passthrough': {'turn_id': 'turn-1'}}},
    # Short command that yielded a session_id then finished inside the turn.
    {'timestamp': '2026-10-27T03:10:06Z', 'type': 'response_item',
     'payload': {'type': 'custom_tool_call_output', 'output': [
      {'type': 'input_text', 'text': json.dumps({
       'chunk_id': '4b0338', 'wall_time_seconds': 1.0,
       'session_id': 65141, 'original_token_count': 0, 'output': '',
      })},
     ], 'internal_chat_message_metadata_passthrough': {'turn_id': 'turn-1'}}},
    {'timestamp': '2026-10-27T03:10:32Z', 'type': 'event_msg',
     'payload': {'type': 'item_completed', 'turn_id': 'turn-1',
                 'item': {'type': 'CommandExecution', 'process_id': '65141', 'status': 'completed', 'exit_code': 0}}},
    # Delegated background agent (pi-gemini-argon) still running when turn completes.
    {'timestamp': '2026-10-27T03:11:50Z', 'type': 'response_item',
     'payload': {'type': 'custom_tool_call_output', 'output': [
      {'type': 'input_text', 'text': json.dumps({
       'chunk_id': '3d98e2', 'wall_time_seconds': 1.0,
       'session_id': 91136, 'original_token_count': 0, 'output': '',
      })},
     ], 'internal_chat_message_metadata_passthrough': {'turn_id': 'turn-1'}}},
    # Stdout JSON mentioning session_id inside output text must never spoof a terminal.
    {'timestamp': '2026-10-27T03:17:13Z', 'type': 'response_item',
     'payload': {'type': 'custom_tool_call_output', 'output': [
      {'type': 'input_text', 'text': json.dumps({
       'chunk_id': 'a50f65', 'wall_time_seconds': 0.01, 'exit_code': 0,
       'original_token_count': 20, 'output': '{"session_id": 77777}',
      })},
     ], 'internal_chat_message_metadata_passthrough': {'turn_id': 'turn-1'}}},
    {'timestamp': '2026-10-27T03:20:24Z', 'type': 'event_msg',
     'payload': {'type': 'task_complete', 'turn_id': 'turn-1', 'last_agent_message': 'Delegated to Argon.'}},
   ]
   rollout.write_text('\n'.join(json.dumps(r) for r in rows) + '\n')

   # Active cohort has 91136 (83341 is an old daemon from >2h earlier).
   self.assertEqual(set(read_codex_terminals(rollout)['started']), {'83341', '65141', '91136'})
   self.assertEqual(parked_codex_terminals(footer_2, rollout),
                    ('RUNNING', 'Background work: waiting on 1 terminal', False))

   with patch.object(a, 'STATE', root / 'inbox'), closing(a.db()) as con:
    key = ('%46', '482294', 'root', str(rollout))
    overlays = {}
    _, previous = read_lifecycle(rollout, 0)
    self.assertTrue(sync_attention_overlay(con, 'sock', '%46', '482294', key, footer_2, previous, overlays))
    row = dict(con.execute('SELECT * FROM panes').fetchone())
    self.assertEqual((row['state'], row['reason'], row['needs_review']),
                     ('RUNNING', 'Background work: waiting on 1 terminal', 0))
    self.assertEqual(a.agent_emoji(row), '⏳')

    # Repeated scans while 91136 is running keep the same revision.
    self.assertTrue(sync_attention_overlay(con, 'sock', '%46', '482294', key, footer_2, previous, overlays))
    self.assertEqual(con.execute('SELECT revision FROM panes').fetchone()[0], row['revision'])

    # Observer restart recovery: overlays dict is empty, but DB has Background work: waiting on 1 terminal.
    overlays.clear()
    # Now 91136 finishes after task_complete, leaving only the old mount_models.py daemon (83341).
    rows.append({
     'timestamp': '2026-10-27T03:33:09Z', 'type': 'event_msg',
     'payload': {'type': 'item_completed', 'turn_id': 'turn-1',
                 'item': {'type': 'CommandExecution', 'process_id': '91136', 'status': 'completed', 'exit_code': 0}},
    })
    rollout.write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
    self.assertIsNone(parked_codex_terminals(footer_1_ps, rollout))
    self.assertTrue(sync_attention_overlay(con, 'sock', '%46', '482294', key, footer_1_ps, previous, overlays))
    completed_row = dict(con.execute('SELECT * FROM panes').fetchone())
    self.assertEqual((completed_row['state'], completed_row['needs_review'], completed_row['event_key']),
                     ('IDLE', 1, 'turn-1'))
    self.assertGreater(completed_row['revision'], row['revision'])
    self.assertEqual(a.agent_emoji(completed_row), '👀')

    # Once acknowledged by the user, subsequent observer ticks keep it in 💤.
    a.acknowledge(con, completed_row)
    ack_row = dict(con.execute('SELECT * FROM panes').fetchone())
    self.assertFalse(sync_attention_overlay(con, 'sock', '%46', '482294', key, footer_1_ps, previous, overlays))
    after_row = dict(con.execute('SELECT * FROM panes').fetchone())
    self.assertEqual(after_row['revision'], ack_row['revision'])
    self.assertEqual(after_row['acknowledged'], ack_row['acknowledged'])

    # Parallel cohort (2 active jobs) steps down from 2 -> 1 -> IDLE, and direct function_call_output works.
    rows.extend([
     {'timestamp': '2026-10-27T03:40:00Z', 'type': 'event_msg',
      'payload': {'type': 'task_started', 'turn_id': 'turn-2'}},
     {'timestamp': '2026-10-27T03:40:10Z', 'type': 'response_item',
      'payload': {'type': 'function_call_output',
                  'output': 'Chunk ID: ede5c5\nWall time: 1.0022 seconds\nProcess running with session ID 41090\nOriginal token count: 0\nOutput:\n'}},
     {'timestamp': '2026-10-27T03:40:30Z', 'type': 'response_item',
      'payload': {'type': 'custom_tool_call_output', 'output': [
       {'type': 'input_text', 'text': json.dumps({
        'chunk_id': '998877', 'wall_time_seconds': 1.0,
        'session_id': 41091, 'original_token_count': 0, 'output': '',
       })},
      ], 'internal_chat_message_metadata_passthrough': {'turn_id': 'turn-2'}}},
     {'timestamp': '2026-10-27T03:41:00Z', 'type': 'event_msg',
      'payload': {'type': 'task_complete', 'turn_id': 'turn-2', 'last_agent_message': 'Two jobs running.'}},
    ])
    rollout.write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
    _, previous2 = read_lifecycle(rollout, 0)
    self.assertEqual(parked_codex_terminals(footer_2, rollout),
                     ('RUNNING', 'Background work: waiting on 2 terminals', False))
    self.assertTrue(sync_attention_overlay(con, 'sock', '%46', '482294', key, footer_2, previous2, overlays))
    self.assertEqual(con.execute('SELECT reason FROM panes').fetchone()[0],
                     'Background work: waiting on 2 terminals')

    # Job 1 finishes; job 2 still running.
    rows.append({
     'timestamp': '2026-10-27T03:42:00Z', 'type': 'event_msg',
     'payload': {'type': 'item_completed', 'turn_id': 'turn-2',
                 'item': {'type': 'CommandExecution', 'process_id': '41090', 'status': 'completed', 'exit_code': 0}},
    })
    rollout.write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
    self.assertEqual(parked_codex_terminals(footer_1_ps, rollout),
                     ('RUNNING', 'Background work: waiting on 1 terminal', False))
    self.assertTrue(sync_attention_overlay(con, 'sock', '%46', '482294', key, footer_1_ps, previous2, overlays))
    self.assertEqual(con.execute('SELECT reason FROM panes').fetchone()[0],
                     'Background work: waiting on 1 terminal')

    # Turn abort never holds background wait even if footer remains.
    rows.extend([
     {'timestamp': '2026-10-27T03:45:00Z', 'type': 'event_msg',
      'payload': {'type': 'turn_aborted', 'turn_id': 'turn-2'}},
    ])
    rollout.write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
    self.assertIsNone(parked_codex_terminals(footer_1_ps, rollout))

    # Late SubagentStop after the root turn already settled to IDLE recovers to IDLE once prompt is quiet.
    a.record(con, 'sock', '%46', '482294', 'codex', 'RUNNING', 'Subagent finished; parent may continue',
             event_time=a.time.time() - 5)
    idle_screen = '• Completed `/root/terra_gemma_audit`\n\n› Ask Codex to do anything\n  GPT-6.1-Sol high · ~/proj · Main\n'
    self.assertTrue(sync_attention_overlay(con, 'sock', '%46', '482294', key, idle_screen, previous2, overlays))
    row = con.execute('SELECT state, reason, needs_review FROM panes').fetchone()
    self.assertEqual((row['state'], row['reason'], row['needs_review']),
                     ('IDLE', 'Response finished; review needed', 1))

 def test_combined_working_footer_recovers_stale_idle_mapped_codex(self):
  """Mapped Codex stays RUNNING while the HUD shows Working, even after task_complete.

  Codex 0.17x+ merges `• Working (... esc to interrupt)` onto the background-terminal
  footer. Lifecycle can remain on the settled IDLE event while the TUI is still busy;
  screen Working must override that stale IDLE (and empty terminal ledgers).
  """
  combined = (
   '• Completed `/root/type2`\n\n'
   '• Working (31m 17s • esc to interrupt) · 1 background terminal running · /ps to view · /stop to close\n'
   '  └ Tip: Start a fresh idea with /new; the previous session stays in history.\n\n\n'
   '› Ask Codex to do anything\n\n'
   '  GPT-6.2-Astra high · /Volumes/vms/proj/example · Task · Main [default]\n'
   '  ← for agents · ? for shortcuts\n'
  )
  idle_prompt = (
   '• Completed `/root/type2`\n\n'
   '› Ask Codex to do anything\n\n'
   '  GPT-6.2-Astra high · /Volumes/vms/proj/example · Task · Main [default]\n'
   '  ← for agents · ? for shortcuts\n'
  )
  self.assertEqual(codex_terminal_footer(combined), 1)
  with tempfile.TemporaryDirectory() as directory:
   root = Path(directory)
   rollout = root / 'rollout.jsonl'
   # Settled turn with no live unified_exec session_ids — the live bug's ledger shape.
   rollout.write_text('\n'.join(json.dumps(r) for r in [
    {'timestamp': '2026-12-01T13:36:29Z', 'type': 'event_msg',
     'payload': {'type': 'task_started', 'turn_id': 'turn-stale'}},
    {'timestamp': '2026-12-01T13:38:17Z', 'type': 'event_msg',
     'payload': {'type': 'task_complete', 'turn_id': 'turn-stale',
                 'last_agent_message': 'Done for now.'}},
   ]) + '\n')
   self.assertIsNone(parked_codex_terminals(combined, rollout))
   with patch.object(a, 'STATE', root / 'inbox'), closing(a.db()) as con:
    key = ('%85717', '28752', 'root', str(rollout))
    overlays = {}
    _, previous = read_lifecycle(rollout, 0)
    self.assertEqual(previous[0][0], 'IDLE')
    a.record(con, 'sock', '%85717', '28752', 'codex', *previous[0], event_key=previous[2])
    # User already acknowledged the settled result → badge would be 💤 without the fix.
    row = dict(con.execute('SELECT * FROM panes').fetchone())
    a.acknowledge(con, row)
    self.assertEqual(a.agent_emoji(dict(con.execute('SELECT * FROM panes').fetchone())), '💤')
    self.assertTrue(sync_attention_overlay(
     con, 'sock', '%85717', '28752', key, combined, previous, overlays, rollout_path=str(rollout)))
    busy = dict(con.execute('SELECT * FROM panes').fetchone())
    self.assertEqual((busy['state'], busy['reason'], busy['needs_review']),
                     ('RUNNING', 'Working', 0))
    self.assertEqual(a.agent_emoji(busy), '🏃')
    # When the Working HUD clears, restore the settled lifecycle IDLE for review.
    self.assertTrue(sync_attention_overlay(
     con, 'sock', '%85717', '28752', key, idle_prompt, previous, overlays, rollout_path=str(rollout)))
    settled = dict(con.execute('SELECT * FROM panes').fetchone())
    self.assertEqual((settled['state'], settled['needs_review'], settled['event_key']),
                     ('IDLE', 1, 'turn-stale'))
    self.assertEqual(a.agent_emoji(settled), '👀')

 def test_agy_darwin_transcript_discovery(self):
  import subprocess
  with tempfile.TemporaryDirectory() as directory:
   base = Path(directory) / 'antigravity-cli'
   conv = 'e4e0d414-d51a-456c-9653-98167ee00c3e'
   transcript = base / 'brain' / conv / '.system_generated/logs/transcript.jsonl'
   transcript.parent.mkdir(parents=True)
   transcript.write_text('')
   output = f'p123\nn{base}/presence/{conv}.lock\n'
   with patch('codex_observer.sys.platform', 'darwin'), patch(
       'codex_observer.subprocess.run', return_value=subprocess.CompletedProcess([], 0, output, '')
   ) as run:
    self.assertEqual(agy_transcript_for_pid(123), str(transcript))
    self.assertIn('123', run.call_args.args[0])

 def test_agy_observer_screen_model_and_transcript_discovery(self):
  table = {
   100: (1, 'zsh'),
   200: (100, 'agy'),
   300: (200, '/bin/bash -c echo hi'),
  }
  self.assertEqual(native_agy_pids(100, table), [200])
  approval = (
   '╭─ Requesting permission for: ─────────────────────────────────────────╮\n'
   '│ Run this command?                                                    │\n'
   '│  > 1. Yes, allow once                                                │\n'
   '│    2. Yes, allow for this conversation                               │\n'
   '│    3. No, tell the agent what to do instead (esc)                    │\n'
   '╰──────────────────────────────────────────────────────────────────────╯\n'
   ' ↑/↓ Navigate · Enter to select · Esc to cancel\n'
   ' ~/proj/tmux-attn   Claude Opus 4.6 · high\n'
  )
  self.assertEqual(agy_screen(approval), ('WAIT', 'Approval dialog visible', False))
  self.assertEqual(agy_screen_model(approval), ('Claude Opus 4.6', 'high'))

  working = (
   ' > 支援 agy\n'
   ' ⠋ Thinking... (4s)\n'
   ' esc to cancel\n'
   ' ~/proj/tmux-attn   Gemini 3.1 Pro · high\n'
  )
  self.assertEqual(agy_screen(working), ('RUNNING', 'Working', False))
  self.assertEqual(agy_screen_model(working), ('Gemini 3.1 Pro', 'high'))

  idle = (
   '✦ Done!\n'
   ' > Type your message or @path/to/file\n'
   ' ~/proj/tmux-attn   Claude Opus 4.6 · high\n'
  )
  self.assertEqual(agy_screen(idle), ('IDLE', 'Waiting for next task', False))

  queued_running = (
   '● Ran 2 commands\n'
   '⣾  Generating...\n'
   '────────────────────────────────────────\n'
   '> \n'
   '────────────────────────────────────────\n'
   'Press ↑ to edit queued messages   auto · Gemini 4 Neon · high\n'
  )
  self.assertEqual(agy_screen(queued_running), ('RUNNING', 'Working', False))

  spinner_running = (
   '● Running command\n'
   '⣷  Running command...\n'
   '────────────────────────────────────────\n'
   '> \n'
   '────────────────────────────────────────\n'
   'Press ctrl+o to expand   auto · Gemini 4 Neon · high\n'
  )
  self.assertEqual(agy_screen(spinner_running), ('RUNNING', 'Working', False))

  idle_with_quoted_spinner = (
   '  ⣷ Generating...\n'
   '────────────────────────────────────────\n'
   '> \n'
   '────────────────────────────────────────\n'
   '? for shortcuts   auto · Gemini 4 Neon · high\n'
  )
  self.assertEqual(agy_screen(idle_with_quoted_spinner), ('IDLE', 'Waiting for next task', False))

  with tempfile.TemporaryDirectory() as directory:
   root = Path(directory)
   brain = root / '.gemini/antigravity-cli/brain/a6913bdd-8c2a-4e35-b098-357b4d52dc86/.system_generated/logs'
   brain.mkdir(parents=True)
   transcript = brain / 'transcript.jsonl'
   transcript.write_text(json.dumps({
    'step_index': 0, 'type': 'USER_INPUT',
    'content': '<USER_REQUEST>\n支援 agy\n</USER_REQUEST>',
   }) + '\n')
   with patch.object(a, 'STATE', root / 'inbox'), closing(a.db()) as con:
    live = {('%28', '100'): {'path': '/proj/tmux-attn'}}
    with patch('codex_observer.tmux', return_value=approval), \
         patch('codex_observer.agy_transcript_for_pid', return_value=str(transcript)):
     observe_agy(con, 'sock', live, table)
     row = dict(con.execute('SELECT * FROM panes WHERE pane=?', ('%28',)).fetchone())
     self.assertEqual((row['agent'], row['state'], row['reason']), ('agy', 'WAIT', 'Approval dialog visible'))
     self.assertEqual(row['transcript_path'], str(transcript))
     self.assertEqual((row['hint_model'], row['hint_effort']), ('Claude Opus 4.6', 'high'))

 def test_agy_console_new_clears_preview_on_conversation_switch_and_welcome_screen(self):
  import subprocess
  table = {100: (1, 'zsh'), 200: (100, 'agy')}
  welcome = (
   '  ▀▀▀▀▀▀  Antigravity CLI v2.0.0\n'
   '  ▄▄▄▄▄▄  Gemini 4 Neon (high)\n'
   '  ▀▀▀▀▀▀  ~/proj/tmux-attn\n'
   '────────────────────────────────────────\n'
   '> Type your message or @path/to/file\n'
   '────────────────────────────────────────\n'
   '? for shortcuts   auto · Gemini 4 Neon · high\n'
  )
  finished = (
   '  ▀▀▀▀▀▀  Antigravity CLI v2.0.0\n'
   '  ▄▄▄▄▄▄  Gemini 4 Neon (high)\n'
   '✦ Done!\n'
   '────────────────────────────────────────\n'
   '> Type your message or @path/to/file\n'
   '────────────────────────────────────────\n'
   '? for shortcuts   auto · Gemini 4 Neon · high\n'
  )
  self.assertTrue(agy_welcome_screen(welcome))
  self.assertFalse(agy_welcome_screen(finished))

  with tempfile.TemporaryDirectory() as directory:
   root = Path(directory)
   base = root / '.gemini/antigravity-cli'
   old_conv = '11111111-1111-1111-1111-111111111111'
   new_conv = '22222222-2222-2222-2222-222222222222'
   old_t = base / 'brain' / old_conv / '.system_generated/logs/transcript.jsonl'
   old_t.parent.mkdir(parents=True)
   old_t.write_text(json.dumps({
    'step_index': 0, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\nold task\n</USER_REQUEST>',
   }) + '\n' + json.dumps({
    'step_index': 1, 'type': 'PLANNER_RESPONSE', 'content': 'old answer',
   }) + '\n')
   new_lock = base / 'presence' / f'{new_conv}.lock'
   new_lock.parent.mkdir(parents=True)
   new_lock.write_text('')
   new_t = base / 'brain' / new_conv / '.system_generated/logs/transcript.jsonl'
   # New lock file discovers the pending transcript path even before transcript.jsonl is written.
   with patch('codex_observer.sys.platform', 'darwin'), patch(
       'codex_observer.subprocess.run',
       return_value=subprocess.CompletedProcess([], 0, f'p200\nn{new_lock}\n', ''),
   ):
    self.assertEqual(agy_transcript_for_pid(200), str(new_t))

   with patch.object(a, 'STATE', root / 'inbox'), closing(a.db()) as con:
    live = {('%28', '100'): {'pane': '%28', 'pid': '100', 'session': 'work', 'window': 'agy',
                             'window_id': '@1', 'path': '/proj/tmux-attn', 'command': 'agy'}}
    # 1. Conversation switch (old -> new pending transcript) clears stale preview and unread state.
    a.record(con, 'sock', '%28', '100', 'agy', 'IDLE', 'Response finished; review needed', True)
    a.remember_preview(con, 'sock', '%28', '100', user='old task', agent='old answer', transcript_path=str(old_t))
    with patch('codex_observer.tmux', return_value=finished), \
         patch('codex_observer.agy_transcript_for_pid', return_value=str(old_t)):
     observe_agy(con, 'sock', live, table)
     self.assertEqual(a.agents_payload(con, 'sock', live)['agents'][0]['preview']['agent'], 'old answer')
    with patch('codex_observer.tmux', return_value=welcome), \
         patch('codex_observer.agy_transcript_for_pid', return_value=str(new_t)):
     observe_agy(con, 'sock', live, table)
     row = dict(con.execute('SELECT * FROM panes WHERE pane=?', ('%28',)).fetchone())
     self.assertEqual((row['state'], row['needs_review'], row['transcript_path']), ('IDLE', 0, str(new_t)))
     self.assertEqual(a.agents_payload(con, 'sock', live)['agents'][0]['preview'], {'users': [], 'agent': ''})

    # 2. Empty welcome screen clears stale preview even if agy hasn't opened a new lock yet.
    a.record(con, 'sock', '%28', '100', 'agy', 'IDLE', 'Response finished; review needed', True)
    a.remember_preview(con, 'sock', '%28', '100', user='old task', agent='old answer', transcript_path=str(old_t))
    with patch('codex_observer.tmux', return_value=welcome), \
         patch('codex_observer.agy_transcript_for_pid', return_value=''):
     observe_agy(con, 'sock', live, table)
     row = dict(con.execute('SELECT * FROM panes WHERE pane=?', ('%28',)).fetchone())
     self.assertEqual((row['state'], row['needs_review'], row['reset_path']), ('IDLE', 0, str(old_t)))
     self.assertEqual(a.agents_payload(con, 'sock', live)['agents'][0]['preview'], {'users': [], 'agent': ''})


if __name__=='__main__':unittest.main(verbosity=2)

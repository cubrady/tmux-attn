import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.request import Request, urlopen

import attention as a
from test_http_support import domain_web_handler


class SmartProjectMaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.good = self.root / 'good-proj'
        self.good.mkdir()
        self.gone = self.root / 'gone-proj'
        self.gone.mkdir()
        self.pinned_gone = self.root / 'pinned-gone'
        self.pinned_gone.mkdir()
        self.discovery = {
            'agents': [{'id': 'codex', 'label': 'Codex', 'available': True, 'executable': '/fake/bin/codex'},
                       {'id': 'claude', 'label': 'Claude Code', 'available': True, 'executable': '/fake/bin/claude'}],
            'path': '/fake/bin:/usr/bin',
        }
        self.sessions = [{'id': '$1', 'name': 'main', 'attached': 1, 'windows': 1}]
        for mock in (
            patch.object(a, 'STATE', self.root / 'state'),
            patch.object(a, 'user_home', return_value=self.root),
            patch.object(a, 'local_host_name', return_value='local'),
            patch.object(a, 'work_discovery', return_value=self.discovery),
            patch.object(a, 'work_sessions', return_value=self.sessions),
            patch.object(a, 'work_launch_history', return_value=[]),
            patch.object(a, 'accept_trust_prompt'),
            patch.object(a, 'db', return_value=io.StringIO()),
            patch.object(a, 'agents_payload', return_value={'agents': []}),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def test_inaccessible_pinned_and_unpinned_projects_are_completely_hidden_without_rescanning(self):
        with a.closing(a.work_db()) as con, con:
            con.execute('INSERT INTO projects(path,agent,last_used,pinned) VALUES(?,?,100,0)',
                        (str(self.good), 'codex'))
            con.execute('INSERT INTO projects(path,agent,last_used,pinned) VALUES(?,?,200,0)',
                        (str(self.gone), 'codex'))
            con.execute('INSERT INTO projects(path,agent,last_used,pinned) VALUES(?,?,300,1)',
                        (str(self.pinned_gone), 'claude'))
        self.gone.rmdir()
        self.pinned_gone.rmdir()

        code, first = a.work_options()
        self.assertEqual(code, 200)
        self.assertEqual([p['path'] for p in first['projects']], [str(self.good)])

        # Subsequent open within TTL must do zero filesystem probes!
        with patch.object(a, 'probe_project_access', wraps=a.probe_project_access) as probe:
            code, second = a.work_options()
            self.assertEqual(code, 200)
            self.assertEqual([p['path'] for p in second['projects']], [str(self.good)])
            probe.assert_not_called()

        # Pinned inaccessible project is retained in DB (hidden, not deleted) so it can self-heal later.
        with a.closing(a.work_db()) as con:
            row = con.execute("""SELECT h.status, p.pinned FROM projects p
                JOIN project_health h ON h.path = p.path WHERE p.path=?""", (str(self.pinned_gone),)).fetchone()
            self.assertEqual((row['status'], row['pinned']), ('missing', 1))

        # Re-creating the folder + observing live activity revives it immediately without deleting pin.
        self.pinned_gone.mkdir()
        a.remember_work_projects([{'path': str(self.pinned_gone), 'agent': 'claude', 'updated': 500}])
        code, revived = a.work_options()
        self.assertEqual(code, 200)
        self.assertEqual([p['path'] for p in revived['projects']], [str(self.pinned_gone), str(self.good)])
        self.assertTrue(revived['projects'][0]['pinned'])

    def test_fail_fast_demotion_hides_deleted_project_on_launch_error(self):
        a.remember_work_projects([{'path': str(self.gone), 'agent': 'codex', 'updated': 100}])
        self.gone.rmdir()
        code, body = a.dispatch_work_start({
            'path': str(self.gone), 'agent': 'codex', 'request_id': 'req-failfast-123', 'session': '$1',
        })
        self.assertEqual(code, 400)
        self.assertFalse(body['ok'])
        # Even though checked_at is fresh, failure demoted it immediately so it's hidden now.
        _, opts = a.work_options()
        self.assertEqual(opts['projects'], [])

    def test_mount_prefix_short_circuits_and_preserves_unmounted_projects(self):
        self.assertEqual(a.project_mount_prefix('/Volumes/vms/proj/alpha'), '/Volumes/vms')
        self.assertEqual(a.project_mount_prefix('/mnt/nas/work/beta'), '/mnt/nas')
        self.assertEqual(a.project_mount_prefix('/Users/dev/proj'), '')

        missing_vol = '/Volumes/nonexistent-test-vol-99999'
        p1 = f'{missing_vol}/proj/one'
        p2 = f'{missing_vol}/proj/two'
        with a.closing(a.work_db()) as con, con:
            con.execute('INSERT INTO projects(path,agent,last_used,pinned) VALUES(?,?,100,0)', (p1, 'codex'))
            con.execute('INSERT INTO projects(path,agent,last_used,pinned) VALUES(?,?,200,0)', (p2, 'claude'))

        stat_calls = []
        real_stat = os.stat

        def spy_stat(target, *args, **kwargs):
            stat_calls.append(str(target))
            return real_stat(target, *args, **kwargs)

        with a.closing(a.work_db()) as con:
            with patch.object(os, 'stat', side_effect=spy_stat):
                a.reconcile_work_projects(con, unchecked_only=True, now=1000.0)
            rows = {r['path']: dict(r) for r in con.execute('SELECT * FROM project_health')}
        # Only the mount root was statted once — neither child path was statted!
        self.assertEqual([p for p in stat_calls if p.startswith('/Volumes/')], [missing_vol])
        self.assertEqual(rows[p1]['status'], 'unmounted')
        self.assertEqual(rows[p2]['status'], 'unmounted')
        self.assertEqual(rows[p1]['first_missing_at'], 0.0)

    def test_old_missing_unpinned_projects_are_pruned_while_pinned_stay_hidden(self):
        old_time = 1000.0
        now = old_time + a.PROJECT_PRUNE_AGE + 60.0
        self.gone.rmdir()
        self.pinned_gone.rmdir()
        with a.closing(a.work_db()) as con, con:
            con.execute('INSERT INTO projects(path,agent,last_used,pinned) VALUES(?,?,10,0)', (str(self.gone), 'codex'))
            con.execute('INSERT INTO projects(path,agent,last_used,pinned) VALUES(?,?,20,1)', (str(self.pinned_gone), 'claude'))
            con.execute("""INSERT INTO project_health(path,status,checked_at,miss_count,first_missing_at)
                VALUES(?,'missing',?,3,?)""", (str(self.gone), old_time, old_time))
            con.execute("""INSERT INTO project_health(path,status,checked_at,miss_count,first_missing_at)
                VALUES(?,'missing',?,3,?)""", (str(self.pinned_gone), old_time, old_time))
            a.reconcile_work_projects(con, unchecked_only=False, now=now)
            remaining = {
                r['path']: r['status']
                for r in con.execute("""SELECT p.path, h.status FROM projects p
                    LEFT JOIN project_health h ON h.path = p.path""")
            }
        self.assertNotIn(str(self.gone), remaining)
        self.assertEqual(remaining[str(self.pinned_gone)], 'missing')

    def test_work_launch_history_caches_by_file_mtime_and_size(self):
        # Stop the setUp patch on work_launch_history so we test the real caching function.
        self.doCleanups()
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir).resolve()
            hist = home / '.zsh_history'
            hist.write_text(': 100:0;codex --model gpt-5\n')
            with patch.object(a, 'work_history_text', wraps=a.work_history_text) as reader:
                first = a.work_launch_history(home)
                calls_after_first = reader.call_count
                self.assertGreater(calls_after_first, 0)
                second = a.work_launch_history(home)
                self.assertEqual(reader.call_count, calls_after_first)
                self.assertEqual(first, second)
                hist.write_text(': 100:0;codex --model gpt-5\n: 200:0;claude --effort high\n')
                third = a.work_launch_history(home)
                self.assertGreater(reader.call_count, calls_after_first)
                self.assertEqual(len(third), 2)


class ModelCatalogAndLaunchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.project = self.root / 'my-repo'
        self.project.mkdir()
        self.discovery = {
            'agents': [
                {'id': 'codex', 'label': 'Codex', 'available': True, 'executable': '/fake/bin/codex'},
                {'id': 'claude', 'label': 'Claude Code', 'available': True, 'executable': '/fake/bin/claude'},
                {'id': 'pi', 'label': 'Pi', 'available': True, 'executable': '/fake/bin/pi'},
                {'id': 'agy', 'label': 'Antigravity', 'available': True, 'executable': '/fake/bin/agy'},
                {'id': 'grok', 'label': 'Grok CLI', 'available': True, 'executable': '/fake/bin/grok'},
            ],
            'path': '/fake/bin:/usr/bin',
        }
        self.sessions = [{'id': '$1', 'name': 'main', 'attached': 1, 'windows': 1}]
        for mock in (
            patch.object(a, 'STATE', self.root / 'state'),
            patch.object(a, 'user_home', return_value=self.root),
            patch.object(a, 'codex_home', return_value=self.root / '.codex'),
            patch.object(a, 'local_host_name', return_value='local'),
            patch.object(a, 'work_discovery', return_value=self.discovery),
            patch.object(a, 'work_sessions', return_value=self.sessions),
            patch.object(a, 'accept_trust_prompt'),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def test_three_tier_model_catalog_reads_local_files_and_recent_prefs(self):
        (self.root / '.codex').mkdir()
        (self.root / '.codex' / 'config.toml').write_text('model = "gpt-6-luna"\nmodel_reasoning_effort = "high"\n')
        (self.root / '.codex' / 'models_cache.json').write_text(json.dumps({
            'models': [
                {'slug': 'gpt-6-luna', 'display_name': 'GPT-6 Luna',
                 'supported_reasoning_levels': [{'effort': 'low'}, {'effort': 'high'}, {'effort': 'max'}]},
                {'slug': 'gpt-5.6-terra', 'display_name': 'GPT-5.6 Terra',
                 'supported_reasoning_levels': [{'effort': 'high'}, {'effort': 'ultra'}]},
            ]
        }))
        (self.root / '.claude').mkdir()
        (self.root / '.claude' / 'settings.json').write_text(json.dumps({'model': 'opus', 'effortLevel': 'xhigh'}))
        (self.root / '.pi' / 'agent').mkdir(parents=True)
        (self.root / '.pi' / 'agent' / 'settings.json').write_text(json.dumps({
            'defaultProvider': 'nocory', 'defaultModel': 'claude-sonnet-5-5', 'defaultThinkingLevel': 'medium',
        }))
        (self.root / '.pi' / 'agent' / 'models.json').write_text(json.dumps({
            'providers': {'nocory': {'models': [
                {'id': 'claude-sonnet-5-5', 'name': 'Sonnet 5.5', 'reasoning': True},
                {'id': 'fast-nonthink', 'name': 'Fast Plain', 'reasoning': False},
            ]}}
        }))

        catalog = a.work_model_catalog(self.discovery, observed_agents=[
            {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'max', 'updated': 500},
        ])
        self.assertEqual(catalog['codex']['default_model'], 'gpt-6-luna')
        self.assertEqual(catalog['codex']['default_effort'], 'high')
        terra = next(m for m in catalog['codex']['models'] if m['id'] == 'gpt-5.6-terra')
        self.assertEqual(terra['efforts'], ['high', 'ultra'])
        self.assertTrue(catalog['codex']['hot_switch'])

        self.assertEqual(catalog['claude']['default_model'], 'opus')
        self.assertEqual(catalog['claude']['default_effort'], 'xhigh')
        recent_claude = next(m for m in catalog['claude']['models'] if m['id'] == 'claude-opus-5-5')
        self.assertTrue(recent_claude['recent'])

        plain_pi = next(m for m in catalog['pi']['models'] if m['id'] == 'nocory/fast-nonthink')
        self.assertEqual(plain_pi['efforts'], [])

    def test_agy_variant_grouping_and_launch_arg_merging_strips_conflicts(self):
        fake_proc = Mock(
            returncode=0,
            stdout=('gemini-4-neon-high\tGemini 4 Neon (High)\n'
                    'gemini-4-neon-xhigh\tGemini 4 Neon (Extra High)\n'
                    'gemini-4-neon-medium\tGemini 4 Neon (Medium)\n'),
        )
        with patch.object(a.subprocess, 'run', return_value=fake_proc):
            grouped = a._introspect_agy_models('/fake/bin/agy')
        self.assertEqual(len(grouped), 1)
        self.assertEqual(grouped[0]['id'], 'gemini-4-neon')
        self.assertEqual(grouped[0]['label'], 'Gemini 4 Neon')
        self.assertEqual(grouped[0]['efforts'], ['medium', 'high', 'xhigh'])
        self.assertEqual(grouped[0]['variants']['xhigh'], 'gemini-4-neon-xhigh')

        # Merging overrides replaces conflicting model & effort flags cleanly.
        merged_claude = a.merge_work_launch_args(
            'claude', ['--dangerously-skip-permissions', '--model', 'sonnet', '--effort=low'],
            model='opus', effort='xhigh',
        )
        self.assertEqual(merged_claude, ['--dangerously-skip-permissions', '--model', 'opus', '--effort', 'xhigh'])

        merged_codex = a.merge_work_launch_args(
            'codex', ['--sandbox', 'workspace-write', '-m', 'old', '-c', 'model_reasoning_effort=low'],
            model='gpt-5.6-luna', effort='high',
        )
        self.assertEqual(merged_codex, ['--sandbox', 'workspace-write', '-m', 'gpt-5.6-luna', '-c', 'model_reasoning_effort=high'])

        merged_agy = a.merge_work_launch_args(
            'agy', ['--dangerously-skip-permissions'],
            model='gemini-4-neon', effort='xhigh',
            catalog_entry={'models': grouped},
        )
        self.assertEqual(merged_agy, ['--dangerously-skip-permissions', '--model', 'gemini-4-neon-xhigh'])

    def test_work_start_injects_model_effort_and_saves_per_project_agent_prefs(self):
        with patch.object(a, 'tmux', side_effect=['', '@7\t%42\t987']) as tmux:
            code, res = a.dispatch_work_start({
                'path': str(self.project), 'agent': 'claude', 'session': '$1',
                'request_id': 'req-model-claude-1', 'model': 'opus', 'effort': 'xhigh',
            })
            self.assertEqual(code, 200, res)
            self.assertEqual(res['model'], 'opus')
            self.assertEqual(res['effort'], 'xhigh')
            args = tmux.call_args.args
            self.assertEqual(args[-5:], ('/fake/bin/claude', '--model', 'opus', '--effort', 'xhigh'))

        # Starting a different agent on the same project saves its own independent preference.
        with patch.object(a, 'tmux', side_effect=['', '@8\t%43\t988']) as tmux:
            code, res = a.dispatch_work_start({
                'path': str(self.project), 'agent': 'codex', 'session': '$1',
                'request_id': 'req-model-codex-1', 'model': 'gpt-5.6-luna', 'effort': 'high',
            })
            self.assertEqual(code, 200, res)
            args = tmux.call_args.args
            self.assertEqual(args[-5:], ('/fake/bin/codex', '-m', 'gpt-5.6-luna', '-c', 'model_reasoning_effort=high'))

        with patch.object(a, 'db', return_value=io.StringIO()), \
             patch.object(a, 'agents_payload', return_value={'agents': []}):
            _, opts = a.work_options()
        prefs = opts['project_prefs'][str(self.project)]
        self.assertEqual(prefs['claude'], {'model': 'opus', 'effort': 'xhigh'})
        self.assertEqual(prefs['codex'], {'model': 'gpt-5.6-luna', 'effort': 'high'})

        # Reject invalid model / effort strings.
        self.assertEqual(a.dispatch_work_start({
            'path': str(self.project), 'agent': 'claude', 'session': '$1',
            'request_id': 'req-bad-model-1', 'model': 'opus; touch /tmp/pwn',
        })[0], 400)
        self.assertEqual(a.dispatch_work_start({
            'path': str(self.project), 'agent': 'claude', 'session': '$1',
            'request_id': 'req-bad-effort-1', 'effort': 'super-turbo',
        })[0], 400)


class HotSwitchModelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.project = self.root / 'repo'
        self.project.mkdir()
        for mock in (
            patch.object(a, 'STATE', self.root / 'state'),
            patch.object(a, 'local_host_name', return_value='local'),
            patch.object(a, 'resolve_socket', return_value='/tmp/test.sock'),
            patch.object(a.time, 'sleep', return_value=None),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def _seed_pane(self, agent='claude', state='IDLE', model=''):
        with a.closing(a.db()) as con, con:
            con.execute("""INSERT INTO panes(socket,pane,pid,agent,state,reason,updated,needs_review,hint_model,hint_effort,hint_model_at)
                VALUES('/tmp/test.sock','%9','555',?,?,'Ready',100,0,?,'',0)""", (agent, state, model))

    def test_build_hot_switch_commands_for_all_supported_agents(self):
        self.assertEqual(a.build_hot_switch_commands('claude', model='sonnet', effort='high')[0],
                         ['/model sonnet', '/effort high'])
        self.assertEqual(a.build_hot_switch_commands('pi', model='nocory/claude-sonnet-5-5', effort='max')[0],
                         ['/model nocory/claude-sonnet-5-5', '/thinking max'])
        self.assertEqual(a.build_hot_switch_commands('codex', model='gpt-5.6-luna', effort='high')[0],
                         ['/model gpt-5.6-luna --reasoning=high'])
        self.assertEqual(a.build_hot_switch_commands('codex', effort='low', current_model='gpt-6-luna')[0],
                         ['/model gpt-6-luna --reasoning=low'])
        self.assertEqual(a.build_hot_switch_commands('agy', model='gemini-4-neon', effort='xhigh', catalog_entry={
            'models': [{'id': 'gemini-4-neon', 'variants': {'xhigh': 'gemini-4-neon-xhigh'}}]
        })[0], ['/model gemini-4-neon-xhigh'])
        self.assertTrue(a.build_hot_switch_commands('opencode', model='foo')[3])

    def test_dispatch_switch_model_enforces_state_locks_and_updates_live_hints(self):
        live = {'pane': '%9', 'pid': '555', 'command': 'claude', 'path': str(self.project)}

        # Running pane is rejected.
        self._seed_pane('claude', 'RUNNING')
        with patch.object(a, 'live_pane_meta', return_value=live), patch.object(a, 'send_to_pane') as send:
            code, body = a.dispatch_switch_model({'pane': '%9', 'pid': '555', 'agent': 'claude', 'model': 'opus'})
            self.assertEqual(code, 409)
            self.assertIn('執行中', body['error'])
            send.assert_not_called()

        # WAIT (approval/question) pane is rejected.
        with a.closing(a.db()) as con, con:
            con.execute("UPDATE panes SET state='WAIT' WHERE pane='%9'")
        with patch.object(a, 'live_pane_meta', return_value=live), patch.object(a, 'send_to_pane') as send:
            code, body = a.dispatch_switch_model({'pane': '%9', 'pid': '555', 'agent': 'claude', 'model': 'opus'})
            self.assertEqual(code, 409)
            self.assertIn('等待確認', body['error'])
            send.assert_not_called()

        # IDLE pane succeeds, sends slash commands, updates pane_model() hint & project_agent_prefs!
        with a.closing(a.db()) as con, con:
            con.execute("UPDATE panes SET state='IDLE' WHERE pane='%9'")
        with patch.object(a, 'live_pane_meta', return_value=live), \
             patch.object(a, 'send_to_pane', return_value=None) as send, \
             patch.object(a, 'tmux', side_effect=['❯ ', 'Set model to Opus and effort to high']):
            code, body = a.dispatch_switch_model({
                'pane': '%9', 'pid': '555', 'agent': 'claude', 'model': 'opus', 'effort': 'high',
            })
            self.assertEqual(code, 200, body)
            self.assertEqual(body['commands'], ['/model opus', '/effort high'])
            self.assertEqual([c.args[2] for c in send.call_args_list], ['/model opus', '/effort high'])

        with a.closing(a.db()) as con:
            row = dict(con.execute("SELECT * FROM panes WHERE pane='%9'").fetchone())
            self.assertEqual(a.pane_model(con, row), ('opus', 'high'))
        with a.closing(a.work_db()) as con:
            prefs = a.load_project_agent_prefs(con)
            self.assertEqual(prefs[str(self.project)]['claude'], {'model': 'opus', 'effort': 'high'})

    def test_dispatch_switch_model_cancels_accidental_picker_and_reports_error(self):
        live = {'pane': '%9', 'pid': '555', 'command': 'pi', 'path': str(self.project)}
        self._seed_pane('pi', 'IDLE')
        with patch.object(a, 'live_pane_meta', return_value=live), \
             patch.object(a, 'send_to_pane', return_value=None), \
             patch.object(a, 'tmux', side_effect=['before', 'Enter to select · Escape/Ctrl+C to cancel', '']) as tmux_mock:
            code, body = a.dispatch_switch_model({'pane': '%9', 'pid': '555', 'agent': 'pi', 'model': 'ambiguous'})
            self.assertEqual(code, 409)
            self.assertIn('互動選單', body['error'])
            # Verify Escape was sent to dismiss picker.
            self.assertEqual(tmux_mock.call_args_list[-1].args[:4], ('send-keys', '-t', '%9', 'Escape'))

    def test_http_work_models_and_switch_model_routes_forward_to_peers(self):
        class Quiet(domain_web_handler(app=a, fleet_only=True)):
            def log_message(self, *_args):
                pass

        server = a.ThreadingHTTPServer(('127.0.0.1', 0), Quiet)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f'http://127.0.0.1:{server.server_port}'
        with patch.object(a, 'work_peer_request', return_value=(200, {'ok': True, 'catalog': {'claude': {}}})) as peer:
            with urlopen(base + '/api/work-models?host=peer&refresh=1') as response:
                self.assertEqual(json.load(response)['catalog'], {'claude': {}})
            peer.assert_called_once_with('peer', '/api/work-models?refresh=1')
        with patch.object(a, 'work_peer_request', return_value=(200, {'ok': True, 'model': 'opus', 'effort': 'high'})) as peer:
            req = Request(
                base + '/api/switch-model',
                data=json.dumps({'host': 'peer', 'pane': '%1', 'pid': '42', 'agent': 'claude', 'model': 'opus', 'effort': 'high'}).encode(),
                headers={'Content-Type': 'application/json'},
            )
            with urlopen(req) as response:
                self.assertEqual(json.load(response)['model'], 'opus')
            self.assertEqual(peer.call_args.args[:2], ('peer', '/api/switch-model'))


if __name__ == '__main__':
    unittest.main()

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import attention
from web_security import WebSecurity


class QuickRepliesUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / 'state'
        self.orig_state = attention.STATE
        attention.STATE = self.state

    def tearDown(self):
        attention.STATE = self.orig_state
        self.tmp.cleanup()

    def test_sanitize_learnable_phrase_filters_noise_and_secrets(self):
        self.assertEqual(attention.sanitize_learnable_phrase('  繼續  '), '繼續')
        self.assertEqual(attention.sanitize_learnable_phrase('跑測試\n修到過'), '跑測試\n修到過')
        # Too short / too long / >2 lines
        self.assertIsNone(attention.sanitize_learnable_phrase('a'))
        self.assertIsNone(attention.sanitize_learnable_phrase('x' * 101))
        self.assertIsNone(attention.sanitize_learnable_phrase('line1\nline2\nline3'))
        # Code block, pure URL, secrets, long opaque tokens
        self.assertIsNone(attention.sanitize_learnable_phrase('```py\nprint(1)\n```'))
        self.assertIsNone(attention.sanitize_learnable_phrase('https://example.com/some/path'))
        self.assertIsNone(attention.sanitize_learnable_phrase('use sk-proj-abc1234567890xyz'))
        self.assertIsNone(attention.sanitize_learnable_phrase('password=mysecretvalue'))
        self.assertIsNone(attention.sanitize_learnable_phrase('Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9'))
        self.assertIsNone(attention.sanitize_learnable_phrase('a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6q7r8'))

    def test_record_frecency_threshold_pin_and_hide_persistence(self):
        now = 1_765_000_000
        # Seen once -> below threshold (count >= 2)
        self.assertTrue(attention.record_sent_phrase('繼續', now=now))
        self.assertEqual(attention.read_quick_replies(now=now)['learned'], [])

        # Seen twice -> appears in learned
        self.assertTrue(attention.record_sent_phrase('  繼續  ', now=now + 60))
        learned = attention.read_quick_replies(now=now + 60)['learned']
        self.assertEqual(len(learned), 1)
        self.assertEqual(learned[0]['text'], '繼續')
        self.assertEqual(learned[0]['count'], 2)

        # Older high-count vs recent phrase frecency ranking
        for i in range(4):
            attention.record_sent_phrase('old phrase', now=now - 60 * 86400 + i)
        for i in range(3):
            attention.record_sent_phrase('recent phrase', now=now + 120 + i)
        ranked = [row['text'] for row in attention.read_quick_replies(now=now + 130)['learned']]
        self.assertEqual(ranked[0], 'recent phrase')
        self.assertIn('繼續', ranked)
        self.assertIn('old phrase', ranked)

        # Pinning a learned phrase promotes it and removes it from learned suggestions
        code, body = attention.dispatch_quick_replies({
            'action': 'pin_learned',
            'norm': 'recent phrase',
            'auto_send': True,
            'agent': 'claude',
        }, now=now + 200)
        self.assertEqual(code, 200)
        self.assertEqual(len(body['pinned']), 1)
        self.assertEqual(body['pinned'][0]['text'], 'recent phrase')
        self.assertTrue(body['pinned'][0]['auto_send'])
        self.assertEqual(body['pinned'][0]['agent'], 'claude')
        self.assertNotIn('recent phrase', [row['text'] for row in body['learned']])

        # Hiding a learned phrase stays hidden even if user sends it again
        code, body = attention.dispatch_quick_replies({'action': 'hide_learned', 'norm': '繼續'}, now=now + 210)
        self.assertEqual(code, 200)
        self.assertEqual(body['hidden_count'], 1)
        self.assertNotIn('繼續', [row['text'] for row in body['learned']])
        attention.record_sent_phrase('繼續', now=now + 220)
        self.assertNotIn('繼續', [row['text'] for row in attention.read_quick_replies(now=now + 230)['learned']])

        # Unhide restores it
        code, body = attention.dispatch_quick_replies({'action': 'unhide_all'}, now=now + 240)
        self.assertEqual(code, 200)
        self.assertEqual(body['hidden_count'], 0)
        self.assertIn('繼續', [row['text'] for row in body['learned']])

    def test_save_edit_reorder_delete_and_import_idempotency(self):
        now = 1_765_000_000
        code, b1 = attention.dispatch_quick_replies({
            'action': 'save', 'text': '先跑測試', 'label': '跑測試', 'auto_send': False, 'agent': '',
        }, now=now)
        self.assertEqual(code, 200)
        id1 = b1['saved_id']

        code, b2 = attention.dispatch_quick_replies({
            'action': 'save', 'text': '/compact', 'label': '/compact', 'auto_send': True, 'agent': 'claude',
        }, now=now + 1)
        self.assertEqual(code, 200)
        id2 = b2['saved_id']

        # Reorder swaps id2 before id1
        code, br = attention.dispatch_quick_replies({'action': 'reorder', 'ids': [id2, id1]}, now=now + 2)
        self.assertEqual(code, 200)
        self.assertEqual([row['id'] for row in br['pinned']], [id2, id1])

        # Edit updates existing id
        code, be = attention.dispatch_quick_replies({
            'action': 'save', 'id': id1, 'text': '跑全部測試並修到過', 'label': '全測', 'auto_send': True, 'agent': 'codex',
        }, now=now + 3)
        self.assertEqual(code, 200)
        edited = next(row for row in be['pinned'] if row['id'] == id1)
        self.assertEqual(edited['text'], '跑全部測試並修到過')
        self.assertEqual(edited['agent'], 'codex')
        self.assertTrue(edited['auto_send'])

        # Delete removes id2
        code, bd = attention.dispatch_quick_replies({'action': 'delete', 'id': id2}, now=now + 4)
        self.assertEqual(code, 200)
        self.assertEqual([row['id'] for row in bd['pinned']], [id1])

        # Idempotent transcript import
        transcript = Path(self.tmp.name) / 'claude-session.jsonl'
        lines = [
            json.dumps({'type': 'user', 'message': {'role': 'user', 'content': '幫我看一下 diff'}}),
            json.dumps({'type': 'user', 'message': {'role': 'user', 'content': '幫我看一下 diff'}}),
            json.dumps({'type': 'user', 'message': {'role': 'user', 'content': '幫我看一下 diff'}}),
            json.dumps({'type': 'user', 'message': {'role': 'user', 'content': 'only once phrase'}}),
            json.dumps({'type': 'user', 'message': {'role': 'user', 'content': 'sk-secret-token-1234567890'}}),
        ]
        transcript.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        stats1 = attention.import_quick_reply_history(now=now + 10, transcript_files=[(transcript, 'claude', now + 5)])
        self.assertEqual(stats1['scanned_files'], 1)
        self.assertEqual(stats1['imported'], 1)
        learned1 = attention.read_quick_replies(now=now + 10)['learned']
        self.assertEqual(len(learned1), 1)
        self.assertEqual(learned1[0]['text'], '幫我看一下 diff')
        self.assertEqual(learned1[0]['count'], 3)

        # Importing a second time does not double-count
        attention.import_quick_reply_history(now=now + 20, transcript_files=[(transcript, 'claude', now + 5)])
        learned2 = attention.read_quick_replies(now=now + 20)['learned']
        self.assertEqual(learned2[0]['count'], 3)


class QuickRepliesHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / 'state'
        self.orig_state = attention.STATE
        attention.STATE = self.state
        self.key_file = Path(self.tmp.name) / 'auth.key'
        self.security = WebSecurity(self.key_file, bind='127.0.0.1', port=0)
        handler = attention.make_web_handler(bind='127.0.0.1', port=0, security=self.security)
        self.server = attention.BoundedHTTPServer(('127.0.0.1', 0), handler)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        attention.STATE = self.orig_state
        self.tmp.cleanup()

    def _req(self, path, payload=None, *, auth=True):
        headers = {'Accept': 'application/json'}
        if auth:
            headers['Authorization'] = f'Bearer {self.security.token}'
        data = None
        method = 'GET'
        if payload is not None:
            method = 'POST'
            data = json.dumps(payload).encode()
            headers['Content-Type'] = 'application/json'
        req = Request(f'http://127.0.0.1:{self.port}{path}', data=data, headers=headers, method=method)
        with urlopen(req, timeout=5) as res:
            return res.status, json.loads(res.read().decode())

    def test_http_endpoints_require_auth_and_learn_from_send(self):
        with self.assertRaises(HTTPError) as ctx:
            self._req('/api/quick-replies', auth=False)
        self.assertEqual(ctx.exception.code, 401)
        ctx.exception.close()

        code, body = self._req('/api/quick-replies')
        self.assertEqual(code, 200)
        self.assertEqual(body['pinned'], [])
        self.assertEqual(body['learned'], [])

        code, body = self._req('/api/quick-replies', {
            'action': 'save', 'text': '繼續執行', 'label': '繼續', 'auto_send': True, 'agent': '',
        })
        self.assertEqual(code, 200)
        self.assertEqual(len(body['pinned']), 1)

        # Two successful /api/send calls learn the phrase automatically via the real dispatch_send path
        with mock.patch.object(attention, 'send_to_pane', return_value=None), \
             mock.patch.object(attention, 'pause_retry_for_manual_input', return_value=None):
            for _ in range(2):
                code, res = self._req('/api/send', {'pane': '%1', 'pid': '1', 'text': '檢查一下 log', 'submit': True, 'images': []})
                self.assertEqual(code, 200)
                self.assertTrue(res['ok'])

        code, body = self._req('/api/quick-replies')
        self.assertEqual(code, 200)
        self.assertEqual([row['text'] for row in body['learned']], ['檢查一下 log'])
        self.assertEqual(body['learned'][0]['count'], 2)


if __name__ == '__main__':
    unittest.main()

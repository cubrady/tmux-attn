"""Web sends with pasted images or files show those attachments on the matching message in the history."""
import importlib.util
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch


spec = importlib.util.spec_from_file_location('attention_sent_attachment_tests', Path(__file__).with_name('attention.py'))
a = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a)

IMAGE = {'id': 'a' * 32 + '.png', 'name': 'shot.png', 'kind': 'image'}
PDF = {'id': 'b' * 32 + '.pdf', 'name': 'report.pdf', 'kind': 'file'}


NOW = int(time.time())


class MatchTests(unittest.TestCase):
    def test_exact_text_and_placeholder_for_image_only_sends(self):
        records = [{'text': '看這張', 'items': [IMAGE]}, {'text': '', 'items': [PDF]}]
        matched = a.match_sent_attachments(['看這張', a.ATTACHMENT_ONLY_TEXT], records)
        self.assertEqual(matched, [[IMAGE], [PDF]])

    def test_agent_may_append_text_and_clipped_messages_still_match(self):
        long_text = '第一段說明很長' * 30 + '\n第二段'
        clipped = a.clip_preview(long_text, 60)
        records = [{'text': 'hello', 'items': [IMAGE]}, {'text': long_text, 'items': [PDF]}]
        self.assertEqual(a.match_sent_attachments(['hello /path/to/shot.png'], records), [[IMAGE]])
        self.assertEqual(a.match_sent_attachments([clipped], records), [[PDF]])

    def test_each_send_is_used_once_newest_first(self):
        records = [{'text': '繼續', 'items': [PDF]}, {'text': '繼續', 'items': [IMAGE]}]
        self.assertEqual(a.match_sent_attachments(['繼續', '繼續'], records), [[IMAGE], [PDF]])

    def test_unrelated_or_text_only_messages_get_nothing(self):
        records = [{'text': 'other', 'items': [IMAGE]}]
        self.assertEqual(a.match_sent_attachments(['hello', a.ATTACHMENT_ONLY_TEXT], records), [[], []])
        self.assertEqual(a.match_sent_attachments(['hello'], []), [[]])


class ParserTests(unittest.TestCase):
    def test_image_only_user_turns_keep_a_placeholder(self):
        codex = json.dumps({'type': 'response_item', 'payload': {
            'type': 'message', 'role': 'user', 'content': [{'type': 'input_image', 'image_url': 'data:x'}]}})
        claude = json.dumps({'type': 'user', 'message': {'role': 'user', 'content': [
            {'type': 'image', 'source': {'type': 'base64', 'data': 'x'}}]}})
        self.assertEqual(a._parse_codex_lines([codex])[0], [a.ATTACHMENT_ONLY_TEXT])
        self.assertEqual(a._parse_claude_lines([claude])[0], [a.ATTACHMENT_ONLY_TEXT])

    def test_text_and_tool_result_images_are_unchanged(self):
        with_text = json.dumps({'type': 'user', 'message': {'role': 'user', 'content': [
            {'type': 'text', 'text': '看這張'}, {'type': 'image', 'source': {}}]}})
        tool_result = json.dumps({'type': 'user', 'message': {'role': 'user', 'content': [
            {'type': 'tool_result', 'content': [{'type': 'image', 'source': {}}]}]}})
        self.assertEqual(a._parse_claude_lines([with_text])[0], ['看這張'])
        self.assertEqual(a._parse_claude_lines([tool_result])[0], [])


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        state = patch.object(a, 'STATE', Path(self.temp.name))
        state.start()
        self.addCleanup(state.stop)

    def test_items_take_names_from_the_client_and_fall_back_to_ids(self):
        items = a.sent_attachment_items([IMAGE['id']], [PDF['id']], [IMAGE])
        self.assertEqual(items, [IMAGE, {'id': PDF['id'], 'name': PDF['id'], 'kind': 'file'}])

    def test_preview_gets_attachments_aligned_with_users(self):
        a.record_sent_attachments('%1', '123', '看這張', [IMAGE], now=NOW - 10)
        a.record_sent_attachments('%1', '123', '', [PDF], now=NOW - 9)
        preview = {'users': ['older', '看這張', a.ATTACHMENT_ONLY_TEXT], 'agent': 'ok'}
        result = a.preview_with_sent_attachments(preview, '%1', '123')
        self.assertEqual(result['attachments'], [[], [IMAGE], [PDF]])
        self.assertEqual(result['users'], ['older', '看這張', a.ATTACHMENT_ONLY_TEXT])

    def test_other_panes_and_pids_do_not_leak(self):
        a.record_sent_attachments('%1', '123', 'hi', [IMAGE], now=NOW - 10)
        self.assertEqual(a.preview_with_sent_attachments({'users': ['hi']}, '%2', '123')['attachments'], [[]])
        self.assertEqual(a.preview_with_sent_attachments({'users': ['hi']}, '%1', '999')['attachments'], [[]])

    def test_expired_records_are_dropped_and_each_pane_is_capped(self):
        a.record_sent_attachments('%1', '123', 'old', [IMAGE], now=NOW - a.UPLOAD_TTL_SECONDS - 5)
        later = NOW
        a.record_sent_attachments('%1', '123', 'new', [PDF], now=later)
        self.assertEqual([r['text'] for r in a.sent_attachment_records('%1', '123', now=later)], ['new'])
        for index in range(a.SENT_ATTACHMENTS_PER_PANE + 5):
            a.record_sent_attachments('%1', '123', f'm{index}', [PDF], now=later + index)
        self.assertEqual(len(a.sent_attachment_records('%1', '123', now=later + 100)), a.SENT_ATTACHMENTS_PER_PANE)

    def test_send_records_attachments_and_text_only_sends_do_not(self):
        base = {'pane': '%1', 'pid': '123', 'text': '請看', 'images': [IMAGE['id']],
                'attachments': [IMAGE]}
        with patch.object(a, 'send_to_pane', return_value=None), \
             patch.object(a, 'local_host_name', return_value='home'), \
             patch.object(a, 'pause_retry_for_manual_input', return_value=None):
            self.assertEqual(a.dispatch_send(base)[0], 200)
            self.assertEqual(a.dispatch_send({'pane': '%1', 'pid': '123', 'text': 'plain'})[0], 200)
        records = a.sent_attachment_records('%1', '123')
        self.assertEqual(records, [{'text': '請看', 'items': [IMAGE]}])

    def test_failed_send_records_nothing(self):
        with patch.object(a, 'send_to_pane', return_value='pane not found or pid mismatch'), \
             patch.object(a, 'local_host_name', return_value='home'), \
             patch.object(a, 'pause_retry_for_manual_input', return_value=None):
            code, _ = a.dispatch_send({'pane': '%1', 'pid': '123', 'text': 'x', 'images': [IMAGE['id']],
                                       'attachments': [IMAGE]})
        self.assertEqual(code, 409)
        self.assertEqual(a.sent_attachment_records('%1', '123'), [])


if __name__ == '__main__':
    unittest.main()

"""Upload shrinking: cross-session dedupe (probe), raw binary transport, peer relay fallback."""
import base64
import hashlib
import http.client
import json
import os
import tempfile
import threading
import time
import unittest
import zipfile
import io
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import attention as a
from test_http_support import domain_web_handler
from http.cookies import SimpleCookie
from web_security import COOKIE_NAME, WebSecurity

PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 24
LIVE = {('%1', '123'): {'pane': '%1', 'pid': '123', 'session': 'work', 'window': 'one', 'window_id': '@1', 'path': '/proj'}}
SHA = lambda data: hashlib.sha256(data).hexdigest()


class StateCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.previous = a.STATE
        a.STATE = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(setattr, a, 'STATE', self.previous)


class FakeResp:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return json.dumps(self.payload).encode()


class AliasTests(StateCase):
    def store(self, data=PNG, filename=''):
        upload_id, error = a.store_upload(data, filename)
        self.assertIsNone(error)
        return upload_id

    def test_recorded_digest_resolves_to_the_stored_upload(self):
        upload_id = self.store()
        a.record_upload_aliases(upload_id, SHA(PNG), [SHA(b'original-bytes')])
        for digest in (SHA(PNG), SHA(b'original-bytes')):
            self.assertEqual(a.find_upload_by_digest(digest, 'image'),
                             {'id': upload_id, 'bytes': len(PNG), 'sha256': SHA(PNG)})

    def test_kind_must_match_how_the_upload_was_stored(self):
        upload_id = self.store()
        a.record_upload_aliases(upload_id, SHA(PNG), [])
        self.assertIsNone(a.find_upload_by_digest(SHA(PNG), 'file'))

    def test_unknown_malformed_or_deleted_digests_miss_and_dangling_aliases_are_dropped(self):
        upload_id = self.store()
        a.record_upload_aliases(upload_id, SHA(PNG), [])
        for bad in ('', 'xyz', 'A' * 64, None, 7, SHA(b'never stored')):
            self.assertIsNone(a.find_upload_by_digest(bad, 'image'), bad)
        a.upload_path(upload_id).unlink()
        self.assertIsNone(a.find_upload_by_digest(SHA(PNG), 'image'))
        self.assertEqual(list(a.upload_alias_dir().iterdir()), [])

    def test_hit_refreshes_the_ttl_so_a_reused_upload_is_not_pruned_next(self):
        upload_id = self.store()
        a.record_upload_aliases(upload_id, SHA(PNG), [])
        old = time.time() - 6 * 86400
        os.utime(a.upload_path(upload_id), (old, old))
        a.find_upload_by_digest(SHA(PNG), 'image')
        self.assertGreater(a.upload_path(upload_id).stat().st_mtime, time.time() - 60)

    def test_zip_whose_extracted_folder_was_pruned_is_not_reused(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w') as archive:
            archive.writestr('a.txt', 'hello')
        data = buffer.getvalue()
        upload_id = self.store(data, 'bundle.zip')
        a.record_upload_aliases(upload_id, SHA(data), [])
        self.assertIsNotNone(a.find_upload_by_digest(SHA(data), 'file'))
        import shutil
        shutil.rmtree(a.extracted_folder(upload_id))
        self.assertIsNone(a.find_upload_by_digest(SHA(data), 'file'))

    def test_prune_uploads_removes_aliases_of_pruned_files(self):
        upload_id = self.store()
        a.record_upload_aliases(upload_id, SHA(PNG), [])
        old = time.time() - 30 * 86400
        os.utime(a.upload_path(upload_id), (old, old))
        a.prune_uploads()
        self.assertEqual(list(a.upload_alias_dir().iterdir()), [])

    def test_malformed_digests_are_never_written_as_alias_files(self):
        upload_id = self.store()
        a.record_upload_aliases(upload_id, SHA(PNG), ['../../etc/passwd', 'g' * 64, '', None])
        self.assertEqual([p.name for p in a.upload_alias_dir().iterdir()], [SHA(PNG)])


class DispatchTests(StateCase):
    def setUp(self):
        super().setUp()
        for patcher in (patch.object(a, 'live_panes', return_value=LIVE), patch.object(a, 'local_host_name', return_value='home'),
                        patch.object(a, 'load_peers', return_value=[])):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_upload_records_its_own_digest_and_the_claimed_raw_digest(self):
        raw_digest = SHA(b'what the phone had before transcoding')
        code, body = a.dispatch_upload({'pane': '%1', 'pid': '123', 'data': base64.b64encode(PNG).decode(),
                                        'raw_sha256': raw_digest})
        self.assertEqual(code, 200)
        for digest in (SHA(PNG), raw_digest):
            self.assertEqual(a.find_upload_by_digest(digest, 'image')['id'], body['id'])

    def test_upload_rejects_a_malformed_raw_digest(self):
        code, body = a.dispatch_upload({'pane': '%1', 'pid': '123', 'data': base64.b64encode(PNG).decode(), 'raw_sha256': 'nope'})
        self.assertEqual((code, body['error']), (400, 'invalid raw_sha256'))

    def test_probe_reports_hit_and_miss_without_needing_a_live_pane(self):
        upload_id, _ = a.store_upload(PNG)
        a.record_upload_aliases(upload_id, SHA(PNG), [])
        code, body = a.dispatch_upload_probe({'sha256': SHA(PNG), 'kind': 'image'})
        self.assertEqual((code, body), (200, {'ok': True, 'found': True, 'id': upload_id, 'bytes': len(PNG), 'sha256': SHA(PNG)}))
        self.assertEqual(a.dispatch_upload_probe({'sha256': SHA(b'x'), 'kind': 'image'}), (200, {'ok': True, 'found': False}))
        for bad in ({'sha256': 'zz', 'kind': 'image'}, {'sha256': SHA(PNG), 'kind': 'video'}, {'kind': 'image'}, 'x'):
            self.assertEqual(a.dispatch_upload_probe(bad)[0], 400, bad)

    def test_probe_for_a_peer_host_is_relayed_and_an_outdated_peer_just_misses(self):
        peer = {'name': 'lab', 'url': 'http://lab:7788'}
        hit = {'ok': True, 'found': True, 'id': 'f' * 32 + '.png', 'bytes': 9, 'sha256': SHA(b'z'), 'junk': 'dropped'}
        with patch.object(a, 'load_peers', return_value=[peer]), patch.object(a, 'peer_urlopen', return_value=FakeResp(hit)) as opened:
            code, body = a.dispatch_upload_probe({'host': 'lab', 'sha256': SHA(b'z'), 'kind': 'image'})
            self.assertEqual(opened.call_args.args[0].full_url, 'http://lab:7788/api/upload/probe')
            self.assertEqual(json.loads(opened.call_args.args[0].data), {'sha256': SHA(b'z'), 'kind': 'image'})
        self.assertEqual((code, body), (200, {'ok': True, 'found': True, 'id': 'f' * 32 + '.png', 'bytes': 9, 'sha256': SHA(b'z')}))
        gone = HTTPError('http://lab', 404, 'nf', Message(), None)
        with patch.object(a, 'load_peers', return_value=[peer]), patch.object(a, 'peer_urlopen', side_effect=gone):
            self.assertEqual(a.dispatch_upload_probe({'host': 'lab', 'sha256': SHA(b'z'), 'kind': 'image'}), (200, {'ok': True, 'found': False}))
        with patch.object(a, 'load_peers', return_value=[peer]), patch.object(a, 'peer_urlopen', side_effect=OSError('down')):
            self.assertEqual(a.dispatch_upload_probe({'host': 'lab', 'sha256': SHA(b'z'), 'kind': 'image'}), (200, {'ok': True, 'found': False}))
        self.assertEqual(a.dispatch_upload_probe({'host': 'nowhere', 'sha256': SHA(b'z'), 'kind': 'image'}), (200, {'ok': True, 'found': False}))

    def test_raw_upload_stores_bytes_exactly_and_matches_the_json_reply_shape(self):
        code, body = a.dispatch_upload_raw({'pane': '%1', 'pid': '123', 'raw_sha256': SHA(b'orig')}, PNG)
        self.assertEqual(code, 200)
        self.assertEqual(a.upload_path(body['id']).read_bytes(), PNG)
        self.assertEqual((body['bytes'], body['sha256'], body['host']), (len(PNG), SHA(PNG), 'home'))
        self.assertEqual(a.find_upload_by_digest(SHA(b'orig'), 'image')['id'], body['id'])

    def test_raw_upload_validates_pane_size_type_and_filename(self):
        self.assertEqual(a.dispatch_upload_raw({'pane': '%1', 'pid': '123'}, b'')[0], 400)
        self.assertEqual(a.dispatch_upload_raw({'pane': '%1'}, PNG)[0], 400)
        self.assertEqual(a.dispatch_upload_raw({'pane': '%1', 'pid': '999'}, PNG)[0], 409)
        self.assertEqual(a.dispatch_upload_raw({'pane': '%1', 'pid': '123', 'filename': 'x' * 300}, PNG)[0], 400)
        self.assertEqual(a.dispatch_upload_raw({'pane': '%1', 'pid': '123', 'raw_sha256': 'bad'}, PNG)[0], 400)
        code, body = a.dispatch_upload_raw({'pane': '%1', 'pid': '123'}, b'MZ-not-an-image')
        self.assertEqual((code, body['error']), (400, 'unsupported image type'))
        with patch.object(a, 'MAX_UPLOAD_BYTES', 8):
            self.assertEqual(a.dispatch_upload_raw({'pane': '%1', 'pid': '123'}, PNG)[0], 413)

    def test_raw_upload_accepts_a_document_filename(self):
        code, body = a.dispatch_upload_raw({'pane': '%1', 'pid': '123', 'filename': 'notes.txt'}, b'hello\n')
        self.assertEqual(code, 200)
        self.assertTrue(body['id'].endswith('.txt'))

    def test_raw_upload_for_a_peer_host_relays_the_bytes_unencoded(self):
        peer = {'name': 'lab', 'url': 'http://lab:7788'}
        with patch.object(a, 'load_peers', return_value=[peer]), \
             patch.object(a, 'peer_urlopen', return_value=FakeResp({'ok': True, 'id': 'f' * 32 + '.png', 'bytes': len(PNG)})) as opened:
            code, body = a.dispatch_upload_raw({'host': 'lab', 'pane': '%9', 'pid': '9', 'filename': 'a b.txt', 'raw_sha256': SHA(b'o')}, PNG)
        self.assertEqual((code, body['id']), (200, 'f' * 32 + '.png'))
        request = opened.call_args.args[0]
        self.assertTrue(request.full_url.startswith('http://lab:7788/api/upload-bin?'))
        self.assertNotIn('host=', request.full_url)
        self.assertIn('filename=a+b.txt', request.full_url)
        self.assertEqual(request.data, PNG)
        self.assertEqual(request.get_header('Content-type'), 'application/octet-stream')
        self.assertGreaterEqual(opened.call_args.kwargs['timeout'], 15)

    def test_raw_upload_falls_back_to_json_base64_when_the_peer_predates_the_raw_route(self):
        peer = {'name': 'lab', 'url': 'http://lab:7788'}
        for status in (404, 415):
            calls = []

            def opener(request, timeout=0, _status=status):
                calls.append(request)
                if len(calls) == 1:
                    raise HTTPError(request.full_url, _status, 'old', Message(), None)
                return FakeResp({'ok': True, 'id': 'e' * 32 + '.png'})

            with patch.object(a, 'load_peers', return_value=[peer]), patch.object(a, 'peer_urlopen', side_effect=opener):
                code, body = a.dispatch_upload_raw({'host': 'lab', 'pane': '%9', 'pid': '9', 'raw_sha256': SHA(b'o')}, PNG)
            self.assertEqual((code, body['id']), (200, 'e' * 32 + '.png'), status)
            self.assertEqual(calls[1].full_url, 'http://lab:7788/api/upload')
            sent = json.loads(calls[1].data)
            self.assertEqual(base64.b64decode(sent['data']), PNG)
            self.assertEqual(sent['raw_sha256'], SHA(b'o'))


class HttpTests(StateCase):
    def serve(self):
        handler = domain_web_handler(app=a)

        class Quiet(handler):
            def log_message(self, format, *args):
                pass

        server = a.ThreadingHTTPServer(('127.0.0.1', 0), Quiet)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def post(self, port, path, body, content_type='application/octet-stream', length=None):
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=3)
        conn.putrequest('POST', path)
        conn.putheader('Content-Type', content_type)
        conn.putheader('Content-Length', str(len(body) if length is None else length))
        conn.endheaders(body)
        response = conn.getresponse()
        return response.status, json.loads(response.read() or b'{}')

    def test_raw_upload_then_probe_over_real_http(self):
        port = self.serve()
        with patch.object(a, 'live_panes', return_value=LIVE), patch.object(a, 'load_peers', return_value=[]):
            status, body = self.post(port, f'/api/upload-bin?pane=%251&pid=123&raw_sha256={SHA(b"orig")}', PNG)
            self.assertEqual(status, 200, body)
            self.assertEqual(a.upload_path(body['id']).read_bytes(), PNG)
            status, found = self.post(port, '/api/upload/probe',
                                      json.dumps({'sha256': SHA(b'orig'), 'kind': 'image'}).encode(), 'application/json')
            self.assertEqual((status, found['found'], found['id']), (200, True, body['id']))

    def test_raw_upload_size_limit_is_enforced_from_content_length_before_reading(self):
        port = self.serve()
        with patch.object(a, 'MAX_UPLOAD_BYTES', 16), patch.object(a, 'live_panes', return_value=LIVE):
            self.assertEqual(self.post(port, '/api/upload-bin?pane=%251&pid=123', b'', length=17)[0], 413)
            self.assertEqual(self.post(port, '/api/upload-bin?pane=%251&pid=123', b'')[0], 400)

    def test_raw_upload_query_cannot_smuggle_a_peer_only_flag(self):
        port = self.serve()
        with patch.object(a, 'live_panes', return_value={}), patch.object(a, 'load_peers', return_value=[]):
            status, body = self.post(port, '/api/upload-bin?pane=%251&pid=1&_local_only=1', PNG)
            self.assertEqual(status, 409)


class VendorAssetTests(StateCase):
    """The lazily loaded video converter is served from web/icons/vendor, a directory every updater deploys."""

    def setUp(self):
        super().setUp()
        self.root = Path(self.tmp.name) / 'checkout'
        (self.root / 'web/icons/vendor').mkdir(parents=True)
        (self.root / 'web/index.html').write_text('<html></html>')
        self.body = b'export const x = 1;' * 200
        (self.root / 'web/icons/vendor/lib-1.0.min.js').write_bytes(self.body)
        (self.root / 'web/icons/vendor/notes.txt').write_text('nope')
        patcher = patch.object(a, 'ROOT', self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def serve(self):
        handler = domain_web_handler(app=a)

        class Quiet(handler):
            def log_message(self, format, *args):
                pass

        server = a.ThreadingHTTPServer(('127.0.0.1', 0), Quiet)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def get(self, port, path, **headers):
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=3)
        conn.request('GET', path, headers=headers)
        response = conn.getresponse()
        return response.status, dict(response.getheaders()), response.read()

    def test_vendor_script_is_served_as_javascript_revalidated_and_gzipped(self):
        port = self.serve()
        status, headers, body = self.get(port, '/icons/vendor/lib-1.0.min.js')
        self.assertEqual((status, body), (200, self.body))
        self.assertEqual(headers['Content-Type'], 'text/javascript; charset=utf-8')
        self.assertEqual(headers['Cache-Control'], 'private, no-cache')
        self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
        status, headers, body = self.get(port, '/icons/vendor/lib-1.0.min.js', **{'Accept-Encoding': 'gzip'})
        self.assertEqual(headers['Content-Encoding'], 'gzip')
        import gzip
        self.assertEqual(gzip.decompress(body), self.body)
        self.assertLess(len(body), len(self.body))
        status, _headers, body = self.get(port, '/icons/vendor/lib-1.0.min.js', **{'If-None-Match': headers['ETag'], 'Accept-Encoding': 'gzip'})
        self.assertEqual((status, body), (304, b''))

    def test_only_plain_js_names_inside_the_vendor_folder_resolve(self):
        port = self.serve()
        for path in ('/icons/vendor/notes.txt', '/icons/vendor/missing.js', '/icons/vendor/../index.html',
                     '/icons/vendor/%2e%2e/index.html', '/icons/vendor/sub/lib-1.0.min.js', '/icons/vendor/', '/icons/vendor/.js',
                     '/icons/vendor/LIB-1.0.min.JS'):
            self.assertEqual(self.get(port, path)[0], 404, path)


class SecurityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.security = WebSecurity(Path(self.tmp.name) / 'config/auth.key')
        self.host = '127.0.0.1:7788'

    def browser(self, media_type='application/octet-stream', **extra):
        return {'Host': self.host, 'Origin': 'http://' + self.host, 'Content-Type': media_type,
                'X-Tmux-Attn-Request': '1', **extra}

    def logged_in(self, media_type='application/octet-stream'):
        _status, _body, result = self.security.login(self.security.token, self.browser('application/json'))
        cookie = SimpleCookie(result['Set-Cookie'])
        return self.browser(media_type, Cookie=f'{COOKIE_NAME}={cookie[COOKIE_NAME].value}')

    def test_raw_media_type_is_allowed_only_on_the_raw_upload_route(self):
        headers = self.logged_in()
        self.assertIsNone(self.security.authorize('POST', '/api/upload-bin', headers))
        for path in ('/api/send', '/api/upload', '/api/upload/probe', '/api/kill'):
            self.assertEqual(self.security.authorize('POST', path, headers)[0], 415, path)

    def test_peers_can_use_the_raw_route_with_a_bearer_token(self):
        headers = {'Host': self.host, 'Content-Type': 'application/octet-stream', 'Authorization': 'Bearer ' + self.security.token}
        self.assertIsNone(self.security.authorize('POST', '/api/upload-bin', headers))
        self.assertEqual(self.security.authorize('POST', '/api/send', headers)[0], 415)

    def test_raw_upload_needs_authentication_origin_and_the_custom_header(self):
        self.assertEqual(self.security.authorize('POST', '/api/upload-bin', self.browser())[0], 401)
        good = self.logged_in()
        for remove, expected in (('Origin', 403), ('X-Tmux-Attn-Request', 403), ('Content-Type', 415)):
            headers = {k: v for k, v in good.items() if k != remove}
            self.assertEqual(self.security.authorize('POST', '/api/upload-bin', headers)[0], expected, remove)
        for origin in ('null', 'https://attacker.example'):
            self.assertEqual(self.security.authorize('POST', '/api/upload-bin', {**good, 'Origin': origin})[0], 403, origin)

    def test_form_style_media_types_stay_rejected_on_the_raw_route(self):
        for media_type in ('text/plain', 'multipart/form-data', 'application/x-www-form-urlencoded', 'application/json'):
            self.assertEqual(self.security.authorize('POST', '/api/upload-bin', self.logged_in(media_type))[0], 415, media_type)


if __name__ == '__main__':
    unittest.main()

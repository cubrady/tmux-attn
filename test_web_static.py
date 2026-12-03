"""The dashboard page is compressed and revalidated, never re-sent unchanged; the API stays uncached."""
import gzip
import http.client
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import attention as a
from web_security import WebSecurity


class NoFeeds:
    @staticmethod
    def status():
        return {}

    @staticmethod
    def invalidate(_host=''):
        pass


class WebStaticTests(unittest.TestCase):
    PAGE = ('<!doctype html><title>dash</title>' + '<p>tmux attention card</p>' * 400).encode()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.index = self.root / 'index.html'
        self.index.write_bytes(self.PAGE)
        self.security = WebSecurity(self.root / 'auth.key')
        with patch.object(a, 'web_index_path', return_value=self.index):
            base = a.make_web_handler(security=self.security, snapshots=NoFeeds())

        class Quiet(base):
            def log_message(self, *_args):
                pass

        self.server = a.BoundedHTTPServer(('127.0.0.1', 0), Quiet, max_workers=4)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.close)

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def get(self, path='/', headers=None, authenticated=True):
        merged = {'Authorization': 'Bearer ' + self.security.token} if authenticated else {}
        merged.update(headers or {})
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        try:
            conn.request('GET', path, headers=merged)
            response = conn.getresponse()
            return response.status, response.getheaders(), response.read()
        finally:
            conn.close()

    @staticmethod
    def header(headers, name):
        values = [value for key, value in headers if key.lower() == name.lower()]
        return values[0] if values else None

    def test_gzip_is_served_when_the_client_accepts_it(self):
        status, headers, body = self.get(headers={'Accept-Encoding': 'gzip, br'})
        self.assertEqual(status, 200)
        self.assertEqual(self.header(headers, 'Content-Encoding'), 'gzip')
        self.assertIn('Accept-Encoding', self.header(headers, 'Vary'))
        self.assertEqual(self.header(headers, 'Content-Length'), str(len(body)))
        self.assertEqual(gzip.decompress(body), self.PAGE)
        self.assertLess(len(body), len(self.PAGE) // 4)

    def test_identity_is_served_without_gzip_or_when_gzip_is_refused(self):
        for accept in (None, 'identity', 'gzip;q=0', 'br'):
            with self.subTest(accept=accept):
                status, headers, body = self.get(headers={'Accept-Encoding': accept} if accept else {})
                self.assertEqual(status, 200)
                self.assertIsNone(self.header(headers, 'Content-Encoding'))
                self.assertEqual(body, self.PAGE)
                self.assertIn('Accept-Encoding', self.header(headers, 'Vary'))

    def test_page_is_revalidated_not_stored_and_api_is_never_cached(self):
        _status, headers, _body = self.get()
        cache = self.header(headers, 'Cache-Control')
        self.assertIn('no-cache', cache)
        self.assertNotIn('no-store', cache)
        self.assertRegex(self.header(headers, 'ETag'), r'^"[0-9a-f]{16,}(-gzip)?"$')
        status, api_headers, _ = self.get('/api/auth')
        self.assertEqual(status, 200)
        self.assertEqual(self.header(api_headers, 'Cache-Control'), 'no-store')

    def test_matching_etag_gets_304_without_a_body(self):
        for accept in ({}, {'Accept-Encoding': 'gzip'}):
            with self.subTest(accept=accept):
                _status, headers, _body = self.get(headers=accept)
                etag = self.header(headers, 'ETag')
                for presented in (etag, f'W/{etag}', f'"other", {etag}', '*'):
                    status, again, body = self.get(headers={**accept, 'If-None-Match': presented})
                    self.assertEqual((status, body), (304, b''), presented)
                    self.assertEqual(self.header(again, 'ETag'), etag)
                    self.assertIn('no-cache', self.header(again, 'Cache-Control'))

    def test_etag_of_the_other_encoding_does_not_match(self):
        _s, plain_headers, _ = self.get()
        _s, gzip_headers, _ = self.get(headers={'Accept-Encoding': 'gzip'})
        plain_etag, gzip_etag = (self.header(h, 'ETag') for h in (plain_headers, gzip_headers))
        self.assertNotEqual(plain_etag, gzip_etag)
        status, _h, body = self.get(headers={'Accept-Encoding': 'gzip', 'If-None-Match': plain_etag})
        self.assertEqual(status, 200)
        self.assertEqual(gzip.decompress(body), self.PAGE)

    def test_edited_page_is_served_without_restarting_the_server(self):
        # `tmux-attn update` replaces web/index.html in place and leaves the web service running.
        _s, headers, _ = self.get()
        old_etag = self.header(headers, 'ETag')
        newer = self.PAGE + b'<p>new card</p>'
        self.index.write_bytes(newer)
        os.utime(self.index, ns=(1, self.index.stat().st_mtime_ns + 5_000_000_000))
        status, headers, body = self.get(headers={'If-None-Match': old_etag})
        self.assertEqual((status, body), (200, newer))
        self.assertNotEqual(self.header(headers, 'ETag'), old_etag)

    def test_unauthenticated_visitor_gets_the_login_page_never_a_304(self):
        _s, headers, _ = self.get()
        etag = self.header(headers, 'ETag')
        status, login_headers, body = self.get(headers={'If-None-Match': etag}, authenticated=False)
        self.assertEqual(status, 200)
        self.assertNotEqual(body, self.PAGE)
        self.assertIn(b'<form id="login"', body)
        self.assertEqual(self.header(login_headers, 'Cache-Control'), 'no-store')
        self.assertIsNone(self.header(login_headers, 'ETag'))


if __name__ == '__main__':
    unittest.main()

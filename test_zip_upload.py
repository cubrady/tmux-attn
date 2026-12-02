"""A zip attachment is unpacked safely into a temporary folder and the agent is told to read it."""
import base64
import importlib.util
import io
import os
import stat
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch


spec = importlib.util.spec_from_file_location('attention_zip_tests', Path(__file__).with_name('attention.py'))
a = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a)


def make_zip(entries, symlinks=()):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
        for name, target in symlinks:
            info = zipfile.ZipInfo(name)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, target)
    return buf.getvalue()


class ZipUploadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.previous_state = a.STATE
        a.STATE = Path(self.tmp.name) / 'state'
        self.outside = Path(self.tmp.name) / 'outside'

    def tearDown(self):
        a.STATE = self.previous_state
        self.tmp.cleanup()

    def upload(self, data):
        file_id, error = a.store_upload(data, 'bundle.zip')
        self.assertIsNone(error)
        return file_id

    def tree(self, folder):
        return sorted(str(p.relative_to(folder)) for p in folder.rglob('*') if p.is_file())

    def test_extracts_nested_files_into_a_private_folder(self):
        file_id = self.upload(make_zip({'a.txt': 'hello', 'src/b.py': 'print(1)', 'src/deep/c.md': '# c'}))
        folder = a.extracted_folder(file_id)
        self.assertEqual(folder.parent, a.STATE / 'unzipped')
        self.assertEqual(self.tree(folder), ['a.txt', 'src/b.py', 'src/deep/c.md'])
        self.assertEqual((folder / 'a.txt').read_text(), 'hello')
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((folder / 'a.txt').stat().st_mode), 0o600)
        self.assertTrue(a.upload_path(file_id).is_file(), 'the original zip is kept')

    def test_refuses_paths_that_escape_the_folder(self):
        data = make_zip({'../evil.txt': 'x', '/abs.txt': 'x', 'a/../../up.txt': 'x', '..\\win.txt': 'x',
                         'C:/drive.txt': 'x', 'ok.txt': 'fine'})
        folder = a.extracted_folder(self.upload(data))
        self.assertEqual(self.tree(folder), ['ok.txt'])
        self.assertFalse((folder.parent / 'evil.txt').exists())
        self.assertFalse((folder.parent.parent / 'evil.txt').exists())

    def test_skips_symlinks_and_mac_junk(self):
        self.outside.mkdir()
        (self.outside / 'secret').write_text('s')
        data = make_zip({'ok.txt': 'x', '__MACOSX/._ok.txt': 'x', 'dir/.DS_Store': 'x'},
                        symlinks=[('link', str(self.outside / 'secret')), ('dirlink', str(self.outside))])
        folder = a.extracted_folder(self.upload(data))
        self.assertEqual(self.tree(folder), ['ok.txt'])
        self.assertFalse((folder / 'link').exists() or (folder / 'link').is_symlink())

    def test_size_is_counted_as_written_not_as_declared(self):
        with patch.object(a, 'EXTRACT_MAX_BYTES', 1000):
            file_id = self.upload(make_zip({'big.txt': 'a' * 5000}))
        self.assertIsNone(a.extracted_folder(file_id))
        self.assertEqual(list((a.STATE / 'unzipped').iterdir()), [], 'no partial folder is left behind')
        self.assertTrue(a.upload_path(file_id).is_file(), 'the zip is still attached as a plain file')

    def test_too_many_entries_and_empty_archives_are_not_extracted(self):
        with patch.object(a, 'EXTRACT_MAX_ENTRIES', 3):
            self.assertIsNone(a.extracted_folder(self.upload(make_zip({f'{i}.txt': 'x' for i in range(4)}))))
        self.assertIsNone(a.extracted_folder(self.upload(b'PK\x05\x06' + bytes(18))))

    def test_corrupt_zip_body_falls_back_to_the_plain_file(self):
        good = make_zip({'a.txt': 'x' * 100})
        file_id = self.upload(good[:-30] + b'\x00' * 30)
        self.assertIsNone(a.extracted_folder(file_id))

    def test_non_utf8_names_from_windows_archives_are_recovered(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as archive:
            archive.writestr('XXXX.txt', 'x')
        # Windows tools store the name as raw GBK bytes without the UTF-8 flag.
        raw = buf.getvalue().replace(b'XXXX.txt', '報告'.encode('gbk') + b'.txt')
        folder = a.extracted_folder(self.upload(raw))
        self.assertEqual(self.tree(folder), ['報告.txt'])

    def test_other_extensions_are_not_extracted(self):
        file_id, _ = a.store_upload(b'%PDF-1.4\n', 'doc.pdf')
        self.assertIsNone(a.extracted_folder(file_id))
        self.assertFalse((a.STATE / 'unzipped').exists())

    def test_extracted_folder_rejects_untrusted_ids(self):
        for bad in ('../x.zip', 'a' * 32 + '.txt', '', None, 'a' * 32 + '.zip/../..'):
            self.assertIsNone(a.extracted_folder(bad))

    def test_send_pastes_a_read_this_folder_note_instead_of_the_zip_path(self):
        file_id = self.upload(make_zip({'a.txt': 'hello', 'b/c.txt': 'world'}))
        folder = a.extracted_folder(file_id)
        pasted = []
        with patch.object(a, 'live_pane_meta', return_value={'pane': '%1'}), \
             patch.object(a, 'tmux', return_value='123'), \
             patch.object(a, 'paste_to_pane', side_effect=lambda pane, content, sock=None: pasted.append(content)):
            self.assertIsNone(a.send_to_pane('%1', '123', 'please review', submit=False, files=[file_id]))
        self.assertEqual(pasted[0], 'please review')
        self.assertIn(str(folder), pasted[1])
        self.assertIn('2 files', pasted[1])
        self.assertNotIn(str(a.upload_path(file_id)), pasted[1])
        self.assertNotIn('a.txt', pasted[1], 'archive entry names are not echoed into the prompt')

    def test_send_falls_back_to_the_zip_path_when_nothing_was_extracted(self):
        file_id = self.upload(b'PK\x05\x06' + bytes(18))
        pasted = []
        with patch.object(a, 'live_pane_meta', return_value={'pane': '%1'}), \
             patch.object(a, 'tmux', return_value='123'), \
             patch.object(a, 'paste_to_pane', side_effect=lambda pane, content, sock=None: pasted.append(content)):
            self.assertIsNone(a.send_to_pane('%1', '123', '', submit=False, files=[file_id]))
        self.assertEqual(pasted, [str(a.upload_path(file_id))])

    def test_upload_endpoint_reports_the_extracted_file_count(self):
        data = base64.b64encode(make_zip({'a.txt': 'x', 'b.txt': 'y'})).decode()
        with patch.object(a, 'live_pane_meta', return_value={'pane': '%1'}), \
             patch.object(a, 'local_host_name', return_value='home'):
            code, body = a.dispatch_upload({'pane': '%1', 'pid': '123', 'data': data, 'filename': 'x.zip'})
        self.assertEqual((code, body['ok'], body['extracted']), (200, True, 2))
        self.assertEqual(a.peer_upload_reply(body)['extracted'], 2)
        self.assertNotIn('extracted', a.peer_upload_reply({'ok': True, 'id': body['id']}))

    def test_extracted_folder_goes_away_with_its_zip(self):
        file_id = self.upload(make_zip({'a.txt': 'x'}))
        folder = a.extracted_folder(file_id)
        a.upload_path(file_id).unlink()
        a.prune_extracted()
        self.assertFalse(folder.exists())

    def test_oldest_folders_are_pruned_past_the_total_cap(self):
        first = self.upload(make_zip({'a.txt': 'x' * 600}))
        os.utime(a.extracted_folder(first), (time.time() - 100,) * 2)
        with patch.object(a, 'EXTRACT_MAX_TOTAL_BYTES', 1000):
            second = self.upload(make_zip({'b.txt': 'y' * 600}))
        self.assertIsNone(a.extracted_folder(first))
        self.assertIsNotNone(a.extracted_folder(second))


if __name__ == '__main__':
    unittest.main()

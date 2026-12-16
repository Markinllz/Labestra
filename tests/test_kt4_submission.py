import stat
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile, ZipInfo
from labestra.kt4.submission import extract_checked


class SubmissionArchiveTests(unittest.TestCase):
    def test_archive_traversal_is_rejected_before_any_file_is_written(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            with ZipFile(root / 'bad.zip', 'w') as archive:
                archive.writestr('valid.txt', 'ok')
                archive.writestr('../outside.txt', 'bad')
            with self.assertRaisesRegex(ValueError, 'Unsafe archive path'):
                extract_checked(root / 'bad.zip', root / 'out')
            self.assertFalse((root / 'out').exists())
            self.assertFalse((root / 'outside.txt').exists())

    def test_symlinks_are_rejected(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            item = ZipInfo('link')
            item.create_system = 3
            item.external_attr = (stat.S_IFLNK | 0o777) << 16
            with ZipFile(root / 'bad.zip', 'w') as archive:
                archive.writestr(item, '/tmp/outside')
            with self.assertRaisesRegex(ValueError, 'Archive links'):
                extract_checked(root / 'bad.zip', root / 'out')

    def test_regular_nested_artifacts_are_extracted_byte_identically(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            body = b'{"usage": 12}\n'
            with ZipFile(root / 'ok.zip', 'w') as archive:
                archive.writestr('session/result.json', body)
            extract_checked(root / 'ok.zip', root / 'out')
            self.assertEqual((root / 'out/session/result.json').read_bytes(), body)

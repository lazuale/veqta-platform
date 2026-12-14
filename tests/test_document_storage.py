import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase

from documents.storage import publish_staged_file, stage_upload, storage_roots


class DocumentStorageTests(SimpleTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.archive = root / "archive"
        self.staging = root / "staging"
        self.archive.mkdir()
        self.staging.mkdir()
        (self.archive / "Общие").mkdir()

    def test_complete_original_and_collision(self):
        first = stage_upload(self.staging, [b"first", b" original"])
        self.assertEqual(first.size_bytes, 14)
        self.assertEqual(first.sha256, hashlib.sha256(b"first original").hexdigest())
        self.assertEqual(list((self.archive / "Общие").iterdir()), [])

        path = publish_staged_file(first, self.archive, "Общие/Отчёт.xlsx")
        self.assertEqual(path.read_bytes(), b"first original")
        self.assertTrue(path.samefile(first.path))

        second = stage_upload(self.staging, [b"second original"])
        with self.assertRaises(FileExistsError):
            publish_staged_file(second, self.archive, "Общие/Отчёт.xlsx")
        self.assertEqual(path.read_bytes(), b"first original")
        self.assertEqual(second.path.read_bytes(), b"second original")

        first.path.unlink()
        self.assertEqual(path.read_bytes(), b"first original")

    def test_reject_partial_or_changed_upload(self):
        def broken_chunks():
            yield b"partial"
            raise OSError("upload interrupted")

        with self.assertRaises(OSError):
            stage_upload(self.staging, broken_chunks())
        self.assertEqual(list(self.staging.iterdir()), [])
        staged = stage_upload(self.staging, [b"first"])
        staged.path.write_bytes(b"other")
        with self.assertRaises(OSError):
            publish_staged_file(staged, self.archive, "Общие/Отчёт.xlsx")
        self.assertEqual(list((self.archive / "Общие").iterdir()), [])

    def test_reject_unsafe_paths(self):
        staged = stage_upload(self.staging, [b"original"])
        with self.assertRaises(ValidationError):
            publish_staged_file(staged, self.archive, "../outside.xlsx")

        (self.archive / "link").symlink_to(self.staging, target_is_directory=True)
        with self.assertRaises(ValueError):
            publish_staged_file(staged, self.archive, "link/Отчёт.xlsx")

        nested = self.archive / "staging"
        nested.mkdir()
        staged_inside = stage_upload(nested, [b"original"])
        with self.assertRaises(ValueError):
            publish_staged_file(staged_inside, self.archive, "Общие/Отчёт.xlsx")

    def test_dev_storage_requires_private_directories(self):
        root = self.archive.parent
        for path in (root, self.archive, self.staging):
            path.chmod(0o700)
        with self.settings(DOCUMENTS_ROOT=root):
            self.assertEqual(storage_roots(), (self.archive, self.staging))
            self.staging.chmod(0o750)
            with self.assertRaises(ValueError):
                storage_roots()

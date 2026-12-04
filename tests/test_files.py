import io
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from data_core import FileStore, LocalFileStore, StorageError


class FailingStream(io.RawIOBase):
    def __init__(self):
        super().__init__()
        self.read_count = 0

    def read(self, size: int = -1) -> bytes:
        self.read_count += 1
        if self.read_count == 1:
            return b"partial"
        raise OSError("synthetic read failure")


class LocalFileStoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.root = Path(self.temporary_directory.name) / "private-assets"
        self.store = LocalFileStore(self.root)

    def test_streams_files_larger_than_github_backend_limit(self):
        from data_core import MAX_FILE_BYTES

        key = "models/large-model.3mf"
        self.store.put(key, io.BytesIO(b"x" * (MAX_FILE_BYTES + 1)))

        self.assertEqual(self.store.root.joinpath(*key.split("/")).stat().st_size, MAX_FILE_BYTES + 1)
        with self.store.open(key) as stored:
            self.assertEqual(stored.read(4), b"xxxx")
        self.assertIsInstance(self.store, FileStore)

    def test_failed_write_preserves_previous_file_and_hides_temporary_files(self):
        self.store.put("photos/print.jpg", io.BytesIO(b"original"))

        with self.assertRaises(StorageError):
            self.store.put("photos/print.jpg", FailingStream())

        with self.store.open("photos/print.jpg") as stored:
            self.assertEqual(stored.read(), b"original")
        self.assertEqual(self.store.list_paths(), ["photos/print.jpg"])

    def test_listing_prefix_delete_and_path_validation(self):
        self.store.put("photos/first.jpg", io.BytesIO(b"one"))
        self.store.put("photos-extra/second.jpg", io.BytesIO(b"two"))

        self.assertEqual(self.store.list_paths("photos"), ["photos/first.jpg"])
        self.assertEqual(self.store.list_paths("photos/first.jpg"), ["photos/first.jpg"])
        with self.assertRaises(ValueError):
            self.store.put("../outside", io.BytesIO(b"bad"))
        self.store.delete("photos/first.jpg")
        self.assertEqual(self.store.list_paths(), ["photos-extra/second.jpg"])
        with self.assertRaises(StorageError):
            self.store.open("photos/first.jpg")

    def test_internal_temporary_directory_cannot_be_used_as_a_key(self):
        for key in (".data-core-tmp/file", ".DATA-CORE-TMP/file"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.store.put(key, io.BytesIO(b"not application data"))

    def test_create_only_is_atomic_and_never_replaces_existing_content(self):
        barrier = threading.Barrier(2)
        other_store = LocalFileStore(self.root)

        def create(store_and_content):
            store, content = store_and_content
            barrier.wait(timeout=10)
            try:
                store.put_new("assets/one", io.BytesIO(content))
            except StorageError as error:
                if str(error) != "A local file already exists at that key.":
                    raise
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(create, ((self.store, b"first"), (other_store, b"second"))))
        self.assertEqual(sorted(results), [False, True])
        with self.store.open("assets/one") as stored:
            self.assertIn(stored.read(), (b"first", b"second"))

    def test_create_only_reports_unsupported_filesystem_without_leaving_a_file(self):
        with patch("data_core.files.os.link", side_effect=OSError("hard links unsupported")):
            with self.assertRaises(StorageError):
                self.store.put_new("assets/one", io.BytesIO(b"content"))
        self.assertEqual(self.store.list_paths(), [])

    @unittest.skipUnless(os.name == "nt", "Windows extended paths")
    def test_windows_extended_path_keeps_root_identity_checks(self):
        target = self.root / "assets" / "one"
        resolved = Path("\\\\?\\" + str(target))
        with patch.object(Path, "resolve", return_value=resolved):
            self.store.put_new("assets/one", io.BytesIO(b"content"))

        outside = self.root.parent / "outside"
        outside.mkdir()
        resolved_outside = Path("\\\\?\\" + str(outside / "one"))
        with patch.object(Path, "resolve", return_value=resolved_outside):
            with self.assertRaises(ValueError):
                self.store.put_new("assets/two", io.BytesIO(b"content"))


if __name__ == "__main__":
    unittest.main()

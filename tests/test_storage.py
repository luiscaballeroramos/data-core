import unittest
from collections.abc import Mapping

from data_core import DataStore, PublicationConflict, StorageError, validate_path


class StorageContractTests(unittest.TestCase):
    def test_validate_path_accepts_nested_relative_paths(self):
        self.assertIsNone(validate_path("projects/part_01/run-2.json"))
        self.assertIsNone(validate_path(".github/workflows/record.yml"))
        self.assertIsNone(validate_path(".gitignore"))

    def test_validate_path_rejects_escaping_and_ambiguous_paths(self):
        for path in (
            "", None, "../secret", "projects/../secret", "/absolute", "a//b",
            "a/./b", "trailing/", r"a\b", "café/data",
        ):
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    validate_path(path)

    def test_public_storage_types_are_exposed(self):
        self.assertTrue(issubclass(PublicationConflict, StorageError))

        class FakeStore:
            def head(self) -> str:
                return "revision"

            def list_paths(self, revision: str, prefix: str | None = None) -> list[str]:
                return []

            def read(self, revision: str, path: str) -> bytes:
                return b""

            def publish(
                self,
                expected_revision: str | None,
                changes: Mapping[str, bytes | None],
                message: str,
            ) -> str:
                return "next-revision"

        self.assertIsInstance(FakeStore(), DataStore)


if __name__ == "__main__":
    unittest.main()

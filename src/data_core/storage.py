import re
from collections.abc import Mapping
from typing import Protocol, runtime_checkable


class StorageError(RuntimeError):
    """A storage operation failed."""


class PublicationConflict(StorageError):
    """The stored revision changed before publication."""


class BinaryReader(Protocol):
    def read(self, size: int = -1) -> bytes: ...


class BinaryWriter(Protocol):
    def write(self, data: bytes | bytearray | memoryview) -> int: ...


@runtime_checkable
class DataStore(Protocol):
    """Versioned storage for opaque, application-owned files.

    Revisions are immutable. ``publish`` applies all changes atomically or leaves
    the current revision unchanged. It raises ``PublicationConflict`` when
    ``expected_revision`` is no longer current. A value of ``None`` deletes a
    path. Passing ``None`` as the expected revision requests initialization and
    is supported only by stores that allow it.
    """

    def head(self) -> str: ...

    def list_paths(self, revision: str, prefix: str | None = None) -> list[str]: ...

    def read(self, revision: str, path: str) -> bytes: ...

    def publish(
        self,
        expected_revision: str | None,
        changes: Mapping[str, bytes | None],
        message: str,
    ) -> str: ...


def validate_path(path: object) -> None:
    """Reject paths that could escape or ambiguously address a store root."""
    if (
        not isinstance(path, str)
        or not path
        or len(path) > 512
        or any(
            not re.fullmatch(r"(?!\.{1,2}$)[A-Za-z0-9_.-]+", part)
            for part in path.split("/")
        )
    ):
        raise ValueError("Invalid storage-relative path.")

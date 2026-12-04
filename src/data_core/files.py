import os
import shutil
import tempfile
from pathlib import Path
from typing import BinaryIO, Protocol, runtime_checkable

from data_core.storage import BinaryReader, StorageError, validate_path


@runtime_checkable
class FileStore(Protocol):
    """Streaming storage for application-owned binary assets."""

    def put(self, key: str, source: BinaryReader) -> None: ...

    def put_new(self, key: str, source: BinaryReader) -> None: ...

    def open(self, key: str) -> BinaryIO: ...

    def list_paths(self, prefix: str | None = None) -> list[str]: ...

    def delete(self, key: str) -> None: ...


class LocalFileStore(FileStore):
    """Store large files in an explicitly configured local directory."""

    _TEMP_DIRECTORY = ".data-core-tmp"

    def __init__(self, root: Path):
        if not isinstance(root, Path):
            raise ValueError("A local storage directory is required.")
        try:
            root = root.expanduser()
            root.mkdir(parents=True, exist_ok=True)
            self.root = root.resolve(strict=True)
        except OSError as error:
            raise StorageError("Could not initialize local file storage.") from error
        if not self.root.is_dir():
            raise StorageError("Local file storage root must be a directory.")

    def _validate_key(self, key: str) -> None:
        validate_path(key)
        if key.split("/", 1)[0].casefold() == self._TEMP_DIRECTORY.casefold():
            raise ValueError("The temporary storage directory is reserved.")

    def _path(self, key: str) -> Path:
        self._validate_key(key)
        path = self.root.joinpath(*key.split("/"))
        try:
            resolved = path.resolve(strict=False)
        except (OSError, RuntimeError) as error:
            raise StorageError("Could not resolve local storage path.") from error
        if resolved != self.root and self.root not in resolved.parents:
            # Windows may resolve the same root with an extended-length prefix.
            depth = len(self.root.parts)
            candidate = next(
                (parent for parent in (resolved, *resolved.parents) if len(parent.parts) == depth),
                None,
            )
            if candidate is not None:
                try:
                    if candidate.samefile(self.root):
                        return path
                except FileNotFoundError:
                    pass
                except OSError as error:
                    raise StorageError("Could not verify local storage path.") from error
            raise ValueError("Storage path escapes its configured root.")
        return path

    def put(self, key: str, source: BinaryReader) -> None:
        self._put(key, source, create_only=False)

    def put_new(self, key: str, source: BinaryReader) -> None:
        self._put(key, source, create_only=True)

    def _put(self, key: str, source: BinaryReader, *, create_only: bool) -> None:
        if not callable(getattr(source, "read", None)):
            raise ValueError("File content must be a binary stream.")
        target = self._path(key)
        temporary_path: Path | None = None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target = self._path(key)
            temporary_directory = self.root / self._TEMP_DIRECTORY
            temporary_directory.mkdir(exist_ok=True)
            if temporary_directory.is_symlink():
                raise StorageError("Temporary storage directory cannot be a symbolic link.")
            with tempfile.NamedTemporaryFile(
                mode="wb",
                prefix="write-",
                dir=temporary_directory,
                delete=False,
            ) as temporary:
                temporary_path = Path(temporary.name)
                shutil.copyfileobj(source, temporary, length=1024 * 1024)
                temporary.flush()
                os.fsync(temporary.fileno())
            target = self._path(key)
            if create_only:
                os.link(temporary_path, target)
            else:
                os.replace(temporary_path, target)
        except FileExistsError:
            raise StorageError("A local file already exists at that key.") from None
        except (OSError, TypeError) as error:
            raise StorageError("Could not store local file.") from error
        finally:
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError as error:
                    raise StorageError("Could not clean temporary file.") from error

    def open(self, key: str) -> BinaryIO:
        path = self._path(key)
        try:
            if not path.is_file() or path.is_symlink():
                raise StorageError("Requested local file does not exist.")
            return path.open("rb")
        except OSError as error:
            raise StorageError("Could not open local file.") from error

    def list_paths(self, prefix: str | None = None) -> list[str]:
        if prefix is not None:
            self._validate_key(prefix)
        result = []

        def raise_walk_error(error: OSError) -> None:
            raise StorageError("Could not enumerate local file storage.") from error

        try:
            for current, directories, filenames in os.walk(
                self.root,
                followlinks=False,
                onerror=raise_walk_error,
            ):
                current_path = Path(current)
                for directory in directories:
                    if (current_path / directory).is_symlink():
                        raise StorageError("Symbolic links are not allowed in local file storage.")
                directories[:] = [
                    directory for directory in directories
                    if not (
                        current_path == self.root and directory == self._TEMP_DIRECTORY
                    )
                ]
                for filename in filenames:
                    path = current_path / filename
                    if path.is_symlink() or not path.is_file():
                        raise StorageError("Unsupported entry in local file storage.")
                    key = path.relative_to(self.root).as_posix()
                    self._validate_key(key)
                    if prefix is None or key == prefix or key.startswith(prefix.rstrip("/") + "/"):
                        result.append(key)
        except OSError as error:
            raise StorageError("Could not enumerate local file storage.") from error
        return sorted(result)

    def delete(self, key: str) -> None:
        path = self._path(key)
        try:
            if not path.is_file() or path.is_symlink():
                raise StorageError("Requested local file does not exist.")
            path.unlink()
        except OSError as error:
            raise StorageError("Could not delete local file.") from error

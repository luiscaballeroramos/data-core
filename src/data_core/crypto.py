"""Password-derived authenticated encryption for binary streams."""

import hashlib
import hmac
import os
import re
import struct
import tempfile

from nacl import bindings, exceptions, pwhash

from data_core.storage import BinaryReader, BinaryWriter, StorageError


_MAGIC = b"data-core-enc\x01"
_CHUNK_BYTES = 1024 * 1024
_KDF_OPS = 2
_KDF_MEMORY = 64 * 1024 * 1024


class DecryptionError(StorageError):
    """Encrypted content could not be authenticated."""


def new_salt() -> bytes:
    return os.urandom(pwhash.argon2id.SALTBYTES)


def _read(source: BinaryReader, size: int) -> bytes:
    try:
        data = source.read(size)
    except (OSError, ValueError):
        raise StorageError("Could not read the binary stream.") from None
    if not isinstance(data, bytes) or len(data) > size:
        raise StorageError("The source did not return a bounded binary read.")
    return data


def _read_exact(source: BinaryReader, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = _read(source, size - len(data))
        if not chunk:
            raise DecryptionError("Encrypted content is incomplete or invalid.")
        data.extend(chunk)
    return bytes(data)


def _write(destination: BinaryWriter, data: bytes) -> None:
    remaining = memoryview(data)
    while remaining:
        try:
            written = destination.write(remaining)
        except (OSError, TypeError, ValueError):
            raise StorageError("Could not write the binary stream.") from None
        if type(written) is not int or not 0 < written <= len(remaining):
            raise StorageError("The destination did not accept the binary stream.")
        remaining = remaining[written:]


def _check_streams(source: BinaryReader, destination: BinaryWriter, context: bytes) -> None:
    if (
        not callable(getattr(source, "read", None))
        or not callable(getattr(destination, "write", None))
        or not isinstance(context, bytes)
    ):
        raise ValueError("Binary streams and a bytes context are required.")


class PasswordCipher:
    """Derive a session key; callers must retain the non-secret salt."""

    def __init__(self, password: str, salt: bytes):
        if (
            not isinstance(password, str)
            or not password
            or not isinstance(salt, bytes)
            or len(salt) != pwhash.argon2id.SALTBYTES
        ):
            raise ValueError("A nonempty password and a valid salt are required.")
        try:
            encoded = password.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("The password is not valid UTF-8.") from None
        try:
            self._key = pwhash.argon2id.kdf(
                bindings.crypto_secretstream_xchacha20poly1305_KEYBYTES,
                encoded,
                salt,
                opslimit=_KDF_OPS,
                memlimit=_KDF_MEMORY,
            )
        except exceptions.CryptoError:
            raise StorageError("Could not derive the encryption key.") from None

    def encrypt(self, source: BinaryReader, destination: BinaryWriter, *, context: bytes = b"") -> None:
        _check_streams(source, destination, context)
        state = bindings.crypto_secretstream_xchacha20poly1305_state()
        header = bindings.crypto_secretstream_xchacha20poly1305_init_push(state, self._key)
        _write(destination, _MAGIC + header)
        associated_data = _MAGIC + context
        current = _read(source, _CHUNK_BYTES)
        while current:
            following = _read(source, _CHUNK_BYTES)
            tag = (
                bindings.crypto_secretstream_xchacha20poly1305_TAG_MESSAGE
                if following else bindings.crypto_secretstream_xchacha20poly1305_TAG_FINAL
            )
            encrypted = bindings.crypto_secretstream_xchacha20poly1305_push(
                state, current, associated_data, tag,
            )
            _write(destination, struct.pack(">I", len(encrypted)) + encrypted)
            if not following:
                return
            current = following
        encrypted = bindings.crypto_secretstream_xchacha20poly1305_push(
            state, b"", associated_data, bindings.crypto_secretstream_xchacha20poly1305_TAG_FINAL,
        )
        _write(destination, struct.pack(">I", len(encrypted)) + encrypted)

    def _decrypt_pass(
        self, source: BinaryReader, destination: BinaryWriter | None, context: bytes,
    ) -> tuple[int, str]:
        if _read_exact(source, len(_MAGIC)) != _MAGIC:
            raise DecryptionError("Encrypted content uses an unsupported format.")
        header = _read_exact(source, bindings.crypto_secretstream_xchacha20poly1305_HEADERBYTES)
        state = bindings.crypto_secretstream_xchacha20poly1305_state()
        bindings.crypto_secretstream_xchacha20poly1305_init_pull(state, header, self._key)
        associated_data = _MAGIC + context
        size = 0
        digest = hashlib.sha256()
        while True:
            length = struct.unpack(">I", _read_exact(source, 4))[0]
            if not bindings.crypto_secretstream_xchacha20poly1305_ABYTES <= length <= (
                _CHUNK_BYTES + bindings.crypto_secretstream_xchacha20poly1305_ABYTES
            ):
                raise DecryptionError("Encrypted content has an invalid frame.")
            encrypted = _read_exact(source, length)
            try:
                plaintext, tag = bindings.crypto_secretstream_xchacha20poly1305_pull(
                    state, encrypted, associated_data,
                )
            except exceptions.CryptoError:
                raise DecryptionError("Password incorrect or encrypted content damaged.") from None
            size += len(plaintext)
            digest.update(plaintext)
            if tag == bindings.crypto_secretstream_xchacha20poly1305_TAG_FINAL:
                if _read(source, 1):
                    raise DecryptionError("Encrypted content has unexpected trailing data.")
                if destination is not None:
                    _write(destination, plaintext)
                return size, digest.hexdigest()
            if tag != bindings.crypto_secretstream_xchacha20poly1305_TAG_MESSAGE:
                raise DecryptionError("Encrypted content has an unsupported frame.")
            if destination is not None:
                _write(destination, plaintext)

    def decrypt(
        self,
        source: BinaryReader,
        destination: BinaryWriter,
        *,
        context: bytes = b"",
        expected_size: int | None = None,
        expected_sha256: str | None = None,
    ) -> None:
        _check_streams(source, destination, context)
        if (
            (expected_size is not None and (type(expected_size) is not int or expected_size < 0))
            or (expected_sha256 is not None and (
                not isinstance(expected_sha256, str)
                or not re.fullmatch(r"[a-f0-9]{64}", expected_sha256)
            ))
        ):
            raise ValueError("Invalid expected plaintext size or SHA-256.")
        try:
            with tempfile.TemporaryFile(mode="w+b") as snapshot:
                while True:
                    chunk = _read(source, _CHUNK_BYTES)
                    if not chunk:
                        break
                    _write(snapshot, chunk)
                snapshot.seek(0)
                size, digest = self._decrypt_pass(snapshot, None, context)
                if (
                    (expected_size is not None and size != expected_size)
                    or (expected_sha256 is not None and not hmac.compare_digest(digest, expected_sha256))
                ):
                    raise DecryptionError("Encrypted content does not match its expected integrity.")
                snapshot.seek(0)
                self._decrypt_pass(snapshot, destination, context)
        except OSError:
            raise StorageError("Could not stage encrypted content for verification.") from None

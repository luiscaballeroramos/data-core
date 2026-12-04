import hashlib
import io
import tempfile
import unittest

from data_core import MAX_FILE_BYTES
from data_core.crypto import DecryptionError, PasswordCipher, new_salt


class LimitedSource(io.BytesIO):
    def read(self, size=-1):
        if size < 0 or size > 1024 * 1024:
            raise AssertionError("A whole-file read was attempted.")
        return super().read(size)


class HashSink:
    def __init__(self):
        self.size = 0
        self.digest = hashlib.sha256()

    def write(self, data):
        self.size += len(data)
        self.digest.update(data)
        return len(data)


class PasswordCipherTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.salt = new_salt()
        cls.cipher = PasswordCipher("synthetic passphrase", cls.salt)

    def encrypt(self, content, context=b"record/1"):
        output = io.BytesIO()
        self.cipher.encrypt(io.BytesIO(content), output, context=context)
        return output.getvalue()

    def test_round_trip_empty_and_nonempty_data_with_context(self):
        reopened = PasswordCipher("synthetic passphrase", self.salt)
        for content in (b"", b"private synthetic project"):
            with self.subTest(content=content):
                encrypted = self.encrypt(content)
                self.assertNotEqual(encrypted, content)
                result = io.BytesIO()
                reopened.decrypt(io.BytesIO(encrypted), result, context=b"record/1")
                self.assertEqual(result.getvalue(), content)

    def test_wrong_password_context_corruption_and_truncation_reveal_no_plaintext(self):
        encrypted = self.encrypt(b"private synthetic project" * 100)
        corrupt = bytearray(encrypted)
        corrupt[-1] ^= 1
        wrong_password = PasswordCipher("incorrect passphrase", self.salt)
        cases = (
            (wrong_password, encrypted, b"record/1"),
            (self.cipher, encrypted, b"record/2"),
            (self.cipher, bytes(corrupt), b"record/1"),
            (self.cipher, encrypted[:-1], b"record/1"),
            (self.cipher, encrypted + b"extra", b"record/1"),
        )
        for cipher, data, context in cases:
            with self.subTest(context=context, length=len(data)):
                output = io.BytesIO()
                with self.assertRaises(DecryptionError):
                    cipher.decrypt(io.BytesIO(data), output, context=context)
                self.assertEqual(output.getvalue(), b"")

    def test_expected_file_hash_and_size_are_checked_before_output(self):
        content = b"private synthetic project"
        encrypted = self.encrypt(content)
        for size, digest in (
            (len(content) + 1, hashlib.sha256(content).hexdigest()),
            (len(content), hashlib.sha256(b"different").hexdigest()),
        ):
            with self.subTest(size=size, digest=digest):
                output = io.BytesIO()
                with self.assertRaises(DecryptionError):
                    self.cipher.decrypt(
                        io.BytesIO(encrypted), output, context=b"record/1",
                        expected_size=size, expected_sha256=digest,
                    )
                self.assertEqual(output.getvalue(), b"")

    def test_streams_a_file_larger_than_the_github_limit(self):
        content = b"synthetic" * (MAX_FILE_BYTES // 9 + 1)
        source = LimitedSource(content)
        with tempfile.TemporaryFile() as encrypted:
            self.cipher.encrypt(source, encrypted, context=b"asset/1")
            encrypted.seek(0)
            output = HashSink()
            self.cipher.decrypt(encrypted, output, context=b"asset/1")

        self.assertGreater(len(content), MAX_FILE_BYTES)
        self.assertEqual(output.size, len(content))
        self.assertEqual(output.digest.digest(), hashlib.sha256(content).digest())

    def test_invalid_password_and_salt_are_rejected(self):
        for password, salt in (("", self.salt), ("password", b"bad")):
            with self.subTest(password=password, salt=salt), self.assertRaises(ValueError):
                PasswordCipher(password, salt)


if __name__ == "__main__":
    unittest.main()

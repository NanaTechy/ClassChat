import json
import tempfile
import unittest
from pathlib import Path

from password_store import PasswordStore, PasswordStoreError


PASSWORD = "correct horse battery staple"


class PasswordStoreTests(unittest.TestCase):
    def test_passwords_are_salted_hashed_and_casefold_usernames(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "passwords.json"
            store = PasswordStore(path, iterations=100_000)

            self.assertEqual(
                store.authenticate_or_register("Alice", PASSWORD),
                "created",
            )
            self.assertEqual(
                store.authenticate_or_register("aLiCe", PASSWORD),
                "authenticated",
            )
            self.assertEqual(
                store.authenticate_or_register("Alice", "incorrect password"),
                "invalid",
            )

            record = json.loads(path.read_text(encoding="utf-8"))["users"]["alice"]
            self.assertNotIn(PASSWORD, path.read_text(encoding="utf-8"))
            self.assertNotEqual(record["salt"], record["password_hash"])

    def test_legacy_accounts_require_administrator_password_reset(self):
        with tempfile.TemporaryDirectory() as directory:
            store = PasswordStore(
                Path(directory) / "passwords.json",
                iterations=100_000,
            )

            self.assertEqual(
                store.authenticate_or_register(
                    "LegacyUser",
                    PASSWORD,
                    legacy_account=True,
                ),
                "legacy",
            )
            store.set_password("LegacyUser", PASSWORD)
            self.assertEqual(
                store.authenticate_or_register(
                    "LegacyUser",
                    PASSWORD,
                    legacy_account=True,
                ),
                "authenticated",
            )

    def test_password_length_is_validated(self):
        with tempfile.TemporaryDirectory() as directory:
            store = PasswordStore(
                Path(directory) / "passwords.json",
                iterations=100_000,
            )
            with self.assertRaisesRegex(PasswordStoreError, "12-128"):
                store.authenticate_or_register("Alice", "short")
            with self.assertRaises(PasswordStoreError):
                store.set_password("Alice", "x" * 129)


if __name__ == "__main__":
    unittest.main()

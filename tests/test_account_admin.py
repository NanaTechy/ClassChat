import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from account_admin import main
from password_store import PasswordStore
from registered_user_store import RegisteredUserStore


PASSWORD = "correct horse battery staple"


class AccountAdminTests(unittest.TestCase):
    def test_password_reset_uses_configured_server_data_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            data_directory = Path(directory)
            RegisteredUserStore(
                data_directory / "registered_users.json"
            ).register("Alice")

            with (
                patch.object(
                    sys,
                    "argv",
                    [
                        "account_admin.py",
                        "Alice",
                        "--data-dir",
                        directory,
                    ],
                ),
                patch(
                    "account_admin.getpass.getpass",
                    side_effect=[PASSWORD, PASSWORD],
                ),
                patch("builtins.print"),
            ):
                main()

            self.assertEqual(
                PasswordStore(
                    data_directory / "passwords.json",
                    iterations=100_000,
                ).authenticate_or_register("Alice", PASSWORD, legacy_account=True),
                "authenticated",
            )


if __name__ == "__main__":
    unittest.main()

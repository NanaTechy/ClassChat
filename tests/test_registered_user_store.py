import json
import tempfile
import unittest
from pathlib import Path

from registered_user_store import (
    RegisteredUserStore,
    RegisteredUserStoreError,
)


class RegisteredUserStoreTests(unittest.TestCase):
    def test_registration_is_case_insensitive_and_persists_between_instances(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registered_users.json"
            RegisteredUserStore(path).register("Alice")
            store = RegisteredUserStore(path)

            self.assertTrue(store.contains("ALICE"))
            self.assertFalse(store.contains("Bob"))

    def test_lists_registered_usernames_case_insensitively(self):
        with tempfile.TemporaryDirectory() as directory:
            store = RegisteredUserStore(Path(directory) / "registered_users.json")
            store.register("Bob")
            store.register("Alice")

            self.assertEqual(store.all_users(), ["alice", "bob"])

    def test_rejects_malformed_store_data(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registered_users.json"
            path.write_text(json.dumps({"users": ["Alice", "ALICE"]}), encoding="utf-8")

            with self.assertRaises(RegisteredUserStoreError):
                RegisteredUserStore(path).contains("Alice")

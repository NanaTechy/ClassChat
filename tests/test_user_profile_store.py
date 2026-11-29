import tempfile
import unittest
from pathlib import Path

from user_profile_store import UserProfileStore, UserProfileStoreError


class UserProfileStoreTests(unittest.TestCase):
    def test_lists_profiles_as_an_independent_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UserProfileStore(Path(directory) / "profiles.json")
            store.add_contact("Alice", "Bob")
            profiles = store.all_profiles()
            profiles["alice"]["chats"].clear()

            self.assertEqual(
                store.get_profile("Alice")["chats"],
                [{"key": "chat:bob", "name": "Bob"}],
            )

    def test_imports_legacy_direct_and_system_history_but_not_group_history(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UserProfileStore(Path(directory) / "profiles.json")
            store.merge_legacy_profile("Alice", {
                "chats": [
                    {"key": "system", "name": "System"},
                    {"key": "chat:bob", "name": "Bob"},
                ],
                "groups": [{"key": "group:study", "name": "Study"}],
                "messages": {
                    "system": [{
                        "tag": "system",
                        "label": "Notice",
                        "text": "Connected",
                        "timestamp": "2026-01-01T10:00:00",
                    }],
                    "chat:bob": [{
                        "tag": "incoming",
                        "label": "Bob",
                        "text": "Hello",
                        "timestamp": "2026-01-01T10:01:00",
                        "attachment": "photo.png",
                    }],
                    "group:study": [{
                        "tag": "incoming",
                        "label": "Carol",
                        "text": "Group history is server-authoritative",
                        "timestamp": "2026-01-01T10:02:00",
                    }],
                },
            })

            profile = store.get_profile("alice")
            self.assertEqual(profile["chats"], [
                {"key": "chat:bob", "name": "Bob"},
            ])
            self.assertEqual(profile["messages"]["system"][0]["text"], "Connected")
            self.assertEqual(
                profile["messages"]["chat:bob"][0]["attachment"],
                "photo.png",
            )
            self.assertNotIn("group:study", profile["messages"])

    def test_direct_messages_are_saved_for_both_users_and_deduplicated(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UserProfileStore(Path(directory) / "profiles.json")

            self.assertTrue(store.append_direct_message(
                "Alice",
                "Bob",
                "Hello",
                "2026-01-01T10:00:00+00:00",
                message_id="message-1",
            ))
            self.assertFalse(store.append_direct_message(
                "Alice",
                "Bob",
                "Hello",
                "2026-01-01T10:00:00+00:00",
                message_id="message-1",
            ))

            alice = store.get_profile("Alice")
            bob = store.get_profile("Bob")
            self.assertEqual(alice["messages"]["chat:bob"][0]["tag"], "outgoing")
            self.assertEqual(bob["messages"]["chat:alice"][0]["tag"], "incoming")
            self.assertEqual(bob["messages"]["chat:alice"][0]["text"], "Hello")
            self.assertEqual(len(alice["messages"]["chat:bob"]), 1)

    def test_rejects_legacy_attachment_paths_instead_of_importing_them(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UserProfileStore(Path(directory) / "profiles.json")
            store.merge_legacy_profile("Alice", {
                "chats": [{"key": "chat:bob", "name": "Bob"}],
                "messages": {
                    "chat:bob": [{
                        "tag": "system",
                        "label": "File",
                        "text": "Received a file",
                        "timestamp": "2026-01-01T10:00:00",
                        "attachment": r"C:\Users\Alice\Downloads\file.png",
                    }],
                },
            })

            self.assertEqual(
                store.get_profile("Alice")["messages"],
                {},
            )

    def test_saves_file_transfer_metadata_without_file_contents(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UserProfileStore(Path(directory) / "profiles.json")
            store.append_direct_event(
                "Alice",
                "Bob",
                {
                    "tag": "system",
                    "label": "File transfer",
                    "text": "Sent photo.png to Bob (10 bytes).",
                    "timestamp": "2026-01-01T10:00:00+00:00",
                    "message_id": "transfer-1",
                },
                {
                    "tag": "system",
                    "label": "File received",
                    "text": "Received photo.png from Alice (10 bytes).",
                    "timestamp": "2026-01-01T10:00:00+00:00",
                    "message_id": "transfer-1",
                    "attachment": "photo.png",
                },
            )

            alice = store.get_profile("Alice")
            bob = store.get_profile("Bob")
            self.assertEqual(
                alice["messages"]["chat:bob"][0]["message_id"],
                "transfer-1",
            )
            self.assertEqual(
                bob["messages"]["chat:alice"][0]["attachment"],
                "photo.png",
            )

    def test_rejects_invalid_contact_names(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UserProfileStore(Path(directory) / "profiles.json")
            with self.assertRaises(UserProfileStoreError):
                store.add_contact("Alice", "System")


if __name__ == "__main__":
    unittest.main()

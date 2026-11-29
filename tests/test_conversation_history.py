import tempfile
import unittest
from pathlib import Path

from conversation_history import ConversationHistory, ConversationHistoryError


class ConversationHistoryTests(unittest.TestCase):
    def test_reads_and_removes_only_the_authenticated_user_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "conversations.json"
            alice = ConversationHistory(path)
            alice.load("Alice")
            alice.add_message("chat", "Bob", "incoming", "Bob", "Hello")
            bob = ConversationHistory(path)
            bob.load("Bob")
            bob.add_message("chat", "Carol", "outgoing", "You", "Private")

            migration_profile = alice.read_profile("ALICE")
            self.assertEqual(
                migration_profile["messages"]["chat:bob"][0]["text"],
                "Hello",
            )
            self.assertTrue(alice.remove_profile("Alice"))
            self.assertIsNone(alice.read_profile("Alice"))
            self.assertIsNotNone(alice.read_profile("Bob"))

            self.assertTrue(alice.remove_profile("Bob"))
            self.assertFalse(path.exists())

    def test_persists_system_chat_users_groups_and_messages_per_username(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "conversations.json"
            history = ConversationHistory(path)
            conversations = history.load("Alice")
            self.assertEqual(conversations["chats"][0]["name"], "System")

            history.add_message("chat", "Bob", "incoming", "Bob", "Hello")
            history.add_conversation("group", "StudyTeam")
            history.add_message("group", "StudyTeam", "incoming", "Carol", "Welcome")
            history.add_message("system", "System", "error", "Server error", "Offline")

            reopened = ConversationHistory(path)
            conversations = reopened.load("aLiCe")
            self.assertEqual(
                [item["name"] for item in conversations["chats"]],
                ["System", "Bob"],
            )
            self.assertEqual(conversations["groups"][0]["name"], "StudyTeam")
            self.assertEqual(reopened.messages("chat:bob")[0]["text"], "Hello")
            self.assertEqual(reopened.messages("group:studyteam")[0]["text"], "Welcome")
            self.assertEqual(reopened.messages("system")[0]["text"], "Offline")

            other_user = ConversationHistory(path)
            self.assertEqual(other_user.load("Bob")["chats"], [
                {"key": "system", "name": "System"},
            ])

    def test_rejects_malformed_history_instead_of_overwriting_it(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "conversations.json"
            path.write_text("{bad json", encoding="utf-8")
            with self.assertRaises(ConversationHistoryError):
                ConversationHistory(path).load("Alice")
            self.assertEqual(path.read_text(encoding="utf-8"), "{bad json")

    def test_deleting_a_chat_removes_its_history_only_from_that_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "conversations.json"
            alice = ConversationHistory(path)
            alice.load("Alice")
            alice.add_message("chat", "Bob", "outgoing", "You -> Bob", "Old message")

            bob = ConversationHistory(path)
            bob.load("Bob")
            bob.add_message("chat", "Alice", "incoming", "Alice", "Hi")

            alice = ConversationHistory(path)
            alice.load("Alice")
            self.assertTrue(alice.delete_conversation("chat", "Bob"))
            self.assertFalse(alice.delete_conversation("chat", "Bob"))

            reopened = ConversationHistory(path)
            self.assertEqual(
                [item["name"] for item in reopened.load("Alice")["chats"]],
                ["System"],
            )
            self.assertEqual(reopened.messages("chat:bob"), [])

            reopened.load("Bob")
            self.assertEqual(
                reopened.messages("chat:alice")[0]["text"],
                "Hi",
            )

    def test_system_conversation_cannot_be_deleted(self):
        with tempfile.TemporaryDirectory() as directory:
            history = ConversationHistory(Path(directory) / "conversations.json")
            history.load("Alice")
            with self.assertRaises(ConversationHistoryError):
                history.delete_conversation("chat", "System")

    def test_persists_attachment_names_without_accepting_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "conversations.json"
            history = ConversationHistory(path)
            history.load("Alice")
            history.add_message(
                "chat",
                "Bob",
                "system",
                "File received",
                "Received photo.jpg.",
                attachment="photo.jpg",
            )

            reopened = ConversationHistory(path)
            reopened.load("Alice")
            self.assertEqual(
                reopened.messages("chat:bob")[0]["attachment"],
                "photo.jpg",
            )
            with self.assertRaisesRegex(ConversationHistoryError, "Attachment name"):
                reopened.add_message(
                    "chat",
                    "Bob",
                    "system",
                    "File received",
                    "Received photo.jpg.",
                    attachment=r"C:\Users\Alice\Downloads\photo.jpg",
                )

    def test_deduplicates_replayed_group_messages_by_server_id(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "conversations.json"
            history = ConversationHistory(path)
            history.load("Alice")
            history.add_message(
                "group",
                "StudyTeam",
                "incoming",
                "StudyTeam / Bob",
                "Welcome",
                "2026-11-28T12:00:00+00:00",
                message_id="message-1",
            )
            history.add_message(
                "group",
                "StudyTeam",
                "incoming",
                "StudyTeam / Bob",
                "Duplicate replay",
                "2026-11-28T12:00:00+00:00",
                message_id="message-1",
            )

            reopened = ConversationHistory(path)
            reopened.load("Alice")
            messages = reopened.messages("group:studyteam")

            self.assertEqual(len(messages), 1)
            self.assertEqual(messages[0]["text"], "Welcome")
            self.assertEqual(messages[0]["message_id"], "message-1")


if __name__ == "__main__":
    unittest.main()

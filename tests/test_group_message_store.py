import json
import tempfile
import unittest
from pathlib import Path

from group_message_store import GroupMessageStore, GroupMessageStoreError


class GroupMessageStoreTests(unittest.TestCase):
    def test_persists_group_history_and_queries_names_case_insensitively(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "group_messages.json"
            store = GroupMessageStore(path)
            first = store.append(
                "StudyTeam",
                "Alice",
                "Welcome",
                "2026-11-28T12:00:00+00:00",
            )
            store.append(
                "OtherTeam",
                "Bob",
                "Separate history",
                "2026-11-28T12:01:00+00:00",
            )

            restored = GroupMessageStore(path).messages("studyteam")

            self.assertEqual(len(restored), 1)
            self.assertEqual(restored[0]["message_id"], first["message_id"])
            self.assertEqual(restored[0]["group"], "StudyTeam")
            self.assertEqual(restored[0]["sender"], "Alice")
            self.assertEqual(restored[0]["text"], "Welcome")

    def test_lists_messages_from_all_groups(self):
        with tempfile.TemporaryDirectory() as directory:
            store = GroupMessageStore(Path(directory) / "group_messages.json")
            store.append("StudyTeam", "Alice", "Group one")
            store.append("OtherTeam", "Bob", "Group two")

            self.assertEqual(
                [item["group"] for item in store.all_messages()],
                ["StudyTeam", "OtherTeam"],
            )

    def test_rejects_malformed_history_without_replacing_it(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "group_messages.json"
            invalid_data = {"messages": "invalid"}
            path.write_text(json.dumps(invalid_data), encoding="utf-8")

            with self.assertRaises(GroupMessageStoreError):
                GroupMessageStore(path).messages("StudyTeam")

            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), invalid_data)

    def test_deletes_only_the_selected_groups_history(self):
        with tempfile.TemporaryDirectory() as directory:
            store = GroupMessageStore(Path(directory) / "group_messages.json")
            store.append("StudyTeam", "Alice", "Remove this")
            other = store.append("OtherTeam", "Bob", "Keep this")

            removed = store.delete_group("studyteam")

            self.assertEqual(len(removed), 1)
            self.assertEqual(removed[0]["group"], "StudyTeam")
            self.assertEqual(store.messages("StudyTeam"), [])
            self.assertEqual(
                store.messages("OtherTeam")[0]["message_id"],
                other["message_id"],
            )


if __name__ == "__main__":
    unittest.main()

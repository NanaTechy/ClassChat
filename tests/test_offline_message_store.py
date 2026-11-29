import json
import tempfile
import unittest
from pathlib import Path

from offline_message_store import OfflineMessageStore


class OfflineMessageStoreTests(unittest.TestCase):
    def test_group_cleanup_preserves_direct_and_other_group_messages(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "offline.json"
            store = OfflineMessageStore(path)
            direct_message = store.enqueue("Alice", "Bob", "Keep this direct message")
            messages = json.loads(path.read_text(encoding="utf-8"))
            messages.extend([
                {
                    "id": "legacy-group-1",
                    "sender": "Alice",
                    "receiver": "Carol",
                    "receiver_key": "carol",
                    "timestamp": "2026-11-28T12:00:00+00:00",
                    "text": "Remove this group message",
                    "status": "group_message",
                    "group": "StudyTeam",
                },
                {
                    "id": "legacy-group-2",
                    "sender": "Alice",
                    "receiver": "Dave",
                    "receiver_key": "dave",
                    "timestamp": "2026-11-28T12:01:00+00:00",
                    "text": "Keep this other group message",
                    "status": "group_message",
                    "group": "OtherTeam",
                },
            ])
            path.write_text(json.dumps(messages), encoding="utf-8")

            removed = store.delete_group("studyteam")

            self.assertEqual([message["id"] for message in removed], ["legacy-group-1"])
            self.assertEqual(store.pending("Bob"), [direct_message])
            self.assertEqual(store.pending("Carol"), [])
            self.assertEqual(
                store.pending("Dave")[0]["group"],
                "OtherTeam",
            )


if __name__ == "__main__":
    unittest.main()

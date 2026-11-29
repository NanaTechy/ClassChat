import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import server
from group_message_store import GroupMessageStore
from registered_user_store import RegisteredUserStore
from server_gui import build_history_rows, collect_dashboard_snapshot
from user_profile_store import UserProfileStore


class ServerGuiHistoryTests(unittest.TestCase):
    def test_dashboard_lists_all_registered_users_with_live_status(self):
        with tempfile.TemporaryDirectory() as directory:
            data_directory = Path(directory)
            registered_users = RegisteredUserStore(
                data_directory / "registered_users.json"
            )
            registered_users.register("Alice")
            registered_users.register("Bob")
            profiles = UserProfileStore(data_directory / "profiles.json")
            group_messages = GroupMessageStore(
                data_directory / "group_messages.json"
            )
            active_users = {
                "alice": SimpleNamespace(username="Alice"),
            }

            with (
                patch.object(server, "REGISTERED_USER_STORE", registered_users),
                patch.object(server, "USER_PROFILE_STORE", profiles),
                patch.object(server, "GROUP_MESSAGE_STORE", group_messages),
                patch.object(server, "active_clients", active_users),
            ):
                users, history = collect_dashboard_snapshot()

        self.assertEqual(users, [
            {"username": "Alice", "status": "Active"},
            {"username": "bob", "status": "Offline"},
        ])
        self.assertEqual(history, [])

    def test_combines_all_profiles_and_groups_without_duplicate_direct_copies(self):
        profiles = {
            "alice": {
                "chats": [{"key": "chat:bob", "name": "Bob"}],
                "messages": {
                    "chat:bob": [{
                        "tag": "outgoing",
                        "label": "You -> Bob",
                        "text": "Hello Bob",
                        "timestamp": "2026-11-28T10:00:00+00:00",
                        "message_id": "direct-1",
                    }],
                    "system": [{
                        "tag": "system",
                        "label": "Notice",
                        "text": "Signed in",
                        "timestamp": "2026-11-28T09:59:00+00:00",
                    }],
                },
            },
            "bob": {
                "chats": [{"key": "chat:alice", "name": "Alice"}],
                "messages": {
                    "chat:alice": [{
                        "tag": "incoming",
                        "label": "Alice",
                        "text": "Hello Bob",
                        "timestamp": "2026-11-28T10:00:00+00:00",
                        "message_id": "direct-1",
                    }],
                },
            },
        }
        groups = [{
            "message_id": "group-1",
            "group": "StudyTeam",
            "sender": "Alice",
            "text": "Group update",
            "timestamp": "2026-11-28T10:01:00+00:00",
        }]

        rows = build_history_rows(profiles, groups)

        self.assertEqual([row["kind"] for row in rows], [
            "System",
            "Direct",
            "Group",
        ])
        direct = rows[1]
        self.assertEqual(direct["sender"], "alice")
        self.assertEqual(direct["recipient"], "Bob")
        self.assertEqual(sum(row["kind"] == "Direct" for row in rows), 1)


if __name__ == "__main__":
    unittest.main()

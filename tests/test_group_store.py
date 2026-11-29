import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from group_store import GroupStore, GroupStoreError


class GroupStoreTests(unittest.TestCase):
    def test_persists_group_definitions_and_case_insensitive_members(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "groups.json"
            store = GroupStore(path)
            store.save({
                "studyteam": SimpleNamespace(
                    name="StudyTeam",
                    members={"alice", "bob"},
                ),
            })

            restored = GroupStore(path).load()

            self.assertEqual(restored, {
                "studyteam": {
                    "name": "StudyTeam",
                    "members": {"alice", "bob"},
                },
            })

    def test_rejects_malformed_group_data_without_replacing_it(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "groups.json"
            path.write_text(json.dumps({"groups": "invalid"}), encoding="utf-8")

            with self.assertRaises(GroupStoreError):
                GroupStore(path).load()

            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8")),
                {"groups": "invalid"},
            )


if __name__ == "__main__":
    unittest.main()

import json
import os
import tempfile
import threading
from pathlib import Path


DEFAULT_GROUP_PATH = Path(__file__).resolve().parent / "data" / "groups.json"


class GroupStoreError(ValueError):
    pass


class GroupStore:
    def __init__(self, path=DEFAULT_GROUP_PATH):
        self.path = Path(path)
        self.lock = threading.Lock()

    def load(self):
        with self.lock:
            if not self.path.exists():
                return {}
            try:
                with self.path.open("r", encoding="utf-8") as store_file:
                    data = json.load(store_file)
            except (OSError, json.JSONDecodeError) as exc:
                raise GroupStoreError(f"Could not read group store: {exc}") from exc

            if not isinstance(data, dict) or not isinstance(data.get("groups"), list):
                raise GroupStoreError("Group store has an invalid format.")

            groups = {}
            for entry in data["groups"]:
                if (
                    not isinstance(entry, dict)
                    or not isinstance(entry.get("name"), str)
                    or not isinstance(entry.get("members"), list)
                ):
                    raise GroupStoreError("Group store has an invalid format.")
                name = entry["name"].strip()
                members = entry["members"]
                if (
                    not name
                    or any(character.isspace() for character in name)
                    or any(
                        not isinstance(member, str)
                        or not member.strip()
                        or any(character.isspace() for character in member)
                        for member in members
                    )
                ):
                    raise GroupStoreError("Group store has an invalid format.")
                key = name.casefold()
                if key in groups:
                    raise GroupStoreError("Group store contains duplicate group names.")
                groups[key] = {
                    "name": name,
                    "members": {member.casefold() for member in members},
                }
            return groups

    def save(self, groups):
        data = {
            "groups": [
                {
                    "name": group.name,
                    "members": sorted(group.members),
                }
                for group in groups.values()
            ]
        }
        temporary_path = None
        with self.lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=self.path.parent,
                    prefix=f".{self.path.name}.",
                    suffix=".tmp",
                    delete=False,
                ) as temporary_file:
                    temporary_path = Path(temporary_file.name)
                    json.dump(data, temporary_file, ensure_ascii=False, indent=2)
                    temporary_file.write("\n")
                os.replace(temporary_path, self.path)
            except OSError as exc:
                raise GroupStoreError(f"Could not save group store: {exc}") from exc
            finally:
                if temporary_path is not None and temporary_path.exists():
                    try:
                        temporary_path.unlink()
                    except OSError as exc:
                        raise GroupStoreError(
                            f"Could not remove temporary group-store file: {exc}"
                        ) from exc

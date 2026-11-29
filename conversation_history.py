import json
import os
import tempfile
import copy
from datetime import datetime
from pathlib import Path


DEFAULT_HISTORY_PATH = Path.home() / ".classchat" / "conversations.json"
MAX_HISTORY_FILE_BYTES = 5 * 1024 * 1024


def _is_attachment_name(value):
    return (
        isinstance(value, str)
        and bool(value)
        and value not in {".", ".."}
        and "/" not in value
        and "\\" not in value
    )


class ConversationHistoryError(ValueError):
    pass


class ConversationHistory:
    def __init__(self, path=DEFAULT_HISTORY_PATH):
        self.path = Path(path)
        self.username_key = None
        self._data = {"users": {}}

    def read_profile(self, username):
        username_key = self._username_key(username)
        if not self.path.exists():
            return None
        try:
            if self.path.stat().st_size > MAX_HISTORY_FILE_BYTES:
                raise ConversationHistoryError(
                    "Local conversation history is too large to import."
                )
            with self.path.open("r", encoding="utf-8") as history_file:
                data = json.load(history_file)
        except ConversationHistoryError:
            raise
        except (OSError, json.JSONDecodeError) as exc:
            raise ConversationHistoryError(
                f"Could not read conversation history: {exc}"
            ) from exc
        if not isinstance(data, dict) or not isinstance(data.get("users"), dict):
            raise ConversationHistoryError(
                "Conversation history has an invalid format."
            )
        profile = data["users"].get(username_key)
        if profile is None:
            return None
        self._validate_profile(profile)
        return copy.deepcopy(profile)

    def remove_profile(self, username):
        username_key = self._username_key(username)
        if not self.path.exists():
            return False
        try:
            with self.path.open("r", encoding="utf-8") as history_file:
                data = json.load(history_file)
        except (OSError, json.JSONDecodeError) as exc:
            raise ConversationHistoryError(
                f"Could not read conversation history: {exc}"
            ) from exc
        if not isinstance(data, dict) or not isinstance(data.get("users"), dict):
            raise ConversationHistoryError(
                "Conversation history has an invalid format."
            )
        if username_key not in data["users"]:
            return False
        data["users"].pop(username_key)
        if not data["users"]:
            try:
                self.path.unlink()
            except OSError as exc:
                raise ConversationHistoryError(
                    f"Could not remove local conversation history: {exc}"
                ) from exc
            return True
        self._data = data
        self.username_key = username_key
        self._save()
        return True

    def load(self, username):
        self.username_key = username.casefold()
        if self.path.exists():
            try:
                with self.path.open("r", encoding="utf-8") as history_file:
                    data = json.load(history_file)
            except (OSError, json.JSONDecodeError) as exc:
                raise ConversationHistoryError(f"Could not read conversation history: {exc}") from exc
            if not isinstance(data, dict) or not isinstance(data.get("users"), dict):
                raise ConversationHistoryError("Conversation history has an invalid format.")
            self._data = data
        else:
            self._data = {"users": {}}

        profile = self._data["users"].setdefault(
            self.username_key,
            {"chats": [], "groups": [], "messages": {}},
        )
        self._validate_profile(profile)
        profile.setdefault("messages", {}).setdefault("system", [])
        if not any(item.get("key") == "system" for item in profile["chats"]):
            profile["chats"].insert(0, {"key": "system", "name": "System"})
        self._save()
        return self.conversations()

    @staticmethod
    def _validate_profile(profile):
        if (
            not isinstance(profile, dict)
            or not isinstance(profile.get("chats"), list)
            or not isinstance(profile.get("groups"), list)
            or not isinstance(profile.get("messages"), dict)
        ):
            raise ConversationHistoryError("User conversation history has an invalid format.")
        for collection in (profile["chats"], profile["groups"]):
            if any(
                not isinstance(item, dict)
                or not isinstance(item.get("key"), str)
                or not isinstance(item.get("name"), str)
                for item in collection
            ):
                raise ConversationHistoryError("Conversation list has an invalid format.")

    def _profile(self):
        if self.username_key is None:
            raise ConversationHistoryError("Conversation history has not been loaded.")
        return self._data["users"][self.username_key]

    def conversations(self):
        profile = self._profile()
        return {
            "chats": [item.copy() for item in profile["chats"]],
            "groups": [item.copy() for item in profile["groups"]],
        }

    def add_conversation(self, kind, name):
        if kind not in {"chat", "group"} or not isinstance(name, str) or not name.strip():
            raise ConversationHistoryError("Conversation type or name is invalid.")
        name = name.strip()
        key = "chat:" + name.casefold() if kind == "chat" else "group:" + name.casefold()
        profile = self._profile()
        collection = profile["chats"] if kind == "chat" else profile["groups"]
        if not any(item["key"] == key for item in collection):
            collection.append({"key": key, "name": name})
        profile["messages"].setdefault(key, [])
        self._save()
        return key

    def delete_conversation(self, kind, name):
        if kind not in {"chat", "group"} or not isinstance(name, str) or not name.strip():
            raise ConversationHistoryError("Conversation type or name is invalid.")
        name = name.strip()
        if kind == "chat" and name.casefold() == "system":
            raise ConversationHistoryError("The System conversation cannot be deleted.")
        key = "chat:" + name.casefold() if kind == "chat" else "group:" + name.casefold()
        profile = self._profile()
        collection = profile["chats"] if kind == "chat" else profile["groups"]
        original_count = len(collection)
        collection[:] = [item for item in collection if item["key"] != key]
        had_messages = key in profile["messages"]
        profile["messages"].pop(key, None)
        if len(collection) == original_count and not had_messages:
            return False
        self._save()
        return True

    def add_message(
        self,
        kind,
        name,
        tag,
        label,
        text,
        timestamp=None,
        attachment=None,
        message_id=None,
    ):
        if attachment is not None and not _is_attachment_name(attachment):
            raise ConversationHistoryError("Attachment name is invalid.")
        if message_id is not None and (
            not isinstance(message_id, str) or not message_id
        ):
            raise ConversationHistoryError("Message ID is invalid.")
        if kind == "system":
            key = "system"
        else:
            if kind not in {"chat", "group"} or not isinstance(name, str) or not name.strip():
                raise ConversationHistoryError("Conversation type or name is invalid.")
            name = name.strip()
            key = "chat:" + name.casefold() if kind == "chat" else "group:" + name.casefold()
        message = {
            "tag": tag,
            "label": label,
            "text": str(text),
            "timestamp": timestamp or datetime.now().isoformat(timespec="seconds"),
        }
        if attachment is not None:
            message["attachment"] = attachment
        if message_id is not None:
            message["message_id"] = message_id
        profile = self._profile()
        if kind != "system":
            collection = profile["chats"] if kind == "chat" else profile["groups"]
            if not any(item["key"] == key for item in collection):
                collection.append({"key": key, "name": name})
        messages = profile["messages"].setdefault(key, [])
        if message_id is not None:
            for existing in messages:
                if (
                    isinstance(existing, dict)
                    and existing.get("message_id") == message_id
                ):
                    return key, existing.copy()
        messages.append(message)
        self._save()
        return key, message

    def messages(self, key):
        messages = self._profile()["messages"].get(key, [])
        if not isinstance(messages, list) or any(
            not isinstance(message, dict)
            or any(
                not isinstance(message.get(field), str)
                for field in ("tag", "label", "text", "timestamp")
            )
            or (
                "attachment" in message
                and not _is_attachment_name(message["attachment"])
            )
            or (
                "message_id" in message
                and (
                    not isinstance(message["message_id"], str)
                    or not message["message_id"]
                )
            )
            for message in messages
        ):
            raise ConversationHistoryError("Conversation messages have an invalid format.")
        return [message.copy() for message in messages]

    def _save(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary_path = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=self.path.parent,
                    prefix=f".{self.path.name}.",
                    suffix=".tmp",
                    delete=False,
                ) as temporary_file:
                    temporary_path = Path(temporary_file.name)
                    json.dump(self._data, temporary_file, ensure_ascii=False, indent=2)
                    temporary_file.write("\n")
                os.replace(temporary_path, self.path)
            finally:
                if temporary_path is not None and temporary_path.exists():
                    temporary_path.unlink()
        except OSError as exc:
            raise ConversationHistoryError(f"Could not save conversation history: {exc}") from exc

    @staticmethod
    def _username_key(username):
        if not isinstance(username, str) or not username.strip():
            raise ConversationHistoryError("Username is invalid.")
        return username.strip().casefold()

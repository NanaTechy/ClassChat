import json
import os
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path


DEFAULT_GROUP_MESSAGE_PATH = (
    Path(__file__).resolve().parent / "data" / "group_messages.json"
)


class GroupMessageStoreError(ValueError):
    pass


class GroupMessageStore:
    def __init__(self, path=DEFAULT_GROUP_MESSAGE_PATH):
        self.path = Path(path)
        self.lock = threading.Lock()

    def append(self, group, sender, text, timestamp=None):
        if not isinstance(group, str) or not group.strip():
            raise GroupMessageStoreError("Group name is invalid.")
        if not isinstance(sender, str) or not sender.strip():
            raise GroupMessageStoreError("Sender is invalid.")
        if not isinstance(text, str):
            raise GroupMessageStoreError("Message text is invalid.")
        message = {
            "message_id": uuid.uuid4().hex,
            "group": group,
            "sender": sender,
            "text": text,
            "timestamp": timestamp or datetime.now(timezone.utc).isoformat(
                timespec="seconds"
            ),
        }
        with self.lock:
            messages = self._read()
            messages.append(message)
            self._write(messages)
        return message.copy()

    def messages(self, group):
        if not isinstance(group, str) or not group.strip():
            raise GroupMessageStoreError("Group name is invalid.")
        group_key = group.casefold()
        with self.lock:
            return [
                message.copy()
                for message in self._read()
                if message["group"].casefold() == group_key
            ]

    def all_messages(self):
        with self.lock:
            return [message.copy() for message in self._read()]

    def delete_group(self, group):
        if not isinstance(group, str) or not group.strip():
            raise GroupMessageStoreError("Group name is invalid.")
        group_key = group.casefold()
        with self.lock:
            messages = self._read()
            removed = [
                message
                for message in messages
                if message["group"].casefold() == group_key
            ]
            if removed:
                retained = [
                    message
                    for message in messages
                    if message["group"].casefold() != group_key
                ]
                self._write(retained)
            return [message.copy() for message in removed]

    def restore_messages(self, messages):
        if not messages:
            return
        with self.lock:
            current = self._read()
            existing_ids = {message["message_id"] for message in current}
            if any(message["message_id"] in existing_ids for message in messages):
                raise GroupMessageStoreError(
                    "Cannot restore group history with duplicate message IDs."
                )
            self._write(current + messages)

    def _read(self):
        if not self.path.exists():
            return []
        try:
            with self.path.open("r", encoding="utf-8") as store_file:
                data = json.load(store_file)
        except (OSError, json.JSONDecodeError) as exc:
            raise GroupMessageStoreError(
                f"Could not read group message history: {exc}"
            ) from exc
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("messages"), list)
            or any(
                not isinstance(message, dict)
                or not isinstance(message.get("message_id"), str)
                or not message["message_id"]
                or not isinstance(message.get("group"), str)
                or not message["group"].strip()
                or not isinstance(message.get("sender"), str)
                or not message["sender"].strip()
                or not isinstance(message.get("text"), str)
                or not isinstance(message.get("timestamp"), str)
                or not message["timestamp"]
                for message in data["messages"]
            )
        ):
            raise GroupMessageStoreError(
                "Group message history has an invalid format."
            )
        messages = data["messages"]
        if len({message["message_id"] for message in messages}) != len(messages):
            raise GroupMessageStoreError(
                "Group message history contains duplicate message IDs."
            )
        return messages

    def _write(self, messages):
        temporary_path = None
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
                json.dump(
                    {"messages": messages},
                    temporary_file,
                    ensure_ascii=False,
                    indent=2,
                )
                temporary_file.write("\n")
            os.replace(temporary_path, self.path)
        except OSError as exc:
            raise GroupMessageStoreError(
                f"Could not save group message history: {exc}"
            ) from exc
        finally:
            if temporary_path is not None and temporary_path.exists():
                try:
                    temporary_path.unlink()
                except OSError as exc:
                    raise GroupMessageStoreError(
                        f"Could not remove temporary group-history file: {exc}"
                    ) from exc

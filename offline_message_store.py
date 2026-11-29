import json
import os
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path


DEFAULT_OFFLINE_MESSAGE_PATH = Path(__file__).resolve().parent / "data" / "offline_messages.json"


class OfflineMessageStoreError(ValueError):
    pass


class OfflineMessageStore:
    def __init__(self, path=DEFAULT_OFFLINE_MESSAGE_PATH):
        self.path = Path(path)
        self.lock = threading.Lock()

    def enqueue(self, sender, receiver, text, timestamp=None, message_id=None):
        message = self._new_message(
            sender,
            receiver,
            text,
            timestamp,
            message_id,
        )
        with self.lock:
            messages = self._read()
            messages.append(message)
            self._write(messages)
        return message.copy()

    @staticmethod
    def _new_message(sender, receiver, text, timestamp=None, message_id=None):
        message = {
            "id": uuid.uuid4().hex,
            "sender": sender,
            "receiver": receiver,
            "receiver_key": receiver.casefold(),
            "timestamp": timestamp or datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "text": text,
        }
        if message_id is not None:
            message["message_id"] = message_id
        return message

    def pending(self, receiver):
        receiver_key = receiver.casefold()
        with self.lock:
            return [
                message.copy()
                for message in self._read()
                if message["receiver_key"] == receiver_key
            ]

    def delete_group(self, group):
        if not isinstance(group, str) or not group.strip():
            raise OfflineMessageStoreError("Group name is invalid.")
        group_key = group.casefold()
        with self.lock:
            messages = self._read()
            removed = [
                message
                for message in messages
                if message.get("status") == "group_message"
                and message["group"].casefold() == group_key
            ]
            if removed:
                removed_ids = {message["id"] for message in removed}
                self._write([
                    message
                    for message in messages
                    if message["id"] not in removed_ids
                ])
            return [message.copy() for message in removed]

    def restore_messages(self, messages):
        if not messages:
            return
        with self.lock:
            current = self._read()
            existing_ids = {message["id"] for message in current}
            if any(message["id"] in existing_ids for message in messages):
                raise OfflineMessageStoreError(
                    "Cannot restore offline messages with duplicate IDs."
                )
            self._write(current + messages)

    def remove(self, message_id):
        with self.lock:
            messages = self._read()
            remaining = [message for message in messages if message["id"] != message_id]
            if len(remaining) == len(messages):
                return False
            self._write(remaining)
            return True

    def _read(self):
        if not self.path.exists():
            return []
        try:
            with self.path.open("r", encoding="utf-8") as store_file:
                messages = json.load(store_file)
        except (OSError, json.JSONDecodeError) as exc:
            raise OfflineMessageStoreError(f"Could not read offline message store: {exc}") from exc
        if not isinstance(messages, list) or any(
            not isinstance(message, dict)
            or not isinstance(message.get("id"), str)
            or not isinstance(message.get("sender"), str)
            or not isinstance(message.get("receiver"), str)
            or not isinstance(message.get("receiver_key"), str)
            or not isinstance(message.get("timestamp"), str)
            or not isinstance(message.get("text"), str)
            or (
                "message_id" in message
                and (
                    not isinstance(message["message_id"], str)
                    or not message["message_id"]
                )
            )
            or (
                "status" in message
                and (
                    not isinstance(message["status"], str)
                    or message["status"] not in {"message", "group_message"}
                )
            )
            or (
                message.get("status") == "group_message"
                and (
                    not isinstance(message.get("group"), str)
                    or not message["group"].strip()
                )
            )
            for message in messages
        ):
            raise OfflineMessageStoreError("Offline message store has an invalid format.")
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
                json.dump(messages, temporary_file, ensure_ascii=False, indent=2)
                temporary_file.write("\n")
            os.replace(temporary_path, self.path)
        except OSError as exc:
            raise OfflineMessageStoreError(f"Could not save offline message store: {exc}") from exc
        finally:
            if temporary_path is not None and temporary_path.exists():
                try:
                    temporary_path.unlink()
                except OSError as exc:
                    raise OfflineMessageStoreError(
                        f"Could not remove temporary offline-message file: {exc}"
                    ) from exc

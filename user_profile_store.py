import copy
import json
import os
import tempfile
import threading
import uuid
from pathlib import Path


DEFAULT_PROFILE_PATH = Path(__file__).resolve().parent / "data" / "user_profiles.json"
MAX_PROFILE_BYTES = 5 * 1024 * 1024
MAX_STORED_PROFILE_BYTES = 8 * 1024 * 1024
MAX_MESSAGE_TEXT_LENGTH = 1_000_000
MAX_PROFILE_MESSAGES = 100_000


class UserProfileStoreError(ValueError):
    pass


class UserProfileStore:
    def __init__(self, path=DEFAULT_PROFILE_PATH):
        self.path = Path(path)
        self.lock = threading.Lock()

    def get_profile(self, username):
        username_key = self._username_key(username)
        with self.lock:
            users = self._read()
            return copy.deepcopy(users.get(username_key, self._empty_profile()))

    def all_profiles(self):
        with self.lock:
            return copy.deepcopy(self._read())

    def add_contact(self, username, contact):
        username_key = self._username_key(username)
        contact_name = self._contact_name(contact)
        contact_key = contact_name.casefold()
        if contact_key == username_key or contact_key == "system":
            raise UserProfileStoreError("Contact name is invalid.")

        with self.lock:
            users = self._read()
            profile = users.setdefault(username_key, self._empty_profile())
            if not any(
                item["name"].casefold() == contact_key
                for item in profile["chats"]
            ):
                profile["chats"].append(
                    {"key": f"chat:{contact_key}", "name": contact_name}
                )
            users[username_key] = profile
            self._write(users)

    def delete_contact(self, username, contact):
        username_key = self._username_key(username)
        contact_name = self._contact_name(contact)
        contact_key = contact_name.casefold()
        with self.lock:
            users = self._read()
            profile = users.setdefault(username_key, self._empty_profile())
            profile["chats"] = [
                item
                for item in profile["chats"]
                if item["name"].casefold() != contact_key
            ]
            profile["messages"].pop(f"chat:{contact_key}", None)
            users[username_key] = profile
            self._write(users)

    def append_direct_message(
        self,
        sender,
        receiver,
        text,
        timestamp,
        message_id=None,
        attachment=None,
    ):
        sender_key = self._username_key(sender)
        receiver_key = self._username_key(receiver)
        message = self._new_message(
            tag="outgoing",
            label=f"You -> {receiver}",
            text=text,
            timestamp=timestamp,
            message_id=message_id,
            attachment=attachment,
        )
        incoming = dict(message)
        incoming["tag"] = "incoming"
        incoming["label"] = sender

        with self.lock:
            users = self._read()
            sender_profile = users.setdefault(
                sender_key,
                self._empty_profile(),
            )
            receiver_profile = users.setdefault(
                receiver_key,
                self._empty_profile(),
            )
            self._ensure_contact(sender_profile, receiver, receiver_key)
            self._ensure_contact(receiver_profile, sender, sender_key)
            added = self._append_message(
                sender_profile,
                f"chat:{receiver_key}",
                message,
            )
            if not added:
                return False
            self._append_message(
                receiver_profile,
                f"chat:{sender_key}",
                incoming,
            )
            users[sender_key] = sender_profile
            users[receiver_key] = receiver_profile
            self._write(users)
            return True

    def append_system_message(self, username, message):
        username_key = self._username_key(username)
        normalized = self._normalize_message(message)
        if not normalized.get("message_id"):
            normalized["message_id"] = str(uuid.uuid4())
        with self.lock:
            users = self._read()
            profile = users.setdefault(username_key, self._empty_profile())
            self._append_message(profile, "system", normalized)
            users[username_key] = profile
            self._write(users)
            return copy.deepcopy(normalized)

    def append_direct_event(self, sender, receiver, outgoing, incoming):
        sender_key = self._username_key(sender)
        receiver_key = self._username_key(receiver)
        outgoing_message = self._normalize_message(outgoing)
        incoming_message = self._normalize_message(incoming)
        if (
            outgoing_message.get("message_id") is None
            or outgoing_message.get("message_id")
            != incoming_message.get("message_id")
        ):
            raise UserProfileStoreError("Direct conversation event ID is invalid.")

        with self.lock:
            users = self._read()
            sender_profile = users.setdefault(
                sender_key,
                self._empty_profile(),
            )
            receiver_profile = users.setdefault(
                receiver_key,
                self._empty_profile(),
            )
            self._ensure_contact(sender_profile, receiver, receiver_key)
            self._ensure_contact(receiver_profile, sender, sender_key)
            sender_added = self._append_message(
                sender_profile,
                f"chat:{receiver_key}",
                outgoing_message,
            )
            receiver_added = self._append_message(
                receiver_profile,
                f"chat:{sender_key}",
                incoming_message,
            )
            if sender_added or receiver_added:
                users[sender_key] = sender_profile
                users[receiver_key] = receiver_profile
                self._write(users)

    def merge_legacy_profile(self, username, legacy_profile):
        username_key = self._username_key(username)
        try:
            serialized = json.dumps(legacy_profile, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise UserProfileStoreError(
                "Local conversation history has an invalid format."
            ) from exc
        if len(serialized.encode("utf-8")) > MAX_PROFILE_BYTES:
            raise UserProfileStoreError(
                "Local conversation history is too large to import."
            )
        if not isinstance(legacy_profile, dict):
            raise UserProfileStoreError(
                "Local conversation history has an invalid format."
            )

        contacts = []
        seen_contacts = set()
        raw_chats = legacy_profile.get("chats", [])
        if not isinstance(raw_chats, list):
            raise UserProfileStoreError(
                "Local conversation history has an invalid format."
            )
        for item in raw_chats:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            try:
                contact_name = self._contact_name(name)
            except UserProfileStoreError:
                continue
            key = contact_name.casefold()
            if key in (username_key, "system") or key in seen_contacts:
                continue
            seen_contacts.add(key)
            contacts.append(
                {"key": f"chat:{key}", "name": contact_name}
            )

        messages_by_key = legacy_profile.get("messages", {})
        if not isinstance(messages_by_key, dict):
            raise UserProfileStoreError(
                "Local conversation history has an invalid format."
            )
        legacy_messages = {}
        message_count = 0
        for conversation_key, messages in messages_by_key.items():
            if not isinstance(conversation_key, str) or not isinstance(messages, list):
                continue
            if conversation_key == "system":
                target_key = "system"
            elif conversation_key.startswith("chat:"):
                name = conversation_key[5:]
                if not name or name.casefold() not in seen_contacts:
                    continue
                target_key = f"chat:{name.casefold()}"
            else:
                continue
            normalized_messages = []
            for entry in messages:
                message_count += 1
                if message_count > MAX_PROFILE_MESSAGES:
                    raise UserProfileStoreError(
                        "Local conversation history contains too many messages."
                    )
                try:
                    normalized_messages.append(self._normalize_message(entry))
                except UserProfileStoreError:
                    continue
            if normalized_messages:
                legacy_messages[target_key] = normalized_messages

        with self.lock:
            users = self._read()
            profile = users.setdefault(username_key, self._empty_profile())
            existing_names = {
                item["name"].casefold()
                for item in profile["chats"]
            }
            for item in contacts:
                if item["name"].casefold() not in existing_names:
                    profile["chats"].append(item)
                    existing_names.add(item["name"].casefold())
            for conversation_key, messages in legacy_messages.items():
                for message in messages:
                    self._append_message(profile, conversation_key, message)
            users[username_key] = profile
            self._write(users)

    @classmethod
    def _normalize_message(cls, message):
        if not isinstance(message, dict):
            raise UserProfileStoreError("Message has an invalid format.")
        tag = message.get("tag")
        label = message.get("label")
        text = message.get("text")
        timestamp = message.get("timestamp")
        if (
            not isinstance(tag, str)
            or len(tag) > 64
            or not isinstance(label, str)
            or len(label) > 256
            or not isinstance(text, str)
            or len(text) > MAX_MESSAGE_TEXT_LENGTH
            or not isinstance(timestamp, str)
            or len(timestamp) > 128
        ):
            raise UserProfileStoreError("Message has an invalid format.")
        normalized = {
            "tag": tag,
            "label": label,
            "text": text,
            "timestamp": timestamp,
        }
        message_id = message.get("message_id")
        if isinstance(message_id, str) and len(message_id) <= 128:
            normalized["message_id"] = message_id
        attachment = message.get("attachment")
        if attachment is not None:
            normalized["attachment"] = cls._attachment_name(attachment)
        return normalized

    @classmethod
    def _new_message(
        cls,
        tag,
        label,
        text,
        timestamp,
        message_id=None,
        attachment=None,
    ):
        message = {
            "tag": tag,
            "label": label,
            "text": text,
            "timestamp": timestamp,
        }
        if message_id is not None:
            message["message_id"] = message_id
        if attachment is not None:
            message["attachment"] = attachment
        return cls._normalize_message(message)

    @staticmethod
    def _append_message(profile, conversation_key, message):
        messages = profile["messages"].setdefault(conversation_key, [])
        message_id = message.get("message_id")
        if message_id is not None and any(
            existing.get("message_id") == message_id for existing in messages
        ):
            return False
        if message_id is None and message in messages:
            return False
        message_count = sum(
            len(conversation_messages)
            for conversation_messages in profile["messages"].values()
        )
        if message_count >= MAX_PROFILE_MESSAGES:
            raise UserProfileStoreError(
                "Conversation history has reached its message limit."
            )
        messages.append(message)
        return True

    def _read(self):
        if not self.path.exists():
            return {}
        try:
            with self.path.open("r", encoding="utf-8") as store_file:
                data = json.load(store_file)
        except (OSError, json.JSONDecodeError) as exc:
            raise UserProfileStoreError(
                f"Could not read conversation store: {exc}"
            ) from exc
        users = data.get("users") if isinstance(data, dict) else None
        if not isinstance(users, dict):
            raise UserProfileStoreError(
                "Conversation store has an invalid format."
            )
        for username_key, profile in users.items():
            if (
                not isinstance(username_key, str)
                or not username_key
                or username_key != username_key.casefold()
                or not isinstance(profile, dict)
                or not isinstance(profile.get("chats"), list)
                or not isinstance(profile.get("messages"), dict)
            ):
                raise UserProfileStoreError(
                    "Conversation store has an invalid format."
                )
            contact_keys = set()
            for item in profile["chats"]:
                if not isinstance(item, dict):
                    raise UserProfileStoreError(
                        "Conversation store has an invalid format."
                    )
                try:
                    name = UserProfileStore._contact_name(item.get("name"))
                except UserProfileStoreError as exc:
                    raise UserProfileStoreError(
                        "Conversation store has an invalid format."
                    ) from exc
                key = f"chat:{name.casefold()}"
                if (
                    name.casefold() in {username_key, "system"}
                    or item.get("key") != key
                    or key in contact_keys
                ):
                    raise UserProfileStoreError(
                        "Conversation store has an invalid format."
                    )
                contact_keys.add(key)
            message_count = 0
            for conversation_key, entries in profile["messages"].items():
                if (
                    not isinstance(conversation_key, str)
                    or (
                        conversation_key != "system"
                        and conversation_key not in contact_keys
                    )
                    or not isinstance(entries, list)
                ):
                    raise UserProfileStoreError(
                        "Conversation store has an invalid format."
                    )
                message_count += len(entries)
                if message_count > MAX_PROFILE_MESSAGES:
                    raise UserProfileStoreError(
                        "Conversation store has too many messages."
                    )
                try:
                    for entry in entries:
                        UserProfileStore._normalize_message(entry)
                except UserProfileStoreError as exc:
                    raise UserProfileStoreError(
                        "Conversation store has an invalid format."
                    ) from exc
        return users

    def _write(self, users):
        temporary_path = None
        try:
            for profile in users.values():
                profile_size = len(
                    json.dumps(profile, ensure_ascii=True).encode("utf-8")
                )
                if profile_size > MAX_STORED_PROFILE_BYTES:
                    raise UserProfileStoreError(
                        "Server conversation history has reached its size limit."
                    )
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
                json.dump({"users": users}, temporary_file, indent=2)
                temporary_file.write("\n")
            os.replace(temporary_path, self.path)
            if os.name != "nt":
                os.chmod(self.path, 0o600)
        except UserProfileStoreError:
            raise
        except (OSError, UnicodeError, TypeError, ValueError) as exc:
            raise UserProfileStoreError(
                f"Could not save conversation store: {exc}"
            ) from exc
        finally:
            if temporary_path is not None and temporary_path.exists():
                try:
                    temporary_path.unlink()
                except OSError as exc:
                    raise UserProfileStoreError(
                        f"Could not remove temporary conversation-store file: {exc}"
                    ) from exc

    @staticmethod
    def _username_key(username):
        if (
            not isinstance(username, str)
            or not username.strip()
            or len(username.strip()) > 64
            or any(character.isspace() for character in username)
        ):
            raise UserProfileStoreError("Username is invalid.")
        return username.strip().casefold()

    @staticmethod
    def _contact_name(contact):
        if (
            not isinstance(contact, str)
            or not contact.strip()
            or len(contact) > 64
            or any(character.isspace() for character in contact)
        ):
            raise UserProfileStoreError("Contact name is invalid.")
        return contact.strip()

    @staticmethod
    def _attachment_name(attachment):
        if not isinstance(attachment, str) or not attachment or len(attachment) > 512:
            raise UserProfileStoreError("Attachment name is invalid.")
        if (
            "/" in attachment
            or "\\" in attachment
            or attachment in (".", "..")
        ):
            raise UserProfileStoreError("Attachment name is invalid.")
        return attachment

    @staticmethod
    def _ensure_contact(profile, name, key):
        if not any(
            item["name"].casefold() == key
            for item in profile["chats"]
        ):
            profile["chats"].append(
                {"key": f"chat:{key}", "name": name}
            )

    @staticmethod
    def _empty_profile():
        return {"chats": [], "messages": {}}

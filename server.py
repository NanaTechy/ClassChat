import argparse
import hashlib
import logging
import os
import socket
import string
import threading
import time
import uuid
import weakref
from datetime import datetime, timezone
from pathlib import Path

from file_transfer import FileTransferError, validate_file_name
from group_message_store import GroupMessageStore, GroupMessageStoreError
from group_store import GroupStore, GroupStoreError
from offline_message_store import OfflineMessageStore, OfflineMessageStoreError
from password_store import PasswordStore, PasswordStoreError
from registered_user_store import RegisteredUserStore, RegisteredUserStoreError
from user_profile_store import UserProfileStore, UserProfileStoreError
from protocol import (
    MessageReader,
    ProtocolError,
    decode_file_chunk,
    make_file_abort_message,
    send_message,
)
from transport_security import create_server_ssl_context


HOST = "127.0.0.1"
PORT = 5000
SOCKET_POLL_INTERVAL = 0.25
TLS_HANDSHAKE_TIMEOUT = 10.0
logger = logging.getLogger(__name__)
active_clients = {}
active_groups = {}
clients_lock = threading.Lock()
presence_lock = threading.Lock()
offline_delivery_locks = weakref.WeakValueDictionary()
offline_delivery_locks_lock = threading.Lock()
group_operation_locks = weakref.WeakValueDictionary()
group_operation_locks_lock = threading.Lock()
MAX_ACTIVE_FILE_TRANSFERS = 16
MAX_REJECTED_FILE_TRANSFERS = 256
GROUP_STORE = GroupStore()
GROUP_MESSAGE_STORE = GroupMessageStore()
OFFLINE_MESSAGE_STORE = OfflineMessageStore()
REGISTERED_USER_STORE = RegisteredUserStore()
PASSWORD_STORE = PasswordStore()
USER_PROFILE_STORE = UserProfileStore()


class ClientSession:
    def __init__(self, username, client_socket):
        self.username = username
        self.socket = client_socket
        self.send_lock = threading.Lock()
        self.presence_subscribed = False
        self.file_transfers = {}
        self.rejected_file_transfers = set()

    def send(self, message):
        with self.send_lock:
            send_message(self.socket, message)


class ChatGroup:
    def __init__(self, name, members):
        self.name = name
        self.members = set(members)


def send_error(client_socket, text, session=None):
    message = {"status": "error", "text": text}
    if session is None:
        send_message(client_socket, message)
    else:
        session.send(message)


def normalize_group_name(group_name):
    if not isinstance(group_name, str):
        return None
    group_name = group_name.strip()
    if not group_name or any(character.isspace() for character in group_name):
        return None
    return group_name


def remove_unavailable_client(username_key, session):
    with presence_lock:
        with clients_lock:
            if active_clients.get(username_key) is not session:
                return
            active_clients.pop(username_key)
            recipients = [
                client
                for client in active_clients.values()
                if client.presence_subscribed
            ]
        _send_presence_update(recipients, session.username, False)
        _broadcast_group_presence(username_key, session.username, False)


def _send_presence_update(recipients, username, online):
    message = {
        "status": "presence_update",
        "username": username,
        "online": online,
    }
    for recipient in recipients:
        try:
            recipient.send(message)
        except OSError as exc:
            logger.debug(
                "Could not send presence update to %s: %s",
                recipient.username,
                exc,
            )


def _broadcast_group_presence(username_key, username, online):
    with clients_lock:
        group_keys = [
            group_key
            for group_key, group in active_groups.items()
            if username_key in group.members
        ]

    text = (
        f"{username} is now online."
        if online
        else f"{username} has left the chat."
    )
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for group_key in group_keys:
        with group_operation_lock(group_key):
            with clients_lock:
                group = active_groups.get(group_key)
                if group is None or username_key not in group.members:
                    continue
                member_keys = sorted(group.members)
                group_name = group.name
                recipients = [
                    (member_key, active_clients[member_key])
                    for member_key in member_keys
                    if member_key in active_clients
                ]

            try:
                stored_message = GROUP_MESSAGE_STORE.append(
                    group_name,
                    "System",
                    text,
                    timestamp,
                )
            except GroupMessageStoreError:
                logger.exception(
                    "Could not save group presence notice for %s",
                    group_name,
                )
                continue

            notice = {
                "status": "group_message",
                "group": group_name,
                "sender": "System",
                "text": text,
                "timestamp": timestamp,
                "message_id": stored_message["message_id"],
            }
            for _, recipient in recipients:
                try:
                    recipient.send(notice)
                except OSError as exc:
                    logger.debug(
                        "Could not send group presence notice to %s: %s",
                        recipient.username,
                        exc,
                    )


def handle_presence_subscribe(session, username_key):
    with presence_lock:
        with clients_lock:
            if active_clients.get(username_key) is not session:
                return
            session.presence_subscribed = True
            online_users = sorted(
                (
                    client.username
                    for client in active_clients.values()
                    if client is not session
                ),
                key=str.casefold,
            )
        session.send({
            "status": "presence_snapshot",
            "users": online_users,
        })


def handle_profile_sync(session, username_key, message):
    imported = False
    import_error = None
    if "legacy_profile" in message:
        try:
            USER_PROFILE_STORE.merge_legacy_profile(
                session.username,
                message["legacy_profile"],
            )
        except UserProfileStoreError as exc:
            import_error = str(exc)
            logger.warning(
                "Could not import legacy conversation history for %s: %s",
                session.username,
                exc,
            )
        else:
            imported = True

    try:
        profile = USER_PROFILE_STORE.get_profile(session.username)
    except UserProfileStoreError as exc:
        logger.exception("Could not load conversation history for %s", session.username)
        send_error(
            session.socket,
            f"Could not load server conversation history: {exc}",
            session,
        )
        return

    with clients_lock:
        groups = [
            {"key": f"group:{group.name.casefold()}", "name": group.name}
            for group in active_groups.values()
            if username_key in group.members
        ]
    session.send({
        "status": "profile_snapshot",
        "chats": profile["chats"],
        "groups": groups,
        "messages": profile["messages"],
        "legacy_imported": imported,
        "legacy_import_error": import_error,
    })


def handle_contact_add(session, message):
    contact = message.get("contact")
    if not isinstance(contact, str) or not contact.strip():
        send_error(session.socket, "A contact username is required.", session)
        return
    contact = contact.strip()
    if contact.casefold() == "system":
        send_error(session.socket, "The username 'System' is reserved.", session)
        return
    try:
        USER_PROFILE_STORE.add_contact(session.username, contact)
    except UserProfileStoreError as exc:
        logger.exception(
            "Could not add contact %s for %s",
            contact,
            session.username,
        )
        send_error(session.socket, f"Could not add contact: {exc}", session)
        return
    session.send({"status": "contact_added", "contact": contact})


def handle_conversation_delete(session, message):
    contact = message.get("contact")
    if not isinstance(contact, str) or not contact.strip():
        send_error(session.socket, "A contact username is required.", session)
        return
    try:
        USER_PROFILE_STORE.delete_contact(session.username, contact.strip())
    except UserProfileStoreError as exc:
        logger.exception(
            "Could not delete contact %s for %s",
            contact,
            session.username,
        )
        send_error(session.socket, f"Could not delete conversation: {exc}", session)
        return
    session.send({
        "status": "conversation_deleted",
        "kind": "chat",
        "name": contact.strip(),
    })


def handle_profile_system_message(session, message):
    try:
        stored_message = USER_PROFILE_STORE.append_system_message(
            session.username,
            message.get("message"),
        )
    except UserProfileStoreError as exc:
        logger.exception(
            "Could not save system history for %s",
            session.username,
        )
        send_error(session.socket, f"Could not save conversation history: {exc}", session)
        return
    session.send({
        "status": "profile_system_saved",
        "message_id": stored_message["message_id"],
    })


def load_group_state():
    stored_groups = GROUP_STORE.load()
    empty_groups = [
        group["name"]
        for group in stored_groups.values()
        if not group["members"]
    ]
    for group_name in empty_groups:
        OFFLINE_MESSAGE_STORE.delete_group(group_name)
        GROUP_MESSAGE_STORE.delete_group(group_name)

    loaded_groups = {
        key: ChatGroup(group["name"], group["members"])
        for key, group in stored_groups.items()
        if group["members"]
    }
    with clients_lock:
        active_groups.clear()
        active_groups.update(loaded_groups)
        if empty_groups:
            GROUP_STORE.save(active_groups)


def offline_delivery_lock(username_key):
    with offline_delivery_locks_lock:
        lock = offline_delivery_locks.get(username_key)
        if lock is None:
            lock = threading.Lock()
            offline_delivery_locks[username_key] = lock
        return lock


def group_operation_lock(group_key):
    with group_operation_locks_lock:
        lock = group_operation_locks.get(group_key)
        if lock is None:
            lock = threading.Lock()
            group_operation_locks[group_key] = lock
        return lock


def deliver_group_history(session, group_name):
    try:
        messages = GROUP_MESSAGE_STORE.messages(group_name)
    except GroupMessageStoreError as exc:
        logger.exception("Could not load history for group %s", group_name)
        send_error(
            session.socket,
            f"Could not load history for group '{group_name}': {exc}",
            session,
        )
        return False

    for stored in messages:
        session.send({
            "status": "group_message",
            "group": stored["group"],
            "sender": stored["sender"],
            "text": stored["text"],
            "timestamp": stored["timestamp"],
            "message_id": stored["message_id"],
            "history": True,
        })
    return True


def valid_transfer_id(transfer_id):
    return (
        isinstance(transfer_id, str)
        and bool(transfer_id)
        and len(transfer_id) <= 64
        and not any(character.isspace() for character in transfer_id)
    )


def remember_rejected_transfer(session, transfer_id):
    if len(session.rejected_file_transfers) >= MAX_REJECTED_FILE_TRANSFERS:
        session.rejected_file_transfers.pop()
    session.rejected_file_transfers.add(transfer_id)


def reject_file_transfer(
    session,
    transfer_id,
    reason,
    recipient=None,
    ignore_following=True,
):
    transfer = session.file_transfers.pop(transfer_id, None)
    if recipient is None and transfer is not None:
        with clients_lock:
            recipient = active_clients.get(transfer["receiver_key"])
    if ignore_following:
        remember_rejected_transfer(session, transfer_id)
    if recipient is not None:
        try:
            recipient.send(make_file_abort_message(
                session.username,
                recipient.username,
                transfer_id,
                reason,
            ))
        except OSError as exc:
            logger.debug("Could not abort file transfer for %s: %s", recipient.username, exc)
    send_error(session.socket, reason, session)


def handle_file_start(session, username_key, message):
    sender = message.get("sender")
    transfer_id = message.get("transfer_id")
    receiver = message.get("receiver")
    filename = message.get("filename")
    size = message.get("size")
    checksum = message.get("sha256")

    if not isinstance(sender, str) or sender.casefold() != username_key:
        send_error(session.socket, "Sender does not match the registered username.", session)
        return
    if not valid_transfer_id(transfer_id):
        send_error(session.socket, "File transfer ID is invalid.", session)
        return
    if transfer_id in session.file_transfers or transfer_id in session.rejected_file_transfers:
        send_error(session.socket, "File transfer ID is already in use.", session)
        return
    if len(session.file_transfers) >= MAX_ACTIVE_FILE_TRANSFERS:
        reject_file_transfer(session, transfer_id, "Too many active file transfers.")
        return
    if not isinstance(receiver, str) or not receiver.strip():
        reject_file_transfer(session, transfer_id, "A recipient username is required.")
        return
    try:
        validate_file_name(filename)
    except FileTransferError as exc:
        reject_file_transfer(session, transfer_id, str(exc))
        return
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        reject_file_transfer(session, transfer_id, "File size is invalid.")
        return
    if (
        not isinstance(checksum, str)
        or len(checksum) != 64
        or any(character not in string.hexdigits for character in checksum)
    ):
        reject_file_transfer(session, transfer_id, "File checksum is invalid.")
        return

    receiver_name = receiver.strip()
    receiver_key = receiver_name.casefold()
    with clients_lock:
        recipient = active_clients.get(receiver_key)
    if recipient is None:
        reject_file_transfer(
            session,
            transfer_id,
            f"User '{receiver_name}' is offline or does not exist.",
        )
        return

    session.file_transfers[transfer_id] = {
        "receiver_key": receiver_key,
        "filename": filename,
        "size": size,
        "checksum": checksum.casefold(),
        "digest": hashlib.sha256(),
        "bytes_sent": 0,
        "next_index": 0,
    }
    try:
        recipient.send(message)
    except OSError as exc:
        remove_unavailable_client(receiver_key, recipient)
        reject_file_transfer(
            session,
            transfer_id,
            f"User '{recipient.username}' is no longer available.",
        )
        logger.debug("Could not start file transfer: %s", exc)


def handle_file_chunk(session, username_key, message):
    sender = message.get("sender")
    transfer_id = message.get("transfer_id")
    if not isinstance(sender, str) or sender.casefold() != username_key:
        send_error(session.socket, "Sender does not match the registered username.", session)
        return
    if not valid_transfer_id(transfer_id):
        send_error(session.socket, "File transfer ID is invalid.", session)
        return
    if transfer_id in session.rejected_file_transfers:
        return
    transfer = session.file_transfers.get(transfer_id)
    if transfer is None:
        reject_file_transfer(session, transfer_id, "File transfer was not started.")
        return

    index = message.get("index")
    if (
        not isinstance(index, int)
        or isinstance(index, bool)
        or index != transfer["next_index"]
    ):
        reject_file_transfer(session, transfer_id, "File chunks arrived out of order.")
        return
    try:
        chunk = decode_file_chunk(message)
    except ProtocolError as exc:
        reject_file_transfer(session, transfer_id, str(exc))
        return
    if transfer["bytes_sent"] + len(chunk) > transfer["size"]:
        reject_file_transfer(session, transfer_id, "File data exceeds the declared size.")
        return

    with clients_lock:
        recipient = active_clients.get(transfer["receiver_key"])
    if recipient is None:
        reject_file_transfer(session, transfer_id, "File recipient disconnected.")
        return
    try:
        recipient.send(message)
    except OSError as exc:
        remove_unavailable_client(transfer["receiver_key"], recipient)
        reject_file_transfer(session, transfer_id, "File recipient disconnected.")
        logger.debug("Could not relay file chunk: %s", exc)
        return
    transfer["digest"].update(chunk)
    transfer["bytes_sent"] += len(chunk)
    transfer["next_index"] += 1


def handle_file_end(session, username_key, message):
    sender = message.get("sender")
    transfer_id = message.get("transfer_id")
    if not isinstance(sender, str) or sender.casefold() != username_key:
        send_error(session.socket, "Sender does not match the registered username.", session)
        return
    if not valid_transfer_id(transfer_id):
        send_error(session.socket, "File transfer ID is invalid.", session)
        return
    if transfer_id in session.rejected_file_transfers:
        session.rejected_file_transfers.discard(transfer_id)
        return
    transfer = session.file_transfers.get(transfer_id)
    if transfer is None:
        send_error(session.socket, "File transfer was not started.", session)
        return
    byte_count = message.get("byte_count")
    if (
        not isinstance(byte_count, int)
        or isinstance(byte_count, bool)
        or byte_count != transfer["size"]
        or transfer["bytes_sent"] != transfer["size"]
    ):
        reject_file_transfer(
            session,
            transfer_id,
            "File byte count does not match its metadata.",
            ignore_following=False,
        )
        return
    if transfer["digest"].hexdigest() != transfer["checksum"]:
        reject_file_transfer(
            session,
            transfer_id,
            "File checksum does not match its metadata.",
            ignore_following=False,
        )
        return

    with clients_lock:
        recipient = active_clients.get(transfer["receiver_key"])
    if recipient is None:
        reject_file_transfer(
            session,
            transfer_id,
            "File recipient disconnected.",
            ignore_following=False,
        )
        return
    try:
        recipient.send(message)
    except OSError as exc:
        remove_unavailable_client(transfer["receiver_key"], recipient)
        reject_file_transfer(
            session,
            transfer_id,
            "File recipient disconnected.",
            ignore_following=False,
        )
        logger.debug("Could not relay file end marker: %s", exc)
        return
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    filename = transfer["filename"]
    try:
        USER_PROFILE_STORE.append_direct_event(
            session.username,
            recipient.username,
            {
                "tag": "system",
                "label": "File transfer",
                "text": (
                    f"Sent {filename} to {recipient.username} "
                    f"({transfer['size']} bytes)."
                ),
                "timestamp": timestamp,
                "message_id": transfer_id,
            },
            {
                "tag": "system",
                "label": "File received",
                "text": (
                    f"Received {filename} from {session.username} "
                    f"({transfer['size']} bytes). Saved in Downloads."
                ),
                "timestamp": timestamp,
                "message_id": transfer_id,
                "attachment": filename,
            },
        )
    except UserProfileStoreError as exc:
        logger.exception(
            "Could not save file-transfer history for %s and %s",
            session.username,
            recipient.username,
        )
        send_error(
            session.socket,
            f"File was delivered, but its history could not be saved: {exc}",
            session,
        )
    session.file_transfers.pop(transfer_id, None)


def handle_file_abort(session, username_key, message):
    sender = message.get("sender")
    transfer_id = message.get("transfer_id")
    if not isinstance(sender, str) or sender.casefold() != username_key:
        send_error(session.socket, "Sender does not match the registered username.", session)
        return
    if not valid_transfer_id(transfer_id):
        send_error(session.socket, "File transfer ID is invalid.", session)
        return
    if transfer_id in session.rejected_file_transfers:
        session.rejected_file_transfers.discard(transfer_id)
        return
    transfer = session.file_transfers.pop(transfer_id, None)
    if transfer is None:
        return
    with clients_lock:
        recipient = active_clients.get(transfer["receiver_key"])
    if recipient is not None:
        try:
            recipient.send(message)
        except OSError as exc:
            remove_unavailable_client(transfer["receiver_key"], recipient)
            logger.debug("Could not relay file abort: %s", exc)


def abort_session_file_transfers(session):
    for transfer_id, transfer in tuple(session.file_transfers.items()):
        with clients_lock:
            recipient = active_clients.get(transfer["receiver_key"])
        if recipient is not None:
            try:
                recipient.send(make_file_abort_message(
                    session.username,
                    recipient.username,
                    transfer_id,
                    "Sender disconnected before the transfer finished.",
                ))
            except OSError as exc:
                logger.debug("Could not abort file transfer for %s: %s", recipient.username, exc)
    session.file_transfers.clear()
    session.rejected_file_transfers.clear()


def handle_group_create(session, username_key, raw_group_name):
    group_name = normalize_group_name(raw_group_name)
    if group_name is None:
        send_error(session.socket, "Group names must be non-empty and contain no whitespace.", session)
        return

    group_key = group_name.casefold()
    store_error = None
    with group_operation_lock(group_key):
        with clients_lock:
            duplicate = group_key in active_groups
            if not duplicate:
                active_groups[group_key] = ChatGroup(group_name, {username_key})
                try:
                    GROUP_STORE.save(active_groups)
                except GroupStoreError as exc:
                    active_groups.pop(group_key)
                    store_error = exc
    if duplicate:
        send_error(session.socket, f"Group '{group_name}' already exists.", session)
        return
    if store_error is not None:
        logger.error("Could not save group %s: %s", group_name, store_error)
        send_error(session.socket, f"Could not save group '{group_name}': {store_error}", session)
        return

    session.send({
        "status": "ack",
        "text": f"Created group '{group_name}'.",
    })
    logger.info("%s created group %s", session.username, group_name)


def handle_group_join(session, username_key, raw_group_name):
    group_name = normalize_group_name(raw_group_name)
    if group_name is None:
        send_error(session.socket, "Group names must be non-empty and contain no whitespace.", session)
        return

    group_key = group_name.casefold()
    store_error = None
    with group_operation_lock(group_key):
        with clients_lock:
            group = active_groups.get(group_key)
            if group is not None:
                if username_key not in group.members:
                    group.members.add(username_key)
                    try:
                        GROUP_STORE.save(active_groups)
                    except GroupStoreError as exc:
                        group.members.discard(username_key)
                        store_error = exc
    if group is None:
        send_error(session.socket, f"Group '{group_name}' does not exist.", session)
        return
    if store_error is not None:
        logger.error("Could not save membership in group %s: %s", group_name, store_error)
        send_error(session.socket, f"Could not join group '{group.name}': {store_error}", session)
        return

    session.send({
        "status": "ack",
        "text": f"Joined group '{group.name}'.",
    })
    deliver_group_history(session, group.name)
    logger.info("%s joined group %s", session.username, group.name)


def handle_group_restore(session, username_key, raw_group_name):
    group_name = normalize_group_name(raw_group_name)
    if group_name is None:
        send_error(session.socket, "Group names must be non-empty and contain no whitespace.", session)
        return

    group_key = group_name.casefold()
    with group_operation_lock(group_key):
        with clients_lock:
            group = active_groups.get(group_key)
            if group is None:
                error_text = f"Group '{group_name}' does not exist."
            elif username_key not in group.members:
                error_text = f"You are not a member of group '{group.name}'."
            else:
                error_text = None
                group_name = group.name
    if error_text is not None:
        send_error(session.socket, error_text, session)
        return

    session.send({
        "status": "ack",
        "text": f"Restored group '{group_name}'.",
    })
    deliver_group_history(session, group_name)
    logger.info("%s restored group %s", session.username, group_name)


def handle_group_leave(session, username_key, raw_group_name):
    group_name = normalize_group_name(raw_group_name)
    if group_name is None:
        send_error(session.socket, "Group names must be non-empty and contain no whitespace.", session)
        return

    group_key = group_name.casefold()
    group_deleted = False
    store_error = None
    with group_operation_lock(group_key):
        with clients_lock:
            group = active_groups.get(group_key)
            is_last_member = (
                group is not None
                and username_key in group.members
                and len(group.members) == 1
            )
            if group is not None:
                group_name = group.name
            if group is not None and username_key in group.members and not is_last_member:
                group.members.remove(username_key)
                try:
                    GROUP_STORE.save(active_groups)
                except GroupStoreError as exc:
                    group.members.add(username_key)
                    store_error = exc

        if store_error is None and is_last_member:
            removed_offline_messages = []
            removed_group_messages = []
            try:
                removed_offline_messages = OFFLINE_MESSAGE_STORE.delete_group(group_name)
                removed_group_messages = GROUP_MESSAGE_STORE.delete_group(group_name)
                with clients_lock:
                    active_groups.pop(group_key)
                    try:
                        GROUP_STORE.save(active_groups)
                    except GroupStoreError:
                        active_groups[group_key] = group
                        raise
                group_deleted = True
            except (
                GroupMessageStoreError,
                GroupStoreError,
                OfflineMessageStoreError,
            ) as exc:
                rollback_errors = []
                if removed_group_messages:
                    try:
                        GROUP_MESSAGE_STORE.restore_messages(removed_group_messages)
                    except GroupMessageStoreError as rollback_error:
                        rollback_errors.append(str(rollback_error))
                if removed_offline_messages:
                    try:
                        OFFLINE_MESSAGE_STORE.restore_messages(removed_offline_messages)
                    except OfflineMessageStoreError as rollback_error:
                        rollback_errors.append(str(rollback_error))
                store_error = exc
                if rollback_errors:
                    store_error = (
                        f"{exc}; rollback also failed: {'; '.join(rollback_errors)}"
                    )

    if store_error is not None:
        logger.error("Could not remove group membership for %s: %s", group_name, store_error)
        send_error(session.socket, f"Could not leave group '{group_name}': {store_error}", session)
        return

    session.send({
        "status": "ack",
        "text": f"Left group '{group_name}'.",
        "group": group_name,
        "group_deleted": group_deleted,
    })
    if group_deleted:
        logger.info("%s left and deleted empty group %s", session.username, group_name)
    else:
        logger.info("%s left group %s", session.username, group_name)


def handle_group_members(session, username_key, raw_group_name):
    group_name = normalize_group_name(raw_group_name)
    if group_name is None:
        send_error(
            session.socket,
            "Group names must be non-empty and contain no whitespace.",
            session,
        )
        return

    group_key = group_name.casefold()
    with group_operation_lock(group_key):
        with clients_lock:
            group = active_groups.get(group_key)
            if group is None:
                error_text = f"Group '{group_name}' does not exist."
            elif username_key not in group.members:
                error_text = f"You are not a member of group '{group.name}'."
            else:
                error_text = None
                group_name = group.name
                members = sorted(
                    (
                        active_clients[member_key].username
                        if member_key in active_clients
                        else member_key
                        for member_key in group.members
                        if member_key != username_key
                    ),
                    key=str.casefold,
                )

    if error_text is not None:
        send_error(session.socket, error_text, session)
        return
    session.send({
        "status": "group_members",
        "group": group_name,
        "members": members,
    })


def handle_group_message(session, username_key, message):
    sender = message.get("sender")
    group_name = normalize_group_name(message.get("group"))
    text = message.get("text")
    if not isinstance(sender, str) or sender.casefold() != username_key:
        send_error(
            session.socket,
            "Sender does not match the registered username.",
            session,
        )
        return
    if group_name is None:
        send_error(session.socket, "A valid group name is required.", session)
        return
    if not isinstance(text, str) or not text.strip():
        send_error(session.socket, "Message text is required.", session)
        return

    group_key = group_name.casefold()
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with group_operation_lock(group_key):
        with clients_lock:
            group = active_groups.get(group_key)
            if group is None:
                error_text = f"Group '{group_name}' does not exist."
                member_keys = []
            elif username_key not in group.members:
                error_text = f"You are not a member of group '{group.name}'."
                member_keys = []
            else:
                error_text = None
                group_name = group.name
                member_keys = sorted(group.members)

        if error_text is not None:
            send_error(session.socket, error_text, session)
            return

        group_message = {
            "status": "group_message",
            "group": group_name,
            "sender": session.username,
            "text": text,
            "timestamp": timestamp,
        }
        try:
            stored_message = GROUP_MESSAGE_STORE.append(
                group_name,
                session.username,
                text,
                timestamp,
            )
        except GroupMessageStoreError as exc:
            logger.exception("Could not save group message history")
            send_error(
                session.socket,
                f"Could not save group message history: {exc}",
                session,
            )
            return
        group_message["message_id"] = stored_message["message_id"]

    delivery_locks = [offline_delivery_lock(key) for key in member_keys]
    for delivery_lock in delivery_locks:
        delivery_lock.acquire()
    try:
        with clients_lock:
            recipients = [
                (member_key, active_clients[member_key])
                for member_key in member_keys
                if member_key in active_clients
            ]

        for member_key, recipient in recipients:
            try:
                recipient.send(group_message)
            except OSError as exc:
                remove_unavailable_client(member_key, recipient)
                logger.debug("Could not deliver group message to %s: %s", recipient.username, exc)
    finally:
        for delivery_lock in reversed(delivery_locks):
            delivery_lock.release()

    logger.info("Broadcast group message from %s to %s", session.username, group_name)
    print(f"[GROUP] {group_name} | {session.username}: {text}")


def deliver_pending_messages(session):
    for pending in OFFLINE_MESSAGE_STORE.pending(session.username):
        message_id = pending.get("message_id", pending["id"])
        if pending.get("status", "message") == "message":
            try:
                USER_PROFILE_STORE.append_direct_message(
                    pending["sender"],
                    session.username,
                    pending["text"],
                    pending["timestamp"],
                    message_id=message_id,
                )
            except UserProfileStoreError as exc:
                logger.exception(
                    "Could not save delivered message history for %s",
                    session.username,
                )
                session.send({
                    "status": "error",
                    "text": f"Could not save delivered message history: {exc}",
                })
                return
        message = {
            "status": pending.get("status", "message"),
            "sender": pending["sender"],
            "receiver": session.username,
            "text": pending["text"],
            "timestamp": pending["timestamp"],
            "offline": True,
            "message_id": message_id,
        }
        if message["status"] == "group_message":
            message["group"] = pending["group"]
        session.send(message)
        if not OFFLINE_MESSAGE_STORE.remove(pending["id"]):
            logger.error(
                "Delivered offline message %s but could not remove it from storage",
                pending["id"],
            )
            break
        logger.info(
            "Delivered stored message from %s to %s",
            pending["sender"],
            session.username,
        )


def handle_direct_message(session, username_key, message):
    sender = message.get("sender")
    receiver = message.get("receiver")
    text = message.get("text")
    if not isinstance(sender, str) or sender.casefold() != username_key:
        send_error(
            session.socket,
            "Sender does not match the registered username.",
            session,
        )
        return
    if not isinstance(receiver, str) or not receiver.strip():
        send_error(session.socket, "A recipient username is required.", session)
        return
    if not isinstance(text, str) or not text.strip():
        send_error(session.socket, "Message text is required.", session)
        return

    receiver_name = receiver.strip()
    receiver_key = receiver_name.casefold()
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    message_id = message.get("message_id")
    if message_id is None:
        message_id = uuid.uuid4().hex
    elif not isinstance(message_id, str) or not message_id or len(message_id) > 128:
        send_error(session.socket, "Message ID is invalid.", session)
        return
    if receiver_key == "system":
        send_error(
            session.socket,
            "The recipient 'System' is reserved for local system messages.",
            session,
        )
        return
    try:
        is_registered = REGISTERED_USER_STORE.contains(receiver_name)
    except RegisteredUserStoreError as exc:
        logger.exception("Could not verify recipient %s", receiver_name)
        send_error(
            session.socket,
            f"Could not verify recipient '{receiver_name}': {exc}",
            session,
        )
        return
    if not is_registered:
        send_error(
            session.socket,
            f"User '{receiver_name}' has not registered.",
            session,
        )
        return
    if receiver_key == username_key:
        send_error(session.socket, "You cannot send a message to yourself.", session)
        return

    with offline_delivery_lock(receiver_key):
        with clients_lock:
            recipient = active_clients.get(receiver_key)
        receiver_display_name = (
            recipient.username if recipient is not None else receiver_name
        )
        try:
            newly_stored = USER_PROFILE_STORE.append_direct_message(
                session.username,
                receiver_display_name,
                text,
                timestamp,
                message_id=message_id,
            )
        except UserProfileStoreError as exc:
            logger.exception(
                "Could not save direct-message history from %s to %s",
                session.username,
                receiver_display_name,
            )
            send_error(
                session.socket,
                f"Could not save conversation history: {exc}",
                session,
            )
            return
        if not newly_stored:
            session.send({
                "status": "ack",
                "sender": session.username,
                "receiver": receiver_display_name,
                "message_id": message_id,
                "text": "Message was already saved.",
            })
            return

        if recipient is None:
            try:
                OFFLINE_MESSAGE_STORE.enqueue(
                    session.username,
                    receiver_display_name,
                    text,
                    timestamp=timestamp,
                    message_id=message_id,
                )
            except OfflineMessageStoreError as exc:
                logger.exception("Could not save an offline message")
                send_error(session.socket, f"Could not save message for later: {exc}", session)
                return
            session.send({
                "status": "ack",
                "sender": session.username,
                "receiver": receiver_display_name,
                "message_id": message_id,
                "text": f"Message saved for {receiver_display_name}; it will be delivered when they reconnect.",
            })
            logger.info(
                "Stored offline message from %s to %s",
                session.username,
                receiver_display_name,
            )
            return

        forwarded_message = {
            "status": "message",
            "sender": session.username,
            "receiver": receiver_display_name,
            "text": text,
            "timestamp": timestamp,
            "message_id": message_id,
        }
        try:
            recipient.send(forwarded_message)
        except OSError as exc:
            remove_unavailable_client(receiver_key, recipient)
            logger.debug("Could not deliver to %s: %s", recipient.username, exc)
            try:
                OFFLINE_MESSAGE_STORE.enqueue(
                    session.username,
                    recipient.username,
                    text,
                    timestamp=timestamp,
                    message_id=message_id,
                )
            except OfflineMessageStoreError as store_exc:
                logger.exception("Could not save message after recipient disconnected")
                send_error(
                    session.socket,
                    f"User '{recipient.username}' is unavailable and message could not be saved: {store_exc}",
                    session,
                )
                return
            session.send({
                "status": "ack",
                "sender": session.username,
                "receiver": recipient.username,
                "text": f"Message saved for {recipient.username}; it will be delivered when they reconnect.",
            })
            return

        session.send({
            "status": "ack",
            "sender": session.username,
            "receiver": recipient.username,
            "text": f"Message delivered to {recipient.username}.",
        })
        logger.info("Forwarded message from %s to %s", session.username, recipient.username)
        print(f"[FORWARDED] {session.username} -> {recipient.username}: {text}")


def handle_client(client_socket, client_address, tls_context=None):
    if tls_context is not None:
        try:
            client_socket.settimeout(TLS_HANDSHAKE_TIMEOUT)
            client_socket = tls_context.wrap_socket(
                client_socket,
                server_side=True,
            )
            client_socket.settimeout(None)
        except OSError as exc:
            logger.info("TLS handshake failed for %s: %s", client_address, exc)
            client_socket.close()
            return

    session = None
    username_key = None
    reader = MessageReader(client_socket)
    try:
        authentication = reader.receive()
        if authentication is None:
            logger.debug("Client %s disconnected before authenticating", client_address)
            return
        if authentication.get("status") != "authenticate":
            send_error(
                client_socket,
                "Authenticate with a username and password before sending messages.",
            )
            return

        username = authentication.get("username")
        if not isinstance(username, str) or not username.strip():
            send_error(client_socket, "A non-empty username is required.")
            return
        username = username.strip()
        if len(username) > 64:
            send_error(client_socket, "Usernames cannot exceed 64 characters.")
            return
        if any(character.isspace() for character in username):
            send_error(client_socket, "Usernames cannot contain whitespace.")
            return
        if username.casefold() == "system":
            send_error(client_socket, "The username 'System' is reserved.")
            return

        username_key = username.casefold()
        new_session = ClientSession(username, client_socket)
        authentication_error = None
        account_status = None
        with offline_delivery_lock(username_key):
            with clients_lock:
                duplicate = username_key in active_clients
            if duplicate:
                send_error(client_socket, f"Username '{username}' is already in use.")
                logger.debug(
                    "Rejected duplicate username %s from %s",
                    username,
                    client_address,
                )
                return
            try:
                legacy_account = REGISTERED_USER_STORE.contains(username)
                account_status = PASSWORD_STORE.authenticate_or_register(
                    username,
                    authentication.get("password"),
                    legacy_account=legacy_account,
                )
                if account_status == "legacy":
                    authentication_error = (
                        "This account predates password authentication. Ask the "
                        "server administrator to set a password with "
                        "'python account_admin.py <username>'."
                    )
                elif account_status == "invalid":
                    authentication_error = "Invalid username or password."
                else:
                    REGISTERED_USER_STORE.register(username)
            except (RegisteredUserStoreError, PasswordStoreError) as exc:
                authentication_error = str(exc)

            if authentication_error is not None:
                send_error(client_socket, authentication_error)
                return

            with presence_lock:
                with clients_lock:
                    new_session.send({
                        "status": "ack",
                        "username": username,
                        "text": (
                            f"Account created and signed in as {username}."
                            if account_status == "created"
                            else f"Signed in as {username}."
                        ),
                    })
                    active_clients[username_key] = new_session
                    active_count = len(active_clients)
                    presence_recipients = [
                        client
                        for client in active_clients.values()
                        if client.presence_subscribed
                    ]
                _send_presence_update(
                    presence_recipients,
                    username,
                    True,
                )
                _broadcast_group_presence(
                    username_key,
                    username,
                    True,
                )

            session = new_session
            print(
                f"[CONNECTED] {username} from {client_address[0]}:{client_address[1]} "
                f"(active clients: {active_count})"
            )
            logger.info(
                "User connected: %s from %s:%s",
                username,
                client_address[0],
                client_address[1],
                extra={
                    "admin_event": "user_connected",
                    "username": username,
                    "client_address": f"{client_address[0]}:{client_address[1]}",
                },
            )
            logger.debug("Authenticated %s from %s", username, client_address)
            try:
                deliver_pending_messages(session)
            except OfflineMessageStoreError as exc:
                logger.exception("Could not deliver stored messages to %s", username)
                session.send({
                    "status": "error",
                    "text": f"Could not load stored messages: {exc}",
                })

        logger.debug("Waiting for messages from %s", username)
        while True:
            message = reader.receive()
            if message is None:
                logger.debug("Client %s closed the connection", username)
                break

            message_status = message.get("status")
            if message_status == "group_create":
                handle_group_create(session, username_key, message.get("group"))
                continue
            if message_status == "group_join":
                handle_group_join(session, username_key, message.get("group"))
                continue
            if message_status == "group_restore":
                handle_group_restore(session, username_key, message.get("group"))
                continue
            if message_status == "presence_subscribe":
                handle_presence_subscribe(session, username_key)
                continue
            if message_status == "profile_sync":
                handle_profile_sync(session, username_key, message)
                continue
            if message_status == "contact_add":
                handle_contact_add(session, message)
                continue
            if message_status == "conversation_delete":
                handle_conversation_delete(session, message)
                continue
            if message_status == "profile_system_message":
                handle_profile_system_message(session, message)
                continue
            if message_status == "group_leave":
                handle_group_leave(session, username_key, message.get("group"))
                continue
            if message_status == "group_members":
                handle_group_members(session, username_key, message.get("group"))
                continue
            if message_status == "group_message":
                handle_group_message(session, username_key, message)
                continue
            if message_status == "file_start":
                handle_file_start(session, username_key, message)
                continue
            if message_status == "file_chunk":
                handle_file_chunk(session, username_key, message)
                continue
            if message_status == "file_end":
                handle_file_end(session, username_key, message)
                continue
            if message_status == "file_abort":
                handle_file_abort(session, username_key, message)
                continue
            if message_status != "message":
                send_error(client_socket, "Unsupported message type.", session)
                continue
            handle_direct_message(session, username_key, message)
    except ProtocolError as exc:
        logger.exception("Protocol error from %s", client_address)
        print(f"[PROTOCOL ERROR] {client_address}: {exc}")
        try:
            send_error(client_socket, str(exc), session)
        except OSError as send_exc:
            logger.debug("Could not send protocol error to %s: %s", client_address, send_exc)
    except OSError as exc:
        logger.debug("Connection lost for %s: %s", client_address, exc)
        print(f"[CONNECTION LOST] {client_address}")
    finally:
        if session is not None:
            abort_session_file_transfers(session)
            with presence_lock:
                with clients_lock:
                    removed = active_clients.get(username_key) is session
                    if removed:
                        active_clients.pop(username_key)
                    active_count = len(active_clients)
                    presence_recipients = [
                        client
                        for client in active_clients.values()
                        if client.presence_subscribed
                    ]
                if removed:
                    _send_presence_update(
                        presence_recipients,
                        session.username,
                        False,
                    )
                    _broadcast_group_presence(
                        username_key,
                        session.username,
                        False,
                    )
        client_socket.close()
        logger.debug("Closed client socket for %s", client_address)
        if session is None:
            print(f"[DISCONNECTED] Unregistered client {client_address}")
        else:
            print(
                f"[DISCONNECTED] {session.username} "
                f"(active clients: {active_count})"
            )
            logger.info(
                "User disconnected: %s",
                session.username,
                extra={
                    "admin_event": "user_disconnected",
                    "username": session.username,
                    "client_address": (
                        f"{client_address[0]}:{client_address[1]}"
                    ),
                },
            )


def run_server(host, port, tls_context, shutdown_event=None):
    load_group_state()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server_socket:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            server_socket.setsockopt(
                socket.SOL_SOCKET,
                socket.SO_EXCLUSIVEADDRUSE,
                1,
            )
        server_socket.bind((host, port))
        server_socket.listen()
        server_socket.settimeout(SOCKET_POLL_INTERVAL)
        print(
            f"[SERVER STARTED] Listening on {host}:{port} "
            f"(PID {os.getpid()}, file {os.path.abspath(__file__)})",
            flush=True,
        )
        logger.info(
            "Server started on %s:%s",
            host,
            port,
            extra={"admin_event": "server_started"},
        )

        try:
            while shutdown_event is None or not shutdown_event.is_set():
                try:
                    client_socket, client_address = server_socket.accept()
                except socket.timeout:
                    continue
                client_thread = threading.Thread(
                    target=handle_client,
                    args=(client_socket, client_address, tls_context),
                    daemon=True,
                )
                client_thread.start()
                logger.debug("Started client handler thread for %s", client_address)
        except KeyboardInterrupt:
            print("\n[SERVER STOPPED]")
        finally:
            if shutdown_event is not None and shutdown_event.is_set():
                with clients_lock:
                    sessions = list(active_clients.values())
                for session in sessions:
                    try:
                        session.socket.shutdown(socket.SHUT_RDWR)
                    except OSError as exc:
                        logger.debug(
                            "Could not close client session %s cleanly: %s",
                            session.username,
                            exc,
                        )
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    with clients_lock:
                        if not active_clients:
                            break
                    time.sleep(0.05)
                with clients_lock:
                    active_count = len(active_clients)
                if active_count:
                    logger.warning(
                        "%s client session(s) did not stop before shutdown",
                        active_count,
                    )
                logger.info(
                    "Server stopped",
                    extra={"admin_event": "server_stopped"},
                )


def configure_data_directory(directory):
    global GROUP_STORE
    global GROUP_MESSAGE_STORE
    global OFFLINE_MESSAGE_STORE
    global REGISTERED_USER_STORE
    global PASSWORD_STORE
    global USER_PROFILE_STORE

    data_directory = Path(directory)
    GROUP_STORE = GroupStore(data_directory / "groups.json")
    GROUP_MESSAGE_STORE = GroupMessageStore(data_directory / "group_messages.json")
    OFFLINE_MESSAGE_STORE = OfflineMessageStore(
        data_directory / "offline_messages.json"
    )
    REGISTERED_USER_STORE = RegisteredUserStore(
        data_directory / "registered_users.json"
    )
    PASSWORD_STORE = PasswordStore(data_directory / "passwords.json")
    USER_PROFILE_STORE = UserProfileStore(data_directory / "user_profiles.json")


def main():
    parser = argparse.ArgumentParser(description="ClassChat TCP server")
    parser.add_argument("--host", default=HOST)
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument(
        "--certfile",
        required=True,
        help="PEM server certificate file",
    )
    parser.add_argument(
        "--keyfile",
        required=True,
        help="PEM server private-key file",
    )
    parser.add_argument("--debug", action="store_true", help="enable debug logging")
    parser.add_argument(
        "--data-dir",
        help="directory for persistent server data (default: project data directory)",
    )
    args = parser.parse_args()
    if args.data_dir:
        configure_data_directory(args.data_dir)
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    tls_context = create_server_ssl_context(args.certfile, args.keyfile)
    run_server(args.host, args.port, tls_context)


if __name__ == "__main__":
    main()

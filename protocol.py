import base64
import json


class ProtocolError(ValueError):
    pass


FILE_CHUNK_SIZE = 48 * 1024
MAX_MESSAGE_SIZE = 12 * 1024 * 1024


def make_authentication_message(username, password):
    return {
        "status": "authenticate",
        "username": username,
        "password": password,
    }


def make_profile_sync_message(legacy_profile=None):
    message = {"status": "profile_sync"}
    if legacy_profile is not None:
        message["legacy_profile"] = legacy_profile
    return message


def make_contact_add_message(contact):
    return {"status": "contact_add", "contact": contact}


def make_conversation_delete_message(contact):
    return {"status": "conversation_delete", "contact": contact}


def make_profile_system_message(message):
    return {"status": "profile_system_message", "message": message}


def make_presence_subscribe_message():
    return {"status": "presence_subscribe"}


def make_direct_message(sender, receiver, text, message_id=None):
    message = {
        "status": "message",
        "sender": sender,
        "receiver": receiver,
        "text": text,
    }
    if message_id is not None:
        message["message_id"] = message_id
    return message


def make_group_create_message(group):
    return {
        "status": "group_create",
        "group": group,
    }


def make_group_join_message(group):
    return {
        "status": "group_join",
        "group": group,
    }


def make_group_restore_message(group):
    return {
        "status": "group_restore",
        "group": group,
    }


def make_group_leave_message(group):
    return {
        "status": "group_leave",
        "group": group,
    }


def make_group_members_message(group):
    return {
        "status": "group_members",
        "group": group,
    }


def make_group_message(sender, group, text):
    return {
        "status": "group_message",
        "sender": sender,
        "group": group,
        "text": text,
    }


def make_file_start_message(sender, receiver, transfer_id, filename, size, checksum):
    return {
        "status": "file_start",
        "sender": sender,
        "receiver": receiver,
        "transfer_id": transfer_id,
        "filename": filename,
        "size": size,
        "sha256": checksum,
    }


def make_file_chunk_message(sender, receiver, transfer_id, index, chunk):
    if not isinstance(chunk, bytes) or not 0 < len(chunk) <= FILE_CHUNK_SIZE:
        raise ProtocolError(f"File chunks must contain 1-{FILE_CHUNK_SIZE} bytes")
    return {
        "status": "file_chunk",
        "sender": sender,
        "receiver": receiver,
        "transfer_id": transfer_id,
        "index": index,
        "length": len(chunk),
        "data": base64.b64encode(chunk).decode("ascii"),
    }


def make_file_end_message(sender, receiver, transfer_id, byte_count):
    return {
        "status": "file_end",
        "sender": sender,
        "receiver": receiver,
        "transfer_id": transfer_id,
        "byte_count": byte_count,
    }


def make_file_abort_message(sender, receiver, transfer_id, reason):
    return {
        "status": "file_abort",
        "sender": sender,
        "receiver": receiver,
        "transfer_id": transfer_id,
        "reason": reason,
    }


def decode_file_chunk(message):
    encoded = message.get("data")
    length = message.get("length")
    if not isinstance(encoded, str):
        raise ProtocolError("File chunk data must be base64 text")
    if (
        not isinstance(length, int)
        or isinstance(length, bool)
        or not 0 < length <= FILE_CHUNK_SIZE
    ):
        raise ProtocolError("File chunk length is outside the allowed range")
    if len(encoded) > ((FILE_CHUNK_SIZE + 2) // 3) * 4:
        raise ProtocolError("Encoded file chunk exceeds the allowed size")
    try:
        chunk = base64.b64decode(encoded.encode("ascii"), validate=True)
    except (UnicodeEncodeError, ValueError) as exc:
        raise ProtocolError("File chunk data is not valid base64") from exc
    if len(chunk) != length:
        raise ProtocolError("File chunk length does not match its data")
    return chunk


def encode_message(message):
    try:
        payload = json.dumps(message, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise ProtocolError("Message must contain JSON-serializable values") from exc

    return (payload + "\n").encode("utf-8")


def send_message(sock, message):
    sock.sendall(encode_message(message))


class MessageReader:
    def __init__(self, sock):
        self.sock = sock
        self.buffer = bytearray()

    def receive(self):
        while True:
            message = self.read_buffered()
            if message is not None:
                return message

            data = self.sock.recv(4096)
            if not data:
                if self.buffer:
                    return decode_message(bytes(self.buffer))
                return None
            self.feed(data)

    def feed(self, data):
        self.buffer.extend(data)

    def read_buffered(self):
        newline = self.buffer.find(b"\n")
        if newline < 0:
            if len(self.buffer) > MAX_MESSAGE_SIZE:
                raise ProtocolError("Message exceeds the maximum allowed size")
            return None

        if newline > MAX_MESSAGE_SIZE:
            raise ProtocolError("Message exceeds the maximum allowed size")
        raw_message = bytes(self.buffer[:newline])
        del self.buffer[:newline + 1]
        return decode_message(raw_message)


def decode_message(raw_message):
    if len(raw_message) > MAX_MESSAGE_SIZE:
        raise ProtocolError("Message exceeds the maximum allowed size")
    try:
        text = raw_message.decode("utf-8")
        message = json.loads(text)
    except UnicodeDecodeError as exc:
        raise ProtocolError("Message is not valid UTF-8") from exc
    except json.JSONDecodeError as exc:
        raise ProtocolError("Message is not valid JSON") from exc

    if not isinstance(message, dict):
        raise ProtocolError("Message JSON must be an object")
    return message

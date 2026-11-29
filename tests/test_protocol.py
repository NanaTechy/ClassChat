import socket
import unittest

from protocol import (
    MAX_MESSAGE_SIZE,
    MessageReader,
    ProtocolError,
    decode_message,
    make_authentication_message,
    make_profile_sync_message,
    make_direct_message,
    make_group_members_message,
    make_presence_subscribe_message,
    send_message,
)


class ProtocolTests(unittest.TestCase):
    def test_builds_authentication_and_profile_sync_requests(self):
        self.assertEqual(
            make_authentication_message("Alice", "a long secret"),
            {
                "status": "authenticate",
                "username": "Alice",
                "password": "a long secret",
            },
        )
        self.assertEqual(
            make_profile_sync_message({"chats": []}),
            {
                "status": "profile_sync",
                "legacy_profile": {"chats": []},
            },
        )

    def test_send_and_receive_json_message(self):
        sender, receiver = socket.socketpair()
        self.addCleanup(sender.close)
        self.addCleanup(receiver.close)

        send_message(sender, make_direct_message("Alice", "Bob", "Hello"))

        message = MessageReader(receiver).receive()
        self.assertEqual(message["status"], "message")
        self.assertEqual(message["sender"], "Alice")
        self.assertEqual(message["receiver"], "Bob")
        self.assertEqual(message["text"], "Hello")

    def test_builds_presence_subscription_message(self):
        self.assertEqual(
            make_presence_subscribe_message(),
            {"status": "presence_subscribe"},
        )

    def test_builds_group_members_request(self):
        self.assertEqual(
            make_group_members_message("StudyTeam"),
            {"status": "group_members", "group": "StudyTeam"},
        )

    def test_receive_rejects_invalid_json(self):
        with self.assertRaises(ProtocolError):
            decode_message(b"{invalid")

    def test_receive_rejects_non_object_json(self):
        with self.assertRaises(ProtocolError):
            decode_message(b'["not", "an", "object"]')

    def test_buffered_reader_handles_partial_and_coalesced_messages(self):
        reader = MessageReader(None)
        reader.feed(b'{"status":"ack"')
        self.assertIsNone(reader.read_buffered())

        reader.feed(b'}\n{"status":"error"}\n')
        self.assertEqual(reader.read_buffered(), {"status": "ack"})
        self.assertEqual(reader.read_buffered(), {"status": "error"})
        self.assertIsNone(reader.read_buffered())

    def test_buffered_reader_rejects_oversized_frames(self):
        reader = MessageReader(None)
        reader.feed(b"x" * (MAX_MESSAGE_SIZE + 1))

        with self.assertRaisesRegex(ProtocolError, "maximum allowed size"):
            reader.read_buffered()


if __name__ == "__main__":
    unittest.main()

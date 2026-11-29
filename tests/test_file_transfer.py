import hashlib
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from file_transfer import (
    FileSendRequest,
    FileTransferError,
    IncomingFileTransfers,
    send_file,
)
from protocol import (
    FILE_CHUNK_SIZE,
    MessageReader,
    make_authentication_message,
    make_file_chunk_message,
    make_file_end_message,
    make_file_start_message,
    send_message,
)
from group_message_store import GroupMessageStore
from offline_message_store import OfflineMessageStore
from password_store import PasswordStore
from registered_user_store import RegisteredUserStore
from user_profile_store import UserProfileStore
from server import handle_client
import server as server_module


class OutgoingFileTransferTests(unittest.TestCase):
    def test_transfer_sends_only_the_filename_not_the_local_path(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "private" / "report.txt"
            source.parent.mkdir()
            source.write_bytes(b"report contents")
            sender, receiver = socket.socketpair()
            try:
                result = send_file(
                    sender,
                    FileSendRequest(source, "Alice", "Bob"),
                )
                reader = MessageReader(receiver)
                messages = [reader.receive() for _ in range(3)]
            finally:
                sender.close()
                receiver.close()

            self.assertEqual(result["filename"], "report.txt")
            self.assertEqual(messages[0]["filename"], "report.txt")
            self.assertNotIn(str(source), str(messages))


class IncomingFileTransferTests(unittest.TestCase):
    def test_rejects_unsafe_names_and_does_not_overwrite_existing_files(self):
        with tempfile.TemporaryDirectory() as directory:
            downloads = Path(directory) / "downloads"
            transfers = IncomingFileTransfers(downloads)
            with self.assertRaisesRegex(FileTransferError, "unsupported characters"):
                transfers.handle(make_file_start_message(
                    "Alice",
                    "Bob",
                    "unsafe",
                    "../escape.txt",
                    0,
                    hashlib.sha256(b"").hexdigest(),
                ))
            self.assertFalse(downloads.exists())

            downloads.mkdir()
            existing_file = downloads / "report.txt"
            existing_file.write_bytes(b"keep")
            transfers.handle(make_file_start_message(
                "Alice",
                "Bob",
                "empty",
                "report.txt",
                0,
                hashlib.sha256(b"").hexdigest(),
            ))
            result = transfers.handle(make_file_end_message(
                "Alice",
                "Bob",
                "empty",
                0,
            ))

            self.assertEqual(existing_file.read_bytes(), b"keep")
            self.assertEqual(Path(result["path"]).name, "report (1).txt")
            self.assertEqual(Path(result["path"]).read_bytes(), b"")

    def test_missing_source_error_does_not_disclose_its_full_path(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "private" / "report.txt"
            with self.assertRaisesRegex(FileTransferError, "report.txt") as raised:
                send_file(None, FileSendRequest(source, "Alice", "Bob"))

            self.assertNotIn(str(source), str(raised.exception))

    def test_rejects_out_of_order_chunks_and_removes_partial_files(self):
        with tempfile.TemporaryDirectory() as directory:
            transfers = IncomingFileTransfers(directory)
            contents = b"abc"
            transfer_id = "ordered"
            transfers.handle(make_file_start_message(
                "Alice",
                "Bob",
                transfer_id,
                "sample.txt",
                len(contents),
                hashlib.sha256(contents).hexdigest(),
            ))

            with self.assertRaisesRegex(FileTransferError, "out of order"):
                transfers.handle(make_file_chunk_message(
                    "Alice",
                    "Bob",
                    transfer_id,
                    1,
                    contents,
                ))

            self.assertEqual(list(Path(directory).iterdir()), [])
            self.assertIsNone(transfers.handle(make_file_end_message(
                "Alice",
                "Bob",
                transfer_id,
                len(contents),
            )))
            self.assertEqual(transfers.ignored, set())

    def test_rejects_checksum_mismatch_without_leaving_a_partial_file(self):
        with tempfile.TemporaryDirectory() as directory:
            transfers = IncomingFileTransfers(directory)
            contents = b"actual bytes"
            transfer_id = "checksum"
            transfers.handle(make_file_start_message(
                "Alice",
                "Bob",
                transfer_id,
                "sample.txt",
                len(contents),
                "0" * 64,
            ))
            transfers.handle(make_file_chunk_message(
                "Alice",
                "Bob",
                transfer_id,
                0,
                contents,
            ))

            with self.assertRaisesRegex(FileTransferError, "checksum"):
                transfers.handle(make_file_end_message(
                    "Alice",
                    "Bob",
                    transfer_id,
                    len(contents),
                ))

            self.assertEqual(list(Path(directory).iterdir()), [])
            self.assertEqual(transfers.ignored, set())


class FileTransferServerIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.store_directory = tempfile.TemporaryDirectory()
        directory = Path(self.store_directory.name)
        self.store_patches = [
            patch("server.REGISTERED_USER_STORE", RegisteredUserStore(
                directory / "registered_users.json"
            )),
            patch("server.PASSWORD_STORE", PasswordStore(
                directory / "passwords.json",
                iterations=100_000,
            )),
            patch("server.USER_PROFILE_STORE", UserProfileStore(
                directory / "user_profiles.json"
            )),
            patch("server.OFFLINE_MESSAGE_STORE", OfflineMessageStore(
                directory / "offline_messages.json"
            )),
            patch("server.GROUP_MESSAGE_STORE", GroupMessageStore(
                directory / "group_messages.json"
            )),
        ]
        for store_patch in self.store_patches:
            store_patch.start()
            self.addCleanup(store_patch.stop)
        self.addCleanup(self.store_directory.cleanup)

    def connect_registered_client(self, username):
        server_socket, client_socket = socket.socketpair()
        client_socket.settimeout(5)
        server_thread = threading.Thread(
            target=handle_client,
            args=(server_socket, ("local", 0)),
            daemon=True,
        )
        server_thread.start()
        self.addCleanup(server_thread.join, 5)
        self.addCleanup(client_socket.close)
        reader = MessageReader(client_socket)
        send_message(
            client_socket,
            make_authentication_message(
                username,
                "test password is long enough",
            ),
        )
        self.assertEqual(reader.receive()["status"], "ack")
        return client_socket, reader, server_thread

    def test_sends_large_file_through_server_and_reassembles_it(self):
        alice_socket, _, alice_thread = self.connect_registered_client("Alice")
        bob_socket, bob_reader, bob_thread = self.connect_registered_client("Bob")
        payload = bytes(range(256)) * (FILE_CHUNK_SIZE // 256 + 3)

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.bin"
            source.write_bytes(payload)
            with tempfile.TemporaryDirectory() as download_directory:
                transfers = IncomingFileTransfers(download_directory)
                send_errors = []

                def transfer_file():
                    try:
                        send_file(
                            alice_socket,
                            FileSendRequest(source, "Alice", "Bob"),
                        )
                    except Exception as exc:
                        send_errors.append(exc)

                sender = threading.Thread(target=transfer_file, daemon=True)
                sender.start()
                received_file = None
                while received_file is None:
                    message = bob_reader.receive()
                    if message is None:
                        self.fail("Server closed the receiver connection during transfer")
                    received_file = transfers.handle(message)

                sender.join(timeout=5)
                self.assertFalse(sender.is_alive())
                self.assertEqual(send_errors, [])
                self.assertEqual(received_file["size"], len(payload))
                self.assertEqual(Path(received_file["path"]).read_bytes(), payload)
                self.assertEqual(
                    server_module.USER_PROFILE_STORE.get_profile("Alice")[
                        "messages"
                    ]["chat:bob"][0]["label"],
                    "File transfer",
                )
                self.assertEqual(
                    server_module.USER_PROFILE_STORE.get_profile("Bob")[
                        "messages"
                    ]["chat:alice"][0]["attachment"],
                    "source.bin",
                )
                transfers.close()

        alice_socket.close()
        bob_socket.close()
        alice_thread.join(timeout=5)
        bob_thread.join(timeout=5)
        self.assertFalse(alice_thread.is_alive())
        self.assertFalse(bob_thread.is_alive())


if __name__ == "__main__":
    unittest.main()

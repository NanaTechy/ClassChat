import logging
import subprocess
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from group_message_store import GroupMessageStore
from offline_message_store import OfflineMessageStore
from password_store import PasswordStore
from group_store import GroupStore, GroupStoreError
from protocol import MessageReader, send_message
from registered_user_store import RegisteredUserStore
from user_profile_store import UserProfileStore
from server import active_clients, active_groups, clients_lock, handle_client
import server as server_module
from tests.tls_helpers import create_test_certificate
from transport_security import create_client_ssl_context


ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "server.py"


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tls_directory = tempfile.TemporaryDirectory()
        cls.certificate, cls.private_key = create_test_certificate(
            cls.tls_directory.name
        )

    @classmethod
    def tearDownClass(cls):
        cls.tls_directory.cleanup()

    def setUp(self):
        self.original_group_store = server_module.GROUP_STORE
        self.original_group_message_store = server_module.GROUP_MESSAGE_STORE
        self.original_registered_user_store = server_module.REGISTERED_USER_STORE
        self.original_password_store = server_module.PASSWORD_STORE
        self.original_user_profile_store = server_module.USER_PROFILE_STORE
        self.original_groups = dict(active_groups)
        self.group_store_directory = tempfile.TemporaryDirectory()
        self.registered_user_store_path = (
            Path(self.group_store_directory.name) / "registered_users.json"
        )
        server_module.GROUP_STORE = GroupStore(
            Path(self.group_store_directory.name) / "groups.json"
        )
        server_module.GROUP_MESSAGE_STORE = GroupMessageStore(
            Path(self.group_store_directory.name) / "group_messages.json"
        )
        server_module.REGISTERED_USER_STORE = RegisteredUserStore(
            self.registered_user_store_path
        )
        server_module.PASSWORD_STORE = PasswordStore(
            Path(self.group_store_directory.name) / "passwords.json",
            iterations=100_000,
        )
        server_module.USER_PROFILE_STORE = UserProfileStore(
            Path(self.group_store_directory.name) / "user_profiles.json"
        )
        with clients_lock:
            active_groups.clear()
        self.addCleanup(self._restore_group_store)

    def _restore_group_store(self):
        with clients_lock:
            active_groups.clear()
            active_groups.update(self.original_groups)
        server_module.GROUP_STORE = self.original_group_store
        server_module.GROUP_MESSAGE_STORE = self.original_group_message_store
        server_module.REGISTERED_USER_STORE = self.original_registered_user_store
        server_module.PASSWORD_STORE = self.original_password_store
        server_module.USER_PROFILE_STORE = self.original_user_profile_store
        self.group_store_directory.cleanup()

    def start_server_process(self, port):
        return subprocess.Popen(
            [
                sys.executable,
                str(SERVER),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--certfile",
                str(self.certificate),
                "--keyfile",
                str(self.private_key),
                "--data-dir",
                str(Path(self.group_store_directory.name) / "process-data"),
            ],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    def connect_tls_client(self, port, timeout=1):
        client = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        client.settimeout(timeout)
        context = create_client_ssl_context(self.certificate)
        return context.wrap_socket(client, server_hostname="127.0.0.1")

    def connect_registered_client(
        self,
        username,
        password="test password is long enough",
    ):
        server_socket, client_socket = socket.socketpair()
        server_thread = threading.Thread(
            target=handle_client,
            args=(server_socket, ("local", 0)),
            daemon=True,
        )
        server_thread.start()
        self.addCleanup(server_thread.join, 5)
        self.addCleanup(client_socket.close)

        reader = MessageReader(client_socket)
        send_message(client_socket, {
            "status": "authenticate",
            "username": username,
            "password": password,
        })
        acknowledgement = reader.receive()
        return server_socket, client_socket, reader, server_thread, acknowledgement

    def test_registers_username_and_removes_it_on_disconnect(self):
        server_socket, client_socket, _, server_thread, acknowledgement = (
            self.connect_registered_client("Alice")
        )
        self.assertEqual(acknowledgement["status"], "ack")
        self.assertEqual(acknowledgement["username"], "Alice")
        self.assertEqual(
            acknowledgement["text"],
            "Account created and signed in as Alice.",
        )
        with clients_lock:
            self.assertIs(active_clients["alice"].socket, server_socket)

        client_socket.close()
        server_thread.join(timeout=5)
        self.assertFalse(server_thread.is_alive())
        with clients_lock:
            self.assertNotIn("alice", active_clients)

    def test_server_stops_when_shutdown_event_is_set(self):
        shutdown_event = threading.Event()
        server_thread = threading.Thread(
            target=server_module.run_server,
            args=("127.0.0.1", 0, None, shutdown_event),
            daemon=True,
        )
        server_thread.start()
        shutdown_event.set()
        server_thread.join(timeout=3)

        self.assertFalse(server_thread.is_alive())

    def test_server_shutdown_disconnects_active_clients(self):
        with socket.socket() as probe_socket:
            probe_socket.bind(("127.0.0.1", 0))
            port = probe_socket.getsockname()[1]

        shutdown_event = threading.Event()
        server_thread = threading.Thread(
            target=server_module.run_server,
            args=("127.0.0.1", port, None, shutdown_event),
            daemon=True,
        )
        server_thread.start()
        client_socket = None
        try:
            deadline = time.monotonic() + 3
            while client_socket is None and time.monotonic() < deadline:
                try:
                    client_socket = socket.create_connection(
                        ("127.0.0.1", port),
                        timeout=0.2,
                    )
                except OSError:
                    if not server_thread.is_alive():
                        self.fail("Server exited before accepting a client.")
                    time.sleep(0.02)
            if client_socket is None:
                self.fail("Server did not start listening.")
            client_socket.settimeout(3)
            reader = MessageReader(client_socket)
            send_message(client_socket, {
                "status": "authenticate",
                "username": "ShutdownUser",
                "password": "test password is long enough",
            })
            acknowledgement = reader.receive()
            if acknowledgement is None:
                self.fail("Server closed before authenticating the client.")
            self.assertEqual(acknowledgement["status"], "ack")
            shutdown_event.set()

            self.assertIsNone(reader.receive())
        finally:
            shutdown_event.set()
            if client_socket is not None:
                client_socket.close()
            server_thread.join(timeout=3)

        self.assertFalse(server_thread.is_alive())
        with clients_lock:
            self.assertNotIn("shutdownuser", active_clients)

    def test_connection_activity_is_emitted_as_structured_server_logs(self):
        records = []

        class CaptureHandler(logging.Handler):
            def emit(self, record):
                records.append(record)

        handler = CaptureHandler()
        previous_level = server_module.logger.level
        server_module.logger.setLevel(logging.INFO)
        server_module.logger.addHandler(handler)
        try:
            _, client_socket, _, thread, response = (
                self.connect_registered_client("ActivityUser")
            )
            self.assertEqual(response["status"], "ack")
            client_socket.close()
            thread.join(timeout=5)
        finally:
            server_module.logger.removeHandler(handler)
            server_module.logger.setLevel(previous_level)

        activities = [
            (record.admin_event, record.username)
            for record in records
            if hasattr(record, "admin_event")
        ]
        self.assertIn(("user_connected", "ActivityUser"), activities)
        self.assertIn(("user_disconnected", "ActivityUser"), activities)
        self.assertNotIn(
            "test password is long enough",
            "\n".join(record.getMessage() for record in records),
        )

    def test_existing_accounts_require_administrator_password_reset(self):
        server_module.REGISTERED_USER_STORE.register("LegacyUser")
        _, client_socket, _, thread, response = self.connect_registered_client(
            "LegacyUser"
        )
        self.assertEqual(response["status"], "error")
        self.assertIn("predates password authentication", response["text"])
        client_socket.close()
        thread.join(timeout=5)

        server_module.PASSWORD_STORE.set_password(
            "LegacyUser",
            "test password is long enough",
        )
        _, client_socket, _, thread, response = self.connect_registered_client(
            "LegacyUser"
        )
        self.assertEqual(response["status"], "ack")
        client_socket.close()
        thread.join(timeout=5)

    def test_rejects_a_wrong_password_for_an_existing_account(self):
        _, client_socket, _, thread, response = self.connect_registered_client("Alice")
        self.assertEqual(response["status"], "ack")
        client_socket.close()
        thread.join(timeout=5)

    def test_rejects_username_only_registration(self):
        server_socket, client_socket = socket.socketpair()
        server_thread = threading.Thread(
            target=handle_client,
            args=(server_socket, ("local", 0)),
            daemon=True,
        )
        server_thread.start()
        reader = MessageReader(client_socket)
        send_message(client_socket, {
            "status": "register",
            "username": "Unprotected",
        })

        response = reader.receive()
        self.assertEqual(response["status"], "error")
        self.assertIn("Authenticate", response["text"])
        self.assertFalse(server_module.REGISTERED_USER_STORE.contains("Unprotected"))
        client_socket.close()
        server_thread.join(timeout=5)

        _, client_socket, _, thread, response = self.connect_registered_client(
            "Alice"
        )
        self.assertEqual(response["status"], "ack")
        client_socket.close()
        thread.join(timeout=5)

        _, client_socket, _, thread, response = self.connect_registered_client(
            "Alice",
            password="a different long password",
        )
        self.assertEqual(response["status"], "error")
        self.assertEqual(response["text"], "Invalid username or password.")
        client_socket.close()
        thread.join(timeout=5)

    def test_direct_message_history_is_saved_for_both_users(self):
        _, alice_socket, alice_reader, alice_thread, alice_ack = (
            self.connect_registered_client("Alice")
        )
        _, bob_socket, bob_reader, bob_thread, bob_ack = (
            self.connect_registered_client("Bob")
        )
        self.assertEqual(alice_ack["status"], "ack")
        self.assertEqual(bob_ack["status"], "ack")

        send_message(alice_socket, {
            "status": "message",
            "sender": "Alice",
            "receiver": "Bob",
            "text": "Stored on the server",
            "message_id": "direct-message-1",
        })
        delivered = bob_reader.receive()
        acknowledgement = alice_reader.receive()
        self.assertEqual(delivered["message_id"], "direct-message-1")
        self.assertEqual(acknowledgement["status"], "ack")

        alice_history = server_module.USER_PROFILE_STORE.get_profile("Alice")
        bob_history = server_module.USER_PROFILE_STORE.get_profile("Bob")
        self.assertEqual(
            alice_history["messages"]["chat:bob"][0]["text"],
            "Stored on the server",
        )
        self.assertEqual(
            bob_history["messages"]["chat:alice"][0]["text"],
            "Stored on the server",
        )
        alice_socket.close()
        bob_socket.close()
        alice_thread.join(timeout=5)
        bob_thread.join(timeout=5)

    def test_profile_sync_imports_legacy_personal_history(self):
        _, client_socket, reader, thread, acknowledgement = (
            self.connect_registered_client("Alice")
        )
        self.assertEqual(acknowledgement["status"], "ack")
        send_message(client_socket, {
            "status": "profile_sync",
            "legacy_profile": {
                "chats": [{"key": "chat:bob", "name": "Bob"}],
                "groups": [{"key": "group:study", "name": "Study"}],
                "messages": {
                    "chat:bob": [{
                        "tag": "incoming",
                        "label": "Bob",
                        "text": "Migrated",
                        "timestamp": "2026-01-01T10:00:00",
                    }],
                    "group:study": [{
                        "tag": "incoming",
                        "label": "Carol",
                        "text": "Not imported",
                        "timestamp": "2026-01-01T10:01:00",
                    }],
                },
            },
        })

        response = reader.receive()
        self.assertEqual(response["status"], "profile_snapshot")
        self.assertTrue(response["legacy_imported"])
        self.assertEqual(response["messages"]["chat:bob"][0]["text"], "Migrated")
        self.assertNotIn("group:study", response["messages"])
        client_socket.close()
        thread.join(timeout=5)

    def test_contact_and_conversation_delete_are_server_side(self):
        _, client_socket, reader, thread, acknowledgement = (
            self.connect_registered_client("Alice")
        )
        self.assertEqual(acknowledgement["status"], "ack")
        send_message(client_socket, {
            "status": "contact_add",
            "contact": "Bob",
        })
        self.assertEqual(reader.receive()["status"], "contact_added")
        self.assertEqual(
            server_module.USER_PROFILE_STORE.get_profile("Alice")["chats"],
            [{"key": "chat:bob", "name": "Bob"}],
        )

        send_message(client_socket, {
            "status": "conversation_delete",
            "contact": "Bob",
        })
        deleted = reader.receive()
        self.assertEqual(deleted["status"], "conversation_deleted")
        self.assertEqual(deleted["name"], "Bob")
        self.assertEqual(
            server_module.USER_PROFILE_STORE.get_profile("Alice")["chats"],
            [],
        )
        client_socket.close()
        thread.join(timeout=5)

    def test_presence_subscription_reports_online_and_offline_users(self):
        _, alice_socket, alice_reader, alice_thread, alice_ack = (
            self.connect_registered_client("Alice")
        )
        alice_socket.settimeout(3)
        self.assertEqual(alice_ack["status"], "ack")
        send_message(alice_socket, {"status": "presence_subscribe"})
        self.assertEqual(alice_reader.receive(), {
            "status": "presence_snapshot",
            "users": [],
        })

        _, bob_socket, bob_reader, bob_thread, bob_ack = (
            self.connect_registered_client("Bob")
        )
        bob_socket.settimeout(3)
        self.assertEqual(bob_ack["status"], "ack")
        self.assertEqual(alice_reader.receive(), {
            "status": "presence_update",
            "username": "Bob",
            "online": True,
        })

        send_message(bob_socket, {"status": "presence_subscribe"})
        self.assertEqual(bob_reader.receive(), {
            "status": "presence_snapshot",
            "users": ["Alice"],
        })

        bob_socket.close()
        self.assertEqual(alice_reader.receive(), {
            "status": "presence_update",
            "username": "Bob",
            "online": False,
        })
        alice_socket.close()
        bob_thread.join(timeout=5)
        alice_thread.join(timeout=5)
        self.assertFalse(bob_thread.is_alive())
        self.assertFalse(alice_thread.is_alive())

    def test_rejects_duplicate_usernames_case_insensitively(self):
        _, first_client, _, first_thread, first_ack = self.connect_registered_client("Alice")
        self.assertEqual(first_ack["status"], "ack")
        _, _, _, duplicate_thread, duplicate_response = (
            self.connect_registered_client("aLiCe")
        )
        self.assertEqual(duplicate_response["status"], "error")
        self.assertIn("already in use", duplicate_response["text"])
        duplicate_thread.join(timeout=5)
        self.assertFalse(duplicate_thread.is_alive())

        with clients_lock:
            self.assertEqual(list(active_clients), ["alice"])
            self.assertEqual(active_clients["alice"].username, "Alice")

        first_client.close()
        first_thread.join(timeout=5)
        self.assertFalse(first_thread.is_alive())
        with clients_lock:
            self.assertNotIn("alice", active_clients)

    def test_server_acknowledges_three_simultaneous_clients(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]

        process = self.start_server_process(port)
        clients = []

        def connect_when_ready():
            deadline = time.monotonic() + 3
            while True:
                try:
                    return self.connect_tls_client(port)
                except OSError:
                    if process.poll() is not None or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)

        try:
            for _ in range(3):
                client = connect_when_ready()
                clients.append(client)
                client.settimeout(3)
                reader = MessageReader(client)
                send_message(client, {
                    "status": "authenticate",
                    "username": f"User{len(clients)}",
                    "password": "test password is long enough",
                })
                acknowledgement = reader.receive()
                self.assertEqual(acknowledgement["status"], "ack")
        finally:
            for client in clients:
                client.close()
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=5)
            process.stdout.close()

    def test_forwards_direct_messages_between_multiple_pairs(self):
        clients = {}
        for username in ("Alice", "Bob", "Carol", "Dave"):
            server_socket, client_socket, reader, thread, acknowledgement = (
                self.connect_registered_client(username)
            )
            self.assertEqual(acknowledgement["status"], "ack")
            clients[username] = {
                "server_socket": server_socket,
                "socket": client_socket,
                "reader": reader,
                "thread": thread,
                "username": username,
            }

        messages = (
            ("Alice", "bOB", "Hello Bob"),
            ("Carol", "Dave", "Hello Dave"),
        )
        send_barrier = threading.Barrier(len(messages) + 1)
        send_errors = []

        def send_concurrently(sender, receiver, text):
            try:
                send_barrier.wait(timeout=2)
                send_message(clients[sender]["socket"], {
                    "status": "message",
                    "sender": sender,
                    "receiver": receiver,
                    "text": text,
                })
            except Exception as exc:
                send_errors.append(exc)

        send_threads = [
            threading.Thread(target=send_concurrently, args=message)
            for message in messages
        ]
        for thread in send_threads:
            thread.start()
        send_barrier.wait(timeout=2)
        for thread in send_threads:
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
        self.assertEqual(send_errors, [])

        for sender, receiver, text in messages:
            sender_client = clients[sender]
            receiver_client = clients[receiver.title()]

            delivered = receiver_client["reader"].receive()
            self.assertEqual(delivered["status"], "message")
            self.assertEqual(delivered["sender"], sender)
            self.assertEqual(delivered["receiver"], receiver_client["username"])
            self.assertEqual(delivered["text"], text)

            acknowledgement = sender_client["reader"].receive()
            self.assertEqual(acknowledgement["status"], "ack")
            self.assertEqual(acknowledgement["receiver"], receiver.title())
            self.assertIn(receiver.title(), acknowledgement["text"])

    def test_creates_joins_and_broadcasts_group_messages(self):
        clients = {}
        for username in ("Alice", "Bob", "Carol"):
            server_socket, client_socket, reader, thread, acknowledgement = (
                self.connect_registered_client(username)
            )
            self.assertEqual(acknowledgement["status"], "ack")
            clients[username] = {
                "server_socket": server_socket,
                "socket": client_socket,
                "reader": reader,
                "thread": thread,
            }

        alice = clients["Alice"]
        send_message(alice["socket"], {
            "status": "group_create",
            "group": "StudyTeam",
        })
        self.assertEqual(alice["reader"].receive()["status"], "ack")

        bob = clients["Bob"]
        send_message(bob["socket"], {
            "status": "group_create",
            "group": "studyteam",
        })
        duplicate_error = bob["reader"].receive()
        self.assertEqual(duplicate_error["status"], "error")
        self.assertIn("already exists", duplicate_error["text"])

        for username in ("Bob", "Carol"):
            client = clients[username]
            send_message(client["socket"], {
                "status": "group_join",
                "group": "studyteam",
            })
            self.assertEqual(client["reader"].receive()["status"], "ack")

        with clients_lock:
            group = active_groups["studyteam"]
            self.assertEqual(group.name, "StudyTeam")
            self.assertEqual(group.members, {"alice", "bob", "carol"})

        send_message(alice["socket"], {
            "status": "group_message",
            "sender": "Alice",
            "group": "studyteam",
            "text": "Review the protocol",
        })
        for client in clients.values():
            group_message = client["reader"].receive()
            self.assertEqual(group_message["status"], "group_message")
            self.assertEqual(group_message["group"], "StudyTeam")
            self.assertEqual(group_message["sender"], "Alice")
            self.assertEqual(group_message["text"], "Review the protocol")

        carol = clients["Carol"]
        carol["socket"].close()
        carol["thread"].join(timeout=5)
        self.assertFalse(carol["thread"].is_alive())
        with clients_lock:
            self.assertIn("carol", active_groups["studyteam"].members)

    def test_rejects_group_messages_from_nonmembers(self):
        _, alice_socket, alice_reader, _, acknowledgement = (
            self.connect_registered_client("Alice")
        )
        self.assertEqual(acknowledgement["status"], "ack")
        send_message(alice_socket, {
            "status": "group_create",
            "group": "PrivateRoom",
        })
        self.assertEqual(alice_reader.receive()["status"], "ack")

        _, bob_socket, bob_reader, _, acknowledgement = (
            self.connect_registered_client("Bob")
        )
        self.assertEqual(acknowledgement["status"], "ack")
        send_message(bob_socket, {
            "status": "group_message",
            "sender": "Bob",
            "group": "privateroom",
            "text": "Unauthorized message",
        })
        error = bob_reader.receive()
        self.assertEqual(error["status"], "error")
        self.assertIn("not a member", error["text"])

    def test_group_join_delivers_full_message_history(self):
        _, alice_socket, alice_reader, _, acknowledgement = (
            self.connect_registered_client("Alice")
        )
        self.assertEqual(acknowledgement["status"], "ack")
        send_message(alice_socket, {
            "status": "group_create",
            "group": "HistoryTeam",
        })
        self.assertEqual(alice_reader.receive()["status"], "ack")
        send_message(alice_socket, {
            "status": "group_message",
            "sender": "Alice",
            "group": "HistoryTeam",
            "text": "First update",
        })
        original = alice_reader.receive()
        self.assertEqual(original["status"], "group_message")

        _, bob_socket, bob_reader, _, acknowledgement = (
            self.connect_registered_client("Bob")
        )
        self.assertEqual(acknowledgement["status"], "ack")
        send_message(bob_socket, {
            "status": "group_join",
            "group": "HistoryTeam",
        })
        self.assertEqual(bob_reader.receive()["status"], "ack")
        replayed = bob_reader.receive()
        self.assertEqual(replayed["status"], "group_message")
        self.assertEqual(replayed["group"], "HistoryTeam")
        self.assertEqual(replayed["sender"], "Alice")
        self.assertEqual(replayed["text"], "First update")
        self.assertTrue(replayed["history"])
        self.assertEqual(replayed["message_id"], original["message_id"])

    def test_group_presence_notices_and_member_listing(self):
        _, alice_socket, alice_reader, alice_thread, acknowledgement = (
            self.connect_registered_client("Alice")
        )
        alice_socket.settimeout(3)
        self.assertEqual(acknowledgement["status"], "ack")
        send_message(alice_socket, {
            "status": "group_create",
            "group": "StudyTeam",
        })
        self.assertEqual(alice_reader.receive()["status"], "ack")

        send_message(alice_socket, {
            "status": "group_members",
            "group": "StudyTeam",
        })
        self.assertEqual(alice_reader.receive(), {
            "status": "group_members",
            "group": "StudyTeam",
            "members": [],
        })

        _, bob_socket, bob_reader, bob_thread, acknowledgement = (
            self.connect_registered_client("Bob")
        )
        bob_socket.settimeout(3)
        self.assertEqual(acknowledgement["status"], "ack")
        send_message(bob_socket, {
            "status": "group_members",
            "group": "StudyTeam",
        })
        self.assertEqual(bob_reader.receive()["status"], "error")

        send_message(bob_socket, {
            "status": "group_join",
            "group": "StudyTeam",
        })
        self.assertEqual(bob_reader.receive()["status"], "ack")
        send_message(alice_socket, {
            "status": "group_members",
            "group": "StudyTeam",
        })
        self.assertEqual(alice_reader.receive(), {
            "status": "group_members",
            "group": "StudyTeam",
            "members": ["Bob"],
        })
        send_message(bob_socket, {
            "status": "group_members",
            "group": "StudyTeam",
        })
        self.assertEqual(bob_reader.receive(), {
            "status": "group_members",
            "group": "StudyTeam",
            "members": ["Alice"],
        })

        bob_socket.close()
        bob_thread.join(timeout=5)
        self.assertFalse(bob_thread.is_alive())
        left_notice = alice_reader.receive()
        self.assertEqual(left_notice["status"], "group_message")
        self.assertEqual(left_notice["sender"], "System")
        self.assertEqual(left_notice["text"], "Bob has left the chat.")

        _, bob_socket, bob_reader, bob_thread, acknowledgement = (
            self.connect_registered_client("Bob")
        )
        bob_socket.settimeout(3)
        self.assertEqual(acknowledgement["status"], "ack")
        online_notice = alice_reader.receive()
        self.assertEqual(online_notice["status"], "group_message")
        self.assertEqual(online_notice["text"], "Bob is now online.")
        self.assertEqual(bob_reader.receive()["text"], "Bob is now online.")

        bob_socket.close()
        self.assertEqual(
            alice_reader.receive()["text"],
            "Bob has left the chat.",
        )
        bob_thread.join(timeout=5)
        alice_socket.close()
        alice_thread.join(timeout=5)
        self.assertFalse(bob_thread.is_alive())
        self.assertFalse(alice_thread.is_alive())

    def test_group_leave_removes_member_and_acknowledges(self):
        _, alice_socket, alice_reader, _, acknowledgement = (
            self.connect_registered_client("Alice")
        )
        self.assertEqual(acknowledgement["status"], "ack")
        send_message(alice_socket, {
            "status": "group_create",
            "group": "LeaveTest",
        })
        self.assertEqual(alice_reader.receive()["status"], "ack")

        _, bob_socket, bob_reader, _, acknowledgement = (
            self.connect_registered_client("Bob")
        )
        self.assertEqual(acknowledgement["status"], "ack")
        send_message(bob_socket, {
            "status": "group_join",
            "group": "LeaveTest",
        })
        self.assertEqual(bob_reader.receive()["status"], "ack")

        send_message(bob_socket, {
            "status": "group_leave",
            "group": "leavetest",
        })
        leave_ack = bob_reader.receive()
        self.assertEqual(leave_ack["status"], "ack")
        self.assertEqual(leave_ack["text"], "Left group 'LeaveTest'.")
        with clients_lock:
            self.assertEqual(active_groups["leavetest"].members, {"alice"})
        server_module.load_group_state()
        with clients_lock:
            self.assertEqual(active_groups["leavetest"].members, {"alice"})

        send_message(bob_socket, {
            "status": "group_message",
            "sender": "Bob",
            "group": "LeaveTest",
            "text": "No longer a member",
        })
        self.assertEqual(bob_reader.receive()["status"], "error")

    def test_last_member_leaving_deletes_group_and_history(self):
        _, alice_socket, alice_reader, _, acknowledgement = (
            self.connect_registered_client("Alice")
        )
        self.assertEqual(acknowledgement["status"], "ack")
        send_message(alice_socket, {
            "status": "group_create",
            "group": "FinalMember",
        })
        self.assertEqual(alice_reader.receive()["status"], "ack")

        send_message(alice_socket, {
            "status": "group_message",
            "sender": "Alice",
            "group": "FinalMember",
            "text": "This history should be deleted",
        })
        self.assertEqual(alice_reader.receive()["status"], "group_message")
        self.assertEqual(
            len(server_module.GROUP_MESSAGE_STORE.messages("FinalMember")),
            1,
        )

        send_message(alice_socket, {
            "status": "group_leave",
            "group": "FinalMember",
        })
        response = alice_reader.receive()
        self.assertEqual(response["status"], "ack")
        self.assertTrue(response["group_deleted"])
        self.assertEqual(response["group"], "FinalMember")
        with clients_lock:
            self.assertNotIn("finalmember", active_groups)
        self.assertEqual(server_module.GROUP_STORE.load(), {})
        self.assertEqual(
            server_module.GROUP_MESSAGE_STORE.messages("FinalMember"),
            [],
        )

    def test_failed_group_deletion_keeps_membership_and_restores_history(self):
        _, alice_socket, alice_reader, _, acknowledgement = (
            self.connect_registered_client("Alice")
        )
        self.assertEqual(acknowledgement["status"], "ack")
        send_message(alice_socket, {
            "status": "group_create",
            "group": "RollbackTeam",
        })
        self.assertEqual(alice_reader.receive()["status"], "ack")
        send_message(alice_socket, {
            "status": "group_message",
            "sender": "Alice",
            "group": "RollbackTeam",
            "text": "Keep this history",
        })
        self.assertEqual(alice_reader.receive()["status"], "group_message")

        with patch.object(
            server_module.GROUP_STORE,
            "save",
            side_effect=GroupStoreError("simulated storage failure"),
        ):
            send_message(alice_socket, {
                "status": "group_leave",
                "group": "RollbackTeam",
            })
            response = alice_reader.receive()

        self.assertEqual(response["status"], "error")
        with clients_lock:
            self.assertEqual(active_groups["rollbackteam"].members, {"alice"})
        self.assertEqual(
            server_module.GROUP_STORE.load()["rollbackteam"]["members"],
            {"alice"},
        )
        self.assertEqual(
            server_module.GROUP_MESSAGE_STORE.messages("RollbackTeam")[0]["text"],
            "Keep this history",
        )

    def test_startup_removes_persisted_empty_groups_and_history(self):
        server_module.GROUP_STORE.save({
            "emptyteam": server_module.ChatGroup("EmptyTeam", set()),
        })
        server_module.GROUP_MESSAGE_STORE.append(
            "EmptyTeam",
            "Alice",
            "Orphaned history",
        )
        with tempfile.TemporaryDirectory() as directory:
            offline_store = OfflineMessageStore(Path(directory) / "offline.json")
            with patch("server.OFFLINE_MESSAGE_STORE", offline_store):
                server_module.load_group_state()

        with clients_lock:
            self.assertNotIn("emptyteam", active_groups)
        self.assertEqual(server_module.GROUP_STORE.load(), {})
        self.assertEqual(
            server_module.GROUP_MESSAGE_STORE.messages("EmptyTeam"),
            [],
        )

    def test_group_restore_does_not_recreate_missing_server_group(self):
        _, alice_socket, alice_reader, _, acknowledgement = (
            self.connect_registered_client("Alice")
        )
        self.assertEqual(acknowledgement["status"], "ack")
        send_message(alice_socket, {
            "status": "group_restore",
            "group": "LegacyTeam",
        })

        restored = alice_reader.receive()
        self.assertEqual(restored["status"], "error")
        self.assertIn("does not exist", restored["text"])
        with clients_lock:
            self.assertNotIn("legacyteam", active_groups)

    def test_group_restore_does_not_add_nonmember_to_existing_group(self):
        _, alice_socket, alice_reader, _, acknowledgement = (
            self.connect_registered_client("Alice")
        )
        self.assertEqual(acknowledgement["status"], "ack")
        send_message(alice_socket, {
            "status": "group_create",
            "group": "PrivateRoom",
        })
        self.assertEqual(alice_reader.receive()["status"], "ack")

        _, bob_socket, bob_reader, _, acknowledgement = (
            self.connect_registered_client("Bob")
        )
        self.assertEqual(acknowledgement["status"], "ack")
        send_message(bob_socket, {
            "status": "group_restore",
            "group": "PrivateRoom",
        })
        error = bob_reader.receive()
        self.assertEqual(error["status"], "error")
        self.assertIn("not a member", error["text"])
        with clients_lock:
            self.assertEqual(active_groups["privateroom"].members, {"alice"})

    def test_group_history_persists_for_offline_members_after_server_reload(self):
        with tempfile.TemporaryDirectory() as directory:
            offline_store = OfflineMessageStore(Path(directory) / "offline.json")
            with patch("server.OFFLINE_MESSAGE_STORE", offline_store):
                _, alice_socket, alice_reader, alice_thread, acknowledgement = (
                    self.connect_registered_client("Alice")
                )
                self.assertEqual(acknowledgement["status"], "ack")
                send_message(alice_socket, {
                    "status": "group_create",
                    "group": "ProjectTeam",
                })
                self.assertEqual(alice_reader.receive()["status"], "ack")

                _, bob_socket, bob_reader, bob_thread, acknowledgement = (
                    self.connect_registered_client("Bob")
                )
                self.assertEqual(acknowledgement["status"], "ack")
                send_message(bob_socket, {
                    "status": "group_join",
                    "group": "ProjectTeam",
                })
                self.assertEqual(bob_reader.receive()["status"], "ack")

                bob_socket.close()
                bob_thread.join(timeout=5)
                self.assertFalse(bob_thread.is_alive())
                alice_socket.close()
                alice_thread.join(timeout=5)
                self.assertFalse(alice_thread.is_alive())

                with clients_lock:
                    self.assertEqual(
                        active_groups["projectteam"].members,
                        {"alice", "bob"},
                    )
                server_module.load_group_state()
                server_module.GROUP_MESSAGE_STORE = GroupMessageStore(
                    Path(self.group_store_directory.name) / "group_messages.json"
                )

                _, alice_socket, alice_reader, alice_thread, acknowledgement = (
                    self.connect_registered_client("Alice")
                )
                alice_socket.settimeout(3)
                self.assertEqual(acknowledgement["status"], "ack")
                alice_online = alice_reader.receive()
                self.assertEqual(alice_online["status"], "group_message")
                self.assertEqual(alice_online["text"], "Alice is now online.")
                send_message(alice_socket, {
                    "status": "group_message",
                    "sender": "Alice",
                    "group": "ProjectTeam",
                    "text": "Status update",
                })
                sent_to_self = alice_reader.receive()
                self.assertEqual(sent_to_self["status"], "group_message")
                self.assertIsNotNone(sent_to_self["timestamp"])

                self.assertEqual(offline_store.pending("Bob"), [])

                alice_socket.close()
                alice_thread.join(timeout=5)
                self.assertFalse(alice_thread.is_alive())
                _, bob_socket, bob_reader, bob_thread, acknowledgement = (
                    self.connect_registered_client("Bob")
                )
                bob_socket.settimeout(3)
                self.assertEqual(acknowledgement["status"], "ack")
                bob_online = bob_reader.receive()
                self.assertEqual(bob_online["status"], "group_message")
                self.assertEqual(bob_online["text"], "Bob is now online.")
                send_message(bob_socket, {
                    "status": "group_restore",
                    "group": "ProjectTeam",
                })
                restored = bob_reader.receive()
                self.assertEqual(restored["status"], "ack")
                self.assertEqual(restored["text"], "Restored group 'ProjectTeam'.")
                received = bob_reader.receive()
                while received["text"] != "Status update":
                    self.assertEqual(received["status"], "group_message")
                    received = bob_reader.receive()
                self.assertEqual(received["status"], "group_message")
                self.assertEqual(received["group"], "ProjectTeam")
                self.assertEqual(received["sender"], "Alice")
                self.assertEqual(received["text"], "Status update")
                self.assertTrue(received["history"])
                self.assertEqual(received["message_id"], sent_to_self["message_id"])
                self.assertEqual(received["timestamp"], sent_to_self["timestamp"])

                bob_socket.close()
                bob_thread.join(timeout=5)
                self.assertFalse(bob_thread.is_alive())

    def test_server_remains_available_after_protocol_error(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]

        process = self.start_server_process(port)
        malformed_client = None
        recovery_client = None

        def connect_when_ready():
            deadline = time.monotonic() + 3
            while True:
                try:
                    return self.connect_tls_client(port)
                except OSError:
                    if process.poll() is not None or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)

        try:
            malformed_client = connect_when_ready()
            malformed_client.settimeout(3)
            malformed_client.sendall(b"{invalid-json}\n")
            protocol_error = MessageReader(malformed_client).receive()
            self.assertEqual(protocol_error["status"], "error")
            self.assertIn("not valid JSON", protocol_error["text"])
            self.assertIsNone(process.poll())

            recovery_client = connect_when_ready()
            recovery_client.settimeout(3)
            reader = MessageReader(recovery_client)
            send_message(recovery_client, {
                "status": "authenticate",
                "username": "Recovery",
                "password": "test password is long enough",
            })
            self.assertEqual(reader.receive()["status"], "ack")
            self.assertIsNone(process.poll())
        finally:
            if malformed_client is not None:
                malformed_client.close()
            if recovery_client is not None:
                recovery_client.close()
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=5)
            process.stdout.close()

    def test_rejects_spoofed_sender_and_queues_offline_recipient(self):
        with tempfile.TemporaryDirectory() as directory:
            store = OfflineMessageStore(Path(directory) / "offline.json")
            with patch("server.OFFLINE_MESSAGE_STORE", store):
                _, bob_socket, _, bob_thread, bob_ack = (
                    self.connect_registered_client("Bob")
                )
                self.assertEqual(bob_ack["status"], "ack")
                bob_socket.close()
                bob_thread.join(timeout=5)
                self.assertFalse(bob_thread.is_alive())

                _, client_socket, reader, _, acknowledgement = (
                    self.connect_registered_client("Alice")
                )
                self.assertEqual(acknowledgement["status"], "ack")

                send_message(client_socket, {
                    "status": "message",
                    "sender": "Mallory",
                    "receiver": "Bob",
                    "text": "Forged sender",
                })
                spoof_error = reader.receive()
                self.assertEqual(spoof_error["status"], "error")
                self.assertIn("does not match", spoof_error["text"])

                send_message(client_socket, {
                    "status": "message",
                    "sender": "Alice",
                    "receiver": "Bob",
                    "text": "Offline recipient",
                })
                saved_ack = reader.receive()
                self.assertEqual(saved_ack["status"], "ack")
                self.assertIn("saved for Bob", saved_ack["text"])
                self.assertEqual(store.pending("bob")[0]["text"], "Offline recipient")

    def test_rejects_unregistered_offline_recipient_without_queuing(self):
        with tempfile.TemporaryDirectory() as directory:
            store = OfflineMessageStore(Path(directory) / "offline.json")
            with patch("server.OFFLINE_MESSAGE_STORE", store):
                _, client_socket, reader, _, acknowledgement = (
                    self.connect_registered_client("Alice")
                )
                self.assertEqual(acknowledgement["status"], "ack")
                send_message(client_socket, {
                    "status": "message",
                    "sender": "Alice",
                    "receiver": "NeverRegistered",
                    "text": "This must not be queued",
                })
                response = reader.receive()
                self.assertEqual(response["status"], "error")
                self.assertIn("has not registered", response["text"])
                self.assertEqual(store.pending("NeverRegistered"), [])

    def test_reserves_system_as_a_username(self):
        _, _, _, server_thread, response = self.connect_registered_client("sYsTeM")
        self.assertEqual(response["status"], "error")
        self.assertIn("reserved", response["text"])
        server_thread.join(timeout=5)
        self.assertFalse(server_thread.is_alive())

        _, alice_socket, alice_reader, _, acknowledgement = (
            self.connect_registered_client("Alice")
        )
        self.assertEqual(acknowledgement["status"], "ack")
        send_message(alice_socket, {
            "status": "message",
            "sender": "Alice",
            "receiver": "System",
            "text": "Not a server conversation",
        })
        response = alice_reader.receive()
        self.assertEqual(response["status"], "error")
        self.assertIn("reserved", response["text"])

    def test_persists_and_delivers_offline_messages_after_receiver_reconnects(self):
        with tempfile.TemporaryDirectory() as directory:
            store_path = Path(directory) / "offline.json"
            store = OfflineMessageStore(store_path)
            with patch("server.OFFLINE_MESSAGE_STORE", store):
                with patch(
                    "server.REGISTERED_USER_STORE",
                    RegisteredUserStore(self.registered_user_store_path),
                ):
                    _, bob_socket, _, bob_thread, acknowledgement = (
                        self.connect_registered_client("Bob")
                    )
                    self.assertEqual(acknowledgement["status"], "ack")
                    bob_socket.close()
                    bob_thread.join(timeout=5)
                    self.assertFalse(bob_thread.is_alive())

                # Reload the registry as a restarted server would.
                with patch(
                    "server.REGISTERED_USER_STORE",
                    RegisteredUserStore(self.registered_user_store_path),
                ):
                    _, alice_socket, alice_reader, alice_thread, acknowledgement = (
                        self.connect_registered_client("Alice")
                    )
                    self.assertEqual(acknowledgement["status"], "ack")
                    send_message(alice_socket, {
                        "status": "message",
                        "sender": "Alice",
                        "receiver": "Bob",
                        "text": "Catch up when you return",
                    })
                    self.assertEqual(alice_reader.receive()["status"], "ack")
                    stored_message = OfflineMessageStore(store_path).pending("BOB")[0]
                    self.assertEqual(stored_message["sender"], "Alice")
                    alice_socket.close()
                    alice_thread.join(timeout=5)
                    self.assertFalse(alice_thread.is_alive())

                    _, bob_socket, bob_reader, bob_thread, acknowledgement = (
                        self.connect_registered_client("Bob")
                    )
                    self.assertEqual(acknowledgement["status"], "ack")
                    offline_message = bob_reader.receive()
                    self.assertEqual(offline_message["status"], "message")
                    self.assertEqual(offline_message["sender"], "Alice")
                    self.assertEqual(offline_message["text"], "Catch up when you return")
                    self.assertTrue(offline_message["offline"])
                    self.assertEqual(
                        offline_message["timestamp"],
                        stored_message["timestamp"],
                    )
                    deadline = time.monotonic() + 2
                    while store.pending("Bob") and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertEqual(store.pending("Bob"), [])
                    bob_socket.close()
                    bob_thread.join(timeout=5)
                    self.assertFalse(bob_thread.is_alive())

    def test_second_server_cannot_share_listening_port(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]

        first = self.start_server_process(port)
        second = None
        client = None

        try:
            deadline = time.monotonic() + 3
            while True:
                try:
                    client = self.connect_tls_client(port, timeout=0.5)
                    break
                except OSError:
                    if first.poll() is not None or time.monotonic() >= deadline:
                        self.fail("First server did not start listening")
                    time.sleep(0.05)

            client.settimeout(3)
            reader = MessageReader(client)
            send_message(client, {
                "status": "authenticate",
                "username": "Probe",
                "password": "test password is long enough",
            })
            self.assertEqual(reader.receive()["status"], "ack")
            second = self.start_server_process(port)
            second_output, _ = second.communicate(timeout=3)
            self.assertNotEqual(second.returncode, 0, second_output)
        finally:
            if client is not None:
                client.close()
            if second is not None and second.poll() is None:
                second.terminate()
                second.wait(timeout=5)
            if first.poll() is None:
                first.terminate()
            first.wait(timeout=5)
            first.stdout.close()

if __name__ == "__main__":
    unittest.main()

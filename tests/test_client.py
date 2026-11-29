from contextlib import redirect_stdout
from io import StringIO
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from client import (
    display_message,
    handle_server_message,
    open_downloaded_file,
    parse_file_send,
    parse_open_command,
    parse_group_message,
    parse_group_name_command,
)
from file_transfer import FileTransferError
from protocol import MessageReader, encode_message
from tests.tls_helpers import create_test_certificate
from transport_security import create_server_ssl_context


ROOT = Path(__file__).resolve().parents[1]
CLIENT = ROOT / "client.py"


class ClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tls_directory = tempfile.TemporaryDirectory()
        cls.certificate, cls.private_key = create_test_certificate(
            cls.tls_directory.name
        )
        cls.server_tls_context = create_server_ssl_context(
            cls.certificate,
            cls.private_key,
        )

    @classmethod
    def tearDownClass(cls):
        cls.tls_directory.cleanup()

    def test_parses_group_commands(self):
        self.assertEqual(
            parse_group_name_command("/group-create StudyTeam", "/group-create"),
            "StudyTeam",
        )
        self.assertEqual(
            parse_group_name_command("/group-join StudyTeam", "/group-join"),
            "StudyTeam",
        )
        self.assertEqual(
            parse_group_name_command("/group-leave StudyTeam", "/group-leave"),
            "StudyTeam",
        )
        self.assertIsNone(
            parse_group_name_command(
                "/group-create Study Team",
                "/group-create",
            )
        )
        self.assertEqual(
            parse_group_message("/group-msg StudyTeam Review the protocol"),
            ("StudyTeam", "Review the protocol"),
        )
        self.assertIsNone(parse_group_message("/group-msg StudyTeam"))

    def test_parses_file_send_command_with_spaces_in_path(self):
        self.assertEqual(
            parse_file_send(r"/send Bob C:\Users\Alice\My Documents\notes.txt"),
            ("Bob", Path(r"C:\Users\Alice\My Documents\notes.txt")),
        )
        self.assertIsNone(parse_file_send("/send Bob"))

    def test_parses_open_command_with_spaces_in_filename(self):
        self.assertEqual(
            parse_open_command("/open final image.png"),
            "final image.png",
        )
        self.assertIsNone(parse_open_command("/open"))

    def test_opens_only_files_inside_download_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            download_directory = Path(directory)
            image_path = download_directory / "received image.png"
            image_path.write_bytes(b"image")
            with (
                patch("client.DEFAULT_DOWNLOAD_DIRECTORY", download_directory),
                patch("client._open_with_default_application") as open_file,
            ):
                self.assertEqual(
                    open_downloaded_file("received image.png"),
                    "received image.png",
                )
                open_file.assert_called_once_with(image_path.resolve())
                with self.assertRaises(FileTransferError):
                    open_downloaded_file("../outside.png")
                with self.assertRaises(FileTransferError):
                    open_downloaded_file("missing.png")

    def test_displays_group_leave_acknowledgment(self):
        output = StringIO()
        history = []
        with redirect_stdout(output):
            display_message({
                "status": "ack",
                "text": "Left group 'StudyTeam'.",
                "group": "StudyTeam",
                "group_deleted": True,
            }, history)

        self.assertIn("deleted because it has no members", output.getvalue())
        self.assertEqual(len(history), 1)

    def test_displays_group_member_list(self):
        output = StringIO()
        history = []
        with redirect_stdout(output):
            display_message({
                "status": "group_members",
                "group": "StudyTeam",
                "members": ["Bob", "Carol"],
            }, history)

        entry = "[GROUP StudyTeam] [MEMBERS] Bob, Carol"
        self.assertEqual(output.getvalue(), entry + "\n")
        self.assertEqual(history, [entry])

    def test_received_file_confirmation_hides_local_path(self):
        local_path = r"C:\Users\Alice\downloads\photo.png"

        class FakeTransfers:
            def handle(self, _message):
                return {
                    "filename": "photo.png",
                    "sender": "Alice",
                    "path": local_path,
                    "size": 5,
                }

        output = StringIO()
        history = []
        with redirect_stdout(output):
            handle_server_message(
                {"status": "file_end"},
                history,
                FakeTransfers(),
            )

        self.assertIn("Saved in downloads", output.getvalue())
        self.assertNotIn(local_path, output.getvalue())
        self.assertNotIn(local_path, history[0])

    def test_displays_group_message_with_group_and_sender(self):
        output = StringIO()
        history = []
        with redirect_stdout(output):
            display_message({
                "status": "group_message",
                "group": "StudyTeam",
                "sender": "Alice",
                "text": "Review the protocol",
            }, history)

        expected = "[GROUP StudyTeam] [FROM Alice] Review the protocol"
        self.assertEqual(output.getvalue(), expected + "\n")
        self.assertEqual(history, [expected])

    def test_waits_for_username_without_an_idle_timeout(self):
        process = subprocess.Popen(
            [
                sys.executable,
                str(CLIENT),
            ],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            time.sleep(0.2)
            self.assertIsNone(process.poll())
            process.stdin.write("/quit\n")
            process.stdin.flush()
            self.assertEqual(process.wait(timeout=5), 0)
            self.assertNotIn("[TIMEOUT]", process.stdout.read())
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)
            process.stdin.close()
            process.stdout.close()

    def test_stays_connected_when_server_is_idle(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        release_server = threading.Event()
        server_connected = threading.Event()

        def fake_server():
            with listener:
                connection, _ = listener.accept()
                with ClientTests.server_tls_context.wrap_socket(
                    connection,
                    server_side=True,
                ) as secure_connection:
                    registration = MessageReader(secure_connection).receive()
                    secure_connection.sendall(encode_message({
                        "status": "ack",
                        "username": registration["username"],
                        "text": "connected",
                    }))
                    server_connected.set()
                    release_server.wait(5)

        server_thread = threading.Thread(target=fake_server, daemon=True)
        server_thread.start()
        process = subprocess.Popen(
            [
                sys.executable,
                str(CLIENT),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--ca-cert",
                str(self.certificate),
                "--debug",
            ],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

        try:
            process.stdin.write("Alice\n")
            process.stdin.write("test password is long enough\n")
            process.stdin.flush()
            self.assertTrue(server_connected.wait(timeout=3))
            time.sleep(0.2)
            self.assertIsNone(process.poll())
            process.stdin.write("/quit\n")
            process.stdin.flush()
            self.assertEqual(process.wait(timeout=5), 0)
            output = process.stdout.read()
            self.assertIn("Received username input", output)
            self.assertIn("[CONNECTED]", output)
            self.assertNotIn("[ACK]", output)
            self.assertNotIn("[TIMEOUT]", output)
        finally:
            release_server.set()
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)
            process.stdin.close()
            process.stdout.close()
            server_thread.join(timeout=5)

    def test_group_commands_send_server_requests(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        server_connected = threading.Event()
        requests = queue.Queue()

        def fake_server():
            with listener:
                connection, _ = listener.accept()
                with ClientTests.server_tls_context.wrap_socket(
                    connection,
                    server_side=True,
                ) as secure_connection:
                    reader = MessageReader(secure_connection)
                    registration = reader.receive()
                    secure_connection.sendall(encode_message({
                        "status": "ack",
                        "username": registration["username"],
                        "text": "connected",
                    }))
                    reader.receive()
                    server_connected.set()
                    requests.put(reader.receive())
                    secure_connection.sendall(encode_message({
                        "status": "ack",
                        "text": "Left group 'StudyTeam'.",
                        "group": "StudyTeam",
                    }))
                    requests.put(reader.receive())
                    secure_connection.sendall(encode_message({
                        "status": "group_members",
                        "group": "StudyTeam",
                        "members": ["Bob"],
                    }))

        server_thread = threading.Thread(target=fake_server, daemon=True)
        server_thread.start()
        process = subprocess.Popen(
            [
                sys.executable,
                str(CLIENT),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--ca-cert",
                str(self.certificate),
            ],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

        try:
            process.stdin.write("Alice\n")
            process.stdin.write("test password is long enough\n")
            process.stdin.flush()
            self.assertTrue(server_connected.wait(timeout=3))
            process.stdin.write("/group-leave StudyTeam\n")
            process.stdin.flush()
            self.assertEqual(
                requests.get(timeout=3),
                {"status": "group_leave", "group": "StudyTeam"},
            )
            process.stdin.write("/group-members StudyTeam\n")
            process.stdin.flush()
            self.assertEqual(
                requests.get(timeout=3),
                {"status": "group_members", "group": "StudyTeam"},
            )
            process.stdin.write("/quit\n")
            process.stdin.flush()
            self.assertEqual(process.wait(timeout=5), 0)
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)
            process.stdin.close()
            process.stdout.close()
            server_thread.join(timeout=5)

    def test_reports_missing_connection_acknowledgment(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        release_server = threading.Event()

        def fake_server():
            with listener:
                connection, _ = listener.accept()
                with ClientTests.server_tls_context.wrap_socket(
                    connection,
                    server_side=True,
                ) as secure_connection:
                    MessageReader(secure_connection).receive()
                    release_server.wait(5)

        server_thread = threading.Thread(target=fake_server, daemon=True)
        server_thread.start()
        process = subprocess.Popen(
            [
                sys.executable,
                str(CLIENT),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--ca-cert",
                str(self.certificate),
                "--connection-timeout",
                "0.2",
            ],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

        try:
            process.stdin.write("Alice\n")
            process.stdin.write("test password is long enough\n")
            process.stdin.flush()
            self.assertEqual(process.wait(timeout=5), 0)
            self.assertIn("no server acknowledgment arrived", process.stdout.read())
        finally:
            release_server.set()
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)
            process.stdin.close()
            process.stdout.close()
            server_thread.join(timeout=5)

    def test_displays_registration_errors(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]

        def fake_server():
            with listener:
                connection, _ = listener.accept()
                with ClientTests.server_tls_context.wrap_socket(
                    connection,
                    server_side=True,
                ) as secure_connection:
                    MessageReader(secure_connection).receive()
                    secure_connection.sendall(encode_message({
                        "status": "error",
                        "text": "Username is already in use.",
                    }))

        server_thread = threading.Thread(target=fake_server, daemon=True)
        server_thread.start()
        process = subprocess.Popen(
            [
                sys.executable,
                str(CLIENT),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--ca-cert",
                str(self.certificate),
                "--debug",
            ],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

        try:
            process.stdin.write("Alice\n")
            process.stdin.write("test password is long enough\n")
            process.stdin.flush()
            self.assertEqual(process.wait(timeout=5), 0)
            output = process.stdout.read()
            self.assertIn("[ERROR] Username is already in use.", output)
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)
            process.stdin.close()
            process.stdout.close()
            server_thread.join(timeout=5)

    def test_reports_connection_refused_for_invalid_port(self):
        result = subprocess.run(
            [
                sys.executable,
                str(CLIENT),
                "--host",
                "127.0.0.1",
                "--port",
                "0",
            ],
            cwd=ROOT,
            input="Alice\ntest password is long enough\n",
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("Could not connect to 127.0.0.1:0", result.stdout)

    def test_reports_unresolvable_server_address(self):
        host = "does-not-exist.invalid"
        result = subprocess.run(
            [
                sys.executable,
                str(CLIENT),
                "--host",
                host,
                "--port",
                "5000",
            ],
            cwd=ROOT,
            input="Alice\ntest password is long enough\n",
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn(f"Could not resolve server address: {host}", result.stdout)

    def test_receives_server_data_while_waiting_for_user_input(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        release_server = threading.Event()
        server_errors = []
        outgoing_messages = queue.Queue()

        def fake_server():
            try:
                with listener:
                    connection, _ = listener.accept()
                    with ClientTests.server_tls_context.wrap_socket(
                        connection,
                        server_side=True,
                    ) as secure_connection:
                        reader = MessageReader(secure_connection)
                        registration = reader.receive()
                        secure_connection.sendall(encode_message({
                            "status": "ack",
                            "username": registration["username"],
                            "text": "connected",
                        }))
                        reader.receive()
                        time.sleep(0.4)
                        secure_connection.sendall(encode_message({
                            "status": "message",
                            "sender": "Bob",
                            "receiver": registration["username"],
                            "text": "async-received",
                        }))
                        outgoing_messages.put(reader.receive())
                        secure_connection.sendall(encode_message({
                            "status": "ack",
                            "receiver": "Bob",
                            "text": "Message delivered to Bob.",
                        }))
                        release_server.wait(5)
            except OSError as exc:
                server_errors.append(exc)

        server_thread = threading.Thread(target=fake_server, daemon=True)
        server_thread.start()
        process = subprocess.Popen(
            [
                sys.executable,
                "-u",
                str(CLIENT),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--ca-cert",
                str(self.certificate),
                "--debug",
            ],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        output = queue.Queue()

        def collect_output():
            while True:
                character = process.stdout.read(1)
                if not character:
                    return
                output.put(character)

        output_thread = threading.Thread(target=collect_output, daemon=True)
        output_thread.start()

        try:
            process.stdin.write("Alice\n")
            process.stdin.write("test password is long enough\n")
            process.stdin.flush()

            captured = ""
            deadline = time.monotonic() + 5
            while "async-received" not in captured and time.monotonic() < deadline:
                try:
                    captured += output.get(timeout=0.1)
                except queue.Empty:
                    continue

            self.assertIn("async-received", captured)
            self.assertIn("Alice>", captured)

            process.stdin.write("/msg Bob Hello there\n")
            process.stdin.flush()
            sent_message = outgoing_messages.get(timeout=3)
            self.assertEqual(sent_message["status"], "message")
            self.assertEqual(sent_message["sender"], "Alice")
            self.assertEqual(sent_message["receiver"], "Bob")
            self.assertEqual(sent_message["text"], "Hello there")

            deadline = time.monotonic() + 3
            while (
                "Received server message with status=ack" not in captured
                and time.monotonic() < deadline
            ):
                try:
                    captured += output.get(timeout=0.1)
                except queue.Empty:
                    continue
            self.assertIn("Received server message with status=ack", captured)
            self.assertNotIn("[ACK]", captured)
            self.assertNotIn("Message delivered to Bob.", captured)
            self.assertIn("[TO Bob] Hello there", captured)
            self.assertIn("[FROM Bob] async-received", captured)

            process.stdin.write("/history\n")
            process.stdin.flush()
            deadline = time.monotonic() + 3
            while (
                captured.count("[TO Bob] Hello there") < 2
                or captured.count("[FROM Bob] async-received") < 2
            ) and time.monotonic() < deadline:
                try:
                    captured += output.get(timeout=0.1)
                except queue.Empty:
                    continue
            self.assertGreaterEqual(captured.count("[TO Bob] Hello there"), 2)
            self.assertGreaterEqual(captured.count("[FROM Bob] async-received"), 2)

            process.stdin.write("/quit\n")
            process.stdin.flush()
            self.assertEqual(process.wait(timeout=5), 0)
        finally:
            release_server.set()
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)
            server_thread.join(timeout=5)
            output_thread.join(timeout=5)
            process.stdin.close()
            process.stdout.close()

        self.assertFalse(server_errors)


if __name__ == "__main__":
    unittest.main()

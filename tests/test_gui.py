import queue
import socket
import ssl
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, call, patch

from PIL import Image

from gui import (
    ClassChatGUI,
    attachment_kind,
    network_worker,
    open_video_with_default_player,
    prepare_image_preview,
)
from file_transfer import FileSendRequest
from protocol import (
    MessageReader,
    encode_message,
    make_direct_message,
    make_group_create_message,
    make_group_join_message,
    make_group_members_message,
    make_group_message,
    make_authentication_message,
    make_contact_add_message,
    make_conversation_delete_message,
    make_presence_subscribe_message,
    make_profile_sync_message,
    send_message,
)
from tests.tls_helpers import create_test_certificate
from transport_security import create_server_ssl_context


class GuiNetworkTests(unittest.TestCase):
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

    def test_acknowledgments_are_not_displayed(self):
        gui = Mock()

        ClassChatGUI._handle_message(gui, {
            "status": "ack",
            "text": "Message delivered to Bob.",
        })

        gui._append_transcript.assert_not_called()
        gui._set_status.assert_not_called()

    def test_presence_messages_update_online_users(self):
        gui = Mock()
        gui.username = "Alice"
        gui.online_users = set()
        gui._refresh_conversation_lists = Mock()

        ClassChatGUI._handle_message(gui, {
            "status": "presence_snapshot",
            "users": ["Bob", "Carol"],
        })
        self.assertEqual(gui.online_users, {"bob", "carol"})
        self.assertTrue(gui.presence_ready)

        ClassChatGUI._handle_message(gui, {
            "status": "presence_update",
            "username": "Bob",
            "online": False,
        })
        self.assertEqual(gui.online_users, {"carol"})
        self.assertEqual(gui._refresh_conversation_lists.call_count, 2)

    def test_conversation_list_shows_active_and_offline_users(self):
        gui = Mock()
        gui.chat_list = Mock()
        gui.group_list = Mock()
        gui.conversation_lists = {
            "chats": [
                {"key": "system", "name": "System"},
                {"key": "chat:bob", "name": "Bob"},
                {"key": "chat:carol", "name": "Carol"},
            ],
            "groups": [{"key": "group:study", "name": "Study"}],
        }
        gui.selected_by_kind = {"chat": "chat:bob", "group": None}
        gui.online_users = {"bob"}
        gui.presence_ready = True

        ClassChatGUI._refresh_conversation_lists(gui)

        self.assertEqual(gui.chat_list.insert.call_args_list, [
            call("end", "System"),
            call("end", "Bob (Active)"),
            call("end", "Carol (Offline)"),
        ])
        gui.chat_list.selection_set.assert_called_once_with(1)

    def test_connection_subscribes_to_presence_updates(self):
        gui = Mock()
        gui.stopping = threading.Event()
        gui.conversation_lists = {"chats": [], "groups": []}
        gui.outgoing = queue.Queue()
        gui.password_var = Mock()
        gui._queue_outgoing = lambda message: ClassChatGUI._queue_outgoing(
            gui,
            message,
        )
        wake_reader = Mock()
        wake_writer = Mock()
        client_socket = Mock()

        with (
            patch("gui.socket.socketpair", return_value=(wake_reader, wake_writer)),
            patch("gui.threading.Thread"),
        ):
            ClassChatGUI._handle_connected(
                gui,
                (
                    client_socket,
                    Mock(),
                    "Alice",
                    "localhost",
                    5000,
                    None,
                    None,
                ),
            )

        self.assertEqual(
            gui.outgoing.get_nowait(),
            make_profile_sync_message(),
        )
        self.assertEqual(
            gui.outgoing.get_nowait(),
            make_presence_subscribe_message(),
        )
        self.assertFalse(gui.presence_ready)

    def test_gui_connection_registers_inside_verified_tls(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        registrations = queue.Queue()

        def fake_server():
            with listener:
                connection, _ = listener.accept()
                with GuiNetworkTests.server_tls_context.wrap_socket(
                    connection,
                    server_side=True,
                ) as secure_connection:
                    reader = MessageReader(secure_connection)
                    registrations.put(reader.receive())
                    send_message(secure_connection, {
                        "status": "ack",
                        "username": "Alice",
                        "text": "Signed in as Alice.",
                    })

        server_thread = threading.Thread(target=fake_server, daemon=True)
        server_thread.start()
        gui = Mock()
        gui.ca_cert = self.certificate
        gui.events = queue.Queue()
        gui.stopping = threading.Event()

        try:
            ClassChatGUI._connect_worker(
                gui,
                "127.0.0.1",
                port,
                "Alice",
                "a valid long password",
            )
            event, connection = gui.events.get(timeout=3)
            self.assertEqual(event, "connected")
            self.assertIsInstance(connection[0], ssl.SSLSocket)
            self.assertEqual(registrations.get(timeout=3), {
                "status": "authenticate",
                "username": "Alice",
                "password": "a valid long password",
            })
            connection[0].close()
        finally:
            listener.close()
            server_thread.join(timeout=3)
        self.assertFalse(server_thread.is_alive())

    def test_offline_delivery_ack_becomes_a_system_notice(self):
        gui = Mock()
        gui._record_message = Mock()

        ClassChatGUI._handle_message(gui, {
            "status": "ack",
            "text": "Message saved for Bob; it will be delivered when they reconnect.",
        })

        gui._record_message.assert_called_once_with(
            "chat",
            "System",
            "system",
            "Offline message",
            "Your message to Bob is queued until they reconnect.",
        )

    def test_restored_group_ack_is_recognized(self):
        gui = Mock()
        gui._ensure_conversation.return_value = "group:studyteam"
        gui.selected_by_kind = {}
        gui.active_sidebar = "chat"
        gui.history_username = None
        gui._record_message = Mock()

        ClassChatGUI._handle_message(gui, {
            "status": "ack",
            "text": "Restored group 'StudyTeam'.",
        })

        self.assertEqual(gui.selected_by_kind["group"], "group:studyteam")
        gui._record_message.assert_called_once_with(
            "chat",
            "System",
            "system",
            "Group",
            "You restored group StudyTeam.",
        )

    def test_group_deletion_ack_is_shown_in_system_conversation(self):
        gui = Mock()
        gui._record_message = Mock()

        ClassChatGUI._handle_message(gui, {
            "status": "ack",
            "text": "Left group 'StudyTeam'.",
            "group": "StudyTeam",
            "group_deleted": True,
        })

        gui._record_message.assert_called_once_with(
            "chat",
            "System",
            "system",
            "Group deleted",
            "Group StudyTeam was deleted because no members remain.",
        )

    def test_routes_direct_group_and_server_messages_to_their_conversations(self):
        gui = Mock()
        gui.username = "Alice"
        gui._record_message = Mock()

        ClassChatGUI._handle_message(gui, {
            "status": "message",
            "sender": "Bob",
            "text": "While you were away",
            "offline": True,
            "timestamp": "2026-11-28T12:00:00+00:00",
        })
        gui._record_message.assert_called_once_with(
            "chat",
            "Bob",
            "incoming",
            "Bob (offline message)",
            "While you were away",
            "2026-11-28T12:00:00+00:00",
        )

        gui._record_message.reset_mock()
        ClassChatGUI._handle_message(gui, {
            "status": "group_message",
            "group": "StudyTeam",
            "sender": "Carol",
            "text": "Group update",
        })
        gui._record_message.assert_called_once_with(
            "group",
            "StudyTeam",
            "incoming",
            "StudyTeam / Carol",
            "Group update",
            None,
        )

        gui._record_message.reset_mock()
        ClassChatGUI._handle_message(gui, {
            "status": "group_message",
            "group": "StudyTeam",
            "sender": "Carol",
            "text": "Replayed update",
            "message_id": "message-1",
        })
        self.assertEqual(
            gui._record_message.call_args.kwargs["message_id"],
            "message-1",
        )

        gui._record_message.reset_mock()
        ClassChatGUI._handle_message(gui, {
            "status": "error",
            "text": "Server unavailable",
        })
        gui._record_message.assert_called_once_with(
            "chat",
            "System",
            "error",
            "Server error",
            "Server unavailable",
            persist=False,
        )

    def test_record_message_ignores_duplicate_server_history_ids(self):
        gui = Mock()
        gui._ensure_conversation.return_value = "group:studyteam"
        gui.conversation_messages = {
            "group:studyteam": [{"message_id": "message-1"}],
        }
        gui.history_username = None
        gui.selected_by_kind = {}
        gui.active_sidebar = "chat"

        ClassChatGUI._record_message(
            gui,
            "group",
            "StudyTeam",
            "incoming",
            "StudyTeam / Bob",
            "Welcome",
            message_id="message-1",
        )

        self.assertEqual(len(gui.conversation_messages["group:studyteam"]), 1)
        gui._queue_outgoing.assert_not_called()

    def test_server_errors_are_not_requeued_as_profile_events(self):
        gui = Mock()
        gui.connected = True
        gui.profile_sync_complete = True
        gui.conversation_messages = {}
        gui.selected_by_kind = {}
        gui._ensure_conversation.return_value = "system"

        ClassChatGUI._record_message(
            gui,
            "chat",
            "System",
            "error",
            "Server error",
            "Could not save profile.",
            persist=False,
        )

        self.assertEqual(
            gui.conversation_messages["system"][0]["text"],
            "Could not save profile.",
        )

    def test_group_controls_and_requests_use_group_messages(self):
        gui = Mock()
        gui._update_composer_state = Mock()
        ClassChatGUI._set_chat_controls(gui, "normal")
        gui.group_entry.configure.assert_called_once_with(state="normal")
        gui.create_group_button.configure.assert_called_once_with(state="normal")
        gui.join_group_button.configure.assert_called_once_with(state="normal")

        gui._get_group_name.return_value = "StudyTeam"
        gui._queue_outgoing.return_value = True
        ClassChatGUI.create_group(gui)
        gui._queue_outgoing.assert_called_once_with(
            make_group_create_message("StudyTeam")
        )
        gui._queue_outgoing.reset_mock()
        ClassChatGUI.join_group(gui)
        gui._queue_outgoing.assert_called_once_with(
            make_group_join_message("StudyTeam")
        )

    def test_view_group_members_requests_selected_group(self):
        gui = Mock()
        gui.connected = True
        gui.selected_conversation = ("group", "StudyTeam")
        gui._queue_outgoing.return_value = True

        ClassChatGUI.view_group_members(gui)

        gui._queue_outgoing.assert_called_once_with(
            make_group_members_message("StudyTeam")
        )

    def test_group_members_response_is_recorded_in_group_chat(self):
        gui = Mock()
        gui._record_message = Mock()

        ClassChatGUI._handle_message(gui, {
            "status": "group_members",
            "group": "StudyTeam",
            "members": ["Bob", "Carol"],
        })

        gui._record_message.assert_called_once_with(
            "group",
            "StudyTeam",
            "system",
            "Group members",
            "Other members: Bob, Carol",
            None,
        )

    def test_group_send_waits_for_broadcast_and_displays_sender(self):
        gui = Mock()
        gui.connected = True
        gui.profile_sync_complete = True
        gui.username = "Alice"
        gui.selected_conversation = ("group", "StudyTeam")
        gui.group_var.get.return_value = "StudyTeam"
        gui.message_var.get.return_value = "Hello"
        gui._queue_outgoing.return_value = True
        gui._record_message = Mock()

        self.assertEqual(ClassChatGUI.send_group_message(gui), "break")
        gui._queue_outgoing.assert_called_once_with(
            make_group_message("Alice", "StudyTeam", "Hello")
        )
        gui._record_message.assert_not_called()
        gui.message_var.set.assert_called_once_with("")
        gui.message_entry.focus_set.assert_called_once_with()

        gui._queue_outgoing.reset_mock()
        gui._record_message.reset_mock()
        ClassChatGUI._handle_message(gui, {
            "status": "group_message",
            "group": "StudyTeam",
            "sender": "Bob",
            "text": "Hi Alice",
        })
        gui._record_message.assert_called_once_with(
            "group",
            "StudyTeam",
            "incoming",
            "StudyTeam / Bob",
            "Hi Alice",
            None,
        )

        gui._record_message.reset_mock()
        ClassChatGUI._handle_message(gui, {
            "status": "group_message",
            "group": "StudyTeam",
            "sender": "Bob",
            "text": "While you were away",
            "offline": True,
            "timestamp": "2026-11-28T12:00:00+00:00",
        })
        gui._record_message.assert_called_once_with(
            "group",
            "StudyTeam",
            "incoming",
            "StudyTeam / Bob (offline message)",
            "While you were away",
            "2026-11-28T12:00:00+00:00",
        )

        gui._record_message.reset_mock()
        ClassChatGUI._handle_message(gui, {
            "status": "group_message",
            "group": "StudyTeam",
            "sender": "Alice",
            "text": "Hello",
        })
        gui._record_message.assert_called_once_with(
            "group",
            "StudyTeam",
            "outgoing",
            "StudyTeam / Alice",
            "Hello",
            None,
        )

    def test_timezone_aware_message_timestamp_displays_in_local_time(self):
        timestamp = "2026-11-28T12:00:00+00:00"
        expected = datetime.fromisoformat(timestamp).astimezone().strftime("%H:%M")

        self.assertEqual(ClassChatGUI._format_timestamp(timestamp), expected)
        self.assertEqual(ClassChatGUI._format_timestamp("2026-11-28T12:00:00"), "12:00")

    def test_direct_chat_tab_queues_direct_message(self):
        gui = Mock()
        gui.connected = True
        gui.username = "Alice"
        gui.selected_conversation = ("chat", "Bob")
        gui.recipient_var.get.return_value = "Bob"
        gui.message_var.get.return_value = "Hello"
        gui._queue_outgoing.return_value = True
        gui._record_message = Mock()
        gui._queue_outgoing.return_value = True
        gui.message_entry = Mock()

        self.assertEqual(ClassChatGUI.send_message(gui), "break")
        outgoing = gui._queue_outgoing.call_args.args[0]
        self.assertEqual(
            {key: value for key, value in outgoing.items() if key != "message_id"},
            make_direct_message("Alice", "Bob", "Hello"),
        )
        message_id = outgoing["message_id"]
        gui._record_message.assert_called_once_with(
            "chat",
            "Bob",
            "outgoing",
            "You -> Bob",
            "Hello",
            message_id=message_id,
        )

    def test_start_chat_requests_a_server_conversation(self):
        gui = Mock()
        gui.connected = True
        gui.profile_sync_complete = True
        gui.new_chat_var.get.return_value = "Bob"
        gui.conversation_lists = {
            "chats": [{"key": "system", "name": "System"}],
            "groups": [],
        }
        gui.conversation_messages = {"system": []}
        gui.selected_by_kind = {"chat": "system", "group": None}
        gui.chat_tab = object()
        gui._queue_outgoing.return_value = True

        ClassChatGUI.start_chat(gui)

        gui._queue_outgoing.assert_called_once_with(make_contact_add_message("Bob"))
        self.assertEqual(
            gui.conversation_lists["chats"],
            [
                {"key": "system", "name": "System"},
                {"key": "chat:bob", "name": "Bob"},
            ],
        )
        self.assertEqual(gui.selected_conversation, ("chat", "Bob"))
        gui.recipient_var.set.assert_called_once_with("Bob")
        gui._render_conversation.assert_called_once_with()

    def test_deleting_a_chat_requests_server_history_removal(self):
        gui = Mock()
        gui.connected = True
        gui.profile_sync_complete = True
        gui.selected_conversation = ("chat", "Bob")
        gui._queue_outgoing.return_value = True

        ClassChatGUI.delete_selected_conversation(gui)

        gui._queue_outgoing.assert_called_once_with(
            make_conversation_delete_message("Bob")
        )
        self.assertEqual(gui._set_status.call_args.args[0], "Removing conversation with Bob...")

    def test_profile_snapshot_replaces_local_lists_with_server_data(self):
        gui = Mock()
        gui.username = "Alice"
        gui.legacy_profile = None
        gui.legacy_history_error = None
        gui.pending_profile_events = []
        gui.conversation_lists = {"chats": [], "groups": []}
        gui.conversation_messages = {}
        gui.chat_tab = object()

        ClassChatGUI._handle_profile_snapshot(gui, {
            "status": "profile_snapshot",
            "chats": [{"key": "chat:bob", "name": "Bob"}],
            "groups": [{"key": "group:study", "name": "Study"}],
            "messages": {
                "chat:bob": [{
                    "tag": "incoming",
                    "label": "Bob",
                    "text": "Hello",
                    "timestamp": "2026-01-01T10:00:00",
                }],
            },
            "legacy_imported": False,
            "legacy_import_error": None,
        })

        self.assertEqual(
            [item["name"] for item in gui.conversation_lists["chats"]],
            ["System", "Bob"],
        )
        self.assertEqual(gui.conversation_lists["groups"][0]["name"], "Study")
        self.assertEqual(
            gui.conversation_messages["chat:bob"][0]["text"],
            "Hello",
        )
        self.assertTrue(gui.profile_sync_complete)

    def test_removes_legacy_profile_only_after_server_confirms_import(self):
        gui = Mock()
        gui.username = "Alice"
        gui.legacy_profile = {"chats": [], "groups": [], "messages": {}}
        gui.legacy_history_error = None
        gui.pending_profile_events = []
        gui.conversation_lists = {"chats": [], "groups": []}
        gui.conversation_messages = {}
        gui.chat_tab = object()

        ClassChatGUI._handle_profile_snapshot(gui, {
            "status": "profile_snapshot",
            "chats": [],
            "groups": [],
            "messages": {},
            "legacy_imported": True,
            "legacy_import_error": None,
        })

        gui.history.remove_profile.assert_called_once_with("Alice")
        self.assertIsNone(gui.legacy_profile)

    def test_logout_resets_active_profile_before_another_login(self):
        gui = Mock()
        gui.logging_out = True
        gui.username = "Alice"
        gui.history_username = "Alice"
        gui.chat_tab = object()
        gui.conversation_lists = {
            "chats": [{"key": "chat:bob", "name": "Bob"}],
            "groups": [{"key": "group:studyteam", "name": "StudyTeam"}],
        }
        gui.conversation_messages = {
            "chat:bob": [{"text": "private"}],
            "group:studyteam": [{"text": "group"}],
        }
        gui.outgoing = queue.Queue()
        gui._reset_active_profile = lambda: ClassChatGUI._reset_active_profile(gui)

        ClassChatGUI._reset_logged_out_session(gui)

        self.assertEqual(gui.username, "")
        self.assertIsNone(gui.history_username)
        self.assertEqual(gui.conversation_lists, {
            "chats": [{"key": "system", "name": "System"}],
            "groups": [],
        })
        self.assertEqual(gui.conversation_messages, {"system": []})
        gui.username_var.set.assert_called_once_with("")
        gui._set_connection_form.assert_called_once_with("normal")

    def test_logout_shuts_down_the_active_socket(self):
        gui = Mock()
        gui.connected = True
        gui.logging_out = False
        gui.username = "Alice"
        gui.client_socket = Mock()

        ClassChatGUI.logout(gui)

        gui.client_socket.shutdown.assert_called_once_with(socket.SHUT_RDWR)
        gui._record_message.assert_called_once()
        gui._set_status.assert_called_once_with("Logging out...")

    def test_switching_user_clears_the_previous_profile_before_connecting(self):
        gui = Mock()
        gui.connected = False
        gui.connecting = False
        gui.logging_out = False
        gui.history_username = "Alice"
        gui.host_var.get.return_value = "127.0.0.1"
        gui.username_var.get.return_value = "Bob"
        gui.port_var.get.return_value = "5000"

        with patch("gui.threading.Thread") as thread:
            ClassChatGUI.connect(gui)

        gui._reset_active_profile.assert_called_once_with()
        self.assertIsNone(gui.username)
        thread.return_value.start.assert_called_once_with()

    def test_file_picker_queues_a_direct_file_transfer(self):
        gui = Mock()
        gui.connected = True
        gui.username = "Alice"
        gui.selected_conversation = ("chat", "Bob")
        gui._queue_outgoing.return_value = True

        with patch("gui.filedialog.askopenfilename", return_value=r"C:\Files\report.txt"):
            ClassChatGUI.choose_file(gui)

        request = gui._queue_outgoing.call_args.args[0]
        self.assertIsInstance(request, FileSendRequest)
        self.assertEqual(request.path, Path(r"C:\Files\report.txt"))
        self.assertEqual(request.sender, "Alice")
        self.assertEqual(request.receiver, "Bob")
        gui._set_status.assert_called_once_with("Preparing to send report.txt to Bob.")

    def test_received_media_hides_download_path_and_records_attachment_name(self):
        gui = Mock()
        gui._record_message = Mock()
        download_path = Path(r"C:\ClassChat\downloads\photo.jpg")

        ClassChatGUI._handle_file_event(
            gui,
            "file_received",
            {
                "filename": "photo.jpg",
                "sender": "Bob",
                "size": 123,
                "path": str(download_path),
            },
        )

        args, kwargs = gui._record_message.call_args
        self.assertEqual(args[:4], ("chat", "Bob", "system", "File received"))
        self.assertIn("photo.jpg", args[4])
        self.assertNotIn(str(download_path), args[4])
        self.assertEqual(kwargs["attachment"], "photo.jpg")
        gui._set_status.assert_called_once_with("Downloaded photo.jpg.")

    def test_image_preview_loads_and_scales_supported_image(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "photo.jpg"
            Image.new("RGB", (1920, 1080), color="blue").save(path)

            preview = prepare_image_preview(path)

            self.assertEqual(preview.size, (960, 540))
            self.assertEqual(attachment_kind(path.name), "image")

    def test_media_attachment_opens_inside_download_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            downloads = Path(directory)
            image_path = downloads / "photo.png"
            image_path.write_bytes(b"image")
            gui = Mock()
            gui._show_image = Mock()

            with patch("gui.DEFAULT_DOWNLOAD_DIRECTORY", downloads):
                ClassChatGUI._open_attachment(gui, image_path.name)

            gui._show_image.assert_called_once_with(image_path.resolve(), "photo.png")
            gui._set_status.assert_not_called()

    def test_video_attachment_uses_default_player_action(self):
        with tempfile.TemporaryDirectory() as directory:
            downloads = Path(directory)
            video_path = downloads / "clip.mp4"
            video_path.write_bytes(b"video")
            gui = Mock()
            gui._play_video = Mock()

            with patch("gui.DEFAULT_DOWNLOAD_DIRECTORY", downloads):
                ClassChatGUI._open_attachment(gui, video_path.name)

            gui._play_video.assert_called_once_with(video_path.resolve(), "clip.mp4")
            gui._set_status.assert_not_called()

    def test_rendered_image_action_opens_received_attachment(self):
        gui = Mock()
        gui.selected_conversation = ("chat", "Bob")
        gui.conversation_messages = {
            "chat:bob": [{
                "tag": "system",
                "label": "File received",
                "text": "Received photo.png.",
                "timestamp": "2026-11-28T12:00:00",
                "attachment": "photo.png",
            }],
        }
        gui.attachment_tags = set()
        gui._conversation_key = lambda kind, name: f"{kind}:{name.casefold()}"
        gui._format_timestamp = ClassChatGUI._format_timestamp
        gui._update_composer_state = Mock()
        gui._open_attachment = Mock()

        ClassChatGUI._render_conversation(gui)

        inserts = [call.args for call in gui.transcript.insert.call_args_list]
        self.assertTrue(any("View image: photo.png" in args[1] for args in inserts))
        binding = gui.transcript.tag_bind.call_args
        self.assertEqual(binding.args[:2], ("attachment_0", "<Button-1>"))
        binding.args[2](None)
        gui._open_attachment.assert_called_once_with("photo.png")

    def test_video_uses_the_system_default_player(self):
        path = Path(r"C:\ClassChat\downloads\clip.mp4")
        with patch("gui.sys.platform", "win32"):
            with patch("gui.os.startfile", create=True) as startfile:
                open_video_with_default_player(path)

        startfile.assert_called_once_with(str(path))

    def test_worker_receives_events_and_sends_queued_messages(self):
        client_socket, server_socket = socket.socketpair()
        wake_reader, wake_writer = socket.socketpair()
        outgoing = queue.Queue()
        events = queue.Queue()
        stopping = threading.Event()
        worker = threading.Thread(
            target=network_worker,
            args=(client_socket, MessageReader(client_socket), wake_reader, outgoing, events, stopping),
            daemon=True,
        )
        worker.start()

        try:
            server_socket.sendall(encode_message({
                "status": "message",
                "sender": "Alice",
                "receiver": "Bob",
                "text": "Hello",
            }))
            event, received = events.get(timeout=2)
            self.assertEqual(event, "message")
            self.assertEqual(received["text"], "Hello")

            outgoing.put(make_direct_message("Bob", "Alice", "Reply"))
            wake_writer.sendall(b"\0")
            sent = MessageReader(server_socket).receive()
            self.assertEqual(sent["sender"], "Bob")
            self.assertEqual(sent["receiver"], "Alice")
            self.assertEqual(sent["text"], "Reply")
        finally:
            stopping.set()
            wake_writer.close()
            worker.join(timeout=2)
            server_socket.close()

        self.assertFalse(worker.is_alive())


if __name__ == "__main__":
    unittest.main()

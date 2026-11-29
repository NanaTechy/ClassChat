import argparse
import logging
import os
import queue
import select
import socket
import ssl
import subprocess
import sys
import threading
import tkinter as tk
import uuid
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, ttk

from PIL import Image, ImageOps, ImageTk

from conversation_history import ConversationHistory, ConversationHistoryError
from file_transfer import (
    DEFAULT_DOWNLOAD_DIRECTORY,
    FILE_TRANSFER_STATUSES,
    FileSendRequest,
    FileTransferError,
    IncomingFileTransfers,
    send_file as transmit_file,
    validate_file_name,
)
from protocol import (
    MessageReader,
    ProtocolError,
    make_direct_message,
    make_group_create_message,
    make_group_join_message,
    make_group_leave_message,
    make_group_members_message,
    make_group_message,
    make_group_restore_message,
    make_authentication_message,
    make_contact_add_message,
    make_conversation_delete_message,
    make_presence_subscribe_message,
    make_profile_sync_message,
    make_profile_system_message,
    send_message,
)
from transport_security import create_client_ssl_context


HOST = "127.0.0.1"
PORT = 5000
CONNECTION_TIMEOUT = 30.0
POLL_INTERVAL_MS = 50
IMAGE_EXTENSIONS = {
    ".bmp",
    ".gif",
    ".jpeg",
    ".jpg",
    ".png",
    ".tif",
    ".tiff",
    ".webp",
}
VIDEO_EXTENSIONS = {
    ".avi",
    ".m4v",
    ".mkv",
    ".mov",
    ".mp4",
    ".mpeg",
    ".mpg",
    ".webm",
    ".wmv",
}
IMAGE_PREVIEW_SIZE = (960, 720)
logger = logging.getLogger(__name__)

COLORS = {
    "background": "#0b1020",
    "panel": "#121a2c",
    "field": "#1b253a",
    "border": "#2a3650",
    "text": "#e8eef8",
    "muted": "#9eacc2",
    "accent": "#7c6cff",
    "accent_hover": "#9589ff",
    "incoming": "#b9d7ff",
    "outgoing": "#8ce4cb",
    "error": "#ff8798",
}


def attachment_kind(filename):
    extension = Path(filename).suffix.casefold()
    if extension in IMAGE_EXTENSIONS:
        return "image"
    if extension in VIDEO_EXTENSIONS:
        return "video"
    return None


def prepare_image_preview(path):
    try:
        with Image.open(path) as source:
            image = ImageOps.exif_transpose(source)
            image.thumbnail(IMAGE_PREVIEW_SIZE)
            if image.mode not in {"1", "L", "P", "RGB", "RGBA"}:
                image = image.convert("RGB")
            return image.copy()
    except (OSError, Image.DecompressionBombError) as exc:
        raise FileTransferError(
            f"Image '{Path(path).name}' is invalid, unsupported, or too large."
        ) from exc


def open_video_with_default_player(path):
    path = os.fspath(path)
    if sys.platform == "win32":
        startfile = getattr(os, "startfile", None)
        if startfile is None:
            raise OSError("No default application launcher is available.")
        startfile(path)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def network_worker(client_socket, reader, wake_reader, outgoing, events, stopping):
    disconnect_reason = "Server connection closed."
    file_transfers = IncomingFileTransfers()
    send_lock = threading.Lock()

    def handle_network_message(message):
        if message.get("status") in FILE_TRANSFER_STATUSES:
            try:
                result = file_transfers.handle(message)
            except FileTransferError as exc:
                events.put(("file_error", str(exc)))
                return
            if result is not None:
                event = (
                    "file_received"
                    if message["status"] == "file_end"
                    else "file_aborted"
                )
                events.put((event, result))
            return
        events.put(("message", message))

    try:
        while not stopping.is_set():
            while True:
                message = reader.read_buffered()
                if message is None:
                    break
                handle_network_message(message)

            has_pending_tls_data = (
                isinstance(client_socket, ssl.SSLSocket)
                and client_socket.pending() > 0
            )
            readable, _, _ = select.select(
                [client_socket, wake_reader],
                [],
                [],
                0 if has_pending_tls_data else None,
            )
            if has_pending_tls_data and client_socket not in readable:
                readable.append(client_socket)
            if wake_reader in readable:
                wake_reader.recv(4096)
                if stopping.is_set():
                    break
                while True:
                    try:
                        message = outgoing.get_nowait()
                    except queue.Empty:
                        break
                    if isinstance(message, FileSendRequest):
                        threading.Thread(
                            target=file_send_worker,
                            args=(
                                client_socket,
                                message,
                                send_lock,
                                events,
                                stopping,
                            ),
                            daemon=True,
                        ).start()
                    else:
                        with send_lock:
                            send_message(client_socket, message)

            if client_socket in readable:
                data = client_socket.recv(4096)
                if not data:
                    disconnect_reason = "Server closed the connection."
                    break
                reader.feed(data)
    except (OSError, ProtocolError) as exc:
        disconnect_reason = str(exc)
    finally:
        file_transfers.close()
        client_socket.close()
        wake_reader.close()
        if not stopping.is_set():
            events.put(("disconnected", disconnect_reason))


def file_send_worker(client_socket, request, send_lock, events, stopping):
    if stopping.is_set():
        return
    try:
        result = transmit_file(client_socket, request, send_lock)
    except (FileTransferError, OSError, ProtocolError) as exc:
        events.put(("file_send_error", str(exc)))
    else:
        events.put(("file_send_result", result))


class ClassChatGUI:
    def __init__(self, root, ca_cert=None):
        self.root = root
        self.ca_cert = ca_cert
        self.root.title("ClassChat")
        self.root.geometry("1020x700")
        self.root.minsize(820, 580)
        self.root.configure(background=COLORS["background"])
        self.root.protocol("WM_DELETE_WINDOW", self.close)

        self.events = queue.Queue()
        self.outgoing = queue.Queue()
        self.stopping = threading.Event()
        self.connecting = False
        self.connected = False
        self.logging_out = False
        self.client_socket = None
        self.wake_writer = None
        self.username = None

        self.host_var = tk.StringVar(value=HOST)
        self.port_var = tk.StringVar(value=str(PORT))
        self.username_var = tk.StringVar()
        self.password_var = tk.StringVar()
        self.recipient_var = tk.StringVar()
        self.new_chat_var = tk.StringVar()
        self.message_var = tk.StringVar()
        self.group_var = tk.StringVar()
        self.status_var = tk.StringVar(value="Not connected")
        self.history = ConversationHistory()
        self.history_username = None
        self.legacy_profile = None
        self.legacy_history_error = None
        self.profile_sync_complete = False
        self.pending_profile_events = []
        self.conversation_lists = {
            "chats": [{"key": "system", "name": "System"}],
            "groups": [],
        }
        self.online_users = set()
        self.presence_ready = False
        self.conversation_messages = {"system": []}
        self.selected_conversation = ("chat", "System")
        self.selected_by_kind = {"chat": "system", "group": None}
        self.active_sidebar = "chat"
        self.attachment_tags = set()

        self._configure_styles()
        self._build_ui()
        self.root.after(POLL_INTERVAL_MS, self._poll_events)

    def _configure_styles(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure("App.TFrame", background=COLORS["background"])
        style.configure("Panel.TFrame", background=COLORS["panel"])
        style.configure(
            "Title.TLabel",
            background=COLORS["background"],
            foreground=COLORS["text"],
            font=("Segoe UI", 25, "bold"),
        )
        style.configure(
            "Subtitle.TLabel",
            background=COLORS["background"],
            foreground=COLORS["muted"],
            font=("Segoe UI", 10),
        )
        style.configure(
            "PanelTitle.TLabel",
            background=COLORS["panel"],
            foreground=COLORS["text"],
            font=("Segoe UI", 10, "bold"),
        )
        style.configure(
            "FieldLabel.TLabel",
            background=COLORS["panel"],
            foreground=COLORS["muted"],
            font=("Segoe UI", 9),
        )
        style.configure(
            "Status.TLabel",
            background=COLORS["panel"],
            foreground=COLORS["muted"],
            font=("Segoe UI", 9),
        )
        style.configure(
            "TEntry",
            fieldbackground=COLORS["field"],
            foreground=COLORS["text"],
            padding=(9, 8),
            borderwidth=0,
        )
        style.configure(
            "TCombobox",
            fieldbackground=COLORS["field"],
            foreground=COLORS["text"],
            padding=(8, 7),
        )
        style.configure(
            "TNotebook",
            background=COLORS["background"],
            borderwidth=0,
        )
        style.configure(
            "TNotebook.Tab",
            background=COLORS["field"],
            foreground=COLORS["muted"],
            padding=(14, 8),
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", COLORS["panel"])],
            foreground=[("selected", COLORS["text"])],
        )
        style.configure(
            "Accent.TButton",
            background=COLORS["accent"],
            foreground="#ffffff",
            padding=(15, 9),
            borderwidth=0,
            font=("Segoe UI", 9, "bold"),
        )
        style.map(
            "Accent.TButton",
            background=[
                ("disabled", COLORS["border"]),
                ("active", COLORS["accent_hover"]),
            ],
        )
        style.configure(
            "Secondary.TButton",
            background=COLORS["field"],
            foreground=COLORS["text"],
            padding=(14, 9),
            borderwidth=0,
            font=("Segoe UI", 9, "bold"),
        )

    def _build_ui(self):
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=1)
        container = ttk.Frame(self.root, style="App.TFrame", padding=(26, 22))
        container.grid(row=0, column=0, sticky="nsew")
        container.columnconfigure(0, weight=1)
        container.rowconfigure(2, weight=1)

        header = ttk.Frame(container, style="App.TFrame")
        header.grid(row=0, column=0, sticky="ew", pady=(0, 18))
        ttk.Label(header, text="ClassChat", style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            header,
            text="Direct and group messaging over TCP",
            style="Subtitle.TLabel",
        ).pack(anchor="w", pady=(3, 0))

        connection_panel = ttk.Frame(
            container,
            style="Panel.TFrame",
            padding=(16, 13),
        )
        connection_panel.grid(row=1, column=0, sticky="ew", pady=(0, 14))
        for column, weight in enumerate((2, 1, 2, 2, 0, 0)):
            connection_panel.columnconfigure(column, weight=weight)

        ttk.Label(
            connection_panel,
            text="SERVER",
            style="FieldLabel.TLabel",
        ).grid(row=0, column=0, sticky="w", padx=(0, 12))
        ttk.Label(
            connection_panel,
            text="PORT",
            style="FieldLabel.TLabel",
        ).grid(row=0, column=1, sticky="w", padx=(0, 12))
        ttk.Label(
            connection_panel,
            text="USERNAME",
            style="FieldLabel.TLabel",
        ).grid(row=0, column=2, sticky="w", padx=(0, 12))
        ttk.Label(
            connection_panel,
            text="PASSWORD",
            style="FieldLabel.TLabel",
        ).grid(row=0, column=3, sticky="w", padx=(0, 12))
        ttk.Label(
            connection_panel,
            text="",
            style="FieldLabel.TLabel",
        ).grid(row=0, column=4, sticky="w")
        ttk.Label(
            connection_panel,
            text="",
            style="FieldLabel.TLabel",
        ).grid(row=0, column=5, sticky="w")

        self.host_entry = ttk.Entry(
            connection_panel,
            textvariable=self.host_var,
            style="TEntry",
        )
        self.host_entry.grid(row=1, column=0, sticky="ew", padx=(0, 12), pady=(5, 0))
        self.port_entry = ttk.Entry(
            connection_panel,
            textvariable=self.port_var,
            style="TEntry",
            width=8,
        )
        self.port_entry.grid(row=1, column=1, sticky="ew", padx=(0, 12), pady=(5, 0))
        self.username_entry = ttk.Entry(
            connection_panel,
            textvariable=self.username_var,
            style="TEntry",
        )
        self.username_entry.grid(row=1, column=2, sticky="ew", padx=(0, 12), pady=(5, 0))
        self.password_entry = ttk.Entry(
            connection_panel,
            textvariable=self.password_var,
            style="TEntry",
            show="*",
        )
        self.password_entry.grid(row=1, column=3, sticky="ew", padx=(0, 12), pady=(5, 0))
        self.connect_button = ttk.Button(
            connection_panel,
            text="Connect",
            command=self.connect,
            style="Accent.TButton",
        )
        self.connect_button.grid(row=1, column=4, sticky="ew", pady=(5, 0))
        self.logout_button = ttk.Button(
            connection_panel,
            text="Log out",
            command=self.logout,
            style="Secondary.TButton",
            state="disabled",
        )
        self.logout_button.grid(row=1, column=5, sticky="ew", padx=(8, 0), pady=(5, 0))

        workspace = ttk.Panedwindow(container, orient="horizontal")
        workspace.grid(row=2, column=0, sticky="nsew", pady=(0, 14))
        sidebar = ttk.Frame(workspace, style="Panel.TFrame", padding=10, width=220)
        conversation_panel = ttk.Frame(workspace, style="Panel.TFrame", padding=12)
        conversation_panel.columnconfigure(0, weight=1)
        conversation_panel.rowconfigure(1, weight=1)
        workspace.add(sidebar, weight=0)
        workspace.add(conversation_panel, weight=1)

        ttk.Label(sidebar, text="CONVERSATIONS", style="FieldLabel.TLabel").pack(
            anchor="w",
            padx=4,
            pady=(2, 8),
        )
        self.sidebar_tabs = ttk.Notebook(sidebar)
        self.sidebar_tabs.pack(fill="both", expand=True)
        self.chat_tab = ttk.Frame(self.sidebar_tabs, style="Panel.TFrame", padding=6)
        self.groups_tab = ttk.Frame(self.sidebar_tabs, style="Panel.TFrame", padding=6)
        self.sidebar_tabs.add(self.chat_tab, text="Chat")
        self.sidebar_tabs.add(self.groups_tab, text="Groups")
        self._build_chat_tab()
        self._build_groups_tab()
        self.sidebar_tabs.bind("<<NotebookTabChanged>>", self._on_sidebar_tab_changed)

        self.conversation_title = ttk.Label(
            conversation_panel,
            text="System",
            style="PanelTitle.TLabel",
        )
        self.conversation_title.grid(row=0, column=0, sticky="w", pady=(0, 10))
        transcript_panel = ttk.Frame(conversation_panel, style="Panel.TFrame")
        transcript_panel.grid(row=1, column=0, sticky="nsew")
        transcript_panel.columnconfigure(0, weight=1)
        transcript_panel.rowconfigure(0, weight=1)
        self.transcript = tk.Text(
            transcript_panel,
            background=COLORS["field"],
            foreground=COLORS["text"],
            insertbackground=COLORS["text"],
            selectbackground=COLORS["accent"],
            font=("Segoe UI", 10),
            wrap="word",
            padx=14,
            pady=13,
            spacing1=3,
            spacing3=8,
            borderwidth=0,
            state="disabled",
        )
        self.transcript.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(
            transcript_panel,
            orient="vertical",
            command=self.transcript.yview,
        )
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.transcript.configure(yscrollcommand=scrollbar.set)
        self.transcript.tag_configure("meta", foreground=COLORS["muted"])
        self.transcript.tag_configure("incoming", foreground=COLORS["incoming"])
        self.transcript.tag_configure("outgoing", foreground=COLORS["outgoing"])
        self.transcript.tag_configure("system", foreground=COLORS["text"])
        self.transcript.tag_configure("error", foreground=COLORS["error"])
        composer = ttk.Frame(conversation_panel, style="Panel.TFrame")
        composer.grid(row=2, column=0, sticky="ew", pady=(10, 0))
        composer.columnconfigure(0, weight=1)
        self.message_entry = ttk.Entry(
            composer,
            textvariable=self.message_var,
            style="TEntry",
            state="disabled",
        )
        self.message_entry.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self.message_entry.bind("<Return>", self._send_selected_message)
        self.send_button = ttk.Button(
            composer,
            text="Send",
            command=self._send_selected_message,
            style="Secondary.TButton",
            state="disabled",
        )
        self.send_button.grid(row=0, column=1, sticky="ew")
        self.file_button = ttk.Button(
            composer,
            text="Send file",
            command=self.choose_file,
            style="Secondary.TButton",
            state="disabled",
        )
        self.file_button.grid(row=0, column=2, sticky="ew", padx=(8, 0))
        footer = ttk.Frame(container, style="App.TFrame")
        footer.grid(row=3, column=0, sticky="ew", pady=(2, 0))
        self.status_label = ttk.Label(
            footer,
            textvariable=self.status_var,
            style="Status.TLabel",
        )
        self.status_label.pack(side="left")
        ttk.Label(
            footer,
            text="Messages are relayed through the ClassChat server",
            style="Subtitle.TLabel",
        ).pack(side="right")
        self._refresh_conversation_lists()
        self._render_conversation()
        self._record_message(
            "chat",
            "System",
            "system",
            "Welcome",
            "System messages and server notifications appear here.",
        )

    def _build_chat_tab(self):
        self.chat_tab.columnconfigure(0, weight=1)
        self.chat_tab.rowconfigure(0, weight=1)
        frame = ttk.Frame(self.chat_tab, style="Panel.TFrame")
        frame.grid(row=0, column=0, sticky="nsew")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        self.chat_list = tk.Listbox(
            frame,
            background=COLORS["panel"],
            foreground=COLORS["text"],
            selectbackground=COLORS["accent"],
            selectforeground="#ffffff",
            highlightthickness=0,
            borderwidth=0,
            activestyle="none",
            font=("Segoe UI", 10),
        )
        self.chat_list.grid(row=0, column=0, sticky="nsew")
        chat_scrollbar = ttk.Scrollbar(frame, orient="vertical", command=self.chat_list.yview)
        chat_scrollbar.grid(row=0, column=1, sticky="ns")
        self.chat_list.configure(yscrollcommand=chat_scrollbar.set)
        self.chat_list.bind("<<ListboxSelect>>", lambda event: self._select_conversation("chat"))
        self.new_chat_entry = ttk.Entry(
            self.chat_tab,
            textvariable=self.new_chat_var,
            style="TEntry",
            state="disabled",
        )
        self.new_chat_entry.grid(row=1, column=0, sticky="ew", pady=(8, 5))
        chat_actions = ttk.Frame(self.chat_tab, style="Panel.TFrame")
        chat_actions.grid(row=2, column=0, sticky="ew")
        chat_actions.columnconfigure(0, weight=1)
        chat_actions.columnconfigure(1, weight=1)
        self.new_chat_button = ttk.Button(
            chat_actions,
            text="New chat",
            command=self.start_chat,
            style="Secondary.TButton",
            state="disabled",
        )
        self.new_chat_button.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        self.delete_chat_button = ttk.Button(
            chat_actions,
            text="Delete",
            command=self.delete_selected_conversation,
            style="Secondary.TButton",
            state="disabled",
        )
        self.delete_chat_button.grid(row=0, column=1, sticky="ew", padx=(4, 0))

    def _build_groups_tab(self):
        self.groups_tab.columnconfigure(0, weight=1)
        self.groups_tab.rowconfigure(0, weight=1)
        frame = ttk.Frame(self.groups_tab, style="Panel.TFrame")
        frame.grid(row=0, column=0, sticky="nsew")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        self.group_list = tk.Listbox(
            frame,
            background=COLORS["panel"],
            foreground=COLORS["text"],
            selectbackground=COLORS["accent"],
            selectforeground="#ffffff",
            highlightthickness=0,
            borderwidth=0,
            activestyle="none",
            font=("Segoe UI", 10),
        )
        self.group_list.grid(row=0, column=0, sticky="nsew")
        group_scrollbar = ttk.Scrollbar(
            frame,
            orient="vertical",
            command=self.group_list.yview,
        )
        group_scrollbar.grid(row=0, column=1, sticky="ns")
        self.group_list.configure(yscrollcommand=group_scrollbar.set)
        self.group_list.bind(
            "<<ListboxSelect>>",
            lambda event: self._select_conversation("group"),
        )
        self.group_entry = ttk.Entry(
            self.groups_tab,
            textvariable=self.group_var,
            style="TEntry",
            state="disabled",
        )
        self.group_entry.grid(row=1, column=0, sticky="ew", pady=(8, 6))
        self.create_group_button = ttk.Button(
            self.groups_tab,
            text="Create group",
            command=self.create_group,
            style="Secondary.TButton",
            state="disabled",
        )
        self.create_group_button.grid(row=2, column=0, sticky="ew", pady=(0, 5))
        self.join_group_button = ttk.Button(
            self.groups_tab,
            text="Join group",
            command=self.join_group,
            style="Secondary.TButton",
            state="disabled",
        )
        self.join_group_button.grid(row=3, column=0, sticky="ew")
        self.leave_group_button = ttk.Button(
            self.groups_tab,
            text="Leave group",
            command=self.delete_selected_conversation,
            style="Secondary.TButton",
            state="disabled",
        )
        self.leave_group_button.grid(row=4, column=0, sticky="ew", pady=(6, 0))
        self.view_members_button = ttk.Button(
            self.groups_tab,
            text="View members",
            command=self.view_group_members,
            style="Secondary.TButton",
            state="disabled",
        )
        self.view_members_button.grid(row=5, column=0, sticky="ew", pady=(6, 0))

    def _refresh_conversation_lists(self):
        for kind, widget, collection_name in (
            ("chat", self.chat_list, "chats"),
            ("group", self.group_list, "groups"),
        ):
            widget.delete(0, "end")
            conversations = self.conversation_lists[collection_name]
            for conversation in conversations:
                display_name = conversation["name"]
                if (
                    kind == "chat"
                    and display_name.casefold() != "system"
                    and self.presence_ready
                ):
                    status = (
                        "Active"
                        if display_name.casefold() in self.online_users
                        else "Offline"
                    )
                    display_name = f"{display_name} ({status})"
                widget.insert("end", display_name)
            selected_key = self.selected_by_kind[kind]
            selected_index = next(
                (
                    index
                    for index, conversation in enumerate(conversations)
                    if conversation["key"] == selected_key
                ),
                None,
            )
            if selected_index is not None:
                widget.selection_set(selected_index)

    def _on_sidebar_tab_changed(self, event=None):
        selected_index = self.sidebar_tabs.index("current")
        self.active_sidebar = "chat" if selected_index == 0 else "group"
        selected_key = self.selected_by_kind[self.active_sidebar]
        collection_name = "chats" if self.active_sidebar == "chat" else "groups"
        conversation = next(
            (
                item
                for item in self.conversation_lists[collection_name]
                if item["key"] == selected_key
            ),
            None,
        )
        if conversation is not None:
            self.selected_conversation = (self.active_sidebar, conversation["name"])
            self._render_conversation()
        else:
            self.selected_conversation = ("group", "")
            self._render_conversation()
        self._update_composer_state()

    def _select_conversation(self, kind):
        widget = self.chat_list if kind == "chat" else self.group_list
        selection = widget.curselection()
        if not selection:
            return
        collection_name = "chats" if kind == "chat" else "groups"
        conversation = self.conversation_lists[collection_name][selection[0]]
        self.selected_by_kind[kind] = conversation["key"]
        self.selected_conversation = (kind, conversation["name"])
        if kind == "chat":
            self.recipient_var.set(conversation["name"])
        else:
            self.group_var.set(conversation["name"])
        self._render_conversation()
        self._update_composer_state()

    def _conversation_key(self, kind, name):
        if kind == "system" or (
            kind == "chat" and isinstance(name, str) and name.casefold() == "system"
        ):
            return "system"
        prefix = "chat" if kind == "chat" else "group"
        return f"{prefix}:{name.casefold()}"

    def _ensure_conversation(self, kind, name):
        if kind == "system" or (
            kind == "chat" and isinstance(name, str) and name.casefold() == "system"
        ):
            return "system"
        key = self._conversation_key(kind, name)
        collection_name = "chats" if kind == "chat" else "groups"
        conversations = self.conversation_lists[collection_name]
        if not any(conversation["key"] == key for conversation in conversations):
            conversations.append({"key": key, "name": name})
            self._refresh_conversation_lists()
        self.conversation_messages.setdefault(key, [])
        return key

    def _record_message(
        self,
        kind,
        name,
        tag,
        label,
        text,
        timestamp=None,
        attachment=None,
        message_id=None,
        persist=True,
    ):
        is_system_event = kind == "system" or (
            kind == "chat"
            and isinstance(name, str)
            and name.casefold() == "system"
        )
        if is_system_event and message_id is None:
            message_id = uuid.uuid4().hex
        key = self._ensure_conversation(kind, name)
        if message_id is not None and any(
            entry.get("message_id") == message_id
            for entry in self.conversation_messages.get(key, [])
        ):
            return
        entry = {
            "tag": tag,
            "label": label,
            "text": str(text),
            "timestamp": timestamp or datetime.now().isoformat(timespec="seconds"),
        }
        if attachment is not None:
            entry["attachment"] = attachment
        if message_id is not None:
            entry["message_id"] = message_id
        self.conversation_messages.setdefault(key, []).append(entry)
        if (
            is_system_event
            and persist
            and getattr(self, "connected", False)
        ):
            if self.profile_sync_complete:
                self._queue_outgoing(make_profile_system_message(entry))
            else:
                self.pending_profile_events.append(entry.copy())
        if self.selected_by_kind.get(kind) == key and self.active_sidebar == kind:
            self._render_conversation()

    def _render_conversation(self):
        kind, name = self.selected_conversation
        key = self._conversation_key(kind, name)
        self.conversation_title.configure(text=name or "Groups")
        self.transcript.configure(state="normal")
        for tag in self.attachment_tags:
            self.transcript.tag_delete(tag)
        self.attachment_tags.clear()
        self.transcript.delete("1.0", "end")
        for index, entry in enumerate(self.conversation_messages.get(key, [])):
            try:
                timestamp = self._format_timestamp(entry["timestamp"])
            except (KeyError, TypeError, ValueError):
                timestamp = ""
            self.transcript.insert(
                "end",
                f"{timestamp}  {entry.get('label', '')}\n",
                "meta",
            )
            self.transcript.insert(
                "end",
                f"{entry.get('text', '')}\n\n",
                entry.get("tag", "system"),
            )
            filename = entry.get("attachment")
            kind = attachment_kind(filename) if isinstance(filename, str) else None
            if kind is not None:
                action = "View image" if kind == "image" else "Play video"
                attachment_tag = f"attachment_{index}"
                self.transcript.tag_configure(
                    attachment_tag,
                    foreground=COLORS["accent"],
                    underline=True,
                )
                self.transcript.tag_bind(
                    attachment_tag,
                    "<Button-1>",
                    lambda _event, name=filename: self._open_attachment(name),
                )
                self.transcript.insert(
                    "end",
                    f"{action}: {filename}\n\n",
                    attachment_tag,
                )
                self.attachment_tags.add(attachment_tag)
        self.transcript.see("end")
        self.transcript.configure(state="disabled")
        self._update_composer_state()

    @staticmethod
    def _format_timestamp(value):
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is not None:
            parsed = parsed.astimezone()
        return parsed.strftime("%H:%M")

    def _update_composer_state(self):
        if not hasattr(self, "message_entry"):
            return
        kind, name = self.selected_conversation
        can_send = (
            self.connected
            and self.profile_sync_complete
            and bool(name)
            and not (kind == "chat" and name.casefold() == "system")
        )
        self.message_entry.configure(state="normal" if can_send else "disabled")
        self.send_button.configure(state="normal" if can_send else "disabled")
        can_send_file = can_send and kind == "chat"
        self.file_button.configure(state="normal" if can_send_file else "disabled")
        groups_state = (
            "normal"
            if self.connected and self.profile_sync_complete
            else "disabled"
        )
        if hasattr(self, "group_entry"):
            self.group_entry.configure(state=groups_state)
            self.create_group_button.configure(state=groups_state)
            self.join_group_button.configure(state=groups_state)
            self.new_chat_entry.configure(state=groups_state)
            self.new_chat_button.configure(state=groups_state)
            self.delete_chat_button.configure(
                state=(
                    "normal"
                    if self.history_username is not None
                    and kind == "chat"
                    and name.casefold() != "system"
                    else "disabled"
                )
            )
            self.leave_group_button.configure(
                state=(
                    "normal"
                    if self.connected and kind == "group" and bool(name)
                    else "disabled"
                )
            )
            self.view_members_button.configure(
                state=(
                    "normal"
                    if self.connected and kind == "group" and bool(name)
                    else "disabled"
                )
            )

    def _append_transcript(self, tag, label, text):
        kind, name = self.selected_conversation
        self._record_message(kind, name, tag, label, text)

    def _set_status(self, text, is_error=False):
        self.status_var.set(text)
        self.status_label.configure(
            foreground=COLORS["error"] if is_error else COLORS["muted"]
        )

    def _set_connection_form(self, state):
        for entry in (
            self.host_entry,
            self.port_entry,
            self.username_entry,
            self.password_entry,
        ):
            entry.configure(state=state)
        if self.logging_out:
            button_text = "Logging out..."
        elif self.connecting:
            button_text = "Connecting..."
        elif self.connected:
            button_text = "Connected"
        else:
            button_text = "Connect"
        self.connect_button.configure(
            state="disabled" if state == "disabled" or self.logging_out else "normal",
            text=button_text,
        )
        self.logout_button.configure(
            state="normal" if self.connected and not self.logging_out else "disabled"
        )

    def connect(self):
        if self.connected or self.connecting or self.logging_out:
            return

        host = self.host_var.get().strip()
        username = self.username_var.get().strip()
        password = self.password_var.get()
        if not host:
            self._set_status("Enter a server address.", is_error=True)
            return
        if not username or any(character.isspace() for character in username):
            self._set_status(
                "Enter a username without whitespace.",
                is_error=True,
            )
            return
        if not password:
            self._set_status("Enter a password.", is_error=True)
            return
        try:
            port = int(self.port_var.get())
        except ValueError:
            self._set_status("Port must be a number.", is_error=True)
            return
        if not 1 <= port <= 65535:
            self._set_status("Port must be between 1 and 65535.", is_error=True)
            return

        if (
            self.history_username is not None
            and self.history_username.casefold() != username.casefold()
        ):
            self._reset_active_profile()
            self.username = None
        try:
            legacy_profile = self.history.read_profile(username)
            history_error = None
        except ConversationHistoryError as exc:
            logger.exception("Could not read local history for migration")
            legacy_profile = None
            history_error = str(exc)
        self.connecting = True
        self._set_status(f"Connecting to {host}:{port}...")
        self._set_connection_form("disabled")
        threading.Thread(
            target=self._connect_worker,
            args=(host, port, username, password, legacy_profile, history_error),
            daemon=True,
        ).start()

    def _connect_worker(
        self,
        host,
        port,
        username,
        password,
        legacy_profile=None,
        history_error=None,
    ):
        client_socket = None
        transferred = False
        try:
            client_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            client_socket.settimeout(CONNECTION_TIMEOUT)
            client_socket.connect((host, port))
            client_socket = create_client_ssl_context(self.ca_cert).wrap_socket(
                client_socket,
                server_hostname=host,
            )
            reader = MessageReader(client_socket)
            send_message(
                client_socket,
                make_authentication_message(username, password),
            )
            acknowledgement = reader.receive()
            if acknowledgement is None:
                self.events.put((
                    "connect_error",
                    "Server closed before acknowledging sign-in.",
                ))
                return
            if acknowledgement.get("status") == "error":
                self.events.put((
                    "connect_error",
                    acknowledgement.get("text", "Sign-in was rejected."),
                ))
                return
            if acknowledgement.get("status") != "ack":
                raise ProtocolError("Server did not acknowledge sign-in.")

            client_socket.settimeout(None)
            if self.stopping.is_set():
                return
            self.events.put((
                "connected",
                (
                    client_socket,
                    reader,
                    username,
                    host,
                    port,
                    legacy_profile,
                    history_error,
                ),
            ))
            transferred = True
        except socket.timeout:
            self.events.put((
                "connect_error",
                f"Connection or sign-in timed out after {CONNECTION_TIMEOUT:g} seconds.",
            ))
        except (OSError, ProtocolError) as exc:
            self.events.put(("connect_error", str(exc)))
        finally:
            if client_socket is not None and not transferred:
                client_socket.close()

    def _handle_connected(self, connection):
        (
            client_socket,
            reader,
            username,
            host,
            port,
            legacy_profile,
            history_error,
        ) = connection
        if self.stopping.is_set():
            client_socket.close()
            return

        self.connecting = False
        self.connected = True
        self.client_socket = client_socket
        self.username = username
        self.password_var.set("")
        self.history_username = None
        self.legacy_profile = legacy_profile
        self.legacy_history_error = history_error
        self.profile_sync_complete = False
        self.pending_profile_events = []
        self.online_users = set()
        self.presence_ready = False
        self.conversation_lists = {
            "chats": [{"key": "system", "name": "System"}],
            "groups": [],
        }
        self.conversation_messages = {"system": []}
        self.selected_by_kind = {"chat": "system", "group": None}
        self.selected_conversation = ("chat", "System")
        self.active_sidebar = "chat"
        self.sidebar_tabs.select(self.chat_tab)
        self._refresh_conversation_lists()
        self._set_connection_form("disabled")
        if history_error is None:
            self._set_status(
                f"Connected as {username}; syncing server history..."
            )
        else:
            self._set_status(
                f"Connected as {username}; local history could not be migrated: "
                f"{history_error}",
                is_error=True,
            )
        self._set_chat_controls("disabled")
        self._append_transcript(
            "system",
            "Connected",
            f"Connected to {host}:{port} as {username}.",
        )

        try:
            wake_reader, self.wake_writer = socket.socketpair()
        except OSError as exc:
            client_socket.close()
            self.connected = False
            self.client_socket = None
            self.connecting = False
            self._set_connection_form("normal")
            self._set_chat_controls("disabled")
            self._set_status(f"Could not start network worker: {exc}", is_error=True)
            return

        self.outgoing = queue.Queue()
        threading.Thread(
            target=network_worker,
            args=(
                client_socket,
                reader,
                wake_reader,
                self.outgoing,
                self.events,
                self.stopping,
            ),
            daemon=True,
        ).start()
        self._queue_outgoing(make_profile_sync_message(legacy_profile))
        self._queue_outgoing(make_presence_subscribe_message())

    def _set_chat_controls(self, state):
        self.group_entry.configure(state=state)
        self.create_group_button.configure(state=state)
        self.join_group_button.configure(state=state)
        self._update_composer_state()

    def _queue_outgoing(self, message):
        if self.wake_writer is None:
            self._set_status("The network worker is not ready.", is_error=True)
            return False
        self.outgoing.put(message)
        try:
            self.wake_writer.sendall(b"\0")
        except OSError as exc:
            self._set_status(f"Could not queue message: {exc}", is_error=True)
            return False
        return True

    def _get_group_name(self):
        group_name = self.group_var.get().strip()
        if not group_name or any(character.isspace() for character in group_name):
            self._set_status("Enter a group name without whitespace.", is_error=True)
            return None
        return group_name

    def create_group(self):
        group_name = self._get_group_name()
        if group_name is not None and self._queue_outgoing(
            make_group_create_message(group_name)
        ):
            self._set_status(f"Group creation request sent for {group_name}.")

    def join_group(self):
        group_name = self._get_group_name()
        if group_name is not None and self._queue_outgoing(
            make_group_join_message(group_name)
        ):
            self._set_status(f"Group join request sent for {group_name}.")

    def view_group_members(self):
        kind, group_name = self.selected_conversation
        if not self.connected:
            self._set_status("Connect before checking group members.", is_error=True)
            return
        if kind != "group" or not group_name:
            self._set_status("Select a group to view its members.", is_error=True)
            return
        if self._queue_outgoing(make_group_members_message(group_name)):
            self._set_status(f"Requested members of {group_name}.")

    def start_chat(self):
        if not self.connected or not self.profile_sync_complete:
            self._set_status("Connect before starting a conversation.", is_error=True)
            return
        name = self.new_chat_var.get().strip()
        if not name or any(character.isspace() for character in name):
            self._set_status("Enter a username without whitespace.", is_error=True)
            return
        if name.casefold() == "system":
            self._set_status("System is reserved for server messages.", is_error=True)
            return

        existing = next(
            (
                conversation
                for conversation in self.conversation_lists["chats"]
                if conversation["name"].casefold() == name.casefold()
            ),
            None,
        )
        if existing is not None:
            name = existing["name"]
        else:
            if not self._queue_outgoing(make_contact_add_message(name)):
                return
            key = f"chat:{name.casefold()}"
            self.conversation_lists["chats"].append({"key": key, "name": name})
            self.conversation_messages.setdefault(key, [])

        key = self._conversation_key("chat", name)
        self.selected_by_kind["chat"] = key
        self.selected_conversation = ("chat", name)
        self.recipient_var.set(name)
        self.new_chat_var.set("")
        self.sidebar_tabs.select(self.chat_tab)
        self.active_sidebar = "chat"
        self._refresh_conversation_lists()
        self._render_conversation()

    def delete_selected_conversation(self):
        kind, name = self.selected_conversation
        if not name or (kind == "chat" and name.casefold() == "system"):
            self._set_status("Select a conversation to remove.", is_error=True)
            return
        if not self.profile_sync_complete:
            self._set_status("Wait for server history to finish syncing.", is_error=True)
            return
        request = (
            make_conversation_delete_message(name)
            if kind == "chat"
            else make_group_leave_message(name)
        )
        if not self._queue_outgoing(request):
            return
        self._set_status(
            f"Removing conversation with {name}..."
            if kind == "chat"
            else f"Leaving group {name}..."
        )

    def _remove_conversation_from_ui(self, kind, name, notice):
        key = self._conversation_key(kind, name)
        collection_name = "chats" if kind == "chat" else "groups"
        self.conversation_lists[collection_name] = [
            item
            for item in self.conversation_lists[collection_name]
            if item["key"] != key
        ]
        self.conversation_messages.pop(key, None)
        if kind == "chat":
            self.selected_by_kind["chat"] = "system"
            self.recipient_var.set("")
        else:
            self.selected_by_kind["group"] = None
            self.group_var.set("")

        if self.active_sidebar == kind:
            if kind == "chat":
                self.selected_conversation = ("chat", "System")
            else:
                self.selected_conversation = ("group", "")
        self._refresh_conversation_lists()
        self._render_conversation()
        self._record_message("chat", "System", "system", notice[0], notice[1])

    def _handle_message(self, message):
        status = message.get("status")
        if status == "profile_snapshot":
            self._handle_profile_snapshot(message)
            return
        if status == "presence_snapshot":
            users = message.get("users")
            if not isinstance(users, list) or any(
                not isinstance(user, str) or not user.strip()
                for user in users
            ):
                self._set_status("Received invalid user-presence data.", is_error=True)
                return
            current_user = (
                self.username.casefold()
                if isinstance(self.username, str)
                else None
            )
            self.online_users = {
                user.casefold()
                for user in users
                if user.casefold() != current_user
            }
            self.presence_ready = True
            self._refresh_conversation_lists()
            return
        if status == "presence_update":
            username = message.get("username")
            online = message.get("online")
            if (
                not isinstance(username, str)
                or not username.strip()
                or not isinstance(online, bool)
            ):
                self._set_status("Received invalid user-presence data.", is_error=True)
                return
            user_key = username.casefold()
            if (
                not isinstance(self.username, str)
                or user_key != self.username.casefold()
            ):
                if online:
                    self.online_users.add(user_key)
                else:
                    self.online_users.discard(user_key)
                self._refresh_conversation_lists()
            return
        if status == "ack":
            text = message.get("text", "")
            if message.get("group_deleted"):
                group_name = message.get("group", "Unknown group")
                self._record_message(
                    "chat",
                    "System",
                    "system",
                    "Group deleted",
                    f"Group {group_name} was deleted because no members remain.",
                )
            for prefix, action in (
                ("Created group '", "created"),
                ("Joined group '", "joined"),
                ("Restored group '", "restored"),
            ):
                if text.startswith(prefix) and "'" in text[len(prefix):]:
                    group_name = text[len(prefix):].split("'", 1)[0]
                    key = self._ensure_conversation("group", group_name)
                    self.selected_by_kind["group"] = key
                    if self.active_sidebar == "group":
                        self.selected_conversation = ("group", group_name)
                        self._refresh_conversation_lists()
                        self._render_conversation()
                    self._record_message(
                        "chat",
                        "System",
                        "system",
                        "Group",
                        f"You {action} group {group_name}.",
                    )
                    self._set_status(f"You {action} group {group_name}.")
                    break
            if text.startswith("Left group '"):
                group_name = text[len("Left group '"):].split("'", 1)[0]
                self._remove_conversation_from_ui(
                    "group",
                    group_name,
                    ("Group left", f"Left group {group_name}."),
                )
                self._set_status(f"Left group {group_name}.")
            if text.startswith("Message saved for "):
                receiver = text[len("Message saved for "):].split(";", 1)[0]
                self._record_message(
                    "chat",
                    "System",
                    "system",
                    "Offline message",
                    f"Your message to {receiver} is queued until they reconnect.",
                )
            return
        if status == "conversation_deleted":
            name = message.get("name")
            if not isinstance(name, str) or not name:
                self._set_status(
                    "Received invalid conversation deletion data.",
                    is_error=True,
                )
                return
            self._remove_conversation_from_ui(
                "chat",
                name,
                (
                    "Conversation deleted",
                    f"Deleted the server conversation with {name}.",
                ),
            )
            self._set_status(f"Deleted conversation with {name}.")
            return
        if status in {"contact_added", "profile_system_saved"}:
            return
        if status == "group_members":
            group_name = message.get("group")
            members = message.get("members")
            if (
                not isinstance(group_name, str)
                or not isinstance(members, list)
                or any(not isinstance(member, str) or not member for member in members)
            ):
                self._set_status("Received invalid group member data.", is_error=True)
                return
            member_text = (
                "Other members: " + ", ".join(members)
                if members
                else "There are no other members in this group."
            )
            self._record_message(
                "group",
                group_name,
                "system",
                "Group members",
                member_text,
                message.get("timestamp"),
            )
            self._set_status(f"Displayed members of {group_name}.")
            return
        if status == "message":
            sender = message.get("sender", "Unknown sender")
            label = sender + (" (offline message)" if message.get("offline") else "")
            message_id = message.get("message_id")
            message_options = (
                {"message_id": message_id}
                if isinstance(message_id, str)
                else {}
            )
            self._record_message(
                "chat",
                sender,
                "incoming",
                label,
                message.get("text", ""),
                message.get("timestamp"),
                **message_options,
            )
        elif status == "group_message":
            sender = message.get("sender", "Unknown sender")
            group_name = message.get("group", "Unknown group")
            sender_is_self = (
                isinstance(sender, str)
                and isinstance(self.username, str)
                and sender.casefold() == self.username.casefold()
            )
            message_id = message.get("message_id")
            message_options = (
                {"message_id": message_id}
                if message_id is not None
                else {}
            )
            self._record_message(
                "group",
                group_name,
                "outgoing" if sender_is_self else "incoming",
                f"{group_name} / {sender}"
                + (" (offline message)" if message.get("offline") else ""),
                message.get("text", ""),
                message.get("timestamp"),
                **message_options,
            )
        elif status == "error":
            text = message.get("text", "Unknown server error")
            self._record_message(
                "chat",
                "System",
                "error",
                "Server error",
                text,
                persist=False,
            )
            self._set_status(text, is_error=True)
        else:
            self._record_message("chat", "System", "system", "Server", str(message))

    def _handle_profile_snapshot(self, message):
        chats = message.get("chats")
        groups = message.get("groups")
        messages = message.get("messages")
        imported = message.get("legacy_imported")
        import_error = message.get("legacy_import_error")
        if (
            not isinstance(chats, list)
            or not isinstance(groups, list)
            or not isinstance(messages, dict)
            or imported not in (True, False)
            or (
                import_error is not None
                and not isinstance(import_error, str)
            )
        ):
            self._set_status("Received invalid server conversation history.", is_error=True)
            return

        chat_list = [{"key": "system", "name": "System"}]
        group_list = []
        valid_keys = {"system"}
        for collection, expected_prefix, destination in (
            (chats, "chat:", chat_list),
            (groups, "group:", group_list),
        ):
            for item in collection:
                if (
                    not isinstance(item, dict)
                    or not isinstance(item.get("name"), str)
                    or not item["name"].strip()
                    or any(character.isspace() for character in item["name"])
                ):
                    self._set_status(
                        "Received invalid server conversation history.",
                        is_error=True,
                    )
                    return
                name = item["name"]
                expected_key = expected_prefix + name.casefold()
                if item.get("key") != expected_key:
                    self._set_status(
                        "Received invalid server conversation history.",
                        is_error=True,
                    )
                    return
                if expected_prefix == "chat:" and name.casefold() == "system":
                    continue
                destination.append({"key": expected_key, "name": name})
                valid_keys.add(expected_key)

        loaded_messages = {"system": []}
        for key, entries in messages.items():
            if (
                not isinstance(key, str)
                or key not in valid_keys
                or not isinstance(entries, list)
                or any(
                    not isinstance(entry, dict)
                    or any(
                        not isinstance(entry.get(field), str)
                        for field in ("tag", "label", "text", "timestamp")
                    )
                    or (
                        "attachment" in entry
                        and (
                            not isinstance(entry["attachment"], str)
                            or not entry["attachment"]
                            or "/" in entry["attachment"]
                            or "\\" in entry["attachment"]
                        )
                    )
                    or (
                        "message_id" in entry
                        and (
                            not isinstance(entry["message_id"], str)
                            or not entry["message_id"]
                        )
                    )
                    for entry in entries
                )
            ):
                self._set_status(
                    "Received invalid server conversation history.",
                    is_error=True,
                )
                return
            loaded_messages[key] = [entry.copy() for entry in entries]

        pending_events = self.pending_profile_events
        self.pending_profile_events = []
        self.conversation_lists = {"chats": chat_list, "groups": group_list}
        self.conversation_messages = loaded_messages
        for entry in pending_events:
            self.conversation_messages["system"].append(entry)

        self.history_username = self.username
        self.profile_sync_complete = True
        self.selected_by_kind = {"chat": "system", "group": None}
        self.selected_conversation = ("chat", "System")
        self.sidebar_tabs.select(self.chat_tab)
        self.active_sidebar = "chat"
        self._refresh_conversation_lists()
        self._render_conversation()
        self._set_chat_controls("normal")

        for entry in pending_events:
            self._queue_outgoing(make_profile_system_message(entry))
        for group in group_list:
            self._queue_outgoing(make_group_restore_message(group["name"]))

        if imported and self.legacy_profile is not None:
            try:
                self.history.remove_profile(self.username)
            except ConversationHistoryError as exc:
                logger.exception("Could not remove migrated local history")
                self._set_status(
                    f"History is on the server, but the local copy remains: {exc}",
                    is_error=True,
                )
                return
            self.legacy_profile = None

        if isinstance(import_error, str) and import_error:
            self._set_status(
                f"Signed in, but local history was not imported: {import_error}",
                is_error=True,
            )
        elif self.legacy_history_error:
            self._set_status(
                f"Signed in; local history could not be migrated: "
                f"{self.legacy_history_error}",
                is_error=True,
            )
        else:
            self._set_status(f"Signed in as {self.username}.")
        self.legacy_history_error = None

    def _handle_file_event(self, event, payload):
        if event == "file_received":
            filename = Path(payload["path"]).name
            kind = attachment_kind(filename)
            attachment = filename if kind is not None else None
            text = (
                f"Received {filename} from {payload['sender']} "
                f"({payload['size']} bytes). Saved in Downloads."
            )
            self._record_message(
                "chat",
                payload["sender"],
                "system",
                "File received",
                text,
                attachment=attachment,
            )
            self._set_status(f"Downloaded {filename}.")
        elif event == "file_aborted":
            text = (
                f"{payload['filename']} from {payload['sender']} was canceled: "
                f"{payload['reason']}"
            )
            self._record_message(
                "chat",
                payload["sender"],
                "error",
                "File transfer canceled",
                text,
            )
            self._set_status(text, is_error=True)
        elif event == "file_send_result":
            text = (
                f"Sent {payload['filename']} to {payload['receiver']} "
                f"({payload['size']} bytes)."
            )
            self._record_message(
                "chat",
                payload["receiver"],
                "system",
                "File transfer",
                text,
            )
            self._set_status(text)
        else:
            self._record_message(
                "chat",
                "System",
                "error",
                "File transfer error",
                payload,
            )
            self._set_status(payload, is_error=True)

    def _open_attachment(self, filename):
        kind = attachment_kind(filename)
        if kind is None:
            self._set_status("This file type cannot be opened here.", is_error=True)
            return
        try:
            safe_name = validate_file_name(filename)
            download_directory = DEFAULT_DOWNLOAD_DIRECTORY.resolve()
            path = (download_directory / safe_name).resolve()
            if path.parent != download_directory or not path.is_file():
                raise FileTransferError(
                    f"Downloaded file '{safe_name}' is no longer available."
                )
        except FileTransferError as exc:
            self._set_status(str(exc), is_error=True)
            return
        except OSError as exc:
            detail = exc.strerror or "I/O error"
            logger.error("Could not access received file %s: %s", filename, detail)
            self._set_status(
                f"Could not access downloaded file '{filename}'.",
                is_error=True,
            )
            return

        if kind == "image":
            self._show_image(path, safe_name)
        else:
            self._play_video(path, safe_name)

    def _show_image(self, path, filename):
        try:
            preview = prepare_image_preview(path)
        except FileTransferError as exc:
            logger.warning("Could not preview received image %s: %s", filename, exc)
            self._set_status(str(exc), is_error=True)
            return

        try:
            window = tk.Toplevel(self.root)
            window.title(f"Image: {filename}")
            window.configure(background=COLORS["background"])
            photo = ImageTk.PhotoImage(preview, master=window)
            image_label = ttk.Label(window, image=photo)
            image_label.image = photo
            image_label.pack(padx=12, pady=12)
        except tk.TclError:
            logger.exception("Could not display received image %s", filename)
            self._set_status(f"Could not display image '{filename}'.", is_error=True)

    def _play_video(self, path, filename):
        try:
            open_video_with_default_player(path)
        except OSError as exc:
            detail = exc.strerror or "I/O error"
            logger.error("Could not open received video %s: %s", filename, detail)
            self._set_status(
                f"Could not open video '{filename}' in the default media player.",
                is_error=True,
            )
        else:
            self._set_status(f"Opened video '{filename}' in the default media player.")

    def _handle_disconnected(self, reason):
        was_logging_out = self.logging_out
        self.connected = False
        self.client_socket = None
        self.connecting = False
        self.online_users = set()
        self.presence_ready = False
        self._refresh_conversation_lists()
        if self.wake_writer is not None:
            self.wake_writer.close()
            self.wake_writer = None
        if was_logging_out:
            self._reset_logged_out_session()
            self._set_status("Logged out.")
            return
        self._set_connection_form("normal")
        self._set_chat_controls("disabled")
        self._record_message("chat", "System", "error", "Disconnected", reason)
        self._set_status(reason, is_error=True)

    def logout(self):
        if not self.connected or self.logging_out:
            return
        self.logging_out = True
        self._set_connection_form("disabled")
        self._set_chat_controls("disabled")
        self._record_message(
            "chat",
            "System",
            "system",
            "Logged out",
            f"Disconnected from the server as {self.username}.",
        )
        self._set_status("Logging out...")
        if self.client_socket is not None:
            try:
                self.client_socket.shutdown(socket.SHUT_RDWR)
            except OSError as exc:
                logger.debug("Socket was already closing during logout: %s", exc)

    def _reset_logged_out_session(self):
        self.logging_out = False
        self.username = ""
        self.password_var.set("")
        self._reset_active_profile()
        self.username_var.set("")
        self.outgoing = queue.Queue()
        self._set_chat_controls("disabled")
        self._set_connection_form("normal")

    def _reset_active_profile(self):
        self.history_username = None
        self.legacy_profile = None
        self.legacy_history_error = None
        self.profile_sync_complete = False
        self.pending_profile_events = []
        self.online_users = set()
        self.presence_ready = False
        self.conversation_lists = {
            "chats": [{"key": "system", "name": "System"}],
            "groups": [],
        }
        self.conversation_messages = {"system": []}
        self.selected_by_kind = {"chat": "system", "group": None}
        self.selected_conversation = ("chat", "System")
        self.active_sidebar = "chat"
        self.sidebar_tabs.select(self.chat_tab)
        self.recipient_var.set("")
        self.group_var.set("")
        self.message_var.set("")
        self.new_chat_var.set("")
        self._refresh_conversation_lists()
        self._render_conversation()

    def _poll_events(self):
        while True:
            try:
                event, payload = self.events.get_nowait()
            except queue.Empty:
                break

            if event == "connected":
                self._handle_connected(payload)
            elif event == "connect_error":
                self.connecting = False
                self._set_connection_form("normal")
                self._record_message(
                    "chat",
                    "System",
                    "error",
                    "Connection error",
                    payload,
                )
                self._set_status(payload, is_error=True)
            elif event == "message":
                self._handle_message(payload)
            elif event in {
                "file_received",
                "file_aborted",
                "file_send_result",
                "file_send_error",
                "file_error",
            }:
                self._handle_file_event(
                    "file_error" if event in {"file_send_error", "file_error"} else event,
                    payload,
                )
            elif event == "disconnected":
                self._handle_disconnected(payload)

        if not self.stopping.is_set():
            self.root.after(POLL_INTERVAL_MS, self._poll_events)

    def _send_selected_message(self, event=None):
        if self.selected_conversation[0] == "group":
            return self.send_group_message(event)
        return self.send_message(event)

    def send_message(self, event=None):
        if not self.connected:
            return "break"
        kind, selected_name = self.selected_conversation
        if kind != "chat" or selected_name.casefold() == "system":
            self._set_status("Select a user conversation before sending.", is_error=True)
            return "break"
        recipient = selected_name.strip()
        text = self.message_var.get().strip()
        if not recipient or any(character.isspace() for character in recipient):
            self._set_status(
                "Enter a recipient username without whitespace.",
                is_error=True,
            )
            return "break"
        if not text:
            self._set_status("Enter a message to send.", is_error=True)
            return "break"

        message_id = uuid.uuid4().hex
        if not self._queue_outgoing(
            make_direct_message(self.username, recipient, text, message_id)
        ):
            return "break"

        self._record_message(
            "chat",
            recipient,
            "outgoing",
            f"You -> {recipient}",
            text,
            message_id=message_id,
        )
        self.message_var.set("")
        self.message_entry.focus_set()
        return "break"

    def send_group_message(self, event=None):
        if not self.connected:
            return "break"
        kind, selected_name = self.selected_conversation
        if kind != "group":
            self._set_status("Select a group conversation before sending.", is_error=True)
            return "break"
        group_name = selected_name.strip()
        text = self.message_var.get().strip()
        if not group_name or any(character.isspace() for character in group_name):
            self._set_status("Enter a group name without whitespace.", is_error=True)
            return "break"
        if not text:
            self._set_status("Enter a message to send.", is_error=True)
            return "break"
        if not self._queue_outgoing(
            make_group_message(self.username, group_name, text)
        ):
            return "break"

        self.message_var.set("")
        self.message_entry.focus_set()
        return "break"

    def choose_file(self):
        if not self.connected:
            return
        kind, selected_name = self.selected_conversation
        if kind != "chat" or selected_name.casefold() == "system":
            self._set_status("Select a user conversation before sending a file.", is_error=True)
            return
        recipient = selected_name.strip()
        if not recipient or any(character.isspace() for character in recipient):
            self._set_status(
                "Enter a recipient username without whitespace.",
                is_error=True,
            )
            return
        selected_path = filedialog.askopenfilename(title="Select a file to send")
        if not selected_path:
            return
        path = Path(selected_path)
        request = FileSendRequest(path, self.username, recipient)
        if self._queue_outgoing(request):
            self._set_status(f"Preparing to send {path.name} to {recipient}.")

    def close(self):
        self.stopping.set()
        if self.wake_writer is not None:
            try:
                self.wake_writer.sendall(b"\0")
            except OSError:
                logger.debug("Network worker wake-up socket is already closed")
            self.wake_writer.close()
        self.root.destroy()


def main():
    parser = argparse.ArgumentParser(description="ClassChat graphical client")
    parser.add_argument(
        "--ca-cert",
        help="CA or self-signed server certificate used to verify the server",
    )
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    root = tk.Tk()
    ClassChatGUI(root, args.ca_cert)
    root.mainloop()


if __name__ == "__main__":
    main()

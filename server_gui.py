import logging
import queue
import ssl
import threading
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import ttk

import server
from group_message_store import GroupMessageStoreError
from registered_user_store import RegisteredUserStoreError
from user_profile_store import UserProfileStoreError


PROJECT_DIRECTORY = Path(__file__).resolve().parent
SNAPSHOT_INTERVAL_SECONDS = 2


class DashboardLogHandler(logging.Handler):
    def __init__(self, events):
        super().__init__()
        self.events = events
        self.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)s %(name)s: %(message)s",
                datefmt="%H:%M:%S",
            )
        )

    def emit(self, record):
        self.events.put((
            "server_log",
            self.format(record),
            record.created,
            getattr(record, "admin_event", None),
            getattr(record, "username", None),
            getattr(record, "client_address", None),
        ))


def build_history_rows(profiles, group_messages):
    rows = []
    seen_direct = set()
    seen_groups = set()

    for owner, profile in profiles.items():
        contacts = {
            f"chat:{item['name'].casefold()}": item["name"]
            for item in profile["chats"]
        }
        for conversation_key, messages in profile["messages"].items():
            if conversation_key == "system":
                for message in messages:
                    rows.append({
                        "timestamp": message["timestamp"],
                        "kind": "System",
                        "conversation": "System",
                        "sender": owner,
                        "recipient": "",
                        "text": message["text"],
                    })
                continue
            if not conversation_key.startswith("chat:"):
                continue

            other_key = conversation_key[5:]
            other_name = contacts.get(conversation_key, other_key)
            for message in messages:
                if message.get("tag") == "outgoing":
                    sender = owner
                    recipient = other_name
                elif message.get("tag") == "incoming":
                    sender = message["label"]
                    recipient = owner
                else:
                    sender = message.get("label") or owner
                    recipient = other_name

                message_id = message.get("message_id")
                if message_id:
                    dedupe_key = ("id", message_id)
                else:
                    dedupe_key = (
                        "content",
                        sender.casefold(),
                        recipient.casefold(),
                        message["timestamp"],
                        message["text"],
                    )
                if dedupe_key in seen_direct:
                    continue
                seen_direct.add(dedupe_key)

                text = message["text"]
                attachment = message.get("attachment")
                if attachment:
                    text = f"{text} [file: {attachment}]"
                rows.append({
                    "timestamp": message["timestamp"],
                    "kind": "Direct",
                    "conversation": f"{sender} / {recipient}",
                    "sender": sender,
                    "recipient": recipient,
                    "text": text,
                })

    for message in group_messages:
        message_id = message["message_id"]
        if message_id in seen_groups:
            continue
        seen_groups.add(message_id)
        rows.append({
            "timestamp": message["timestamp"],
            "kind": "Group",
            "conversation": message["group"],
            "sender": message["sender"],
            "recipient": "",
            "text": message["text"],
        })

    return sorted(rows, key=lambda row: row["timestamp"])


def collect_dashboard_snapshot():
    registered_users = server.REGISTERED_USER_STORE.all_users()
    profiles = server.USER_PROFILE_STORE.all_profiles()
    group_messages = server.GROUP_MESSAGE_STORE.all_messages()
    with server.clients_lock:
        active_users = {
            username_key: session.username
            for username_key, session in server.active_clients.items()
        }

    users = [
        {
            "username": active_users.get(username, username),
            "status": "Active" if username in active_users else "Offline",
        }
        for username in registered_users
    ]
    history = build_history_rows(profiles, group_messages)
    return users, history


class ServerAdminGUI:
    def __init__(self, root):
        self.root = root
        self.root.title("ClassChat Server")
        self.root.geometry("1180x760")
        self.events = queue.Queue()
        self.server_stop = threading.Event()
        self.monitor_stop = threading.Event()
        self.data_lock = threading.Lock()
        self.server_thread = None
        self.last_snapshot_error = None
        self.last_user_rows = None
        self.last_history_rows = None

        self.previous_logger_level = server.logger.level
        self.log_handler = DashboardLogHandler(self.events)
        server.logger.setLevel(logging.DEBUG)
        server.logger.addHandler(self.log_handler)

        self.host_var = tk.StringVar(value=server.HOST)
        self.port_var = tk.StringVar(value=str(server.PORT))
        self.cert_var = tk.StringVar(
            value=str(PROJECT_DIRECTORY / "certs" / "server.crt")
        )
        self.key_var = tk.StringVar(
            value=str(PROJECT_DIRECTORY / "certs" / "server.key")
        )
        self.data_var = tk.StringVar(value=str(PROJECT_DIRECTORY / "data"))
        self.status_var = tk.StringVar(value="Stopped")

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._close)
        self.monitor_thread = threading.Thread(
            target=self._snapshot_worker,
            name="server-dashboard-snapshot",
            daemon=True,
        )
        self.monitor_thread.start()
        self.root.after(100, self._process_events)

    def _build_ui(self):
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(1, weight=1)
        settings = ttk.LabelFrame(self.root, text="Server")
        settings.grid(row=0, column=0, sticky="ew", padx=8, pady=8)
        for column in (1, 3, 5, 7):
            settings.columnconfigure(column, weight=1)

        fields = (
            ("Host", self.host_var),
            ("Port", self.port_var),
            ("Certificate", self.cert_var),
            ("Private key", self.key_var),
            ("Data directory", self.data_var),
        )
        self.settings_entries = []
        for index, (label, variable) in enumerate(fields):
            row, pair = divmod(index, 3)
            label_column = pair * 2
            ttk.Label(settings, text=label).grid(
                row=row,
                column=label_column,
                sticky="w",
                padx=(6, 3),
                pady=4,
            )
            entry = ttk.Entry(settings, textvariable=variable)
            entry.grid(
                row=row,
                column=label_column + 1,
                sticky="ew",
                padx=(0, 8),
                pady=4,
            )
            self.settings_entries.append(entry)

        controls = ttk.Frame(settings)
        controls.grid(row=2, column=0, columnspan=6, sticky="ew", padx=6, pady=5)
        self.start_button = ttk.Button(
            controls,
            text="Start server",
            command=self.start_server,
        )
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(
            controls,
            text="Stop server",
            command=self.stop_server,
            state="disabled",
        )
        self.stop_button.pack(side="left", padx=6)
        ttk.Label(controls, textvariable=self.status_var).pack(
            side="left",
            padx=8,
        )

        self.tabs = ttk.Notebook(self.root)
        self.tabs.grid(row=1, column=0, sticky="nsew", padx=8, pady=(0, 8))
        self.log_tab = ttk.Frame(self.tabs)
        self.users_tab = ttk.Frame(self.tabs)
        self.activity_tab = ttk.Frame(self.tabs)
        self.history_tab = ttk.Frame(self.tabs)
        self.tabs.add(self.log_tab, text="Server log")
        self.tabs.add(self.users_tab, text="Users")
        self.tabs.add(self.activity_tab, text="Connection activity")
        self.tabs.add(self.history_tab, text="Chat history")

        self.log_tab.rowconfigure(0, weight=1)
        self.log_tab.columnconfigure(0, weight=1)
        self.log_text = tk.Text(self.log_tab, wrap="word", state="disabled")
        self.log_text.grid(row=0, column=0, sticky="nsew")
        log_scrollbar = ttk.Scrollbar(
            self.log_tab,
            orient="vertical",
            command=self.log_text.yview,
        )
        log_scrollbar.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=log_scrollbar.set)

        self.user_tree = self._make_tree(
            self.users_tab,
            (("username", "Username", 240), ("status", "Status", 120)),
        )
        self.activity_tree = self._make_tree(
            self.activity_tab,
            (
                ("time", "Time", 180),
                ("event", "Event", 140),
                ("username", "Username", 200),
                ("address", "Address", 200),
            ),
        )
        self.history_tree = self._make_tree(
            self.history_tab,
            (
                ("timestamp", "Timestamp", 190),
                ("kind", "Type", 90),
                ("conversation", "Conversation", 210),
                ("sender", "Sender", 150),
                ("recipient", "Recipient", 150),
                ("text", "Message / event", 520),
            ),
        )

    @staticmethod
    def _make_tree(parent, columns):
        parent.rowconfigure(0, weight=1)
        parent.columnconfigure(0, weight=1)
        identifiers = tuple(column[0] for column in columns)
        tree = ttk.Treeview(
            parent,
            columns=identifiers,
            show="headings",
        )
        for identifier, heading, width in columns:
            tree.heading(identifier, text=heading)
            tree.column(identifier, width=width, minwidth=80, stretch=True)
        tree.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(
            parent,
            orient="vertical",
            command=tree.yview,
        )
        scrollbar.grid(row=0, column=1, sticky="ns")
        horizontal_scrollbar = ttk.Scrollbar(
            parent,
            orient="horizontal",
            command=tree.xview,
        )
        horizontal_scrollbar.grid(row=1, column=0, sticky="ew")
        tree.configure(
            yscrollcommand=scrollbar.set,
            xscrollcommand=horizontal_scrollbar.set,
        )
        return tree

    def start_server(self):
        if self.server_thread is not None and self.server_thread.is_alive():
            return
        host = self.host_var.get().strip()
        data_directory_value = self.data_var.get().strip()
        if not host or not data_directory_value:
            self._append_log("ERROR: Host and data directory are required.")
            return
        try:
            data_directory = Path(data_directory_value).expanduser()
            port = int(self.port_var.get())
            if not 1 <= port <= 65535:
                raise ValueError("Port must be between 1 and 65535.")
            tls_context = server.create_server_ssl_context(
                self.cert_var.get().strip(),
                self.key_var.get().strip(),
            )
            with self.data_lock:
                server.configure_data_directory(data_directory)
        except (OSError, ssl.SSLError, ValueError) as exc:
            self._append_log(f"ERROR: {exc}")
            self.status_var.set("Start failed")
            return

        self.server_stop = threading.Event()
        self.status_var.set("Starting...")
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.server_thread = threading.Thread(
            target=self._run_server,
            args=(host, port, tls_context),
            name="classchat-server",
            daemon=True,
        )
        self._set_settings_state("disabled")
        self.server_thread.start()

    def _run_server(self, host, port, tls_context):
        try:
            server.run_server(
                host,
                port,
                tls_context,
                shutdown_event=self.server_stop,
            )
        except (
            OSError,
            UnicodeError,
            server.GroupStoreError,
            server.GroupMessageStoreError,
            server.OfflineMessageStoreError,
        ) as exc:
            server.logger.exception("Server stopped because of an error")
            self.events.put(("server_failed", str(exc)))
        else:
            self.events.put(("server_exited",))

    def stop_server(self):
        if self.server_thread is not None and self.server_thread.is_alive():
            self.status_var.set("Stopping...")
            self.stop_button.configure(state="disabled")
            self.server_stop.set()

    def _snapshot_worker(self):
        store_errors = (
            RegisteredUserStoreError,
            UserProfileStoreError,
            GroupMessageStoreError,
            OSError,
            UnicodeError,
        )
        while not self.monitor_stop.is_set():
            try:
                with self.data_lock:
                    snapshot = collect_dashboard_snapshot()
            except store_errors as exc:
                error = str(exc)
                if error != self.last_snapshot_error:
                    self.events.put(("snapshot_error", error))
                    self.last_snapshot_error = error
            else:
                self.last_snapshot_error = None
                self.events.put(("snapshot", snapshot))
            self.monitor_stop.wait(SNAPSHOT_INTERVAL_SECONDS)

    def _process_events(self):
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            event_type = event[0]
            if event_type == "server_log":
                self._handle_server_log(event)
            elif event_type == "snapshot":
                self._update_snapshot(*event[1])
            elif event_type == "snapshot_error":
                self._append_log(f"Dashboard data error: {event[1]}")
            elif event_type == "server_failed":
                self.status_var.set("Stopped (error)")
                self.start_button.configure(state="normal")
                self.stop_button.configure(state="disabled")
                self._set_settings_state("normal")
                self._append_log(f"Server failed: {event[1]}")
            elif event_type == "server_exited":
                self.status_var.set("Stopped")
                self.start_button.configure(state="normal")
                self.stop_button.configure(state="disabled")
                self._set_settings_state("normal")
        if not self.monitor_stop.is_set():
            self.root.after(100, self._process_events)

    def _handle_server_log(self, event):
        _, line, created, admin_event, username, address = event
        self._append_log(line)
        if admin_event == "server_started":
            self.status_var.set("Running")
            self.start_button.configure(state="disabled")
        elif admin_event == "server_stopped":
            self.status_var.set("Stopped")
        elif admin_event in {"user_connected", "user_disconnected"}:
            self.activity_tree.insert(
                "",
                "end",
                values=(
                    self._format_time(created),
                    "Connected" if admin_event == "user_connected" else "Disconnected",
                    username or "",
                    address or "",
                ),
            )

    def _update_snapshot(self, users, history):
        user_rows = [
            (item["username"], item["status"])
            for item in users
        ]
        if user_rows != self.last_user_rows:
            self._replace_rows(self.user_tree, user_rows)
            self.last_user_rows = user_rows

        history_rows = [
            (
                item["timestamp"],
                item["kind"],
                item["conversation"],
                item["sender"],
                item["recipient"],
                item["text"],
            )
            for item in history
        ]
        if history_rows != self.last_history_rows:
            self._replace_rows(self.history_tree, history_rows)
            self.last_history_rows = history_rows

    @staticmethod
    def _replace_rows(tree, rows):
        existing = tree.get_children()
        if existing:
            tree.delete(*existing)
        for row in rows:
            tree.insert("", "end", values=row)

    def _append_log(self, line):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", line + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _set_settings_state(self, state):
        for entry in self.settings_entries:
            entry.configure(state=state)

    @staticmethod
    def _format_time(timestamp):
        return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")

    def _close(self):
        self.monitor_stop.set()
        self.stop_server()
        if self.server_thread is not None and self.server_thread.is_alive():
            self.root.after(100, self._finish_close_when_stopped)
            return
        self._finish_close()

    def _finish_close_when_stopped(self):
        if self.server_thread is not None and self.server_thread.is_alive():
            self.root.after(100, self._finish_close_when_stopped)
            return
        self._finish_close()

    def _finish_close(self):
        server.logger.removeHandler(self.log_handler)
        server.logger.setLevel(self.previous_logger_level)
        self.root.destroy()


def main():
    root = tk.Tk()
    ServerAdminGUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()

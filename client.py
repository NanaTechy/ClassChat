import argparse
import getpass
import logging
import os
import queue
import select
import socket
import ssl
import subprocess
import sys
import threading
from pathlib import Path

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
    make_authentication_message,
    make_profile_sync_message,
    send_message,
)
from transport_security import create_client_ssl_context


HOST = "127.0.0.1"
PORT = 5000
CONNECTION_TIMEOUT = 30.0
logger = logging.getLogger(__name__)
COMMAND_HELP = (
    "Commands: /msg <username> <message>, /send <username> <file path>, "
    "/group-create <name>, /group-join <name>, /group-leave <name>, "
    "/group-members <name>, "
    "/open <downloaded filename>\n"
    "          /group-msg <name> <message>, /history, /help, /quit"
)


def read_user_input(messages, prompts, wake_socket):
    while True:
        prompt = prompts.get()
        try:
            text = input(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            logger.debug("Console input closed or interrupted")
            text = "/quit"

        messages.put(text)
        try:
            wake_socket.sendall(b"\0")
        except OSError:
            logger.debug("Input wake-up socket closed")
            return
        logger.debug("Console input queued (length=%d)", len(text))

        if text.lower() in {"/quit", "/exit"}:
            return


def prompt_for_password():
    if sys.stdin.isatty():
        return getpass.getpass("Password: ")
    return input("Password: ")


def display_message(message, chat_history=None):
    status = message.get("status")
    if status in {
        "profile_snapshot",
        "contact_added",
        "conversation_deleted",
        "profile_system_saved",
    }:
        return
    if status == "ack":
        if "group_deleted" in message:
            text = message.get("text", "Left the group.")
            if message["group_deleted"]:
                text += " The group was deleted because it has no members."
            entry = f"[GROUP] {text}"
            if chat_history is not None:
                chat_history.append(entry)
            print(entry)
        return
    if status == "error":
        print(f"[ERROR] {message.get('text', 'Unknown server error')}")
    elif status == "message":
        entry = f"[FROM {message.get('sender', 'Unknown')}] {message.get('text', '')}"
        if chat_history is not None:
            chat_history.append(entry)
        print(entry)
    elif status == "group_message":
        entry = (
            f"[GROUP {message.get('group', 'Unknown')}] "
            f"[FROM {message.get('sender', 'Unknown')}] {message.get('text', '')}"
        )
        if chat_history is not None:
            chat_history.append(entry)
        print(entry)
    elif status == "group_members":
        members = message.get("members")
        if not isinstance(members, list) or any(
            not isinstance(member, str) for member in members
        ):
            print("[ERROR] Server returned an invalid group member list.")
            return
        member_text = ", ".join(members) if members else "No other members"
        entry = f"[GROUP {message.get('group', 'Unknown')}] [MEMBERS] {member_text}"
        if chat_history is not None:
            chat_history.append(entry)
        print(entry)
    else:
        print(f"[SERVER] {message}")


def display_buffered_messages(reader, chat_history=None, transfers=None):
    while True:
        message = reader.read_buffered()
        if message is None:
            return
        logger.debug("Received server message with status=%s", message.get("status"))
        handle_server_message(message, chat_history, transfers)


def handle_server_message(message, chat_history=None, transfers=None):
    if message.get("status") in FILE_TRANSFER_STATUSES and transfers is not None:
        try:
            result = transfers.handle(message)
        except FileTransferError as exc:
            print(f"[FILE ERROR] {exc}")
            logger.debug("Could not process incoming file transfer", exc_info=True)
            return
        if result is not None:
            if message["status"] == "file_end":
                entry = (
                    f"[FILE RECEIVED] {result['filename']} from {result['sender']} "
                    f"({result['size']} bytes). Saved in downloads."
                )
            else:
                entry = (
                    f"[FILE CANCELED] {result['filename']} from {result['sender']}: "
                    f"{result['reason']}"
                )
            print(entry)
            if chat_history is not None:
                chat_history.append(entry)
        return
    display_message(message, chat_history)


def send_file_worker(client_socket, request, send_lock, results, wake_writer):
    try:
        results.put((True, transmit_file(client_socket, request, send_lock)))
    except (FileTransferError, OSError, ProtocolError) as exc:
        results.put((False, str(exc)))
    try:
        wake_writer.sendall(b"\0")
    except OSError:
        logger.debug("File-transfer status wake-up socket is closed")


def display_file_send_results(results):
    while True:
        try:
            succeeded, result = results.get_nowait()
        except queue.Empty:
            return
        if succeeded:
            print(
                f"[FILE SENT] {result['filename']} to {result['receiver']} "
                f"({result['size']} bytes)."
            )
        else:
            print(f"[FILE ERROR] {result}")


def send_synchronized(client_socket, message, send_lock):
    with send_lock:
        send_message(client_socket, message)


def display_chat_history(chat_history):
    print("[CHAT HISTORY]")
    if not chat_history:
        print("(No chat messages yet.)")
        return
    for entry in chat_history:
        print(entry)


def parse_direct_message(text):
    parts = text.split(maxsplit=2)
    if len(parts) != 3 or parts[0].casefold() != "/msg":
        return None
    return parts[1], parts[2]


def parse_group_name_command(text, command):
    parts = text.split(maxsplit=1)
    if len(parts) != 2 or parts[0].casefold() != command:
        return None
    group_name = parts[1]
    if any(character.isspace() for character in group_name):
        return None
    return group_name


def parse_group_message(text):
    parts = text.split(maxsplit=2)
    if (
        len(parts) != 3
        or parts[0].casefold() != "/group-msg"
        or any(character.isspace() for character in parts[1])
    ):
        return None
    return parts[1], parts[2]


def parse_file_send(text):
    parts = text.split(maxsplit=2)
    if len(parts) != 3 or parts[0].casefold() != "/send":
        return None
    return parts[1], Path(parts[2]).expanduser()


def parse_open_command(text):
    parts = text.split(maxsplit=1)
    if len(parts) != 2 or parts[0].casefold() != "/open":
        return None
    return parts[1]


def _open_with_default_application(path):
    if sys.platform == "win32":
        os.startfile(str(path))
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def open_downloaded_file(filename):
    safe_filename = validate_file_name(filename)
    download_directory = DEFAULT_DOWNLOAD_DIRECTORY.resolve()
    path = (download_directory / safe_filename).resolve()
    if path.parent != download_directory or not path.is_file():
        raise FileTransferError(
            f"Downloaded file '{safe_filename}' is not available in downloads."
        )
    _open_with_default_application(path)
    return safe_filename


def run_client(
    host=HOST,
    port=PORT,
    connection_timeout=CONNECTION_TIMEOUT,
    ca_cert=None,
):
    input_messages = queue.Queue()
    prompts = queue.Queue()
    chat_history = []
    wake_reader, wake_writer = socket.socketpair()
    file_wake_reader, file_wake_writer = socket.socketpair()
    file_send_results = queue.Queue()
    file_transfers = None
    send_lock = threading.Lock()
    client_socket = None
    connected = False
    waiting_for_acknowledgment = False
    logger.debug("Waiting for username")

    try:
        while True:
            try:
                username = input("Enter your username: ").strip()
            except (EOFError, KeyboardInterrupt):
                logger.debug("Console input closed before authentication")
                return
            logger.debug("Received username input (length=%d)", len(username))
            if username.lower() in {"/quit", "/exit"}:
                logger.info("User quit before connecting")
                return
            if username:
                break
            logger.debug("Empty username; requesting input again")
        try:
            password = prompt_for_password()
        except (EOFError, KeyboardInterrupt):
            logger.debug("Console input closed before authentication")
            return

        client_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        client_socket.settimeout(connection_timeout)
        logger.debug("Connecting to server %s:%d", host, port)
        client_socket.connect((host, port))
        connected = True
        client_socket.settimeout(connection_timeout)
        client_socket = create_client_ssl_context(ca_cert).wrap_socket(
            client_socket,
            server_hostname=host,
        )
        logger.debug("Connected; authenticating username with server")

        reader = MessageReader(client_socket)
        waiting_for_acknowledgment = True
        send_message(
            client_socket,
            make_authentication_message(username, password),
        )
        logger.debug("Authentication sent; waiting for server acknowledgment")
        acknowledgement = reader.receive()
        if acknowledgement is None:
            print("[DISCONNECTED] Server closed before acknowledging sign-in.")
            return
        if acknowledgement.get("status") == "error":
            display_message(acknowledgement)
            return
        if acknowledgement.get("status") != "ack":
            print("[ERROR] Server did not acknowledge sign-in.")
            return

        waiting_for_acknowledgment = False
        logger.debug("Server acknowledgment received")
        send_message(client_socket, make_profile_sync_message())
        input_thread = threading.Thread(
            target=read_user_input,
            args=(input_messages, prompts, wake_writer),
            daemon=True,
        )
        prompts.put(f"{username}> ")
        input_thread.start()
        file_transfers = IncomingFileTransfers()
        display_buffered_messages(reader, chat_history, file_transfers)
        print(f"[CONNECTED] Server at {host}:{port}")
        print(COMMAND_HELP)
        client_socket.settimeout(None)

        while True:
            logger.debug("Waiting for keyboard or server input")
            has_pending_tls_data = (
                isinstance(client_socket, ssl.SSLSocket)
                and client_socket.pending() > 0
            )
            readable, _, _ = select.select(
                [client_socket, wake_reader, file_wake_reader],
                [],
                [],
                0 if has_pending_tls_data else None,
            )
            if has_pending_tls_data and client_socket not in readable:
                readable.append(client_socket)

            if client_socket in readable:
                data = client_socket.recv(4096)
                if not data:
                    logger.info("Server closed the connection")
                    print("[DISCONNECTED] Server closed the connection.")
                    break

                logger.debug("Received %d bytes from server", len(data))
                reader.feed(data)
                display_buffered_messages(
                    reader,
                    chat_history,
                    file_transfers,
                )

            if wake_reader in readable:
                wake_reader.recv(4096)
                text = input_messages.get()
                logger.debug("Received keyboard input (length=%d)", len(text))

                if text.lower() in {"/quit", "/exit"}:
                    logger.info("User requested disconnect")
                    return

                if text.casefold() == "/history":
                    display_chat_history(chat_history)
                elif text.casefold() == "/help":
                    print(COMMAND_HELP)
                elif text:
                    command = text.split(maxsplit=1)[0].casefold()
                    if command == "/send":
                        request = parse_file_send(text)
                        if request is None:
                            print("[USAGE] /send <username> <file path>")
                        else:
                            receiver, path = request
                            threading.Thread(
                                target=send_file_worker,
                                args=(
                                    client_socket,
                                    FileSendRequest(path, username, receiver),
                                    send_lock,
                                    file_send_results,
                                    file_wake_writer,
                                ),
                                daemon=True,
                            ).start()
                    elif command == "/open":
                        filename = parse_open_command(text)
                        if filename is None:
                            print("[USAGE] /open <downloaded filename>")
                        else:
                            try:
                                opened_filename = open_downloaded_file(filename)
                            except (FileTransferError, OSError) as exc:
                                print(f"[FILE ERROR] {exc}")
                            else:
                                print(
                                    f"[OPENED] {opened_filename} with the default application."
                                )
                    elif command in {
                        "/group-create",
                        "/group-join",
                        "/group-leave",
                        "/group-members",
                    }:
                        group_name = parse_group_name_command(text, command)
                        if group_name is None:
                            print(f"[USAGE] {command} <group>")
                        else:
                            group_request = {
                                "/group-create": make_group_create_message,
                                "/group-join": make_group_join_message,
                                "/group-leave": make_group_leave_message,
                                "/group-members": make_group_members_message,
                            }[command](group_name)
                            send_synchronized(client_socket, group_request, send_lock)
                            logger.debug("%s requested group %s", command, group_name)
                    elif command == "/group-msg":
                        group_message = parse_group_message(text)
                        if group_message is None:
                            print("[USAGE] /group-msg <group> <message>")
                        else:
                            group_name, message_text = group_message
                            send_synchronized(
                                client_socket,
                                make_group_message(username, group_name, message_text),
                                send_lock,
                            )
                            logger.debug("Sending group message to %s", group_name)
                    else:
                        direct_message = parse_direct_message(text)
                        if direct_message is None:
                            print(
                                "[USAGE] /msg <username> <message>, /group-create "
                                "<name>, /group-join <name>, /group-leave <name>, "
                                "/group-members <name>, /group-msg <name> <message>"
                            )
                        else:
                            receiver, message_text = direct_message
                            entry = f"[TO {receiver}] {message_text}"
                            chat_history.append(entry)
                            print(entry)
                            logger.debug("Sending direct message to %s", receiver)
                            send_synchronized(
                                client_socket,
                                make_direct_message(username, receiver, message_text),
                                send_lock,
                            )
                            logger.debug("Direct message sent")

                prompts.put(f"{username}> ")

            if file_wake_reader in readable:
                file_wake_reader.recv(4096)
                display_file_send_results(file_send_results)
    except socket.timeout:
        if waiting_for_acknowledgment:
            logger.error(
                "Server did not acknowledge the connection within %.1f seconds",
                connection_timeout,
            )
            print(
                f"[TIMEOUT] TCP connected, but no server acknowledgment arrived "
                f"within {connection_timeout:g} seconds. "
                "Check the server log and restart server.py, then try again."
            )
        else:
            logger.error(
                "Connection to %s:%d timed out after %.1f seconds",
                host,
                port,
                connection_timeout,
            )
            print(
                f"[TIMEOUT] Could not connect to {host}:{port} "
                f"within {connection_timeout:g} seconds."
            )
    except ConnectionRefusedError:
        print(f"Could not connect to {host}:{port}. Is the server running?")
        logger.debug("Connection refused by server", exc_info=True)
    except socket.gaierror:
        print(f"Could not resolve server address: {host}")
        logger.debug("Could not resolve server address", exc_info=True)
    except ProtocolError as exc:
        print(f"[PROTOCOL ERROR] {exc}")
        logger.debug("Invalid server protocol data", exc_info=True)
    except OSError as exc:
        if connected:
            print(f"[CONNECTION ERROR] {exc}")
        else:
            print(f"Could not connect to {host}:{port}: {exc}")
        logger.debug("Socket operation failed", exc_info=True)
    except KeyboardInterrupt:
        print("\n[EXIT]")
        logger.info("Client interrupted")
    finally:
        if file_transfers is not None:
            file_transfers.close()
        if client_socket is not None:
            client_socket.close()
        wake_reader.close()
        wake_writer.close()
        file_wake_reader.close()
        file_wake_writer.close()
        logger.debug("Client sockets closed")


def main():
    parser = argparse.ArgumentParser(description="ClassChat TCP client")
    parser.add_argument("--host", default=HOST)
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument(
        "--ca-cert",
        help="CA or self-signed server certificate used to verify the server",
    )
    parser.add_argument(
        "--connection-timeout",
        type=float,
        default=CONNECTION_TIMEOUT,
        help="seconds to wait for connection and server acknowledgment (default: 30)",
    )
    parser.add_argument("--debug", action="store_true", help="enable debug logging")
    args = parser.parse_args()
    if args.connection_timeout <= 0:
        parser.error("--connection-timeout must be greater than zero")

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    run_client(args.host, args.port, args.connection_timeout, args.ca_cert)


if __name__ == "__main__":
    main()

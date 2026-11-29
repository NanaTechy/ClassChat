# ClassChat Implementation Task List

This file preserves the assignment checklists and records how each project
section is implemented. For installation, run commands, and everyday usage, see
[README.md](README.md).

Checked implementation items are supported by the code and automated tests.
The final screenshot set and Wireshark capture are included in Section 12 of
the technical report. Per the final evidence scope, no additional captures are
required.

## Project Deliverables

- [x] Server and client source code
- [x] README with setup, run, test, and usage instructions
- [x] Editable technical report mock-up describing the architecture and implementation
- [x] Final screenshots for the demonstrated project sections are included in
  the technical report.
- [x] AI-tool usage report is included in the technical report.
  - [x] Explain why AI was used.
  - [x] Identify where AI was used.
  - [x] Explain what was learned.
  - [x] Document changes made to generated suggestions.

The editable technical report mock-up is in [TECHNICAL_REPORT.md](TECHNICAL_REPORT.md).
The report contains the final screenshot set, Wireshark evidence, lessons
learned, and AI-use disclosure. Before submission, verify the AI disclosure
against course policy and review the repository for secrets and personal data.
The README is for setup and everyday usage; this file retains the assignment
checklists and implementation details.

## 1. TCP Client-Server Communication - 30 Points

### Server tasks

- [x] Create a TCP socket with `AF_INET` and `SOCK_STREAM`.
- [x] Configure the server IP address and port.
- [x] Bind the socket to the address and port.
- [x] Configure the socket to listen for connections.
- [x] Accept client connections.
- [x] Acknowledge successful authentication or first-use account creation.
- [x] Receive client messages.
- [x] Send responses to clients.
- [x] Close each client socket safely on disconnect or failure.

### Client tasks

- [x] Create a TCP socket.
- [x] Configure the server address and port.
- [x] Connect to the server.
- [x] Wait for the authentication acknowledgment.
- [x] Ask for a username and password and use the authenticated username in messages.
- [x] Send messages to the server.
- [x] Receive server responses.
- [x] Display messages and errors.
- [x] Close the connection when the user exits.

### Verification

- [x] Start the server successfully.
- [x] Connect one client.
- [x] Display the connection on the server.
- [x] Send a message from the client to the server.
- [x] Verify that the server receives the message.
- [x] Verify that the server sends an acknowledgment.
- [x] Test an invalid port.
- [x] Test an invalid server address.
- [x] Test normal disconnection.
- [x] Test unexpected disconnection.
- [x] Final client/server screenshot evidence included in the technical report;
  no further capture requested.

### Implementation

The server creates an IPv4 TCP listener and starts a handler thread for each
accepted connection. The client authenticates a username with a password
before sending chat requests. Messages use newline-delimited UTF-8 JSON, so
the protocol reader can handle partial reads and multiple frames received
together. Authentication acknowledgments and errors are returned over the same
connection.

The invalid-address case is covered by a client test using the reserved
`.invalid` domain. The CLI reports a DNS resolution error; handled connection
errors currently leave the process exit status at zero.

Relevant files: [server.py](server.py), [client.py](client.py),
[protocol.py](protocol.py), [test_client.py](tests/test_client.py), and
[test_server.py](tests/test_server.py).

## 2. Advanced Client I/O - 20 Points

- [x] Implement `select()` on the client.
- [x] Monitor the server socket and an input-wakeup socket together.
- [x] Display a received message when the server socket becomes readable.
- [x] Accept keyboard input while also receiving network data.
- [x] Avoid CPU-intensive polling and busy loops.
- [x] Safely handle socket closure and input errors.
- [x] Keep message sending and receiving synchronized.
- [x] Final CLI screenshot evidence included in the technical report; no
  further capture requested.

### Implementation

Standard input is read by a daemon thread because selecting on console input is
not supported on Windows. The thread places input in a queue and signals a
socket pair. The network loop selects on that wake-up socket and the server
connection, allowing incoming messages to be processed while the user is
typing. A send lock prevents concurrent CLI/file-transfer writers from
interleaving JSON frames. The TLS receive loop also checks for plaintext
already buffered inside the TLS socket.

Relevant files: [client.py](client.py), [protocol.py](protocol.py), and
[test_client.py](tests/test_client.py).

## 3. Multi-Client Server - 20 Points

The assignment permits `socketserver`, one thread per client, or I/O
multiplexing. This implementation uses one thread per accepted client.

- [x] Accept clients in the main server loop.
- [x] Create one thread for each accepted client.
- [x] Process each client's JSON messages in its handler thread.
- [x] Track active client connections in a shared dictionary.
- [x] Protect shared client data with a lock.
- [x] Remove disconnected clients safely in the handler's `finally` block.
- [x] Continue accepting new clients after a client disconnects.
- [x] Log client messages and disconnections.
- [x] Test at least three clients simultaneously.

### Implementation

Active users are keyed by case-folded usernames, making username lookup and
duplicate detection case-insensitive. A shared lock protects authentication,
lookup, and removal from the active-client registry. Handler cleanup removes
the connection only if the registry still points to that same session.

Relevant files: [server.py](server.py) and [test_server.py](tests/test_server.py).

## 4. Client-to-Client Communication - 30 Points

### Message protocol

Authentication and direct messages use the same newline-delimited JSON framing.
An authentication request contains a username and password:

```json
{
  "status": "authenticate",
  "username": "Alice",
  "password": "<sent only inside TLS>"
}
```

A direct message includes a sender, receiver, status, and text:

```json
{
  "status": "message",
  "sender": "Alice",
  "receiver": "Bob",
  "text": "Hi, do you know how TCP works?"
}
```

### Server and client tasks

- [x] Create a JSON message protocol.
- [x] Add authentication, acknowledgment, error, and direct-message types.
- [x] Register a user with a unique username.
- [x] Reject duplicate usernames, ignoring case.
- [x] Store an active username-to-client-session mapping.
- [x] Validate the sender against the registered session.
- [x] Validate the receiver username.
- [x] Save messages for offline receivers for delivery when they reconnect.
- [x] Forward messages through the server.
- [x] Acknowledge forwarding or offline storage to the sender.
- [x] Remove disconnected clients from the active-client mapping.
- [x] Log forwarding activity on the server.
- [x] Test direct communication between multiple pairs of clients.
- [x] Final messaging and server-log screenshots included in the technical
  report; no further capture requested.

### Implementation

Clients do not connect directly to each other; the server validates and relays
each message. The sender field must match the registered username, and the
server rejects attempts to message the reserved `System` identity. Each
recipient socket serializes writes so concurrent senders cannot corrupt the
newline-delimited frame stream. Acknowledgments are handled internally by the
clients rather than displayed as chat messages.

Relevant files: [protocol.py](protocol.py), [server.py](server.py),
[client.py](client.py), [gui.py](gui.py), and [test_server.py](tests/test_server.py).

## 5. GUI or Command-Line Interface

The project provides both a CLI and a Tkinter GUI.

### Feature comparison

| Capability | CLI | GUI |
|---|---|---|
| Direct chats | `/msg <username> <message>` addresses each message | Select or create a chat in the Chat tab and use the composer |
| Group operations | `/group-create`, `/group-join`, `/group-leave`, `/group-members`, `/group-msg` | Create, join, leave, and **View members** controls in the Groups tab |
| Group presence notices | Online/leave notices appear as group messages | Notices appear in each joined group's transcript |
| Group history after reconnect | Manually run `/group-join <name>` to request replay | Previously saved groups are restored automatically |
| Conversation history | `/history` shows only the current CLI session; older server history is not displayed | Server-stored per-user chats and direct messages; server-authoritative groups |
| User presence | No contact-list status; group notices show member connection changes | Chat contacts display **Active** or **Offline** and update on connection changes |
| Server notices | Printed in the console | Recorded in the System conversation |
| File sending | `/send <username> <file path>` | Select a direct chat and use **Send file** |
| Received media | Saves files; `/open <filename>` launches the default application (no inline preview) | Image preview and video playback through the default player |
| Conversation management | No selectable sidebar, history deletion, or logout control; `/quit` exits | New chat, delete server-side direct history, leave group, and logout |
| Download path display | Receive confirmation shows the filename and downloads folder, not the full path | Transfer text displays the filename without the local path |

Both interfaces use TLS and password authentication and support direct/group
messages, server-side offline delivery and history, and file transfer between
online users. The sender's source path is not transmitted by either interface.
The CLI does not display previous direct-message history or offer the GUI's
conversation selector and embedded media controls.

### CLI tasks

- [x] Add username/password sign-in and first-use account creation.
- [x] Prompt for CLI passwords without echo in an interactive terminal.
- [x] Add command-based recipient addressing with `/msg <username> <message>`.
- [x] Add a message-entry prompt.
- [x] Display current-session history with `/history`.
- [x] Display sent and received messages clearly.
- [x] Display server errors while handling acknowledgments internally.
- [x] Keep network operations separate from UI formatting and command parsing.
- [x] Add server-side connection and forwarding output.
- [x] Add `/group-leave <name>` to request group departure.
- [x] Add `/group-members <name>` to list the other members of a group.
- [x] Add `/open <filename>` to launch a downloaded file through its default
  application while restricting the target to the downloads directory.
- [x] Hide the full local download path in received-file confirmations.
- [x] Document the CLI's command-only conversation workflow and session-only
  history, including features available only in the GUI.

The CLI stores sent and received lines in memory for the current session; that
display history is not persisted after disconnecting, although direct-message
history is stored on the server for the GUI. It can receive images and videos
as files, but it does not embed previews or playback controls. Received
file confirmations show the filename and downloads folder without the full
local path. `/open <filename>` launches a downloaded file through the
operating system's default application; it does not embed a preview in the
terminal. `/group-leave <name>` leaves a group, and `/group-join <name>` can
request group history after reconnecting. `/exit` is an alias for `/quit`.
Network and framing behavior is implemented in [client.py](client.py) and
[protocol.py](protocol.py).

### GUI implementation task list

- [x] Build a dark Tkinter layout with connection panel, conversation sidebar,
  selected-chat transcript, status area, and message composer.
- [x] Add server, port, username, and password fields with sign-in feedback.
- [x] Add Chat and Groups tabs with selectable conversation lists.
- [x] Add group creation and joining controls.
- [x] Add **View members** for the selected group.
- [x] Show persisted online/offline notices in group conversations when members
  connect or disconnect.
- [x] Add a default System conversation for server messages and errors.
- [x] Load and persist each user's direct-chat list and personal history on the
  server; merge legacy local GUI history after authenticated sign-in.
- [x] Add new-chat, delete-conversation, leave-group, and logout controls with
  per-username state isolation.
- [x] Show **Active** or **Offline** beside known chat contacts and update
  their status when users connect or disconnect.
- [x] Show sent and received messages without displaying acknowledgments.
- [x] Display group messages with the group name and sender.
- [x] Keep the transcript scrollable and restore conversations after reconnect.
- [x] Run connection, receive, and send operations in background workers.
- [x] Marshal network events to Tkinter's main thread through a queue.
- [x] Handle connection failures, server disconnects, and window shutdown.
- [x] Preview received images and open received videos with the system's default
  media player.
- [x] Keep local filesystem paths out of file messages and transfer status text.
- [x] Document GUI-only conversation management, persistent history, media
  actions, and the CLI differences.
- [x] Test the GUI network worker and run the complete test suite.
- [x] Final GUI screenshots included in the technical report; no further
  capture requested.

### GUI behavior

The **System** conversation is available by default and collects server notices
and errors. **New chat** adds a server-side direct conversation; **Delete**
removes that user's server-side conversation and direct-message history.
**Leave group** removes the current user from persisted membership and the
group from the current view.
Known direct-chat contacts display their current **Active** or **Offline**
status. Logging out clears the active profile in the GUI.

Unlike the CLI, the GUI provides selectable Chat and Groups views, automatically
restores server-recorded group memberships on connection, and previews or opens
received media. Direct-conversation deletion affects only the requesting user's
profile; it does not erase the other participant's messages or unregister a
username.

Legacy GUI conversations are read from `.classchat/conversations.json` only
for one-time migration. The server confirms a successful import before that
username's local profile is removed. Group membership and group messages are
never imported from the client; the server remains authoritative for both.

Relevant files: [gui.py](gui.py), [conversation_history.py](conversation_history.py),
and [test_gui.py](tests/test_gui.py).

## 6. Core-System Testing

- [x] One client connects successfully.
- [x] Two clients exchange direct messages.
- [x] Three or more clients remain connected simultaneously.
- [x] A message is sent to an unknown username.
- [x] Two clients attempt to use the same username.
- [x] One client disconnects unexpectedly.
- [x] Clients send messages concurrently while the server handles other clients.
- [x] The server continues running after a protocol error.
- [x] Final screenshot set included in the technical report; no additional
  captures required.

Run the automated tests from the project root:

```powershell
py -3 -m unittest discover -s tests -v
```

The suite covers authentication, password resets, disconnect cleanup, concurrent direct-message
delivery, multiple simultaneous clients, unknown recipients, duplicate
usernames, malformed JSON recovery, GUI networking, file transfers, storage,
and TLS. The final screenshots and Wireshark capture are included in
[TECHNICAL_REPORT.md](TECHNICAL_REPORT.md); no further manual captures are
required.

Relevant files: [tests/](tests/), [protocol.py](protocol.py), and
[server.py](server.py).

## 7. Bonus Features

### 7.1 Group Chatting

- [x] Create a group name and member list.
- [x] Add commands and JSON message types for group creation and membership.
- [x] Let members query the other members of a group.
- [x] Add persistent group notices when members connect or disconnect.
- [x] Persist group definitions and membership on the server.
- [x] Retain membership across disconnects and server restarts until a user leaves.
- [x] Broadcast messages to every online group member.
- [x] Persist the full group message history for later members and reconnections.
- [x] Delete the group, history, and legacy queued data when its final member leaves.
- [x] Reject messages from users who are not group members.
- [x] Display the sender's name in each group message.
- [x] Test a group containing several online users.

Group definitions and membership are stored in `data/groups.json`. A group
creator is the first member; other users can join by name. Names are
case-insensitive and cannot contain whitespace. Disconnecting does not remove
membership; **Leave group** does. The GUI restores memberships persisted by the
server after reconnecting. Group messages are persisted once in
`data/group_messages.json`, broadcast to online members, and replayed to all
members when they join or restore a group. Server-generated online and
disconnect notices are stored in the same history and delivered to active
members of each affected group. A stale local conversation cannot
recreate a missing server-side group. When the last member leaves, the server
removes the group from `data/groups.json`, deletes its history from
`data/group_messages.json`, and removes any legacy queued group messages. It
also removes persisted empty groups and their history when loading server
state. The GUI retains message IDs to avoid duplicating history when it is
replayed; timestamps and sender names are preserved.

CLI examples:

```text
/group-create StudyTeam
/group-join StudyTeam
/group-members StudyTeam
/group-msg StudyTeam Review the protocol
```

In the GUI, use the Groups tab to create or join a group, then send messages
using that group. Choose **View members** in the Groups tab to see the other
members. When a member connects or disconnects, a **System** message is added
to the shared group history. The Chat and Groups views are separate notebook pages, so
another page can be added without changing their workflows.

Relevant files: [group_store.py](group_store.py), [server.py](server.py),
[group_message_store.py](group_message_store.py), [gui.py](gui.py),
[conversation_history.py](conversation_history.py), and
[test_server.py](tests/test_server.py).

### 7.2 File Transfer

- [x] Allow a user to select a file.
- [x] Send filename, size, sender, and receiver metadata.
- [x] Split files into bounded chunks.
- [x] Use explicit chunk lengths and frame messages.
- [x] Reassemble chunks in the correct order.
- [x] Verify the received byte count.
- [x] Verify file integrity with a checksum.
- [x] Test transfer success and failure cases.

Transfers work between two online users. The CLI command is
`/send <username> <file path>`; paths containing spaces are supported. In the
GUI, select a recipient in Chat and choose **Send file**. Received files go in
the project-level `downloads` folder. Existing files are not overwritten;
numeric suffixes are used for duplicate names. Received images have an
in-conversation preview action; videos open with the operating system's default
media player. Conversation history stores the downloaded filename, not its
absolute path.

The server relays `file_start`, indexed `file_chunk`, `file_end`, and
`file_abort` messages without buffering the whole file. Chunks are limited to
48 KiB and include their decoded byte length. The receiver checks order,
declared size, and SHA-256 integrity before atomically finalizing the download.
Unsafe filenames are rejected, partial files are removed on failure, and
incomplete transfers are discarded.

Relevant files: [file_transfer.py](file_transfer.py), [protocol.py](protocol.py),
[server.py](server.py), and [test_file_transfer.py](tests/test_file_transfer.py).

### 7.3 Offline Messages

- [x] Choose server-side JSON storage.
- [x] Store sender, receiver or group, timestamp, and text for messages.
- [x] Save direct messages for offline recipients and persist group history once.
- [x] Reject offline-message recipients who have never registered.
- [x] Deliver queued direct messages and replay group history on join or restore.
- [x] Remove queued entries only after the server successfully writes them.
- [x] Preserve direct messages and group history across server restarts.
- [x] Test offline direct delivery and group history after reconnect.

Direct pending messages are stored in `data/offline_messages.json`, created on
first use. Each entry has a unique ID, sender, receiver, UTC timestamp, and
text. Successfully registered usernames are persisted case-insensitively in
`data/registered_users.json`; an offline message is queued only if its
recipient appears in that registry. Group messages are stored once in
`data/group_messages.json`, with a
stable message ID, group, sender, UTC timestamp, and text; members receive the
complete history when joining or restoring a group after reconnecting. Both
stores use temporary files and atomic replacement. Direct pending messages
are delivered in order and removed only after the socket write succeeds. A
process failure between a successful write and removal can produce a
duplicate, so direct delivery is at-least-once rather than end-to-end
acknowledged. The GUI uses stable group-message IDs to avoid duplicates and
displays timezone-aware timestamps in local time.

Group membership is stored separately in `data/groups.json`. When the final
member leaves, the group definition, group history, and any legacy queued group
messages are deleted; empty groups already stored are cleaned up at startup.
The server-side JSON files are ignored by Git; back them up if their data must
survive machine or disk loss. Existing usernames from before the registry was
introduced must be reset by an administrator before they can sign in. File
transfers are not queued for offline users.

Relevant files: [offline_message_store.py](offline_message_store.py),
[registered_user_store.py](registered_user_store.py),
[group_store.py](group_store.py), [group_message_store.py](group_message_store.py),
[server.py](server.py), [conversation_history.py](conversation_history.py),
and [test_group_message_store.py](tests/test_group_message_store.py),
[test_offline_message_store.py](tests/test_offline_message_store.py).

### 7.4 Encryption and Decryption

- [x] Define a security model: TLS protects TCP connections and clients
  authenticate the server certificate.
- [x] Configure public/private key material through certificate and key files.
- [x] Negotiate session keys using TLS.
- [x] Encrypt client/server messages and file-transfer frames.
- [x] Decrypt and authenticate TLS records before parsing JSON frames.
- [x] Do not hardcode private keys or credentials.
- [x] Explain the algorithm, key handling, and security limitations.
- [x] Wireshark capture shows encrypted TLS application data without readable
  message text (see the technical report).

The server requires certificate and private-key files. CLI and GUI clients use
the system trust store by default or `--ca-cert <file>` for a specified CA or
self-signed server certificate. Hostname/IP verification remains enabled, and
connections require TLS 1.2 or newer. The existing JSON and file-transfer
frames travel inside the TLS stream.

TLS is transport encryption, not end-to-end encryption. The server terminates
TLS and can read message contents; JSON history is not encrypted at rest.
Password authentication protects account sign-in, while network observers can
still see IP addresses, traffic sizes, and timing.

For local client/server testing, capture on the Npcap loopback adapter rather
than Ethernet when connecting to `localhost` or `127.0.0.1`. Use the Wireshark
display filter `tcp.port == 5000` or the capture filter `tcp port 5000`.
Expected traffic includes TLS application data, not readable chat text. The
capture itself remains a manual verification task.

Relevant files: [transport_security.py](transport_security.py),
[server.py](server.py), [client.py](client.py), [gui.py](gui.py), and
[test_transport_security.py](tests/test_transport_security.py).

### 7.5 Account Authentication and Server-Side Personal History

- [x] Add username/password authentication to both clients and reject
  username-only legacy registration requests.
- [x] Store only random-salted PBKDF2-HMAC-SHA256 password hashes, compare
  derived hashes in constant time, and enforce password length limits.
- [x] Preserve legacy registered usernames without allowing them to be claimed
  by another first-time sign-in.
- [x] Provide a local administrator password-reset workflow for legacy
  accounts and forgotten passwords.
- [x] Persist direct-message history and contact lists per user on the server.
- [x] Persist personal System-conversation events and direct file-transfer
  metadata without storing the transferred file contents.
- [x] Merge authenticated users' legacy GUI personal history into the server
  profile, and remove only the imported local profile after server
  confirmation.
- [x] Keep group membership/history server-authoritative and preserve received
  downloads on the recipient's device.
- [x] Test password hashing, wrong-password rejection, legacy reset,
  per-user history, migration filtering, and GUI synchronization.

`data/passwords.json` stores a unique random salt, PBKDF2-HMAC-SHA256 hash,
and iteration count per case-insensitive username. Production uses 600,000
iterations; passwords are limited to 12-128 characters and are sent only
inside the TLS connection. Plaintext passwords are neither written to disk nor
logged. Protect the server host and its data directory: authentication hashes
do not encrypt direct or group history at rest.

Existing usernames with no password record are treated as legacy accounts.
Normal sign-in refuses them; an administrator must stop the server and run
`python account_admin.py <username>` on the server host to set or reset a
password for a username already in `data/registered_users.json`. Pass
`--data-dir <path>` when the server uses a custom data directory. First sign-in
for an unregistered username creates the account. There is no self-service
password recovery.

`data/user_profiles.json` stores per-user direct contacts, sent/received direct
messages, personal System messages, and file-transfer names/status. Successful
file bytes remain in the recipient's local downloads folder so they can be
opened offline and are not retained on the server. Existing GUI
`.classchat/conversations.json` profiles are sent only after password
authentication. The server imports direct and System messages, ignores client
group transcripts (the server group store is authoritative), and confirms the
import before the GUI removes that one local username profile. If import fails,
the original local data remains for retry.

Relevant files: [password_store.py](password_store.py),
[account_admin.py](account_admin.py), [user_profile_store.py](user_profile_store.py),
[conversation_history.py](conversation_history.py), [protocol.py](protocol.py),
[server.py](server.py), [client.py](client.py), [gui.py](gui.py), and the
authentication/profile-store tests.

### 7.6 Local Server Administration Dashboard

- [x] Add a separate Tkinter server dashboard with server start/stop controls.
- [x] Configure host, port, TLS certificate/key, and server data directory in
  the dashboard.
- [x] Show server.py logging output, including structured user connection and
  disconnection events.
- [x] List every registered account and mark it Active or Offline from the
  server's live session registry.
- [x] Combine personal direct/System profile history and authoritative group
  history, avoiding duplicate copies of direct messages.
- [x] Keep store snapshots read-only and refresh them outside the Tkinter event
  loop.
- [x] Test dashboard history aggregation, store snapshots, and graceful server
  shutdown.

`server_gui.py` runs the server in-process so it can observe active sessions
and read the same configured stores. Its tabs show server logs, registered
users, connection activity since the dashboard started, and the complete
saved chat history across profiles and groups. Offline registered usernames
are shown in case-folded form because the registry stores normalized names.
The dashboard exposes message contents and should only be used on a trusted
server host; connection activity is not retained after the dashboard closes.

Relevant files: [server_gui.py](server_gui.py), [server.py](server.py),
[registered_user_store.py](registered_user_store.py),
[user_profile_store.py](user_profile_store.py),
[group_message_store.py](group_message_store.py), and
[tests/test_server_gui.py](tests/test_server_gui.py).

## Setup, Running, and Submission Checklists

### Installation and setup

- [x] Install Python 3.
- [x] Install required Python packages (`Pillow` for image previews; Tkinter
  and the rest of the application use the Python standard library).
- [x] Configure the server host and listening port.
- [x] Configure the client host and port.
- [x] Document operating-system-specific requirements in [README.md](README.md).
- [x] Document TLS certificate setup in [README.md](README.md).

OpenSSL is needed to generate a development certificate, but is not a Python
runtime dependency. The README documents Windows guidance for invoking the
OpenSSL executable by full path when it is not on `PATH`.

### Running the project

- [x] Start the TLS server.
- [x] Start a CLI or GUI client.
- [x] Create or sign in to a username/password account.
- [x] Start additional clients.
- [x] Send direct or group messages.
- [x] Stop clients and the server cleanly.

### Technical report

- [x] State the project objective.
- [x] Diagram the client-server architecture.
- [x] Explain the TCP socket workflow.
- [x] Explain concurrency or I/O multiplexing.
- [x] Document the JSON protocol.
- [x] Explain client authentication and account management.
- [x] Explain message validation and forwarding.
- [x] Explain error and disconnection handling.
- [x] List automated test scenarios and the verified result.
- [x] Include the final screenshots selected for the demonstrated sections.
- [x] Explain implemented bonus features.
- [x] Describe the security model and limitations.
- [x] Discuss challenges, limitations, and personal lessons learned.
- [x] Document AI-tool usage, if applicable.

### Submission

- [x] Core sections 1 through 4 are implemented.
- [x] Code is organized and runnable.
- [x] README setup and run instructions are documented.
- [x] Editable technical report mock-up is included.
- [x] Final screenshots and Wireshark evidence are included.
- [x] Bonus features are implemented, tested, and documented.
- [x] AI usage is disclosed in the technical report.
- [ ] Final submission files have been reviewed for secrets and personal data.

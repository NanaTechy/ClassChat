# ClassChat Technical Report

> **Submission draft.** Final screenshot evidence and the 124-test result are
> included. Before submission, verify student-specific statements, course
> policy details, and the final privacy review.

## Cover Page

| Field | Details |
|---|---|
| Project | ClassChat: TCP Client-Server Messaging Application |
| Course | 413 |
| Student(s) | Lena Sorphamixay |
| Instructor | Yitoshee Rahman |
| Submission date | November 28, 2026 |
| Repository | https://github.com/NanaTechy/ClassChat |

## 1. Executive Summary and Objective

ClassChat is a TCP client-server messaging application with both a command-line
client and a Tkinter graphical interface. The server authenticates users with
passwords, stores per-user direct-message history, queues direct messages for
offline delivery, persists group membership and group history, and relays file
transfers between online users. A local Tkinter server dashboard displays
server logs, account presence, connection activity, and saved chat history.
TLS protects client-server traffic in transit.

The project objective is to demonstrate reliable TCP communication, concurrent
client handling, a structured application protocol, and usable client
interfaces. The implementation also includes group chat, offline messaging,
file transfer, media viewing, and TLS as bonus functionality.

**Project objectives**

- Establish client-server communication over IPv4 TCP sockets.
- Handle multiple clients concurrently and allow clients to send and receive
  without blocking one another.
- Validate active session identities and route messages through the server.
- Authenticate account owners and retain GUI conversation profiles on the
  server rather than on client machines.
- Provide CLI, client GUI, and local server-administration GUI workflows.
- Preserve direct messages for offline recipients and make group history
  available to group members.
- Transfer files safely between online clients and protect network traffic
  with TLS.

## 2. System Architecture

```mermaid
flowchart LR
    CLI["CLI client<br/>select() + input thread"]
    GUI["Tkinter GUI<br/>background network worker"]
    ADMIN["Local server dashboard<br/>controls server and reads server stores"]
    TLS["TLS-protected TCP<br/>newline-delimited JSON"]
    SERVER["ClassChat server<br/>one handler thread per client"]
    CLIENTS["Active-client registry<br/>case-folded usernames"]
    GROUPS["data/groups.json<br/>memberships"]
    HISTORY["data/group_messages.json<br/>persistent group history"]
    OFFLINE["data/offline_messages.json<br/>offline direct queue"]
    USERS["data/registered_users.json<br/>registered usernames"]
    PASSWORDS["data/passwords.json<br/>salted password hashes"]
    PROFILES["data/user_profiles.json<br/>personal conversations"]
    FILES["Online file-transfer relay<br/>bounded chunks"]
    LOCAL["Legacy GUI history<br/>one-time migration source"]
    DOWNLOADS["Recipient downloads folder"]

    CLI --> TLS
    GUI --> TLS
    ADMIN --> SERVER
    TLS --> SERVER
    SERVER --> CLIENTS
    SERVER --> GROUPS
    SERVER --> HISTORY
    SERVER --> OFFLINE
    SERVER --> USERS
    SERVER --> PASSWORDS
    SERVER --> PROFILES
    SERVER --> FILES
    LOCAL --> GUI
    FILES --> DOWNLOADS
```

The server is the central message router; clients do not open direct
client-to-client connections. The server uses an active-client registry for
online routing, JSON files for persistent server data, and a per-connection
handler thread to process each client's requests.

**Main components**

| Component | Responsibility |
|---|---|
| `server.py` | Listener, TLS wrapping, password authentication, client registry, routing, group membership, and request dispatch |
| `server_gui.py` | Local server start/stop controls, server logs, registered-user presence, connection activity, and aggregate history |
| `protocol.py` | JSON frame encoding/decoding, buffered reads, and protocol message builders |
| `client.py` | CLI input, commands, socket multiplexing, and message display |
| `gui.py` | Tkinter interface, GUI network worker, conversation routing, and media actions |
| `conversation_history.py` | Reads and removes legacy local GUI profiles during server migration |
| `password_store.py` | Random-salted, slow password hashing and password verification |
| `user_profile_store.py` | Server-side per-user contacts, direct-message history, and personal notices |
| `account_admin.py` | Server-host-only password setup and reset for registered accounts |
| `group_store.py` | Server-side group names and membership |
| `group_message_store.py` | Server-side persistent group history |
| `offline_message_store.py` | Offline direct-message queue |
| `registered_user_store.py` | Persistent case-insensitive registered-user lookup |
| `file_transfer.py` | Chunked transfer, filename validation, reassembly, and integrity checks |
| `transport_security.py` | Client and server TLS context creation |

## 3. TCP Communication and Socket Workflow

### 3.1 Server workflow

1. The server creates an IPv4 stream socket using `AF_INET` and `SOCK_STREAM`.
2. It binds to the configured host and port, then listens for connections.
   The default is `127.0.0.1:5000`.
3. The accept loop creates a handler thread for each accepted connection.
4. The server wraps the socket with its TLS server context before processing
   application frames.
5. The handler waits for a username/password authentication frame, verifies
   the password hash or creates a new account, and sends an acknowledgment or
   an error.
6. After authentication, the client synchronizes its profile and the handler
   dispatches direct-message, profile, group, and file-transfer requests.
7. On disconnect or failure, the handler removes the client from the active
   registry if that registry still points to the same session, aborts
   incomplete transfers, and closes the socket safely.

### 3.2 Client workflow

1. The CLI or GUI creates an IPv4 TCP socket and connects to the configured
   server address and port.
2. The client wraps the connection in TLS and validates the server certificate
   and hostname.
3. The client sends a password-authentication request over TLS and waits for
   the server's acknowledgment before enabling messaging.
4. The GUI requests its server profile and includes any existing local
   direct/System history in the sync request. The server confirms a successful
   import before the GUI removes that local profile; a failed import leaves it
   available for retry.
5. The client sends newline-delimited JSON requests and reads server responses
   on the same connection.
6. The client displays incoming messages, errors, and transfer results.
7. On user exit, logout, or a connection failure, the socket and related worker
   resources are closed.

### 3.3 Framing and partial reads

TCP is a byte stream and does not preserve application message boundaries.
ClassChat uses UTF-8 JSON followed by a newline as its frame boundary.
`MessageReader` retains incomplete data between socket reads and can extract
multiple complete frames when they arrive together. This handles partial reads
and coalesced messages without assuming that one `recv()` call equals one
message. The protocol rejects JSON frames larger than 12 MiB.

## 4. Concurrency and Advanced Client I/O

### 4.1 Multi-client server

The server's main thread continues accepting connections while a separate
thread handles each client. The shared active-client dictionary uses
case-folded usernames, so lookups and duplicate checks are case-insensitive.
A lock protects updates to shared client and group state. Per-session send
locks serialize writes so concurrent senders do not interleave JSON frames.
Additional locks coordinate offline delivery and group operations.

The handler's cleanup checks that the active-client entry still refers to the
same session before removing it. This prevents a stale handler from removing a
different connection accidentally. Disconnecting does not remove a user's
persisted group membership.

### 4.2 CLI simultaneous input and network reception

On Windows, standard input cannot be selected like a socket. The CLI therefore
reads keyboard input on a daemon thread, places the result in a queue, and
signals a socket pair. The network loop uses `select()` to wait for the server
socket and wake-up sockets together. Incoming server data can consequently be
processed while the user is typing, without a busy loop.

The CLI also accounts for plaintext data already buffered inside a TLS socket.
A send lock coordinates CLI writes and background file-transfer writes.

### 4.3 GUI worker model

The GUI performs connection, receive, and send work outside Tkinter's main
thread. A network worker communicates with the interface through queues; the
main thread polls network events and updates widgets. This keeps socket
operations out of the UI event loop and confines widget updates to the GUI
thread.

## 5. JSON Protocol and Authentication

### 5.1 Authentication and direct messages

Authentication is required before application messages can be sent. Passwords
are transmitted only inside the verified TLS connection:

```json
{
  "status": "authenticate",
  "username": "Alice",
  "password": "<entered by the user>"
}
```

A direct message is routed through the server:

```json
{
  "status": "message",
  "sender": "Alice",
  "receiver": "Bob",
  "text": "Hi, do you know how TCP works?"
}
```

Messages are encoded as UTF-8 JSON objects, each terminated by a newline.
`protocol.py` supplies message builders and the reader/decoder used by both
clients and the server.

### 5.2 Message types

| Status | Purpose |
|---|---|
| `authenticate` | Create a first-use account or authenticate an existing account |
| `ack` | Authentication, delivery, group, or transfer acknowledgment |
| `error` | Report rejected requests or operational failures |
| `profile_sync` | Request the authenticated user's server profile and optionally import legacy GUI data |
| `profile_snapshot` | Return server-side contacts, direct messages, groups, and import result |
| `contact_add` | Add a direct conversation to the authenticated user's profile |
| `conversation_delete` | Delete only the authenticated user's direct history |
| `profile_system_message` | Persist a personal System-conversation event |
| `message` | Send or deliver a direct message |
| `group_create` | Create a group with the creator as its first member |
| `group_join` | Join a named group and receive its history |
| `group_restore` | Restore a persisted membership after reconnecting |
| `group_leave` | Leave a group; the final member's departure deletes it |
| `group_message` | Send, broadcast, or replay a group message |
| `file_start` | Begin a file transfer with metadata |
| `file_chunk` | Carry an indexed, bounded file chunk |
| `file_end` | Finish and verify a transfer |
| `file_abort` | Cancel a transfer or report a transfer failure |

File chunks are base64-encoded in the JSON frame. Each chunk carries its
decoded length, and the receiver checks that the encoded data matches it.

### 5.3 Authentication and user management

The server rejects empty or overlong usernames, whitespace, the reserved
`System` username, and duplicate active usernames regardless of letter case.
First sign-in creates an account only if the username is not already in the
legacy registered-user store. A legacy account without a password record cannot
be claimed by normal sign-in; an administrator must use
`python account_admin.py <username>` on the server host to set/reset its
password. Pass `--data-dir <path>` if the server uses a custom data directory.

`data/passwords.json` stores a unique random salt, PBKDF2-HMAC-SHA256 hash,
and iteration count per case-insensitive username. Production uses 600,000
iterations, and password checks use constant-time comparison. Password length
is limited to 12-128 characters; plaintext is neither stored nor logged. The
case-folded registered-user store still identifies valid offline-message
recipients, and the active-session registry is removed safely on disconnect.
The administrator reset utility operates on the server's local files and must
be run while the server is stopped. Supply `--data-dir <path>` when the server
was started with a custom data directory.

### 5.4 Validation, forwarding, and acknowledgments

The server checks that the sender field matches the registered session. It
validates required fields and rejects unsupported message types, invalid
group requests, unauthorized group messages, malformed recipients, and the
reserved `System` destination. Before queuing a direct message, the server
checks the persistent registered-user store. An unknown username receives an
error and is not queued. A registered user who is not currently online gets
the message queued for later delivery. Acknowledgments are handled internally
by clients and are not displayed as chat messages.

## 6. User Interfaces

### CLI and GUI feature comparison

| Capability | CLI | GUI |
|---|---|---|
| Direct chats | Address each message with `/msg <username> <message>` | Create/select a chat in the Chat tab and use the composer |
| Group operations | `/group-create`, `/group-join`, `/group-leave`, `/group-members`, `/group-msg` | Create, join, leave, and **View members** controls in the Groups tab |
| Group presence notices | Online/leave notices appear as group messages | Notices appear in each joined group's transcript |
| Group history after reconnect | Run `/group-join <name>` to request the history again | Previously saved groups are restored automatically on connection |
| Conversation history | `/history` shows the current session; older server history is not displayed | Contacts and direct messages load from the authenticated server profile |
| User presence | No contact-list status; group notices show member connection changes | Chat contacts show **Active** or **Offline** and update as users connect or disconnect |
| Server notices | Printed in the console | Recorded in the built-in System conversation |
| File sending | `/send <username> <file path>` | Select a direct chat and use **Send file** |
| Received media | `/open <filename>` launches the default application; no inline preview | Image preview and video playback through the default player |
| Conversation controls | No selectable sidebar, history deletion, or logout control; `/quit` exits | New chat, delete server-side personal direct history, leave group, and logout |
| Download path display | Receive confirmation shows the filename and downloads folder, not the full path | Transfer text displays the filename without the local download path |

Both clients use the same TLS-protected server and require username/password
authentication. They support direct and group messages, offline delivery for
registered accounts, and file transfer between online users. Neither client
transmits the sender's source path. GUI conversation deletion removes only the
requesting user's history; it does not erase the other participant's copy or
unregister an account.

### 6.1 Command-line interface

The CLI requests a username and hidden password, displays connection and
server errors, and supports:

```text
/msg <username> <message>
/group-create <name>
/group-join <name>
/group-leave <name>
/group-members <name>
/group-msg <name> <message>
/send <username> <file path>
/open <downloaded filename>
/history
/help
/quit (or /exit)
```

The CLI `/history` command shows sent and received message lines for the
current session only. It does not persist that history after disconnecting.
Use `/group-join <name>` after reconnecting to request history for a group the
user already belongs to. `/open <downloaded filename>` opens a file from the
downloads directory with the operating system's default application; unlike
the GUI, the CLI does not embed an image preview. Received-file confirmations
show the filename and downloads folder without exposing the full local path.
Command parsing and display formatting are separated from protocol and network
handling.

### 6.2 Graphical interface

The Tkinter GUI provides a connection panel, Chat and Groups tabs, a selectable
conversation sidebar, a scrollable transcript, status feedback, and a shared
message composer. It includes a default **System** conversation for server
notices and errors. Server error responses are displayed but are not sent back
as profile events, avoiding repeated errors if profile persistence fails.
Controls support starting direct chats and creating or joining groups; actions
include deleting a direct conversation, leaving a group, and logging out. Chat
contacts display **Active** or **Offline** after the GUI
receives the server's presence snapshot; those labels update when users
connect or disconnect. A **View members** action requests the other members of
the selected group, and group transcripts contain server-generated connect
and disconnect notices for their members.

The GUI loads contacts and direct/System conversation history from the
authenticated server profile. Existing per-user data from
`.classchat/conversations.json` is sent to the server for one-time migration.
Direct and System entries are imported, while group history and membership
remain server-authoritative. The GUI removes only that local user's profile
after receiving confirmation that the server committed the import. Replayed
group messages retain stable message IDs and are served from the server's
authoritative group-history store. Deleting a direct conversation removes only
that user's server-side profile history; **Leave group** sends a server
membership request, and **Log out** disconnects and resets the active GUI
profile.

### 6.3 Image and video support

Received supported images can be previewed inside the GUI. Received videos
open with the operating system's default media player; playback depends on
the installed player and codecs. The GUI displays a filename rather than the
sender's local filesystem path. Supported image extensions include BMP, GIF,
JPEG, PNG, TIFF, and WebP. Common supported video extensions include AVI,
M4V, MKV, MOV, MP4, MPEG, WebM, and WMV. A received-media action resolves
files within the downloads directory. The CLI can receive and save the same
files and can open them with `/open <downloaded filename>`, but it does not
embed an image preview. The CLI receive confirmation shows the filename and
downloads folder without the full local path.

### 6.4 Local server-administration dashboard

`server_gui.py` is a separate Tkinter application that starts and stops the
server in the same process. The operator configures the listening host and
port, TLS certificate and private key, and server data directory before
starting it; it cannot attach to a server started separately with
`server.py`. The dashboard has four tabs:

- **Server log:** displays log records emitted by `server.py`, including
  lifecycle, routing, and error messages.
- **Users:** lists every registered username and marks it **Active** when it
  has a live session or **Offline** otherwise. Offline names appear case-folded
  because the registered-user store persists normalized names.
- **Connection activity:** shows connect/disconnect events with timestamp,
  username, and peer address. This is an in-memory dashboard-session log, not
  a persistent audit log.
- **Chat history:** combines per-user direct messages and personal System
  events from `data/user_profiles.json` with group messages from
  `data/group_messages.json`. Mirrored direct-message copies are deduplicated
  by message ID, with a content-based fallback for older entries.

The dashboard refreshes store snapshots on a worker thread so disk reads do
not block Tkinter. It exposes message contents across accounts, so it is
intended only for a trusted server host. Passwords are not included in the
dashboard history or server log.

## 7. Group Chat and Persistent History

Group names are case-insensitive and cannot contain whitespace. The creator is
the first member; other users join by name. `data/groups.json` stores group
definitions and memberships. A disconnect does not remove membership, so a
group with members who are all offline remains available.

Group messages are stored once in `data/group_messages.json`, including a
stable message ID, group, sender, timestamp, and text. They are broadcast to
online members and replayed after a user joins or restores persisted
membership. The server also stores connect/disconnect notices as messages from
**System** and broadcasts them to the affected group's online members. Members
can query the other group members; the server rejects requests from users who
are not members. The GUI uses the message ID to avoid duplicate history entries.

When the last member leaves, the server removes the group definition, group
history, and any legacy queued group messages. It also removes empty groups
left in persisted data when loading server state. A stale local conversation
cannot recreate a missing server-side group.

## 8. Offline Messages and Data Persistence

Account usernames are stored case-insensitively in
`data/registered_users.json`. This lets the server distinguish an account
holder who is offline from a username that has never registered. Existing
registered usernames without a password record must be reset by an
administrator before the owner can sign in.

Direct messages to registered offline recipients are written to
`data/offline_messages.json`. On reconnect, pending messages are delivered in
order and removed after the server successfully writes them to the client
socket. A process failure after the socket write but before removal may cause
a duplicate, so direct offline delivery is at-least-once rather than
end-to-end acknowledged.

Group messages use the persistent group-history store rather than a new
per-recipient queue. Legacy queued group records are still recognized for
compatibility and are removed if the group is deleted. Group membership is
stored separately from the message and registered-user stores. JSON writes use
a temporary file and atomic replacement. Server-side JSON files are ignored by
Git and should be backed up if their contents need to survive machine or disk
loss. `data/passwords.json` contains only random-salted PBKDF2-HMAC-SHA256
hashes (600,000 iterations in production); it does not encrypt conversation
data in the other JSON files.

`data/user_profiles.json` stores per-account contacts, direct-message history
for both participants, personal System-conversation events, and file-transfer
metadata. `data/groups.json` and `data/group_messages.json` remain authoritative
for group membership and group history. The GUI displays server-synchronized
history; the CLI's `/history` remains an in-memory current-session view and
does not display previous direct messages. Files are not queued for offline
recipients. Completed downloads and incomplete transfer staging files remain
local so recipients can use files offline and avoid unnecessary server-side
retention of private file contents. The server stores transfer metadata, not
the transferred bytes. To bound resource use, legacy imports are limited to
5 MiB, each stored profile to 8 MiB and 100,000 messages, and message text to
1,000,000 characters.

## 9. File Transfer

File transfers are supported between online users. The sender supplies the
filename, sender, receiver, byte size, transfer ID, and SHA-256 checksum. The
server relays `file_start`, indexed `file_chunk`, `file_end`, and `file_abort`
frames without buffering the complete file. Chunks are limited to 48 KiB.

The receiver validates the filename, chunk order, decoded chunk length,
declared size, and final SHA-256 digest. It writes to a temporary file and
finalizes the download atomically after validation. Unsafe names and Windows
reserved filenames are rejected, existing files are not overwritten, and
incomplete transfers are removed on failure or disconnect.

The sender's source path is not transmitted; file messages and send status use
the filename. Received files are saved in the project-level `downloads`
folder.

## 10. TLS Security Model

The server and clients use Python's `ssl` module and require TLS 1.2 or newer.
The server loads a certificate and private key from files. Clients use the
system trust store or a supplied CA certificate and retain hostname/IP
verification. The TLS layer encrypts and authenticates records before the
existing newline-delimited JSON protocol is parsed.

For local development, the README documents creating a self-signed
certificate for `localhost` and `127.0.0.1`. The private key is not stored in
source code. The key file must be protected, especially because the documented
development command creates an unencrypted private key.

**Limitations**

- TLS protects traffic in transit; it is not end-to-end encryption. The server
  terminates TLS and can read message content.
- Password hashes are salted and slow to verify, but server JSON conversation
  data is not encrypted at rest and the server can read it.
- Legacy accounts need an administrator-assisted reset; there is no
  self-service password recovery.
- New unregistered usernames are claimed by the first successful account
  creation; there is no email or external identity verification.
- Network observers can still see IP addresses, traffic sizes, and timing.
- A local Wireshark capture must use the Npcap loopback adapter for
  `localhost`/`127.0.0.1`; Ethernet will not show loopback traffic.

## 11. Setup and Operation

### Requirements

- Python 3.
- Pillow for GUI image previews.
- Tkinter, included with many Python distributions, for the GUI.
- OpenSSL only for generating a development certificate.

### First-time certificate setup

Follow the Windows PowerShell instructions in [README.md](README.md) to create
`certs\server.crt` and `certs\server.key`. Keep the private key private and
replace the self-signed development certificate with a trusted certificate
for deployment.

### Start the server and clients

From the project directory:

```powershell
python server.py --certfile certs\server.crt --keyfile certs\server.key
```

To run the server with its local administration dashboard instead, stop any
other server process using the same port and start:

```powershell
python server_gui.py
```

Enter the host, port, certificate, private key, and data directory in the
dashboard and choose **Start server**. Do not start `server.py` separately
while the dashboard server is running.

Start a GUI client in another PowerShell window:

```powershell
python gui.py --ca-cert certs\server.crt
```

Or start a CLI client:

```powershell
python client.py --host 127.0.0.1 --port 5000 --ca-cert certs\server.crt
```

For a LAN deployment, bind the server to the intended interface, use a
certificate whose Subject Alternative Name matches the client-entered host,
and configure appropriate firewall rules.

## 12. Testing and Verification

### Automated testing

Run the suite from the project directory:

```powershell
py -3 -m unittest discover -s tests -v
```

**Verified result (2026-11-28):** 124 tests passed in the full run using the
project virtual environment. The final test output is included in the screenshot
evidence below.

| Test area | Scenarios covered | Result |
|---|---|---|
| TCP and authentication | Account creation/sign-in, wrong passwords, legacy resets, duplicate names, invalid addresses/ports, missing acknowledgments, disconnects | Automated tests pass |
| Client I/O | Input while receiving, idle connections, CLI command parsing | Automated tests pass |
| Multi-client routing | Multiple clients, concurrent direct conversations, disconnect cleanup | Automated tests pass |
| Protocol | JSON encode/decode, invalid JSON, partial and coalesced frames | Automated tests pass |
| GUI | TLS sign-in, server profiles, legacy migration, routing, groups, logout, media actions | Automated tests pass |
| Server dashboard | Registered-user snapshots, direct/group history aggregation and deduplication, structured connection logs, graceful shutdown | Automated tests pass |
| Group persistence | Join/restore, full history, cleanup on last leave, startup cleanup, rollback on persistence failure | Automated tests pass |
| Offline messages | Registered-recipient validation, direct offline storage and reconnect delivery; legacy group queue cleanup | Automated tests pass |
| File transfer | Large-file transfer, path/name validation, ordered chunks, checksum mismatch, partial-file cleanup | Automated tests pass |
| TLS | TLS version minimum, certificate validation, framed messages through TLS | Automated tests pass |
| GUI visual behavior | Real desktop rendering of client and server dashboards | Final screenshots included below |
| Packet capture | TLS application data visible without readable chat text | Wireshark screenshot included below |

### Final screenshot evidence

The images below are the final evidence set. No additional screenshots or
manual-evidence captures are required. Captions identify the behavior shown;
the screenshots use demo accounts and non-sensitive sample content.

#### Client, authentication, presence, and groups

![Task 1: Connected GUI client](screenshots/report/01-connected-client.png)
*Task 1 — Successful sign-in: the GUI is connected to the local server.*

![Authentication rejection](screenshots/report/02-authentication-rejection.png)
*Authentication behavior — short-password validation and invalid credentials are shown with the password masked.*

![Presence indicators](screenshots/report/03-contact-presence.png)
*Presence — the GUI contact list shows Active and Offline users.*

![Group member list](screenshots/report/05-group-members.png)
*Group membership — the GUI displays other members of `test`.*

![CLI group activity](screenshots/report/14-cli-group-events.png)
*CLI and group activity — the client joins `test` and receives a member message and online/offline notices.*

#### Server messaging, offline delivery, and dashboard

![Group and offline events](screenshots/report/06-group-and-offline-events.png)
*Group and offline activity — server history shows group restoration, presence events, and a message queued while its recipient is offline.*

![Server log](screenshots/report/09-server-log.png)
*Server log — connection, message forwarding, and offline-delivery events.*

![Registered users](screenshots/report/10-dashboard-users.png)
*Dashboard users — registered accounts and their Active/Offline states.*

![Connection activity](screenshots/report/11-dashboard-connection-activity.png)
*Dashboard connection activity — connect/disconnect events, timestamps, and peer addresses.*

![Chat history](screenshots/report/12-dashboard-chat-history.png)
*Dashboard chat history — stored direct, System, and group records.*

#### File transfer and media

![File sent](screenshots/report/07-file-sent.png)
*File transfer — sender confirmation with filename and byte count.*

![File received](screenshots/report/08-file-received.png)
*File transfer — recipient sees the received filename and image-view action without a full path.*

![Opened image preview](screenshots/report/16-image-preview.png)
*Image preview — the GUI opens and renders a received image.*

#### TLS and automated tests

![TLS application data](screenshots/report/13-tls-application-data.png)
*TLS encryption — Wireshark shows TLS 1.2 Application Data and confirms the payload is encrypted.*

![Automated test result](screenshots/report/15-automated-tests.png)
*Automated tests — all 124 tests pass; the final output is `OK`.*

## 13. Challenges, Limitations, and Lessons Learned

### Technical challenges addressed

- TCP reads may split a frame or combine several frames, requiring an explicit
  application framing protocol and buffered reader.
- Windows console input cannot be monitored with socket `select()`, so the CLI
  uses a background input thread and a wake-up socket pair.
- Concurrent clients require synchronization around shared state and socket
  writes.
- Offline persistence and group history need to remain consistent across
  reconnects and server restarts.
- File transfer requires bounded chunks, ordering checks, safe filenames, and
  final integrity verification.
- TLS certificate validation must match the host or IP used by the client.

### Limitations and future work

- Direct offline delivery is at-least-once; there is no end-to-end client
  acknowledgment protocol.
- Server-side JSON data is unencrypted at rest and is intended for a small
  project deployment rather than high-volume production use.
- File transfers require both users to be online.
- Video playback is delegated to the operating system and depends on installed
  players and codecs.
- The CLI's `/history` is limited to the current session.
- The invalid-host CLI test verifies the displayed DNS error; handled
  connection errors currently leave the process exit status at zero.
- Only one device was used to test the application.

## 14. AI Tool Usage Disclosure

GitHub Copilot in VS Code was used to help interpret the assignment, explore
implementation options, work on the client, server, GUI, and supporting tests,
improve documentation, and troubleshoot errors. 

- AI tool/product and model version: GitHub Copilot using the Copilot SDK in VS Code.
- Project areas where assistance was used:
    AI assistance was used when generating and implementing code for the GUI and related 
    server/client processes, as well as to troubleshoot and debug several aspects of the 
    program. In addition, AI assistance was used for documentation and for the draft of this 
    technical report.
- Changes made to generated suggestions: 
    I reviewed over most suggestions and tested the program through the GUI and CLI \
    intensively. If I did not know what a certain command that the AI wanted to run did, I 
    would ask for an explanation of what the command did and why the AI needed to run the 
    command. While I did not implement much code by hand  (only changing little snippets of 
    code), I tried to understand how the actual application worked and how the backend connect 
    to each other.
- What was learned from AI-assisted work: 
    It was cool actually seeing concepts I had learned in class actually being applied, like 
    salt, encryption, hash, and other concepts. However, I did learn that implementing even a 
    basic function was kind of difficult, especially because I am not familiar with Python as 
    I am with other languages, like C#.

## 15. Submission Checklist

- [x] Server and client source code are included.
- [x] README setup, run, test, and usage instructions are included.
- [x] This editable technical report mock-up is included.
- [x] Student/course details and report fields are completed.
- [x] Final screenshots and Wireshark evidence are inserted.
- [x] Automated test result is captured (124 tests passed).
- [x] AI-use statement, model/version details if required, and personal
  contribution claims are verified by the student.
- [x] The final repository is reviewed for secrets and personal information.

## Appendix A. Requirement Traceability

| `TASKLIST.md` area | Report section |
|---|---|
| Project objective and deliverables | Sections 1 and 15 |
| 1. TCP client-server communication | Section 3 |
| 2. Advanced client I/O | Section 4.2 |
| 3. Multi-client server | Section 4.1 |
| 4. Client-to-client communication | Section 5 |
| 5. CLI and GUI | Section 6 |
| 6. Core-system testing | Section 12 |
| 7.1 Group chat | Section 7 |
| 7.2 File transfer | Section 9 |
| 7.3 Offline messages | Section 8 |
| 7.4 TLS encryption | Section 10 |
| 7.6 Local server administration dashboard | Sections 2, 6.4, 11, and 12 |
| Installation and running | Section 11 |
| Technical report, screenshots, AI disclosure | Sections 12, 14, and 15 |

The traceability table maps the assignment checklist in
[TASKLIST.md](TASKLIST.md). The final screenshot set and Wireshark capture are
included in Section 12. For setup and everyday usage, see [README.md](README.md).

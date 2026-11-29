# ClassChat

ClassChat is a TCP client-server chat application with a command-line client
and a Tkinter GUI. A central server handles password-authenticated accounts,
direct and group messages, file transfers between online users, queued offline
direct messages, and persistent conversation history.
See [TASKLIST.md](TASKLIST.md) for the assignment checklists and the
section-by-section implementation details.

## Features

- CLI and GUI clients with case-insensitive usernames.
- Direct messages and persistent group membership.
- Persistent group messages, including member online/offline notices.
- Group member listing for current members.
- Automatically remove a group and its history when its last member leaves.
- Server-side JSON storage for personal profiles, direct-message history,
  offline messages, groups, and group history.
- Password authentication using salted PBKDF2-HMAC-SHA256 hashes.
- File transfers to online users with bounded chunks and SHA-256 verification.
- Migration of existing GUI conversation history to the server after sign-in.
- Live Active/Offline presence indicators for GUI chat contacts.
- Local server dashboard for server logs, user status, connection events, and
  saved direct/group chat history.
- Image previews and video playback for received media.
- TLS encryption for client-server traffic.

## Requirements

- Python 3.
- The GUI requires Pillow for image previews. Install it from the project
  directory with `py -3 -m pip install -r requirements.txt` (see
  [requirements.txt](requirements.txt)). The CLI, server, and remaining GUI
  code use the Python standard library, including Tkinter.
- OpenSSL is needed only to generate a self-signed development certificate.

## First-time TLS setup (Windows PowerShell)

Run these commands from the project directory. The private key is ignored by
Git; keep it private and do not send it to clients.

```powershell
New-Item -ItemType Directory -Force certs

$openssl = "C:\Program Files\Git\usr\bin\openssl.exe"
if (-not (Test-Path $openssl)) {
    $opensslCommand = Get-Command openssl -ErrorAction SilentlyContinue
    if ($null -eq $opensslCommand) {
        throw "OpenSSL was not found. Install Git for Windows or OpenSSL, then retry."
    }
    $openssl = $opensslCommand.Source
}

& $openssl req -x509 -newkey rsa:3072 -sha256 -nodes `
  -keyout certs\server.key -out certs\server.crt -days 365 `
  -subj "/CN=localhost" `
  -addext "subjectAltName=DNS:localhost,IP:127.0.0.1"
```

This creates `certs\server.crt` (the certificate) and `certs\server.key` (the
private key). The self-signed certificate is for local development and is valid
for `localhost` and `127.0.0.1`. The `-nodes` option leaves the private key
unencrypted, so protect the file. For a deployed server, use a certificate
from a trusted CA.

## Run the application

Open a PowerShell window in the project directory and start the server:

```powershell
python server.py --certfile certs\server.crt --keyfile certs\server.key
```

The server listens on `127.0.0.1:5000` by default. In a second PowerShell
window, start the GUI:

```powershell
python gui.py --ca-cert certs\server.crt
```

To run and monitor the server with the local administration dashboard instead
of the console command, stop any existing server process and run:

```powershell
python server_gui.py
```

Set the host, port, certificate, private key, and data directory in the window,
then choose **Start server**. Its tabs show server logs, registered users with
their Active/Offline state, connection/disconnection activity for the current
dashboard session, and saved direct, personal System, and group history. The
dashboard starts the server in-process; do not start `server.py` separately on
the same host and port.

The history tab exposes message contents for every account. Run the dashboard
only on the trusted server host and protect the configured data directory.
Connection activity is held in the dashboard session and is not a persistent
audit log.

Enter `localhost` or `127.0.0.1`, port `5000`, a username, and a password in
the GUI. The first sign-in creates an account if that username is not in the
legacy registered-user list; subsequent sign-ins require the same password.
The client verifies the server certificate before sending credentials.

To use the CLI instead:

```powershell
python client.py --host 127.0.0.1 --port 5000 --ca-cert certs\server.crt
```

If the server uses a certificate already trusted by the operating system, the
client can omit `--ca-cert`. The server's `--host` and `--port` options change
its listening address. For LAN access, bind the server to an appropriate
network interface and use a certificate whose Subject Alternative Name
contains the hostname or IP entered by the client. Do not expose the server
outside a trusted network without suitable firewall rules and a trusted
certificate.

## CLI and GUI feature comparison

Both clients use the same TLS-protected server and support account creation
and password sign-in, direct messaging, group messaging, offline direct-message
delivery, and file transfer between online users. Their user-facing tools
differ:

| Capability | CLI | GUI |
|---|---|---|
| Select a direct conversation | Enter `/msg <username> <message>` for each message | Create/select a conversation in the Chat tab, then use the composer |
| Group create/join/send | `/group-create`, `/group-join`, and `/group-msg` commands | Controls in the Groups tab and the shared composer |
| Leave a group | `/group-leave <name>` command | **Leave group** control |
| View group members | `/group-members <name>` lists the other members | Select a group and choose **View members** |
| Restore group history | Run `/group-join <name>` after reconnecting to request the history again | Previously saved groups are restored automatically on connection |
| Message history | `/history` shows only the current CLI session; the CLI does not display older server history | Conversation lists and messages are loaded from the server |
| User presence | No contact-list status; group online/offline notices appear in group chats | Chat contacts show **Active** or **Offline**; group notices appear in group chats |
| Server notices | Printed in the console | Recorded in the built-in **System** conversation |
| Send files | `/send <username> <file path>`; paths with spaces are supported | Select a direct conversation and use **Send file** |
| View received media | `/open <downloaded filename>` opens the file with the operating system's default application; no inline preview | **View image** previews supported images; **Play video** opens the default player |
| Local file paths | Receive confirmation shows the filename and download folder, not the full path; the sender's source path is not transmitted | Messages and transfer status show the filename, not the local download path |
| Conversation controls | No GUI-style conversation selector, history deletion, or logout control; use `/quit` to exit | New chat, delete server-side direct-chat history, leave group, and logout controls |

Deleting a GUI direct conversation removes that user's server-side conversation
history; it does not delete the other participant's copy or unregister either
user. Both clients display server errors. Offline direct messages can be queued
only for registered usernames; the server delivers them after their next
successful sign-in.

### CLI usage

Enter a username and password when prompted, then use:

```text
/msg Bob Hello Bob!
/group-create StudyTeam
/group-join StudyTeam
/group-leave StudyTeam
/group-members StudyTeam
/group-msg StudyTeam Review the protocol
/send Bob C:\Users\Alice\My Documents\notes.txt
/open notes.txt
/history
/help
/quit
```

The CLI is command- and console-based. Server-side direct and group history is
preserved, but the CLI does not display previous direct conversations or
provide the GUI's visual conversation lists, file picker, or inline image
preview. `/open <downloaded filename>` launches the operating
system's default application for a file in `downloads`; this provides external
image/video viewing rather than an embedded preview. To see group history after
reconnecting, use `/group-join <name>`; the server will replay history for a
current member. `/group-members <name>` lists the other members of a group.
Group member online and disconnect notices are shown as group messages.
`/exit` is an alias for `/quit`.

### GUI usage

The GUI has **Chat** and **Groups** tabs, a scrollable transcript, a built-in
**System** conversation, and controls for starting chats, creating or joining
groups, viewing group members, sending files, deleting a server-side direct
conversation, leaving a group, and logging out. Chat contacts show **Active**
or **Offline**; group transcripts also include member connect/disconnect
notices. The GUI loads chats and personal direct-message history from the
server after sign-in. Existing per-user history in
`.classchat\conversations.json` is merged into the server profile after a
successful authenticated sync, then that user's local profile is removed.
Group membership and group messages remain server-authoritative during
migration.

Received images have a **View image** action. Received videos have a **Play
video** action that opens the system's default media player. Image previews
support BMP, GIF, JPEG, PNG, TIFF, and WebP. Video playback supports common AVI,
M4V, MKV, MOV, MP4, MPEG, WebM, and WMV extensions; playback depends on the
installed player and codecs.

File transfers are supported between online users. Received files are saved in
the project-level `downloads` folder; existing files are not overwritten.
Incoming filenames are validated and transfers are checked for chunk order,
declared size, and SHA-256 integrity. Both clients' receive confirmations hide
the full local download path. Neither client sends the sender's source path to
the server.

## Data and security

The server creates `data\groups.json`, `data\group_messages.json`,
`data\offline_messages.json`, `data\registered_users.json`,
`data\passwords.json`, and `data\user_profiles.json` as needed. Usernames are
case-insensitive. Passwords are never stored as plaintext: the server stores
individual random salts and PBKDF2-HMAC-SHA256 hashes (600,000 iterations),
and compares password proofs in constant time. Passwords must be 12-128
characters. Protect the server's data directory and backups; password hashes
do not encrypt the chat-history JSON files.

On first sign-in, a username absent from the legacy registry creates an
account. A previously registered username without a password hash is treated
as a legacy account and cannot be claimed through ordinary sign-in. Stop the
server and use `python account_admin.py <username>` on the server host to set
or reset that registered account's password. Pass `--data-dir <path>` if the
server uses a custom data directory. There is no self-service password recovery.
New usernames are persisted case-insensitively so the server can
reject offline-message recipients that have never created an account.

Direct-message history, contact lists, and personal System-conversation events
are stored per account in `data\user_profiles.json`; group memberships and
messages remain in their existing server-side stores. Existing GUI history is
merged after successful sign-in; local data is removed only after the server
confirms the import. Received files and incomplete transfer staging files stay
on the recipient's device: downloads need to remain usable offline, and
retaining file contents on the server would increase privacy and storage risks.
The server keeps only file-transfer history metadata (such as the filename),
not file contents.

These files are ignored by Git and should be backed up if their data must
survive machine or disk loss. Group messages are persisted once and replayed
when members join or restore a group; the group and its history are deleted
when its last member leaves, and empty groups from existing data are cleaned
up at startup. Direct messages are delivered from the offline queue in order
and removed after a successful socket write. A process failure between
writing a direct message and removing it can result in a duplicate after
reconnect, so direct delivery is at-least-once, not end-to-end acknowledged.

TLS 1.2 or newer protects traffic in transit and authenticates the server
certificate. TLS is not end-to-end encryption: the server terminates the
connection and can read message contents. Offline JSON data is not encrypted at
rest; password hashes protect account credentials but not stored chat content.
Network observers can still see IP addresses, traffic sizes, and timing.

## Tests

Run the automated test suite from the project directory:

```powershell
py -3 -m unittest discover -s tests -v
```

## Troubleshooting

- **The client cannot connect:** confirm the server is running and that the
  host and port match. On Windows, check the listener with
  `Get-NetTCPConnection -LocalPort 5000 -State Listen`.
- **TLS certificate verification fails:** connect using a hostname or IP
  included in the certificate's Subject Alternative Name, and use the correct
  `--ca-cert` file for a self-signed certificate.
- **The client connects but does not receive its sign-in acknowledgment:**
  stop any older server process with Ctrl+C before restarting the server.
  Running processes do not load source changes automatically.
- **Wireshark shows no traffic on Ethernet during a local test:** traffic to
  `localhost` or `127.0.0.1` uses loopback, not Ethernet. Capture on the Npcap
  loopback adapter. Use the display filter `tcp.port == 5000`; a capture filter
  uses `tcp port 5000`. TLS application data should be visible, but chat text
  should not be readable.

import hashlib
import logging
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

from protocol import (
    FILE_CHUNK_SIZE,
    ProtocolError,
    decode_file_chunk,
    make_file_abort_message,
    make_file_chunk_message,
    make_file_end_message,
    make_file_start_message,
    send_message,
)


logger = logging.getLogger(__name__)
FILE_TRANSFER_STATUSES = {"file_start", "file_chunk", "file_end", "file_abort"}
DEFAULT_DOWNLOAD_DIRECTORY = Path(__file__).resolve().parent / "downloads"
_CHECKSUM_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")
MAX_IGNORED_TRANSFERS = 256
_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{index}" for index in range(1, 10)),
    *(f"LPT{index}" for index in range(1, 10)),
}


class FileTransferError(ValueError):
    pass


@dataclass(frozen=True)
class FileSendRequest:
    path: Path
    sender: str
    receiver: str


class _IncomingTransfer:
    def __init__(
        self,
        sender,
        filename,
        size,
        checksum,
        destination,
        temporary_path,
        stream,
    ):
        self.sender = sender
        self.filename = filename
        self.size = size
        self.checksum = checksum
        self.destination = destination
        self.temporary_path = temporary_path
        self.stream = stream
        self.digest = hashlib.sha256()
        self.received = 0
        self.next_index = 0


def validate_file_name(filename):
    if not isinstance(filename, str) or not filename:
        raise FileTransferError("File name is missing.")
    if len(filename) > 255:
        raise FileTransferError("File name exceeds 255 characters.")
    if filename in {".", ".."} or any(
        character in '<>:"/\\|?*' or ord(character) < 32
        for character in filename
    ):
        raise FileTransferError("File name contains unsupported characters.")
    if filename.endswith((" ", ".")):
        raise FileTransferError("File name cannot end with a space or period.")
    if filename.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
        raise FileTransferError("File name is reserved by the operating system.")
    return filename


def _transfer_key(message):
    sender = message.get("sender")
    transfer_id = message.get("transfer_id")
    if not isinstance(sender, str) or not sender:
        raise FileTransferError("File transfer sender is invalid.")
    if (
        not isinstance(transfer_id, str)
        or not transfer_id
        or len(transfer_id) > 64
        or any(character.isspace() for character in transfer_id)
    ):
        raise FileTransferError("File transfer ID is invalid.")
    return sender.casefold(), transfer_id


def _hash_file(path):
    digest = hashlib.sha256()
    size = 0
    try:
        with path.open("rb") as source:
            while True:
                chunk = source.read(FILE_CHUNK_SIZE)
                if not chunk:
                    break
                digest.update(chunk)
                size += len(chunk)
    except OSError as exc:
        detail = exc.strerror or "I/O error"
        raise FileTransferError(
            f"Could not read selected file '{path.name}': {detail}"
        ) from exc
    return size, digest.hexdigest()


def send_file(sock, request, send_lock=None):
    source = Path(request.path).expanduser()
    if not source.is_file():
        raise FileTransferError(f"Selected file '{source.name}' does not exist.")
    filename = validate_file_name(source.name)
    size, checksum = _hash_file(source)
    transfer_id = uuid.uuid4().hex

    def transmit(message):
        if send_lock is None:
            send_message(sock, message)
        else:
            with send_lock:
                send_message(sock, message)

    transmit(
        make_file_start_message(
            request.sender,
            request.receiver,
            transfer_id,
            filename,
            size,
            checksum,
        ),
    )

    def abort(reason):
        transmit(
            make_file_abort_message(
                request.sender,
                request.receiver,
                transfer_id,
                reason,
            ),
        )

    sent = 0
    index = 0
    try:
        source_file = source.open("rb")
    except OSError as exc:
        detail = exc.strerror or "I/O error"
        reason = f"Could not reopen selected file '{filename}': {detail}"
        abort(reason)
        raise FileTransferError(reason) from exc

    with source_file:
        while True:
            try:
                chunk = source_file.read(FILE_CHUNK_SIZE)
            except OSError as exc:
                detail = exc.strerror or "I/O error"
                reason = f"Could not read selected file '{filename}': {detail}"
                abort(reason)
                raise FileTransferError(reason) from exc
            if not chunk:
                break
            if sent + len(chunk) > size:
                abort("Selected file changed while it was being sent.")
                raise FileTransferError("Selected file changed while it was being sent.")
            transmit(
                make_file_chunk_message(
                    request.sender,
                    request.receiver,
                    transfer_id,
                    index,
                    chunk,
                ),
            )
            sent += len(chunk)
            index += 1

    if sent != size:
        abort("Selected file changed while it was being sent.")
        raise FileTransferError("Selected file changed while it was being sent.")

    transmit(
        make_file_end_message(
            request.sender,
            request.receiver,
            transfer_id,
            sent,
        ),
    )
    return {"filename": filename, "receiver": request.receiver, "size": size}


class IncomingFileTransfers:
    def __init__(self, download_directory=DEFAULT_DOWNLOAD_DIRECTORY):
        self.download_directory = Path(download_directory)
        self.transfers = {}
        self.ignored = set()

    def handle(self, message):
        status = message.get("status")
        if status == "file_start":
            self._start(message)
            return None
        if status == "file_chunk":
            return self._write_chunk(message)
        if status == "file_end":
            return self._finish(message)
        if status == "file_abort":
            return self._abort(message)
        return None

    def _remember_ignored(self, key):
        if len(self.ignored) >= MAX_IGNORED_TRANSFERS:
            self.ignored.pop()
        self.ignored.add(key)

    def _reserve_destination(self, filename):
        stem = Path(filename).stem
        suffix = Path(filename).suffix
        index = 0
        while True:
            candidate_name = (
                filename
                if index == 0
                else f"{stem} ({index}){suffix}"
            )
            candidate = self.download_directory / candidate_name
            try:
                with candidate.open("xb"):
                    pass
                return candidate
            except FileExistsError:
                index += 1
            except OSError as exc:
                raise FileTransferError(f"Could not create download file: {exc}") from exc

    def _start(self, message):
        key = _transfer_key(message)
        if key in self.transfers:
            raise FileTransferError("File transfer ID is already active.")

        try:
            filename = validate_file_name(message.get("filename"))
            size = message.get("size")
            checksum = message.get("sha256")
            if not isinstance(size, int) or isinstance(size, bool) or size < 0:
                raise FileTransferError("File size is invalid.")
            if not isinstance(checksum, str) or not _CHECKSUM_PATTERN.fullmatch(checksum):
                raise FileTransferError("File checksum is invalid.")
            self.download_directory.mkdir(parents=True, exist_ok=True)
            destination = self._reserve_destination(filename)
            temporary_path = self.download_directory / f".classchat-{uuid.uuid4().hex}.part"
            try:
                stream = temporary_path.open("xb")
            except OSError:
                destination.unlink(missing_ok=True)
                raise
        except (FileTransferError, OSError) as exc:
            self._remember_ignored(key)
            if isinstance(exc, FileTransferError):
                raise
            raise FileTransferError(f"Could not prepare download: {exc}") from exc

        self.transfers[key] = _IncomingTransfer(
            message["sender"],
            filename,
            size,
            checksum.casefold(),
            destination,
            temporary_path,
            stream,
        )

    def _discard(self, key):
        transfer = self.transfers.pop(key, None)
        if transfer is None:
            return

        cleanup_errors = []
        if not transfer.stream.closed:
            try:
                transfer.stream.close()
            except OSError as exc:
                cleanup_errors.append(exc)
        for path in (transfer.temporary_path, transfer.destination):
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                cleanup_errors.append(exc)
        if cleanup_errors:
            raise FileTransferError(f"Could not clean up incomplete download: {cleanup_errors[0]}")

    def _fail(self, key, reason, ignore_until_end=True) -> NoReturn:
        if ignore_until_end:
            self._remember_ignored(key)
        self._discard(key)
        raise FileTransferError(reason)

    def _write_chunk(self, message):
        key = _transfer_key(message)
        if key in self.ignored:
            return None
        transfer = self.transfers.get(key)
        if transfer is None:
            self._remember_ignored(key)
            raise FileTransferError("Received a chunk for an unknown file transfer.")

        index = message.get("index")
        if not isinstance(index, int) or isinstance(index, bool) or index != transfer.next_index:
            self._fail(key, "File chunks arrived out of order.")
        try:
            chunk = decode_file_chunk(message)
        except ProtocolError as exc:
            self._fail(key, str(exc))
        if transfer.received + len(chunk) > transfer.size:
            self._fail(key, "Received more file data than declared.")
        try:
            transfer.stream.write(chunk)
        except OSError as exc:
            self._fail(key, f"Could not write downloaded file: {exc}")
        transfer.digest.update(chunk)
        transfer.received += len(chunk)
        transfer.next_index += 1
        return None

    def _finish(self, message):
        key = _transfer_key(message)
        if key in self.ignored:
            self.ignored.discard(key)
            return None
        transfer = self.transfers.get(key)
        if transfer is None:
            raise FileTransferError("Received an end marker for an unknown file transfer.")
        byte_count = message.get("byte_count")
        if (
            not isinstance(byte_count, int)
            or isinstance(byte_count, bool)
            or byte_count != transfer.size
            or transfer.received != transfer.size
        ):
            self._fail(
                key,
                "Received file byte count does not match the declared size.",
                ignore_until_end=False,
            )
        if transfer.digest.hexdigest() != transfer.checksum:
            self._fail(
                key,
                "Downloaded file checksum does not match.",
                ignore_until_end=False,
            )

        try:
            transfer.stream.flush()
            os.fsync(transfer.stream.fileno())
            transfer.stream.close()
            os.replace(transfer.temporary_path, transfer.destination)
        except OSError as exc:
            self._fail(
                key,
                f"Could not finalize downloaded file: {exc}",
                ignore_until_end=False,
            )
        self.transfers.pop(key)
        return {
            "filename": transfer.filename,
            "sender": transfer.sender,
            "path": str(transfer.destination),
            "size": transfer.size,
        }

    def _abort(self, message):
        key = _transfer_key(message)
        if key in self.ignored:
            self.ignored.discard(key)
            return None
        transfer = self.transfers.get(key)
        if transfer is None:
            return None
        self._discard(key)
        return {
            "filename": transfer.filename,
            "sender": transfer.sender,
            "reason": message.get("reason", "Sender canceled the transfer."),
        }

    def close(self):
        for key in tuple(self.transfers):
            try:
                self._discard(key)
            except FileTransferError:
                logger.exception("Could not remove incomplete file transfer %s", key[1])

import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
from pathlib import Path


DEFAULT_PASSWORD_PATH = Path(__file__).resolve().parent / "data" / "passwords.json"
PASSWORD_MIN_LENGTH = 12
PASSWORD_MAX_LENGTH = 128
PASSWORD_HASH_ITERATIONS = 600_000
PASSWORD_SALT_BYTES = 16
PASSWORD_HASH_BYTES = 32


class PasswordStoreError(ValueError):
    pass


class PasswordStore:
    def __init__(self, path=DEFAULT_PASSWORD_PATH, iterations=PASSWORD_HASH_ITERATIONS):
        self.path = Path(path)
        if (
            not isinstance(iterations, int)
            or isinstance(iterations, bool)
            or not 100_000 <= iterations <= 2_000_000
        ):
            raise PasswordStoreError("Password-hash iteration count is invalid.")
        self.iterations = iterations
        self.lock = threading.Lock()

    def authenticate_or_register(self, username, password, legacy_account=False):
        username_key = self._username_key(username)
        password_bytes = self._password_bytes(password)
        with self.lock:
            users = self._read()
            record = users.get(username_key)
            if record is not None:
                candidate = self._derive(
                    password_bytes,
                    bytes.fromhex(record["salt"]),
                    record["iterations"],
                )
                if not hmac.compare_digest(
                    candidate.hex(),
                    record["password_hash"],
                ):
                    return "invalid"
                return "authenticated"
            if legacy_account:
                return "legacy"

            users[username_key] = self._new_record(
                password_bytes,
                self.iterations,
            )
            self._write(users)
            return "created"

    def set_password(self, username, password):
        username_key = self._username_key(username)
        password_bytes = self._password_bytes(password)
        with self.lock:
            users = self._read()
            users[username_key] = self._new_record(
                password_bytes,
                self.iterations,
            )
            self._write(users)

    @staticmethod
    def _username_key(username):
        if (
            not isinstance(username, str)
            or not username.strip()
            or len(username.strip()) > 64
            or any(character.isspace() for character in username)
        ):
            raise PasswordStoreError("Username is invalid.")
        return username.strip().casefold()

    @staticmethod
    def _password_bytes(password):
        if (
            not isinstance(password, str)
            or len(password) < PASSWORD_MIN_LENGTH
            or len(password) > PASSWORD_MAX_LENGTH
            or not password.strip()
        ):
            raise PasswordStoreError(
                f"Password must be {PASSWORD_MIN_LENGTH}-{PASSWORD_MAX_LENGTH} characters."
            )
        return password.encode("utf-8")

    @staticmethod
    def _derive(password_bytes, salt, iterations):
        return hashlib.pbkdf2_hmac(
            "sha256",
            password_bytes,
            salt,
            iterations,
            dklen=PASSWORD_HASH_BYTES,
        )

    @classmethod
    def _new_record(cls, password_bytes, iterations):
        salt = secrets.token_bytes(PASSWORD_SALT_BYTES)
        return {
            "salt": salt.hex(),
            "iterations": iterations,
            "password_hash": cls._derive(
                password_bytes,
                salt,
                iterations,
            ).hex(),
        }

    def _read(self):
        if not self.path.exists():
            return {}
        try:
            with self.path.open("r", encoding="utf-8") as store_file:
                data = json.load(store_file)
        except (OSError, json.JSONDecodeError) as exc:
            raise PasswordStoreError(
                f"Could not read password store: {exc}"
            ) from exc

        users = data.get("users") if isinstance(data, dict) else None
        if not isinstance(users, dict):
            raise PasswordStoreError("Password store has an invalid format.")
        for username_key, record in users.items():
            if (
                not isinstance(username_key, str)
                or not username_key
                or username_key != username_key.casefold()
                or not isinstance(record, dict)
                or not isinstance(record.get("salt"), str)
                or not isinstance(record.get("password_hash"), str)
                or not isinstance(record.get("iterations"), int)
                or isinstance(record.get("iterations"), bool)
                or not 100_000 <= record["iterations"] <= 2_000_000
            ):
                raise PasswordStoreError("Password store has an invalid format.")
            try:
                salt = bytes.fromhex(record["salt"])
                password_hash = bytes.fromhex(record["password_hash"])
            except ValueError as exc:
                raise PasswordStoreError(
                    "Password store has an invalid format."
                ) from exc
            if (
                len(salt) != PASSWORD_SALT_BYTES
                or len(password_hash) != PASSWORD_HASH_BYTES
            ):
                raise PasswordStoreError("Password store has an invalid format.")
        return users

    def _write(self, users):
        temporary_path = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.path.parent,
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                delete=False,
            ) as temporary_file:
                temporary_path = Path(temporary_file.name)
                json.dump({"users": users}, temporary_file, indent=2)
                temporary_file.write("\n")
            os.replace(temporary_path, self.path)
            if os.name != "nt":
                os.chmod(self.path, 0o600)
        except OSError as exc:
            raise PasswordStoreError(
                f"Could not save password store: {exc}"
            ) from exc
        finally:
            if temporary_path is not None and temporary_path.exists():
                try:
                    temporary_path.unlink()
                except OSError as exc:
                    raise PasswordStoreError(
                        f"Could not remove temporary password-store file: {exc}"
                    ) from exc

import json
import os
import tempfile
import threading
from pathlib import Path


DEFAULT_REGISTERED_USER_PATH = (
    Path(__file__).resolve().parent / "data" / "registered_users.json"
)


class RegisteredUserStoreError(ValueError):
    pass


class RegisteredUserStore:
    def __init__(self, path=DEFAULT_REGISTERED_USER_PATH):
        self.path = Path(path)
        self.lock = threading.Lock()

    def register(self, username):
        username_key = self._username_key(username)
        with self.lock:
            usernames = self._read()
            if username_key not in usernames:
                usernames.add(username_key)
                self._write(usernames)

    def contains(self, username):
        username_key = self._username_key(username)
        with self.lock:
            return username_key in self._read()

    def all_users(self):
        with self.lock:
            return sorted(self._read())

    @staticmethod
    def _username_key(username):
        if (
            not isinstance(username, str)
            or not username.strip()
            or any(character.isspace() for character in username)
        ):
            raise RegisteredUserStoreError("Username is invalid.")
        return username.strip().casefold()

    def _read(self):
        if not self.path.exists():
            return set()
        try:
            with self.path.open("r", encoding="utf-8") as store_file:
                data = json.load(store_file)
        except (OSError, json.JSONDecodeError) as exc:
            raise RegisteredUserStoreError(
                f"Could not read registered-user store: {exc}"
            ) from exc

        if not isinstance(data, dict) or not isinstance(data.get("users"), list):
            raise RegisteredUserStoreError(
                "Registered-user store has an invalid format."
            )

        usernames = set()
        for username in data["users"]:
            try:
                username_key = self._username_key(username)
            except RegisteredUserStoreError as exc:
                raise RegisteredUserStoreError(
                    "Registered-user store has an invalid format."
                ) from exc
            if username_key in usernames:
                raise RegisteredUserStoreError(
                    "Registered-user store contains duplicate usernames."
                )
            usernames.add(username_key)
        return usernames

    def _write(self, usernames):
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
                json.dump({"users": sorted(usernames)}, temporary_file, indent=2)
                temporary_file.write("\n")
            os.replace(temporary_path, self.path)
        except OSError as exc:
            raise RegisteredUserStoreError(
                f"Could not save registered-user store: {exc}"
            ) from exc
        finally:
            if temporary_path is not None and temporary_path.exists():
                try:
                    temporary_path.unlink()
                except OSError as exc:
                    raise RegisteredUserStoreError(
                        f"Could not remove temporary registered-user file: {exc}"
                    ) from exc

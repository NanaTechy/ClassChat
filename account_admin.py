import argparse
import getpass
from pathlib import Path

from password_store import PasswordStore, PasswordStoreError
from registered_user_store import RegisteredUserStore, RegisteredUserStoreError


def main():
    parser = argparse.ArgumentParser(
        description="Set or reset a ClassChat account password."
    )
    parser.add_argument("username", help="registered username to reset")
    parser.add_argument(
        "--data-dir",
        type=Path,
        help="server data directory (default: project data directory)",
    )
    args = parser.parse_args()

    try:
        data_directory = (
            args.data_dir
            if args.data_dir is not None
            else Path(__file__).resolve().parent / "data"
        )
        registered_users = RegisteredUserStore(
            data_directory / "registered_users.json"
        )
        passwords = PasswordStore(data_directory / "passwords.json")
        if not registered_users.contains(args.username):
            parser.error("username is not in the server's registered-user list")
        password = getpass.getpass("New password: ")
        confirmation = getpass.getpass("Confirm new password: ")
        if password != confirmation:
            parser.error("passwords do not match")
        passwords.set_password(args.username, password)
    except (PasswordStoreError, RegisteredUserStoreError) as exc:
        parser.error(str(exc))

    print(f"Password updated for {args.username}.")


if __name__ == "__main__":
    main()

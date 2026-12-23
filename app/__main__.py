"""Command-line admin tools.

Run inside the container, e.g.:
    docker exec -it choremeleon python -m app create-admin
    docker exec -it choremeleon python -m app reset-admin-password
    docker exec choremeleon python -m app import-quizzes /app/data/quiz-import

`reset-admin-password` is the break-glass path when no admin can sign in
and email isn't working: there is no higher authority to email.
"""
from __future__ import annotations

import argparse
import getpass
import sys

from app import models
from app.admin import MIN_PASSWORD_LENGTH, _EMAIL_RE, create_admin, find_admin
from app.auth import hash_password
from app.database import SessionLocal, init_db


def _ask_password() -> str:
    while True:
        password = getpass.getpass(f"New password (min {MIN_PASSWORD_LENGTH} chars): ")
        if len(password) < MIN_PASSWORD_LENGTH:
            print("Too short.")
            continue
        if password != getpass.getpass("Repeat it: "):
            print("They don't match.")
            continue
        return password


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app", description="Choremeleon admin tools")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create-admin", help="create an admin account")
    create.add_argument("--email")
    reset = sub.add_parser("reset-admin-password", help="set a new password for an admin")
    reset.add_argument("--email")
    sub.add_parser("list-admins", help="list admin accounts")
    imp = sub.add_parser("import-quizzes", help="import reading quizzes (<id>.json + <id>.jpg cover) from a folder")
    imp.add_argument("folder")
    quo = sub.add_parser("import-quotes", help="add the book sentence behind each quiz answer, from a .json file")
    quo.add_argument("file")
    args = parser.parse_args(argv)

    init_db()
    db = SessionLocal()
    try:
        if args.command == "import-quizzes":
            from pathlib import Path

            from app.reading import import_folder

            folder = Path(args.folder)
            if not folder.is_dir():
                print(f"No such folder: {folder}", file=sys.stderr)
                return 1
            counts = import_folder(db, folder)
            print(", ".join(f"{n} {what}" for what, n in sorted(counts.items())) or "No .json files found.")
            return 1 if counts.get("failed") else 0

        if args.command == "import-quotes":
            import json
            from pathlib import Path

            from app.reading import import_quotes

            counts = import_quotes(db, json.loads(Path(args.file).read_text(encoding="utf-8")))
            print(", ".join(f"{n} {what}" for what, n in counts.items()))
            return 0

        if args.command == "list-admins":
            for a in db.query(models.AdminUser).order_by(models.AdminUser.email):
                print(f"{a.email}  {'active' if a.is_active else 'inactive'}")
            return 0

        email = (args.email or input("Admin email: ")).strip().lower()
        if not _EMAIL_RE.match(email):
            print("That doesn't look like an email address.", file=sys.stderr)
            return 1
        existing = find_admin(db, email)

        if args.command == "create-admin":
            if existing:
                print(f"{email} is already an admin. Use reset-admin-password.", file=sys.stderr)
                return 1
            create_admin(db, email, _ask_password())
            print(f"Admin {email} created. Sign in at /admin/login.")
            return 0

        if existing is None:
            print(f"No admin with email {email}.", file=sys.stderr)
            return 1
        existing.password_hash = hash_password(_ask_password())
        existing.is_active = True
        db.commit()
        print(f"Password for {email} changed.")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())

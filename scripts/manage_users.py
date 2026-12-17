"""Manage member accounts (the only password logins).

Members must also be listed in MEMBER_EMAILS in .env, or they cannot sign in.

  python -m scripts.manage_users add EMAIL [--generate]   create / reset password
  python -m scripts.manage_users list
  python -m scripts.manage_users remove EMAIL

--generate prints a random password (hand it over privately; the member can
change it from the UI). Without it you are prompted for one.
"""
from __future__ import annotations

import argparse
import getpass
import secrets
import sys

from sqlalchemy import select

from app import config
from app.auth import MIN_PASSWORD_LEN, MEMBER_ROLES, hash_password
from app.db import init_db, session_scope
from app.models import User


def _add(email: str, generate: bool) -> int:
    email = email.strip().lower()
    if email not in config.MEMBER_EMAILS:
        print(f"warning: {email} is not in MEMBER_EMAILS; add it to .env or "
              f"this account cannot sign in", file=sys.stderr)
    if generate:
        pw = secrets.token_urlsafe(15)
    else:
        pw = getpass.getpass(f"password for {email}: ")
        if pw != getpass.getpass("again: "):
            print("passwords differ", file=sys.stderr)
            return 1
    if len(pw) < MIN_PASSWORD_LEN:
        print(f"password must be at least {MIN_PASSWORD_LEN} characters",
              file=sys.stderr)
        return 1
    with session_scope() as s:
        u = s.scalars(select(User).where(User.email == email)).first()
        if u is None:
            s.add(User(email=email, password_hash=hash_password(pw), role="member"))
            action = "created"
        else:
            u.password_hash = hash_password(pw)
            u.role = "member"
            action = "password reset for"
    print(f"{action} member {email}")
    if generate:
        print(f"password: {pw}")
    return 0


def _list() -> int:
    with session_scope() as s:
        for u in s.scalars(select(User).where(User.role.in_(MEMBER_ROLES))):
            ok = "ok" if u.email in config.MEMBER_EMAILS else "NOT IN MEMBER_EMAILS"
            print(f"{u.email}\t{u.role}\t{ok}")
    return 0


def _remove(email: str) -> int:
    email = email.strip().lower()
    with session_scope() as s:
        u = s.scalars(select(User).where(User.email == email)).first()
        if u is None or u.role not in MEMBER_ROLES:
            print(f"no member {email}", file=sys.stderr)
            return 1
        s.delete(u)
    print(f"removed member {email}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("email")
    a.add_argument("--generate", action="store_true")
    sub.add_parser("list")
    r = sub.add_parser("remove")
    r.add_argument("email")
    args = ap.parse_args(argv)
    init_db()
    if args.cmd == "add":
        return _add(args.email, args.generate)
    if args.cmd == "list":
        return _list()
    return _remove(args.email)


if __name__ == "__main__":
    sys.exit(main())

"""Admin commands: python -m app.cli <command>"""

import argparse
import getpass
import logging
import sys
from datetime import datetime

from sqlalchemy import select

from app.auth import (
    VALID_ROLES,
    check_password_policy,
    create_api_client,
    create_user,
    end_all_sessions,
    hash_password,
    revoke_api_client,
)
from app.db import init_db, session_scope
from app.models import ApiClient, User


def _read_password(from_stdin: bool) -> str:
    if from_stdin:
        return sys.stdin.readline().rstrip("\n")
    first = getpass.getpass("Password: ")
    if getpass.getpass("Repeat password: ") != first:
        raise ValueError("Passwords do not match")
    return first


def _csv(value: str | None) -> list[str]:
    return [v.strip() for v in (value or "").replace(",", " ").split() if v.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-db", help="Create database tables")
    ck = sub.add_parser("create-key", help="Create an API key for a client")
    ck.add_argument("name")
    ck.add_argument("--scopes", default="read", help='Space-separated: "read" or "read read:cost"')
    ck.add_argument("--rate-limit", type=int, help="Requests per minute (default: API_RATE_LIMIT_PER_MINUTE)")
    ck.add_argument("--daily-quota", type=int, help="Requests per UTC day (default: unlimited)")
    ck.add_argument("--origins", help="Comma-separated websites allowed to call from a browser")
    ck.add_argument("--ips", help="Comma-separated IPs/CIDRs allowed (default: any)")
    ck.add_argument("--expires", type=datetime.fromisoformat, help="Expiry, ISO date/time, e.g. 2027-06-30")
    cu = sub.add_parser("create-user", help="Create an admin console user")
    cu.add_argument("email")
    cu.add_argument("--name", default="")
    cu.add_argument("--role", choices=sorted(VALID_ROLES), default="admin")
    cu.add_argument("--password-stdin", action="store_true", help="Read the password from stdin")
    sp = sub.add_parser("set-password", help="Reset a console user's password")
    sp.add_argument("email")
    sp.add_argument("--password-stdin", action="store_true")
    sub.add_parser("list-users", help="List console users")
    sub.add_parser("list-keys", help="List API clients")
    rk = sub.add_parser("revoke-key", help="Revoke an API client by id")
    rk.add_argument("id", type=int)
    sy = sub.add_parser("sync", help="Run a sync now")
    sy.add_argument("kind", choices=["full", "quick"])
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if args.cmd == "init-db":
        init_db()
        print("Database tables are ready.")
        return 0

    if args.cmd == "create-key":
        with session_scope() as s:
            try:
                client, raw = create_api_client(
                    s, args.name, args.scopes,
                    rate_limit_per_minute=args.rate_limit, daily_quota=args.daily_quota,
                    allowed_origins=_csv(args.origins), allowed_ips=_csv(args.ips), expires_at=args.expires,
                )
            except ValueError as e:
                print(e, file=sys.stderr)
                return 1
        print(f"Created client #{client.id} '{client.name}' scopes='{client.scopes}'")
        print(f"API key (shown once, store it securely):\n{raw}")
        return 0

    if args.cmd == "list-keys":
        with session_scope() as s:
            for c in s.scalars(select(ApiClient).order_by(ApiClient.id)):
                state = "active" if c.active else "revoked"
                print(f"#{c.id}\t{c.name}\t{c.key_prefix}…\t{c.scopes}\t{state}\tlast used: {c.last_used_at or '-'}")
        return 0

    if args.cmd == "revoke-key":
        with session_scope() as s:
            client = s.get(ApiClient, args.id)
            if client is None:
                print(f"No client #{args.id}", file=sys.stderr)
                return 1
            revoke_api_client(s, client)
        print(f"Revoked client #{args.id}")
        return 0

    if args.cmd == "create-user":
        try:
            password = _read_password(args.password_stdin)
            with session_scope() as s:
                user = create_user(s, args.email, password, args.role, args.name)
        except ValueError as e:
            print(e, file=sys.stderr)
            return 1
        print(f"Created {user.role} #{user.id} {user.email}. Sign in at /admin")
        return 0

    if args.cmd == "set-password":
        with session_scope() as s:
            user = s.query(User).filter(User.email == args.email.strip().lower()).first()
            if user is None:
                print(f"No user {args.email}", file=sys.stderr)
                return 1
            try:
                password = _read_password(args.password_stdin)
                check_password_policy(password)
            except ValueError as e:
                print(e, file=sys.stderr)
                return 1
            user.password_hash = hash_password(password)
            end_all_sessions(s, user.id)
            s.commit()
        print(f"Password updated for {user.email}; their sessions were signed out.")
        return 0

    if args.cmd == "list-users":
        with session_scope() as s:
            for u in s.scalars(select(User).order_by(User.id)):
                state = "active" if u.active else "disabled"
                print(f"#{u.id}\t{u.email}\t{u.role}\t{state}\tlast login: {u.last_login_at or '-'}")
        return 0

    if args.cmd == "sync":
        from app.sync.service import run_sync

        init_db()
        run = run_sync(args.kind)
        if run is None:
            print("Another sync is already running.", file=sys.stderr)
            return 1
        print(f"Sync #{run.id} ({run.kind}) {run.status}: {run.products_upserted} products, "
              f"{run.options_upserted} options, {run.stock_rows_upserted} stock rows, {run.api_calls} API calls")
        if run.error:
            print(run.error, file=sys.stderr)
        return 0 if run.status == "success" else 1

    return 1


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""One-time interactive token bootstrap for Peloton (Auth0) & Garmin Connect (garth) on Beelink.

Saves persistent OAuth tokens under ~/.hermes/state/peloton-garmin-sync/ so the host
cron job (`sync_dispatch.py`) can run completely headlessly without storing plaintext passwords.

Examples:
  # Authenticate both Peloton and Garmin interactively:
  python3 scripts/auth_setup.py --all

  # Re-authenticate only Garmin (supports MFA prompt or Cloudflare service-ticket fallback):
  python3 scripts/auth_setup.py --garmin
  python3 scripts/auth_setup.py --garmin --garmin-ticket "ST-12345678-..."

  # Re-authenticate only Peloton (password grant or pasted browser Bearer/refresh token):
  python3 scripts/auth_setup.py --peloton
  python3 scripts/auth_setup.py --peloton --peloton-token "<bearer_jwt>" --peloton-refresh "<refresh>"

  # Verify saved tokens work:
  python3 scripts/auth_setup.py --check
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from garmin_client import GarminClient
from peloton_client import PelotonClient

HERMES_HOME = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))).expanduser()
DEFAULT_STATE_DIR = HERMES_HOME / "state" / "peloton-garmin-sync"


def load_dotenv(env_path: Path) -> None:
    if not env_path.is_file():
        return
    for raw in env_path.read_text(errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def setup_peloton(
    token_path: Path,
    access_token: str = "",
    refresh_token: str = "",
) -> None:
    client = PelotonClient(token_path)
    if access_token:
        tokens = client.save_manual_tokens(access_token, refresh_token=refresh_token or None)
        print(f"[Peloton] Saved manual token to {token_path} (user_id={tokens.get('user_id')})")
        return

    email = os.environ.get("PELOTON_USERNAME") or input("Peloton email/username: ").strip()
    password = os.environ.get("PELOTON_PASSWORD") or getpass.getpass("Peloton password: ")
    tokens = client.login_with_password(email, password)
    print(f"[Peloton] Logged in and saved tokens to {token_path} (user_id={tokens.get('user_id')})")


def setup_garmin(token_dir: Path, service_ticket: str = "") -> None:
    import garth
    from garminconnect import Garmin

    token_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(token_dir, 0o700)

    if service_ticket:
        garth.login(service_ticket.strip())
        garth.save(str(token_dir))
        api = Garmin()
        api.login(str(token_dir))
        print(f"[Garmin] Exchanged service ticket and saved tokens to {token_dir}")
        return

    email = os.environ.get("GARMIN_EMAIL") or input("Garmin Connect email: ").strip()
    password = os.environ.get("GARMIN_PASSWORD") or getpass.getpass("Garmin Connect password: ")

    def prompt_mfa() -> str:
        return input("Garmin MFA code: ").strip()

    api = Garmin(email=email, password=password, prompt_mfa=prompt_mfa)
    api.login()
    api.garth.dump(str(token_dir))
    for item in token_dir.iterdir():
        if item.is_file():
            os.chmod(item, 0o600)
    print(f"[Garmin] Logged in and saved OAuth tokens to {token_dir}")


def check_tokens(state_dir: Path) -> int:
    ok = True
    peloton_path = state_dir / "peloton_tokens.json"
    garmin_dir = state_dir / "garmin_tokens"

    try:
        pc = PelotonClient(peloton_path)
        me = pc.get_me()
        print(f"[Peloton] OK — user={me.get('username') or me.get('id')}")
    except Exception as exc:
        print(f"[Peloton] FAIL — {exc}", file=sys.stderr)
        ok = False

    try:
        gc = GarminClient(garmin_dir)
        acts = gc.get_recent_activities(limit=3)
        print(f"[Garmin]  OK — fetched {len(acts)} recent activities")
    except Exception as exc:
        print(f"[Garmin]  FAIL — {exc}", file=sys.stderr)
        ok = False

    return 0 if ok else 1


def main() -> None:
    load_dotenv(HERMES_HOME / ".env")

    p = argparse.ArgumentParser(description="Bootstrap Peloton & Garmin OAuth tokens on Beelink")
    p.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    p.add_argument("--all", action="store_true", help="Authenticate both Peloton and Garmin")
    p.add_argument("--peloton", action="store_true", help="Authenticate Peloton")
    p.add_argument("--garmin", action="store_true", help="Authenticate Garmin Connect")
    p.add_argument("--peloton-token", default="", help="Manual Peloton Bearer JWT (bypass password grant)")
    p.add_argument("--peloton-refresh", default="", help="Optional Peloton Auth0 refresh_token")
    p.add_argument("--garmin-ticket", default="", help="Manual Garmin SSO serviceTicketId (ST-...)")
    p.add_argument("--check", action="store_true", help="Verify saved tokens against both APIs")
    args = p.parse_args()

    if not any([args.all, args.peloton, args.garmin, args.check]):
        p.print_help()
        sys.exit(2)

    if args.all or args.peloton:
        setup_peloton(
            args.state_dir / "peloton_tokens.json",
            access_token=args.peloton_token,
            refresh_token=args.peloton_refresh,
        )

    if args.all or args.garmin:
        setup_garmin(
            args.state_dir / "garmin_tokens",
            service_ticket=args.garmin_ticket,
        )

    if args.check or args.all or args.peloton or args.garmin:
        sys.exit(check_tokens(args.state_dir))


if __name__ == "__main__":
    main()

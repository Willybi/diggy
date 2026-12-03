#!/usr/bin/env python
"""OPS: check / renew the Beatport API v4 token (E3).

Operator tool around ``beatport.auth`` — the module that owns the shared OAuth
token in Redis (``beatport:token``). Read-only towards the Diggy database (no DB
access at all); it only talks to Beatport and to Redis.

Actions (mutually exclusive, ``--check`` by default):
  --check    obtain a valid token (refresh/login if needed), then GET
             ``/my/account`` with it and print the masked username + expiry.
  --login    force a full login (``refresh(force_login=True)``). This is an
             explicit operator action, so it first CLOSES the circuit breaker
             (e.g. after fixing a wrong password in .env): one login attempt.
  --refresh  refresh the token (falls back to a login if the refresh fails).
  --status   print ``status()`` (never contains a token).

Exit code 0 on success, 1 on failure. Secrets are never printed.

Usage (from the VPS — ships in the image under api/):
    docker compose exec api python scripts/beatport_auth.py            # --check
    docker compose exec api python scripts/beatport_auth.py --status
    docker compose exec api python scripts/beatport_auth.py --login
"""

import argparse
import json
import logging
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))  # server/api -> beatport

import requests
from beatport.auth import (
    API_BASE,
    HTTP_TIMEOUT,
    USER_AGENT,
    BeatportAuthError,
    _mask,
    get_auth,
)

logger = logging.getLogger(__name__)


def _fmt_epoch(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def _check(auth) -> int:
    token = auth.get_access_token()
    resp = requests.get(
        f"{API_BASE}/my/account",
        headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT},
        timeout=HTTP_TIMEOUT,
    )
    if resp.status_code == 401:
        auth.invalidate(token)
        print("ÉCHEC : /my/account a répondu 401 (jeton invalidé, relancer --check)")
        return 1
    if resp.status_code != 200:
        print(f"ÉCHEC : /my/account a répondu HTTP {resp.status_code}")
        return 1
    try:
        username = resp.json().get("username")
    except ValueError:
        username = None
    expires = auth.status().get("token_expires_at")
    print(f"OK : compte {_mask(username)}, jeton valide jusqu'à {expires}")
    return 0


def main(action: str) -> int:
    auth = get_auth()
    try:
        if action == "status":
            print(json.dumps(auth.status(), indent=2))
            return 0
        if action == "login":
            auth.reset_circuit()
            result = auth.refresh(force_login=True)
            print(f"OK : {result['action']}, expire le {_fmt_epoch(result['expires_at'])}")
            return 0
        if action == "refresh":
            result = auth.refresh()
            print(f"OK : {result['action']}, expire le {_fmt_epoch(result['expires_at'])}")
            return 0
        return _check(auth)
    except BeatportAuthError as exc:
        print(f"ÉCHEC : {exc}")
        return 1
    except requests.RequestException as exc:
        print(f"ÉCHEC réseau : {type(exc).__name__}")
        return 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(
        description="Check or renew the Beatport API v4 token (beatport.auth). "
        "No Diggy DB access. Defaults to --check."
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", dest="action", action="store_const", const="check",
                       help="get a token then GET /my/account (default)")
    group.add_argument("--login", dest="action", action="store_const", const="login",
                       help="force a full login (closes the circuit breaker first)")
    group.add_argument("--refresh", dest="action", action="store_const", const="refresh",
                       help="refresh the token (re-login if the refresh fails)")
    group.add_argument("--status", dest="action", action="store_const", const="status",
                       help="print the auth status (no secret)")
    parser.set_defaults(action="check")
    args = parser.parse_args()
    sys.exit(main(args.action))

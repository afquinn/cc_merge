#!/usr/bin/env python3
"""Weekly credit card transaction pull from SimpleFIN Bridge -> CSV import folder.

Usage:
    python3 simplefin_weekly.py setup          # one time: claim token, store access URL in Keychain
    python3 simplefin_weekly.py setup --token-file path/to/token   # read token from a file
    python3 simplefin_weekly.py fetch          # weekly job (default)

The setup token defaults to secrets/simpfinbridge next to this script; if that
file is missing, setup prompts for the token instead.
    python3 simplefin_weekly.py fetch --days 60 --out path/to/folder

Standard library only. macOS only (uses the Keychain via the `security` CLI).
"""
import argparse
import base64
import csv
import getpass
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

SERVICE = "simplefin-access-url"
ACCOUNT = "simplefin"
STATE_DIR = Path.home() / ".simplefin"
SEEN_FILE = STATE_DIR / "seen.json"
DEFAULT_OUT = Path(__file__).resolve().parent / "SimpleFin_Imports"
DEFAULT_TOKEN_FILE = Path(__file__).resolve().parent / "secrets" / "simpfinbridge"
# SimpleFIN sits behind Cloudflare, which rejects urllib's default
# "Python-urllib/x.y" User-Agent with a 403.
USER_AGENT = "simplefin-weekly/1.0"
DEFAULT_DAYS = 30  # SimpleFIN caps a single request at roughly 90 days
CSV_FIELDS = ["date", "account", "institution", "description", "amount",
              "currency", "account_id", "transaction_id"]


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def log(msg):
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def notify(msg):
    """macOS notification so a silent failure doesn't go unnoticed."""
    safe = msg.replace("\\", "\\\\").replace('"', "'")
    script = f'display notification "{safe}" with title "SimpleFIN statement job"'
    subprocess.run(["osascript", "-e", script], check=False)


def keychain_get():
    r = subprocess.run(
        ["security", "find-generic-password", "-s", SERVICE, "-a", ACCOUNT, "-w"],
        capture_output=True, text=True)
    if r.returncode != 0:
        return None
    return r.stdout.strip()


def keychain_set(value):
    # Note: the value is briefly visible in this process's argv. Acceptable on a
    # single-user personal machine; revoke the SimpleFIN connection if in doubt.
    subprocess.run(
        ["security", "add-generic-password", "-s", SERVICE, "-a", ACCOUNT,
         "-U", "-w", value],
        check=True)


def load_seen():
    try:
        return set(json.loads(SEEN_FILE.read_text()))
    except (FileNotFoundError, json.JSONDecodeError):
        return set()


def save_seen(seen):
    STATE_DIR.mkdir(mode=0o700, exist_ok=True)
    tmp = SEEN_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(sorted(seen)))
    os.replace(tmp, SEEN_FILE)


# --------------------------------------------------------------------------
# setup: exchange the one-time setup token for an access URL
# --------------------------------------------------------------------------
def read_token(token_file):
    """Setup token from token_file if it exists, otherwise a hidden prompt."""
    if token_file.is_file():
        if token_file.stat().st_mode & 0o077:
            log(f"warning: {token_file} is readable by other users; run: chmod 600 {token_file}")
        log(f"reading setup token from {token_file}")
        return token_file.read_text().strip()
    return getpass.getpass("Paste your SimpleFIN setup token (input hidden): ").strip()


def cmd_setup(token_file):
    token = read_token(token_file)
    if not token:
        sys.exit("Setup token is empty.")
    try:
        claim_url = base64.b64decode(token, validate=False).decode("utf-8").strip()
    except Exception:
        sys.exit("That doesn't look like a valid setup token.")
    if not claim_url.startswith("https://"):
        sys.exit("Decoded claim URL is not https; refusing to continue.")

    req = urllib.request.Request(claim_url, data=b"", method="POST",
                                 headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            access_url = resp.read().decode("utf-8").strip()
    except urllib.error.HTTPError as e:
        sys.exit(f"Claim failed (HTTP {e.code}). Setup tokens are single use; "
                 "create a new one in the SimpleFIN dashboard and retry.")
    if not access_url.startswith("https://"):
        sys.exit("Unexpected response when claiming token.")

    keychain_set(access_url)
    STATE_DIR.mkdir(mode=0o700, exist_ok=True)
    print("Access URL stored in your login Keychain. The setup token is now spent; "
          f"you can delete {token_file}.")


# --------------------------------------------------------------------------
# fetch
# --------------------------------------------------------------------------
def fetch_accounts(access_url, start_epoch):
    parts = urllib.parse.urlsplit(access_url)
    user = urllib.parse.unquote(parts.username or "")
    pw = urllib.parse.unquote(parts.password or "")
    host = parts.hostname + (f":{parts.port}" if parts.port else "")
    base = f"{parts.scheme}://{host}{parts.path.rstrip('/')}"
    url = base + "/accounts?" + urllib.parse.urlencode({"start-date": int(start_epoch)})

    auth = base64.b64encode(f"{user}:{pw}".encode()).decode()
    req = urllib.request.Request(url, headers={"Authorization": f"Basic {auth}",
                                               "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        hint = {
            402: "payment required: check your SimpleFIN subscription",
            403: "access denied: the connection may have been revoked or expired",
        }.get(e.code, "see SimpleFIN docs")
        raise RuntimeError(f"SimpleFIN returned HTTP {e.code} ({hint})")


def server_messages(data):
    """Handle both the older 'errors' (strings) and newer 'errlist' (objects)."""
    out = []
    for item in (data.get("errors") or []) + (data.get("errlist") or []):
        out.append(item.get("msg", str(item)) if isinstance(item, dict) else str(item))
    return out


def cmd_fetch(days, out_dir):
    access_url = keychain_get()
    if not access_url:
        raise RuntimeError("No access URL in Keychain. Run: simplefin_weekly.py setup")

    start = datetime.now() - timedelta(days=days)
    data = fetch_accounts(access_url, start.timestamp())

    problems = server_messages(data)
    accounts = data.get("accounts", [])
    if problems:
        # Typically "reconnect this institution" notices. Surface, but keep going
        # so healthy accounts still get imported.
        notify("SimpleFIN: " + "; ".join(problems)[:200])
        for p in problems:
            log(f"server message: {p}")

    seen = load_seen()
    rows, new_keys, total_returned = [], set(), 0
    for acct in accounts:
        org = (acct.get("org") or {})
        inst = org.get("name") or org.get("domain") or ""
        acct_id = acct.get("id", "")
        txns = acct.get("transactions") or []
        total_returned += len(txns)
        for t in txns:
            if t.get("pending"):
                continue
            key = f"{acct_id}:{t.get('id')}"
            if key in seen or key in new_keys:
                continue
            new_keys.add(key)
            posted = datetime.fromtimestamp(int(t["posted"])).strftime("%Y-%m-%d")
            rows.append({
                "date": posted,
                "account": acct.get("name", ""),
                "institution": inst,
                "description": (t.get("description") or "").strip(),
                "amount": t.get("amount", ""),
                "currency": acct.get("currency", ""),
                "account_id": acct_id,
                "transaction_id": t.get("id", ""),
            })

    if total_returned == 0:
        raise RuntimeError("SimpleFIN returned zero transactions across all accounts; "
                           "a connection may need to be re-linked.")

    log(f"{len(accounts)} accounts, {total_returned} transactions in window, "
        f"{len(rows)} new")
    if not rows:
        return

    rows.sort(key=lambda r: (r["date"], r["account"]))
    out_dir.mkdir(parents=True, exist_ok=True)
    final = out_dir / f"transactions-{datetime.now():%Y%m%d-%H%M%S}.csv"
    fd, tmp_name = tempfile.mkstemp(dir=out_dir, suffix=".tmp")
    with os.fdopen(fd, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp_name, final)

    # Only mark as seen after the CSV is safely on disk.
    save_seen(seen | new_keys)
    log(f"wrote {final}")


# --------------------------------------------------------------------------
def main():
    os.umask(0o077)
    ap = argparse.ArgumentParser()
    ap.add_argument("command", nargs="?", default="fetch", choices=["setup", "fetch"])
    ap.add_argument("--days", type=int, default=DEFAULT_DAYS)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_FILE,
                    help="setup token file (setup only)")
    args = ap.parse_args()

    if args.command == "setup":
        cmd_setup(args.token_file.expanduser())
        return
    try:
        cmd_fetch(min(args.days, 90), args.out.expanduser())
    except Exception as e:
        log(f"ERROR: {e}")
        notify(str(e)[:200])
        sys.exit(1)


if __name__ == "__main__":
    main()

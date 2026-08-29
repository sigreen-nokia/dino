#!/usr/bin/env python3
"""
po_manager.py - Bulk enable/disable Protected Objects via the Deepfield API.

Usage:
    po_manager.py --disable                  Snapshot all PO enabled states, then disable all
    po_manager.py --enable-previous          Re-enable only the POs that were enabled at snapshot time
    po_manager.py --enable-all               Enable every PO regardless of snapshot

Authentication (pick one, in priority order):
    --url / --token   CLI flags
    DF_URL / DF_TOKEN environment variables
    .env file in the same directory as this script

State file (default: .po_state.env in the script directory):
    Override with --state-file <path>
"""

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Optional

import urllib3
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# Lab certs are self-signed/hostname-mismatched — disable verification globally
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------
SCRIPT_DIR = Path(__file__).parent
DEFAULT_STATE_FILE = SCRIPT_DIR / ".po_state.env"
PAGE_SIZE = 100          # items per GET request
DEFAULT_CONCURRENCY = 10 # concurrent PATCH workers

# ---------------------------------------------------------------------------
# .env loader (minimal, no third-party dotenv required)
# ---------------------------------------------------------------------------

def _load_dotenv(path: Path) -> None:
    """Load KEY=VALUE pairs from a .env file into os.environ (no overwrite)."""
    if not path.exists():
        return
    with path.open() as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            os.environ.setdefault(key, value)


# Try loading .env from script directory for API credentials
_load_dotenv(SCRIPT_DIR / ".env")


# ---------------------------------------------------------------------------
# HTTP session with retry
# ---------------------------------------------------------------------------

def _make_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({
        "Content-Type": "application/json",
        "Accept": "application/json",
    })
    session.verify = False
    retry = Retry(
        total=3,
        backoff_factor=1,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET", "PATCH"],
    )
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.mount("http://", HTTPAdapter(max_retries=retry))
    return session


def _url(base_url: str, path: str, token: str) -> str:
    """Append api_key auth to a URL."""
    return f"{base_url}{path}?api_key={token}"


# ---------------------------------------------------------------------------
# API helpers
# ---------------------------------------------------------------------------

def fetch_all_pos(base_url: str, session: requests.Session, token: str) -> list[dict]:
    """Paginate through GET /api/defender/protected-objects and return all POs."""
    endpoint = _url(base_url, "/api/defender/protected-objects", token)
    all_pos: list[dict] = []
    offset = 0

    while True:
        params = {
            "limit": PAGE_SIZE,
            "offset": offset,
            "expand": "false",   # we only need id + enabled; skip heavy expand
        }
        resp = session.get(endpoint, params=params, timeout=30)
        resp.raise_for_status()
        data = resp.json()

        entities: list[dict] = data.get("entities", [])
        all_pos.extend(entities)

        total: int = data.get("total", 0)
        offset += len(entities)

        print(f"  fetched {offset}/{total} POs ...", end="\r", flush=True)

        if offset >= total or not entities:
            break

    print()  # newline after the progress line
    return all_pos


def patch_po_enabled(
    base_url: str,
    session: requests.Session,
    token: str,
    po_id: int,
    enabled: bool,
) -> tuple[int, bool]:
    """PATCH a single PO's enabled flag. Returns (po_id, success)."""
    url = _url(base_url, f"/api/defender/protected-objects/{po_id}", token)
    resp = session.patch(url, json={"enabled": enabled}, timeout=15)
    if resp.status_code not in (200, 204):
        print(f"  WARNING: PATCH PO {po_id} returned {resp.status_code}: {resp.text[:120]}")
        return (po_id, False)
    return (po_id, True)


def bulk_patch_po(
    base_url: str,
    session: requests.Session,
    token: str,
    po_ids: list[int],
    enabled: bool,
    chunk_size: int = 1000,
) -> None:
    """Use the bulk update API to set enabled state in large chunks."""
    total = len(po_ids)
    if total == 0:
        return
    url = _url(base_url, "/api/defender/protected-objects/bulk/update", token)
    # Deduplicate while preserving order
    po_ids = list(dict.fromkeys(po_ids))
    total = len(po_ids)
    done = 0
    for i in range(0, total, chunk_size):
        chunk = po_ids[i:i + chunk_size]
        payload = {
            "ids": chunk,
            "data": {"enabled": enabled},
            "dry_run": False,
            "strict": False,
        }
        resp = session.patch(url, json=payload, timeout=120)
        if resp.status_code not in (200, 204):
            print(f"  WARNING: bulk PATCH returned {resp.status_code}: {resp.text[:200]}")
        done += len(chunk)
        result = resp.json() if resp.ok else {}
        updated = result.get("summary", {}).get("updated", 0 if not resp.ok else len(chunk))
        errors = result.get("summary", {}).get("errors", 0)
        label = "enabled" if enabled else "disabled"
        print(f"  {done}/{total} {label} (chunk updated={updated}, errors={errors})", flush=True)


def patch_po_bulk(
    base_url: str,
    session: requests.Session,
    token: str,
    po_ids: list[int],
    enabled: bool,
    concurrency: int,
    label: str,
) -> None:
    """PATCH a list of PO IDs concurrently, printing progress."""
    total = len(po_ids)
    if total == 0:
        return
    done = 0
    failed = 0
    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        futures = {
            executor.submit(patch_po_enabled, base_url, session, token, po_id, enabled): po_id
            for po_id in po_ids
        }
        for future in as_completed(futures):
            _, success = future.result()
            done += 1
            if not success:
                failed += 1
            if done % 100 == 0 or done == total:
                print(f"  {done}/{total} {label} ...", flush=True)
    if failed:
        print(f"  WARNING: {failed} PATCH requests failed.")


# ---------------------------------------------------------------------------
# State file helpers
# ---------------------------------------------------------------------------

def save_state(pos: list[dict], state_file: Path) -> None:
    """
    Persist PO enabled states to a .env-style file:
        PO_STATE_<id>=true|false
    """
    state_file.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# po_manager snapshot — do not edit manually",
        f"# captured: {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}",
        f"# total_pos: {len(pos)}",
    ]
    for po in pos:
        po_id = po["id"]
        enabled = str(po.get("enabled", False)).lower()
        lines.append(f"PO_STATE_{po_id}={enabled}")
    state_file.write_text("\n".join(lines) + "\n")
    print(f"Saved state for {len(pos)} POs → {state_file}")


def load_state(state_file: Path) -> dict[int, bool]:
    """Return {po_id: was_enabled} from the state file."""
    if not state_file.exists():
        print(f"ERROR: state file not found: {state_file}", file=sys.stderr)
        print("Run --disable first to capture a snapshot.", file=sys.stderr)
        sys.exit(1)

    state: dict[int, bool] = {}
    with state_file.open() as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            if key.startswith("PO_STATE_"):
                try:
                    po_id = int(key[len("PO_STATE_"):])
                    state[po_id] = value.strip().lower() == "true"
                except ValueError:
                    pass
    return state


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------

def do_disable(base_url: str, session: requests.Session, token: str, state_file: Path, concurrency: int) -> None:
    print("Fetching all Protected Objects ...")
    pos = fetch_all_pos(base_url, session, token)
    print(f"Total POs fetched: {len(pos)}")

    save_state(pos, state_file)

    already_disabled = [p for p in pos if not p.get("enabled", False)]
    to_disable = [p for p in pos if p.get("enabled", False)]

    print(f"Already disabled: {len(already_disabled)}")
    print(f"Disabling {len(to_disable)} POs via bulk API ...")
    bulk_patch_po(base_url, session, token, [p["id"] for p in to_disable], False)
    print(f"Done. {len(to_disable)} POs disabled.")


def do_enable_previous(base_url: str, session: requests.Session, token: str, state_file: Path, concurrency: int) -> None:
    state = load_state(state_file)
    previously_enabled = {po_id for po_id, was_on in state.items() if was_on}
    previously_disabled = {po_id for po_id, was_on in state.items() if not was_on}

    print(f"State file has {len(state)} POs: {len(previously_enabled)} enabled, {len(previously_disabled)} disabled.")

    # Fetch current list to find IDs that still exist
    print("Fetching current Protected Objects ...")
    current_pos = fetch_all_pos(base_url, session, token)
    current_map = {po["id"]: po for po in current_pos}

    to_enable = [po_id for po_id in previously_enabled if po_id in current_map]
    to_disable = [po_id for po_id in previously_disabled if po_id in current_map and current_map[po_id].get("enabled", False)]

    missing = [po_id for po_id in state if po_id not in current_map]
    if missing:
        print(f"WARNING: {len(missing)} POs from snapshot no longer exist: {missing[:10]}{'...' if len(missing) > 10 else ''}")

    print(f"Enabling {len(to_enable)} POs via bulk API ...")
    bulk_patch_po(base_url, session, token, to_enable, True)

    print(f"Disabling {len(to_disable)} POs that were off at snapshot time via bulk API ...")
    bulk_patch_po(base_url, session, token, to_disable, False)

    print(f"Done. Restored: {len(to_enable)} enabled, {len(to_disable)} disabled, {len(missing)} missing from snapshot.")


def do_enable_all(base_url: str, session: requests.Session, token: str, concurrency: int) -> None:
    print("Fetching all Protected Objects ...")
    pos = fetch_all_pos(base_url, session, token)
    print(f"Total POs fetched: {len(pos)}")

    already_enabled = [p for p in pos if p.get("enabled", True)]
    to_enable = [p for p in pos if not p.get("enabled", True)]

    print(f"Already enabled: {len(already_enabled)}")
    print(f"Enabling {len(to_enable)} POs via bulk API ...")
    bulk_patch_po(base_url, session, token, [p["id"] for p in to_enable], True)
    print(f"Done. {len(to_enable)} POs enabled.")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Bulk enable/disable Deepfield Protected Objects",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )

    action = p.add_mutually_exclusive_group(required=True)
    action.add_argument(
        "--disable",
        action="store_true",
        help="Snapshot all PO states then disable every PO",
    )
    action.add_argument(
        "--enable",
        action="store_true",
        help="Re-enable only the POs that were enabled at snapshot time",
    )
    action.add_argument(
        "--enable-all",
        action="store_true",
        help="Enable every PO regardless of snapshot state",
    )

    p.add_argument(
        "--url",
        default=os.environ.get("DF_URL", ""),
        help="Deepfield base URL, e.g. https://master.cluster (env: DF_URL)",
    )
    p.add_argument(
        "--token",
        default=os.environ.get("DF_TOKEN", ""),
        help="Deepfield API token (env: DF_TOKEN)",
    )
    p.add_argument(
        "--state-file",
        type=Path,
        default=DEFAULT_STATE_FILE,
        help=f"Path to the PO state snapshot file (default: {DEFAULT_STATE_FILE})",
    )
    p.add_argument(
        "--page-size",
        type=int,
        default=PAGE_SIZE,
        help=f"Number of POs to fetch per request (default: {PAGE_SIZE})",
    )
    p.add_argument(
        "--concurrency",
        type=int,
        default=DEFAULT_CONCURRENCY,
        help=f"Number of concurrent PATCH workers (default: {DEFAULT_CONCURRENCY})",
    )

    return p.parse_args()


def main() -> None:
    args = parse_args()

    if not args.url:
        print("ERROR: Deepfield URL required. Use --url or set DF_URL.", file=sys.stderr)
        sys.exit(1)
    if not args.token:
        print("ERROR: API token required. Use --token or set DF_TOKEN.", file=sys.stderr)
        sys.exit(1)

    base_url = args.url.rstrip("/")
    if "://" not in base_url:
        base_url = "https://" + base_url
    global PAGE_SIZE
    PAGE_SIZE = args.page_size

    session = _make_session()

    if args.disable:
        do_disable(base_url, session, args.token, args.state_file, args.concurrency)
    elif args.enable:
        do_enable_previous(base_url, session, args.token, args.state_file, args.concurrency)
    elif args.enable_all:
        do_enable_all(base_url, session, args.token, args.concurrency)


if __name__ == "__main__":
    main()

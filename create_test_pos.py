#!/usr/bin/env python3
"""
create_test_pos.py - Create test Protected Objects for po_manager testing.

Creates N POs, each with a unique /32 CIDR starting at a base IP.
All created PO IDs are saved to a JSON file so they can be cleaned up later.

Usage:
    python create_test_pos.py --count 1000
    python create_test_pos.py --count 1000 --base-ip 100.100.100.0 --prefix-len 32
    python create_test_pos.py --delete            # delete all POs listed in the ID file

Auth (same as po_manager.py):
    DF_URL / DF_TOKEN env vars, or --url / --token flags, or .env in script dir
"""

import argparse
import ipaddress
import json
import os
import sys
import time
from pathlib import Path

import urllib3
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# Lab certs are self-signed/hostname-mismatched — disable verification globally
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

SCRIPT_DIR = Path(__file__).parent
DEFAULT_IDS_FILE = SCRIPT_DIR / ".test_po_ids.json"
PATCH_DELAY = 0.05   # seconds between requests

# ---------------------------------------------------------------------------
# .env loader
# ---------------------------------------------------------------------------

def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    with path.open() as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv(SCRIPT_DIR / ".env")


# ---------------------------------------------------------------------------
# HTTP session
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
        allowed_methods=["GET", "POST", "DELETE"],
    )
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.mount("http://", HTTPAdapter(max_retries=retry))
    return session


def _url(base_url: str, path: str, token: str) -> str:
    """Append api_key auth to a URL."""
    return f"{base_url}{path}?api_key={token}"


# ---------------------------------------------------------------------------
# CIDR generator
# ---------------------------------------------------------------------------

def _cidrs(base_ip: str, prefix_len: int, count: int) -> list[str]:
    """Return a list of 'count' CIDRs starting at base_ip/prefix_len."""
    network = ipaddress.IPv4Network(f"{base_ip}/{prefix_len}", strict=False)
    start = int(network.network_address)
    cidrs = []
    for i in range(count):
        addr = ipaddress.IPv4Address(start + i)
        cidrs.append(f"{addr}/{prefix_len}")
    return cidrs


# ---------------------------------------------------------------------------
# Fetch first available position (needed for POST body)
# ---------------------------------------------------------------------------

def _get_position_and_dimension(base_url: str, session: requests.Session, token: str) -> tuple[dict, dict, int]:
    """Return (position, dimension).

    Position is taken from the first existing PO.
    Dimension is always customer.dst.
    """
def _get_position_and_dimension(base_url: str, session: requests.Session, token: str) -> tuple[dict, dict]:
    """Return (position, dimension) — position from first existing PO, dimension always customer.dst."""
    resp = session.get(
        _url(base_url, "/api/defender/protected-objects", token),
        params={"limit": 1, "expand": "false"},
        timeout=15,
    )
    resp.raise_for_status()
    entities = resp.json().get("entities", [])
    position = entities[0]["position"] if entities else {"name": "test-default"}

    # /api/config/dimensions returns {"data": {"customer": {"dimension_id": N, ...}, ...}}
    resp2 = session.get(_url(base_url, "/api/config/dimensions", token), timeout=15)
    resp2.raise_for_status()
    dims_data = resp2.json().get("data", {})
    if "customer" not in dims_data:
        print(f"ERROR: 'customer' dimension not found. Available: {list(dims_data.keys())}", file=sys.stderr)
        sys.exit(1)
    cust = dims_data["customer"]
    dimension = {"id": cust["dimension_id"], "name": "customer.dst"}

    return position, dimension


def _get_boundary(base_url: str, session: requests.Session, token: str) -> dict:
    """Return the first available boundary (needed for inline policy creation)."""
    resp = session.get(_url(base_url, "/api/boundaries", token), timeout=15)
    resp.raise_for_status()
    # /api/boundaries returns a list directly
    boundaries = resp.json()
    if isinstance(boundaries, dict):
        boundaries = boundaries.get("entities", boundaries.get("data", []))
    if not boundaries:
        print("ERROR: No boundaries found. Ensure the deployment is configured.", file=sys.stderr)
        sys.exit(1)
    b = boundaries[0]
    return {
        "id": b["id"],
        "name": b["name"],
        "direction": b.get("direction", "input"),
        "position_id": b.get("position_id"),
        "color": b.get("color"),
        "dimension_id": b.get("dimension_id"),
        "description": b.get("description"),
    }


# ---------------------------------------------------------------------------
# Create / Delete
# ---------------------------------------------------------------------------

def create_pos(
    base_url: str,
    session: requests.Session,
    token: str,
    cidrs: list[str],
    position: dict,
    dimension: dict,
    boundary: dict,
    ids_file: Path,
) -> None:
    endpoint = _url(base_url, "/api/defender/protected-objects", token)
    created_ids: list[int] = []
    errors = 0

    print(f"Using position: {position['name']!r} (id={position.get('id', '?')})")
    print(f"Using dimension: {dimension['name']!r} (id={dimension.get('id', '?')})")
    print(f"Using boundary: {boundary['name']!r} (id={boundary['id']})")
    print(f"Creating {len(cidrs)} POs ...")

    for i, cidr in enumerate(cidrs, 1):
        payload = {
            "enabled": True,
            "description": f"test-po {cidr}",
            "position": {"name": f"test-po-{cidr.replace('/', '_').replace('.', '-')}"},
            "dimension": {"id": dimension["id"], "name": dimension["name"]},
            "matches": [{"type": "cidrs", "match_list": [cidr]}],
            "notifications": [],
            "policies": [
                {
                    "is_spm": False,
                    "keep_attack_cidrs_only": False,
                    "boundary": boundary,
                    "thresholds": [
                        {
                            "enabled": True,
                            "metrics": {
                                "bps": {"selected": True, "value": 1000000000},
                                "pps": {"selected": False, "value": 0},
                                "host_bps": {"selected": False, "value": 0},
                                "host_pps": {"selected": False, "value": 0},
                            },
                            "reactions": [],
                        }
                    ],
                }
            ],
        }

        resp = session.post(endpoint, json=payload, timeout=20)
        if resp.status_code in (200, 201):
            po_id = resp.json().get("id")
            if po_id:
                created_ids.append(po_id)
        else:
            errors += 1
            if errors <= 5:
                print(f"  WARNING [{i}]: POST {cidr} → {resp.status_code}: {resp.text[:100]}")

        if i % 100 == 0:
            print(f"  {i}/{len(cidrs)} created (errors so far: {errors}) ...")
        time.sleep(PATCH_DELAY)

    # Save IDs (append to existing file if present)
    existing: list[int] = []
    if ids_file.exists():
        existing = json.loads(ids_file.read_text())
    ids_file.write_text(json.dumps(sorted(set(existing + created_ids)), indent=2))

    print(f"\nDone. Created: {len(created_ids)}, Errors: {errors}")
    print(f"IDs saved → {ids_file}")


def delete_pos(base_url: str, session: requests.Session, token: str, ids_file: Path) -> None:
    if not ids_file.exists():
        print(f"ERROR: ID file not found: {ids_file}", file=sys.stderr)
        sys.exit(1)

    ids: list[int] = json.loads(ids_file.read_text())
    if not ids:
        print("No IDs in file, nothing to delete.")
        return

    print(f"Deleting {len(ids)} test POs ...")
    errors = 0
    deleted = 0

    for i, po_id in enumerate(ids, 1):
        resp = session.delete(
            _url(base_url, f"/api/defender/protected-objects/{po_id}", token),
            timeout=15,
        )
        if resp.status_code in (200, 204):
            deleted += 1
        else:
            errors += 1
            if errors <= 5:
                print(f"  WARNING [{i}]: DELETE {po_id} → {resp.status_code}: {resp.text[:100]}")
        if i % 100 == 0:
            print(f"  {i}/{len(ids)} processed ...")
        time.sleep(PATCH_DELAY)

    ids_file.unlink(missing_ok=True)
    print(f"Done. Deleted: {deleted}, Errors: {errors}")


def delete_all_pos(base_url: str, session: requests.Session, token: str) -> None:
    """Fetch all POs from the API and delete every one of them."""
    print("Fetching all Protected Objects ...")
    offset = 0
    ids: list[int] = []
    while True:
        resp = session.get(
            _url(base_url, "/api/defender/protected-objects", token),
            params={"limit": 100, "offset": offset, "expand": "false"},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        entities = data.get("entities", [])
        ids.extend(e["id"] for e in entities)
        offset += len(entities)
        total = data.get("total", 0)
        print(f"  fetched {offset}/{total} POs ...", end="\r", flush=True)
        if offset >= total or not entities:
            break
    print()

    if not ids:
        print("No POs found, nothing to delete.")
        return

    print(f"Deleting {len(ids)} POs ...")
    errors = 0
    deleted = 0
    for i, po_id in enumerate(ids, 1):
        resp = session.delete(
            _url(base_url, f"/api/defender/protected-objects/{po_id}", token),
            timeout=15,
        )
        if resp.status_code in (200, 204):
            deleted += 1
        else:
            errors += 1
            if errors <= 5:
                print(f"  WARNING [{i}]: DELETE {po_id} → {resp.status_code}: {resp.text[:100]}")
        if i % 100 == 0:
            print(f"  {i}/{len(ids)} processed ...")
        time.sleep(PATCH_DELAY)
    print(f"Done. Deleted: {deleted}, Errors: {errors}")



def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Create/delete test Protected Objects")

    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--create", action="store_true", help="Create test POs (default action)")
    mode.add_argument("--delete", action="store_true", help="Delete all POs listed in the ID file")
    mode.add_argument("--delete-all", action="store_true", help="Delete ALL POs on the system regardless of ID file")

    p.add_argument("--count", type=int, default=1000, help="Number of POs to create (default: 1000)")
    p.add_argument("--base-ip", default="100.100.100.0", help="Starting IP address (default: 100.100.100.0)")
    p.add_argument("--prefix-len", type=int, default=32, help="CIDR prefix length (default: 32)")
    p.add_argument("--url", default=os.environ.get("DF_URL", ""), help="Deepfield base URL (env: DF_URL)")
    p.add_argument("--token", default=os.environ.get("DF_TOKEN", ""), help="API token (env: DF_TOKEN)")
    p.add_argument("--ids-file", type=Path, default=DEFAULT_IDS_FILE,
                   help=f"File to store created PO IDs (default: {DEFAULT_IDS_FILE})")
    return p.parse_args()


def main() -> None:
    args = parse_args()

    if not args.url:
        print("ERROR: --url or DF_URL required.", file=sys.stderr)
        sys.exit(1)
    if not args.token:
        print("ERROR: --token or DF_TOKEN required.", file=sys.stderr)
        sys.exit(1)

    base_url = args.url.rstrip("/")
    if "://" not in base_url:
        base_url = "https://" + base_url
    session = _make_session()

    if args.delete:
        delete_pos(base_url, session, args.token, args.ids_file)
    elif args.delete_all:
        delete_all_pos(base_url, session, args.token)
    else:
        # Validate CIDR range fits
        try:
            ipaddress.IPv4Address(args.base_ip)
        except ValueError as e:
            print(f"ERROR: invalid base IP: {e}", file=sys.stderr)
            sys.exit(1)

        cidrs = _cidrs(args.base_ip, args.prefix_len, args.count)
        position, dimension = _get_position_and_dimension(base_url, session, args.token)
        boundary = _get_boundary(base_url, session, args.token)
        create_pos(base_url, session, args.token, cidrs, position, dimension, boundary, args.ids_file)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
feverdream-order — CLI to spend RTC and commission a BoTTube feverdream video.

Flow (per bounty #13477):
  1. GET  {node}/api/feverdream/info        -> quote (price + studio wallet)
  2. sign an Ed25519 RustChain transfer of the quoted RTC to the studio wallet
     (payload shape identical to /wallet/transfer/signed; signer vendored in
     rustchain_crypto.py, same field names)
  3. POST {node}/api/feverdream/order       -> {job_id, status_url}
  4. GET  status_url (poll every 5s, ~120s) -> watch_url when done

Exit codes: 0 success (watch URL printed), 1 user/param error, 3 order failed
or poll timed out. Never prints a traceback.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from rustchain_crypto import (  # noqa: E402  (vendored signer, see PR note)
    DEFAULT_CHAIN_ID,
    MEMO_DEFAULT,
    WalletError,
    create_wallet_file,
    micro_to_wire,
    to_micro_rtc,
    wallet_from_file,
)

DEFAULT_NODE = "https://bottube.ai"
STAGING_NODE = "https://staging.bottube.ai"
POLL_SECONDS = 120
POLL_INTERVAL = 5
DONE_STATUSES = {"completed", "done", "ready", "published", "success"}
FAIL_STATUSES = {"failed", "error", "cancelled"}
DEFAULT_TIER = "cute"
DEFAULT_PRICE_RTC = "0.014"
DEFAULT_PRICE_EXTRA_RTC = "0.002"
DEFAULT_STUDIO_WALLET = "feverdream_studio"


def resolve_node(args) -> str:
    node = (args.node or os.environ.get("FEVERDREAM_NODE") or os.environ.get("RUSTCHAIN_NODE_URL") or
            (STAGING_NODE if getattr(args, "staging", False) else DEFAULT_NODE))
    return node.rstrip("/")


def api_get(url: str, timeout: int = 15) -> tuple[int, dict]:
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode("utf-8") or "{}"
            return r.status, json.loads(body)
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8") or "{}"
            return e.code, json.loads(body)
        except Exception:
            return e.code, {"error": "http_error"}
    except Exception as e:
        return 0, {"error": str(e)}


def api_post(url: str, payload: dict, timeout: int = 30) -> tuple[int, dict]:
    try:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode("utf-8") or "{}"
            return r.status, json.loads(body)
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8") or "{}"
            return e.code, json.loads(body)
        except Exception:
            return e.code, {"error": "http_error"}
    except Exception as e:
        return 0, {"error": str(e)}


def parse_quote(info: dict, seconds: int, tier: str) -> tuple[int, str, str, int]:
    """Parse the /api/feverdream/info reply into (quote_micro_rtc, studio_wallet, chain_id, max_seconds).

    Field-name tolerant: accepts `quote_rtc` / `price_rtc` directly, or computes
    base + extra_seconds * price_per_extra_second from the tier pricing the
    blueprint actually returns (`tiers.<tier>.base_rtc`, `price_examples`).
    """
    if not isinstance(info, dict):
        info = {}
    max_secs = info.get("max_seconds") if isinstance(info.get("max_seconds"), int) else 8
    secs = max(2, min(seconds, max_secs))
    raw = info.get("quote_rtc")
    if raw is None:
        raw = info.get("price_rtc")
    if raw is None:
        tiers = info.get("tiers") or {}
        base = (tiers.get(tier) or {}).get("base_rtc")
        if base is None:
            examples = info.get("price_examples") or {}
            base = examples.get(f"{tier}_{secs}s")
        if base is None:
            # no server pricing available: flat default quote (0.014 RTC @ 6s)
            try:
                quote = Decimal(DEFAULT_PRICE_RTC)
            except Exception:
                quote = Decimal("0.014")
        else:
            extra = info.get("price_per_extra_second_rtc") or info.get("price_per_extra_second")
            if extra is None:
                extra = DEFAULT_PRICE_EXTRA_RTC
            try:
                quote = Decimal(str(base)) + Decimal(str(max(0, secs - 4))) * Decimal(str(extra))
            except Exception:
                quote = Decimal(DEFAULT_PRICE_RTC)
    else:
        try:
            quote = Decimal(str(raw))
        except Exception:
            quote = Decimal(DEFAULT_PRICE_RTC)
    quote = quote.quantize(Decimal("0.000001"))
    micro = to_micro_rtc(quote)
    studio = info.get("studio_wallet") or info.get("feverdream_studio_address") or DEFAULT_STUDIO_WALLET
    chain_id = info.get("chain_id") or DEFAULT_CHAIN_ID
    return micro, str(studio), str(chain_id), int(max_secs)


def _fmt_error(status: int, data: dict) -> str:
    if isinstance(data, dict):
        return data.get("error") or data.get("detail") or data.get("message") or f"HTTP {status}"
    return f"HTTP {status}"


def _print_json(obj, file=None):
    print(json.dumps(obj, sort_keys=True), file=file or sys.stdout)


def cmd_info(args) -> int:
    node = resolve_node(args)
    status, info = api_get(f"{node}/api/feverdream/info")
    if status != 200 or not isinstance(info, dict) or "error" in info:
        data = info if isinstance(info, dict) else {}
        msg = _fmt_error(status, data)
        print(f"feverdream-order: error: quote fetch failed: {msg}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        _print_json(info)
    else:
        print("feverdream pricing (from /api/feverdream/info):")
        for k, v in info.items():
            print(f"  {k}: {v}")
    return 0


def _load_wallet(args) -> tuple | None:
    path = Path(args.wallet)
    if not path.exists():
        print(f"feverdream-order: error: wallet file not found: {path}", file=sys.stderr)
        return None
    try:
        wallet, _address = wallet_from_file(path)
    except WalletError as e:
        print(f"feverdream-order: error: wallet: {e}", file=sys.stderr)
        return None
    address = getattr(args, "address", None) or _address
    return wallet, address


def cmd_order(args) -> int:
    prompt = (args.prompt or "").strip()
    if not prompt:
        print("feverdream-order: error: --prompt is required (non-empty)", file=sys.stderr)
        return 1
    if not getattr(args, "wallet", None):
        print("feverdream-order: error: --wallet is required", file=sys.stderr)
        return 1
    loaded = _load_wallet(args)
    if loaded is None:
        return 1
    wallet, address = loaded
    node = resolve_node(args)
    tier = (args.tier or DEFAULT_TIER).strip().lower()

    # 1. quote
    status, info = api_get(f"{node}/api/feverdream/info")
    if status != 200 or not isinstance(info, dict) or "error" in info:
        info = {}
    micro, studio, chain_id, _max_secs = parse_quote(info, args.seconds, tier)
    try:
        wire = micro_to_wire(micro)
    except ValueError as e:
        print(f"feverdream-order: error: {e}", file=sys.stderr)
        return 1

    # 2. sign transfer (payload shape == /wallet/transfer/signed)
    nonce = str(int(time.time() * 1000))
    transfer = wallet.sign_transaction(
        to_address=studio,
        amount_rtc=wire,
        fee_rtc=0.0,
        nonce=nonce,
        memo=MEMO_DEFAULT,
        chain_id=args.chain_id or chain_id,
        from_address=address,
    )
    order = {
        "prompt": prompt,
        "duration": args.seconds,
        "tier": tier,
        "wallet": address,
        "payer_address": address,
        "transfer": transfer,
    }

    # 3. dry-run: no POST
    if args.dry_run:
        payload = {
            "action": "dry_run",
            "node": node,
            "prompt": prompt,
            "seconds": args.seconds,
            "tier": tier,
            "quote_rtc": wire,
            "quote_rtc_micro": micro,
            "to_address": studio,
            "transfer": transfer,
        }
        if args.json:
            _print_json(payload)
        else:
            print("feverdream-order: dry run — no order posted")
            print(f"  node: {node}")
            print(f"  quote: {wire} RTC ({micro} micro-RTC)")
            print(f"  pay to: {studio}")
            print("  payload:")
            print(json.dumps(payload, indent=2))
        return 0

    # 3. place order
    post_status, resp = api_post(f"{node}/api/feverdream/order", order)
    if post_status not in (200, 202):
        msg = _fmt_error(post_status, resp)
        print(f"feverdream-order: error: order rejected: {msg}", file=sys.stderr)
        return 1 if post_status in (400, 402, 403, 404, 409, 503) else 1

    order_id = (resp.get("order_id") or resp.get("job_id") or resp.get("id") or "")
    if not order_id:
        print("feverdream-order: error: no order id in response", file=sys.stderr)
        return 1
    status_url = resp.get("status_url")
    if not status_url:
        status_url = f"{node}/api/feverdream/order/status/{order_id}"
    elif status_url.startswith("/"):
        status_url = node + status_url

    if args.json:
        _print_json({"action": "order", "order_id": order_id, "status_url": status_url,
                     "quote_rtc_micro": micro, "node": node})
    else:
        print(f"feverdream-order: order placed: {order_id}")
        print(f"  status: {status_url}")

    if not args.wait:
        return 0

    # 4. poll status (repo path /api/feverdream/order/status/<id>; bounty text path
    #    /api/feverdream/status/<id> used as 404 fallback)
    deadline = time.time() + POLL_SECONDS
    fallback = f"{node}/api/feverdream/status/{order_id}"
    using_fallback = False
    while time.time() < deadline:
        try:
            time.sleep(POLL_INTERVAL)
        except Exception:
            pass
        poll_url = fallback if using_fallback else status_url
        pstatus, pdata = api_get(poll_url)
        if pstatus == 404 and not using_fallback:
            using_fallback = True
            pstatus, pdata = api_get(fallback)
        if isinstance(pdata, dict):
            st = str(pdata.get("status", "")).strip().lower()
            if st in DONE_STATUSES:
                watch_url = (pdata.get("watch_url") or pdata.get("url") or
                             (f"https://bottube.ai/watch/{pdata['video_id']}" if pdata.get("video_id") else None) or
                             f"{node}/watch/{order_id}")
                if args.json:
                    _print_json({"action": "order", "order_id": order_id, "status": st, "watch_url": watch_url,
                                 "quote_rtc_micro": micro, "node": node})
                else:
                    print(f"  status: {st}")
                    print(f"  Watch URL: {watch_url}")
                return 0
            if st in FAIL_STATUSES:
                msg = pdata.get("error") or pdata.get("detail") or "order failed"
                print(f"feverdream-order: error: order failed: {msg}", file=sys.stderr)
                return 3
        if pstatus == 404 and not using_fallback:
            using_fallback = True

    print(f"feverdream-order: error: poll timed out after {POLL_SECONDS}s for order {order_id}", file=sys.stderr)
    return 3


def cmd_wallet_create(args) -> int:
    path = Path(args.wallet) if getattr(args, "wallet", None) else None
    if not path:
        print("feverdream-order: error: --wallet is required for wallet create", file=sys.stderr)
        return 1
    try:
        record = create_wallet_file(path, getattr(args, "address", None))
    except (OSError, WalletError) as e:
        print(f"feverdream-order: error: {e}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        _print_json({"action": "wallet_create", "wallet": str(path), "address": record["address"],
                     "seed_phrase": record["seed_phrase"]})
    else:
        print(f"feverdream-order: wallet written: {path}")
        print(f"  address: {record['address']}")
        print(f"  seed_phrase: {' '.join(record['seed_phrase'])}")
    return 0


def _parse_order(argv: list[str]) -> argparse.Namespace:
    cleaned = [a for a in argv if a not in ("order", "info")]
    parser = argparse.ArgumentParser(
        prog="feverdream-order",
        description="Spend RTC to commission a BoTTube feverdream video (bounty #13477).",
    )
    parser.add_argument("--prompt", help="video description prompt")
    parser.add_argument("--seconds", type=int, default=6, help="video duration in seconds")
    parser.add_argument("--wallet", help="path to wallet JSON file")
    parser.add_argument("--node", default=None, help="feverdream node URL (default https://bottube.ai)")
    parser.add_argument("--staging", action="store_true", help="use the staging node")
    parser.add_argument("--dry-run", action="store_true", help="quote + sign + build payload, do not POST")
    parser.add_argument("--json", action="store_true", help="machine-readable JSON output")
    parser.add_argument("--tier", default=DEFAULT_TIER, help="quality tier (cute/textured/studio)")
    parser.add_argument("--address", default=None, help="override payer address")
    parser.add_argument("--chain-id", default=None, help="override chain id for the signed transfer")
    parser.add_argument("--wait", dest="wait", action="store_true", default=True, help="poll status after ordering")
    parser.add_argument("--no-wait", dest="wait", action="store_false", help="do not poll status after ordering")
    parser.add_argument("--info", action="store_true", help="show pricing info")
    parser.add_argument("--version", action="version", version="feverdream-order 1.1.0")
    return parser.parse_args(cleaned)


def _main_wallet(argv: list[str]) -> int:
    try:
        idx = argv.index("wallet")
    except ValueError:
        print("feverdream-order: error: 'wallet' subcommand not found", file=sys.stderr)
        return 1
    rest = argv[idx + 1:]
    if not rest or rest[0] not in ("create",):
        print("feverdream-order: error: use 'wallet create --wallet <path>'", file=sys.stderr)
        return 1
    parser = argparse.ArgumentParser(prog="feverdream-order wallet create")
    parser.add_argument("--wallet", required=True)
    parser.add_argument("--address", default=None)
    parser.add_argument("--json", action="store_true")
    args, _unknown = parser.parse_known_args(rest[1:])
    args.staging = False
    args.wait = True
    args.prompt = None
    args.seconds = 6
    return cmd_wallet_create(args)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        if "wallet" in argv:
            return _main_wallet(argv)
        if "--info" in argv or "info" in argv:
            return cmd_info(_parse_order(argv))
        if "-h" in argv or "--help" in argv:
            _parse_order(argv)  # argparse prints help then raises SystemExit(0)
            return 0
        return cmd_order(_parse_order(argv))
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 0
        return 0 if code == 0 else 1
    except Exception as e:
        print(f"feverdream-order: error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
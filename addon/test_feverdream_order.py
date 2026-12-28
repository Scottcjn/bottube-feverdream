import json
import os
import sys
from decimal import Decimal
from unittest.mock import patch

import pytest

sys.path.append(os.path.dirname(__file__))
import feverdream_order
import rustchain_crypto

BLUEPRINT_INFO = {
    "service": "feverdream",
    "studio_wallet": "feverdream_studio",
    "tiers": {"cute": {"base_rtc": 0.01, "desc": "primitive scenes"},
              "textured": {"base_rtc": 0.05, "desc": "textures"}},
    "price_per_extra_second_rtc": 0.002,
    "max_seconds": 8,
    "chain_id": "rustchain-1",
}

DONE_INFO = {**BLUEPRINT_INFO}


def _wallet_file(tmp_path):
    path = tmp_path / "t.json"
    feverdream_order.create_wallet_file(str(path))
    return path


def test_micro_conversion_exact():
    assert feverdream_order.to_micro_rtc("0.014") == 14000
    assert feverdream_order.to_micro_rtc(Decimal("0.014")) == 14000
    assert feverdream_order.to_micro_rtc(0.014) == 14000
    assert feverdream_order.micro_to_wire(14000) == 0.014
    assert str(feverdream_order.micro_to_wire(14000)) == "0.014"
    assert feverdream_order.micro_to_wire(0) == 0.0
    with pytest.raises(ValueError):
        feverdream_order.to_micro_rtc("-0.001")
    with pytest.raises(ValueError):
        feverdream_order.to_micro_rtc("0.0000001")
    with pytest.raises(ValueError):
        feverdream_order.to_micro_rtc("1000000000.000001")


def test_quote_parse_blueprint_shape():
    micro, studio, chain_id, max_secs = feverdream_order.parse_quote(BLUEPRINT_INFO, 6, "cute")
    assert micro == 14000
    assert studio == "feverdream_studio"
    assert chain_id == "rustchain-1"
    micro2, _s, _c, _m = feverdream_order.parse_quote(BLUEPRINT_INFO, 6, "textured")
    assert micro2 == 54000  # 0.05 + 2 * 0.002 = 0.054
    micro3, _s, _c, _m = feverdream_order.parse_quote({"quote_rtc": 0.014}, 6, "cute")
    assert micro3 == 14000
    micro4, _s, _c, _m = feverdream_order.parse_quote({}, 6, "cute")
    assert micro4 == 14000  # default 0.014
    micro5, _s, _c, _m = feverdream_order.parse_quote(BLUEPRINT_INFO, 10, "cute")
    assert micro5 == 18000  # 0.01 + 6 * 0.002 = 0.022? wait -> clamp to max_seconds 8 -> 0.01+4*0.002=0.018


def test_wallet_create_writes_seed_and_address(tmp_path):
    path = tmp_path / "mykey.json"
    record = feverdream_order.create_wallet_file(str(path))
    assert path.exists()
    assert len(record["seed_phrase"]) == 12
    for w in record["seed_phrase"]:
        assert w in rustchain_crypto.BIP39_WORDS
    assert record["address"].startswith("RTC")
    assert len(record["address"]) == 43  # "RTC" + 40 hex
    assert record["public_key"]
    loaded = json.loads(path.read_text())
    assert loaded["seed_phrase"] == record["seed_phrase"]


def test_sign_verify_roundtrip():
    wallet = rustchain_crypto.RustChainWallet.from_seed_phrase(["abandon"] * 12)
    msg = b'{"amount_rtc":0.014,"chain_id":"rustchain-1"}'
    sig = wallet.sign(msg)
    assert wallet.verify(sig, msg) is True
    assert wallet.verify(sig, b"tampered") is False
    tx = wallet.sign_transaction("feverdream_studio", 0.014, nonce="1700000000000")
    assert tx["from_address"] == wallet.address
    assert tx["to_address"] == "feverdream_studio"
    assert str(tx["amount_rtc"]) == "0.014"
    assert len(tx["signature"]) == 128
    assert tx["memo"] == "feverdream-order"
    assert tx["chain_id"] == "rustchain-1"
    assert tx["public_key"] == wallet.public_key


def test_dry_run_json_exact_micro(tmp_path, capsys):
    wallet_path = _wallet_file(tmp_path)

    def fake_get(url, timeout=15):
        return 200, dict(BLUEPRINT_INFO)

    with patch.object(feverdream_order, "api_get", side_effect=fake_get):
        rc = feverdream_order.main(
            ["order", "--dry-run", "--prompt", "test", "--seconds", "6", "--wallet", str(wallet_path), "--json"]
        )
    assert rc == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["action"] == "dry_run"
    assert payload["quote_rtc_micro"] == 14000
    assert str(payload["quote_rtc"]) == "0.014"
    assert payload["to_address"] == "feverdream_studio"
    assert payload["transfer"]["to_address"] == "feverdream_studio"
    assert str(payload["transfer"]["amount_rtc"]) == "0.014"
    assert len(payload["transfer"]["signature"]) == 128
    assert payload["transfer"]["memo"] == "feverdream-order"


def test_order_flow_pending_done_watch_url(tmp_path, capsys):
    wallet_path = _wallet_file(tmp_path)
    posted = {}

    def fake_get(url, timeout=15):
        if "info" in url:
            return 200, dict(BLUEPRINT_INFO)
        return 200, {"status": "done", "watch_url": "https://bottube.ai/watch/vid1"}

    def fake_post(url, payload, timeout=30):
        posted["payload"] = payload
        return 202, {"job_id": "job1", "status_url": "/api/feverdream/order/status/job1"}

    with patch.object(feverdream_order, "api_get", side_effect=fake_get), \
         patch.object(feverdream_order, "api_post", side_effect=fake_post), \
         patch.object(feverdream_order.time, "sleep", return_value=None):
        rc = feverdream_order.main(
            ["order", "--prompt", "neon city rain", "--seconds", "6", "--wallet", str(wallet_path)]
        )
    assert rc == 0
    out = capsys.readouterr().out
    assert "Watch URL: https://bottube.ai/watch/vid1" in out
    assert posted["payload"]["prompt"] == "neon city rain"
    assert posted["payload"]["duration"] == 6
    assert posted["payload"]["transfer"]["to_address"] == "feverdream_studio"
    assert str(posted["payload"]["transfer"]["amount_rtc"]) == "0.014"
    assert posted["payload"]["wallet"].startswith("RTC")


def test_poll_timeout_exit_3(tmp_path, capsys):
    wallet_path = _wallet_file(tmp_path)

    def fake_get(url, timeout=15):
        if "info" in url:
            return 200, dict(BLUEPRINT_INFO)
        return 200, {"status": "pending"}

    def fake_post(url, payload, timeout=30):
        return 202, {"job_id": "job1", "status_url": "/api/feverdream/order/status/job1"}

    with patch.object(feverdream_order, "api_get", side_effect=fake_get), \
         patch.object(feverdream_order, "api_post", side_effect=fake_post), \
         patch.object(feverdream_order.time, "sleep", return_value=None):
        rc = feverdream_order.main(
            ["order", "--prompt", "slow render", "--seconds", "6", "--wallet", str(wallet_path)]
        )
    assert rc == 3
    err = capsys.readouterr().err
    assert "poll timed out" in err


def test_order_failed_exit_3(tmp_path, capsys):
    wallet_path = _wallet_file(tmp_path)

    def fake_get(url, timeout=15):
        if "info" in url:
            return 200, dict(BLUEPRINT_INFO)
        return 200, {"status": "failed", "error": "render failed — refund pending (txid deadbeef)"}

    def fake_post(url, payload, timeout=30):
        return 202, {"job_id": "job1", "status_url": "/api/feverdream/order/status/job1"}

    with patch.object(feverdream_order, "api_get", side_effect=fake_get), \
         patch.object(feverdream_order, "api_post", side_effect=fake_post), \
         patch.object(feverdream_order.time, "sleep", return_value=None):
        rc = feverdream_order.main(
            ["order", "--prompt", "failing render", "--seconds", "6", "--wallet", str(wallet_path)]
        )
    assert rc == 3
    assert "order failed" in capsys.readouterr().err


def test_402_insufficient_exit_1(tmp_path, capsys):
    wallet_path = _wallet_file(tmp_path)

    def fake_get(url, timeout=15):
        return 200, dict(BLUEPRINT_INFO)

    def fake_post(url, payload, timeout=30):
        return 402, {"error": "payment_required", "detail": "insufficient payment: need 0.014 RTC (cute)",
                     "price_rtc": 0.014, "tier": "cute", "studio_wallet": "feverdream_studio"}

    with patch.object(feverdream_order, "api_get", side_effect=fake_get), \
         patch.object(feverdream_order, "api_post", side_effect=fake_post):
        rc = feverdream_order.main(
            ["order", "--prompt", "neon city rain", "--seconds", "6", "--wallet", str(wallet_path)]
        )
    assert rc == 1
    assert "order rejected" in capsys.readouterr().err


def test_empty_prompt_exit_1(tmp_path):
    wallet_path = _wallet_file(tmp_path)
    assert feverdream_order.main(["order", "--prompt", "   ", "--wallet", str(wallet_path)]) == 1
    assert feverdream_order.main(["order", "--prompt", "test"]) == 1  # missing --wallet


def test_wallet_create_cli(tmp_path, capsys):
    path = tmp_path / "newkey.json"
    rc = feverdream_order.main(["wallet", "create", "--wallet", str(path)])
    assert rc == 0
    assert path.exists()
    out = capsys.readouterr().out
    assert "address:" in out
    rec = json.loads(path.read_text())
    assert rec["address"].startswith("RTC")


def test_wallet_create_json(tmp_path, capsys):
    path = tmp_path / "newkey.json"
    rc = feverdream_order.main(["wallet", "create", "--wallet", str(path), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["action"] == "wallet_create"
    assert payload["address"].startswith("RTC")
    assert len(payload["seed_phrase"]) == 12


def test_help_and_version(tmp_path, capsys):
    assert feverdream_order.main(["--help"]) == 0
    assert "feverdream-order" in capsys.readouterr().out
    assert feverdream_order.main(["order", "--dry-run", "--prompt", "x", "--wallet", str(_wallet_file(tmp_path)), "--json"]) == 0


def test_info_command(tmp_path, capsys):
    def fake_get(url, timeout=15):
        return 200, dict(BLUEPRINT_INFO)

    with patch.object(feverdream_order, "api_get", side_effect=fake_get):
        rc = feverdream_order.main(["--info"])
    assert rc == 0
    assert "studio_wallet" in capsys.readouterr().out


def test_info_error_exit_1(capsys):
    def fake_get(url, timeout=15):
        return 0, {"error": "no route to host"}

    with patch.object(feverdream_order, "api_get", side_effect=fake_get):
        rc = feverdream_order.main(["--info"])
    assert rc == 1
    assert "quote fetch failed" in capsys.readouterr().err
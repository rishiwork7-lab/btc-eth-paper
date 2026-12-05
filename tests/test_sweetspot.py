import json
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scalper.engine import Engine  # noqa: E402
from scalper.options import BOOKS, RUNNING, SS_RUNNING, SWEETSPOT_CAP_PCT, FridayCondor, step_sweetspot, trade_charges  # noqa: E402
from scalper.server import options_payload, sweetspot_payload  # noqa: E402
from test_engine import PRODUCTS, drain  # noqa: E402

FRI = 1794592800.0      # 2026-11-13 18:00:00 UTC, a Friday


def _mock_chain(asset, code, spot, step):
    strikes = [int(spot + step * i) for i in range(-20, 21)]
    out = []
    half_spr = 1.0 if asset == "BTC" else 0.1
    top_v = 200.0 if asset == "BTC" else 30.0
    decay = 8.0 if asset == "BTC" else 1.2
    for s in strikes:
        dist = abs(s - spot) / step
        cb = max(1.0, (spot - s) + top_v if s < spot else top_v - dist * decay)
        pb = max(1.0, (s - spot) + top_v if s > spot else top_v - dist * decay)
        for k, mid in (("C", cb), ("P", pb)):
            out.append({
                "symbol": f"{k}-{asset}-{s}-{code}",
                "strike_price": str(s),
                "mark_price": str(round(mid, 2)),
                "quotes": {"best_bid": str(round(max(0.2, mid - half_spr), 2)), "best_ask": str(round(mid + half_spr, 2))},
            })
    return {"result": out}


def test_sweetspot_books_are_distinct_from_original_books():
    assert len(SS_RUNNING) == 8
    assert set(SS_RUNNING).isdisjoint(set(RUNNING))
    for b in SS_RUNNING:
        assert BOOKS[b]["group"] == "sweetspot"
    for b in RUNNING:
        assert BOOKS[b].get("group") != "sweetspot"


def test_sweetspot_8_sleeves_coordinated_12pct_cap_and_taxes(tmp_path):
    shutil.copy(ROOT / "config.toml", tmp_path / "config.toml")
    eng = Engine(tmp_path, PRODUCTS)
    eng.inst["BTCUSD"].index, eng.inst["BTCUSD"].index_rx = 60000.0, FRI + 58
    eng.inst["ETHUSD"].index, eng.inst["ETHUSD"].index_rx = 2000.0, FRI + 58

    def fetch(url):
        if "deribit" in url:
            # High volatility (120% DVOL) so raw 8-sleeve max loss exceeds 12% and forces proportional scaling
            return {"result": {"data": [[int(FRI - 3600) * 1000, 120, 120, 120, 120.0]]}}
        if "/v2/history/candles" in url and "resolution=1m" in url:
            e = int(url.split("end=")[1].split("&")[0])
            px = 60100.0 if ".DEXBTUSD" in url else 2005.0
            return {"result": [{"time": e - 60 * j, "close": px} for j in range(0, 31)]}
        if "/v2/history/candles" in url and "resolution=1d" in url:
            d0 = int(FRI // 86400 * 86400)
            # BTC uptrend (60k > 58k), ETH downtrend (2000 < 2100)
            px = 58000.0 if ".DEXBTUSD" in url else 2100.0
            return {"result": [{"time": d0 - 86400 * j, "close": px} for j in range(0, 22)]}
        if "/v2/tickers?" in url:
            if "BTC" in url:
                return {"result": _mock_chain("BTC", "141126", 60000.0, 500)["result"] + _mock_chain("BTC", "151126", 60000.0, 500)["result"]}
            return {"result": _mock_chain("ETH", "141126", 2000.0, 20)["result"] + _mock_chain("ETH", "151126", 2000.0, 20)["result"]}
        if "/v2/products/" in url:
            return {"result": {"taker_commission_rate": "0.0001", "product_specs": {"premium_commission_rate": 0.035}}}
        raise AssertionError(f"unexpected url: {url}")

    orig_book = FridayCondor(eng, 10000.0, fetch=fetch, book="be-btc-condor")
    ss_books = [FridayCondor(eng, 10000.0, fetch=fetch, book=b) for b in SS_RUNNING]

    import time as _t
    real_t = _t.time
    _t.time = lambda: FRI + 60
    try:
        step_sweetspot(ss_books, FRI + 60)
    finally:
        _t.time = real_t

    open_positions = [b.state["pos"] for b in ss_books]
    assert all(p is not None and p["qty"] > 0 for p in open_positions)
    total_max_loss = sum(p["max_loss"] for p in open_positions)
    # Combined worst-case risk across all 8 books must be strictly capped <= 12.0% of $10,000 ($1,200)
    assert total_max_loss <= SWEETSPOT_CAP_PCT / 100.0 * 10000.0 + 1e-6
    assert any(p["sized_down"] for p in open_positions)

    # Verify trend directions: BTC was uptrend (put spreads), ETH was downtrend (call spreads)
    btc_c3 = next(b.state["pos"] for b in ss_books if b.book == "ss-c3-btc")
    eth_c3 = next(b.state["pos"] for b in ss_books if b.book == "ss-c3-eth")
    assert all(not l["call"] for l in btc_c3["legs"]) and btc_c3["trend"]["up"] is True
    assert all(l["call"] for l in eth_c3["legs"]) and eth_c3["trend"]["up"] is False

    # Settle Saturday (18h) books then Sunday (42h) books
    for b in ss_books:
        b.step(FRI + 19 * 3600)
    for b in ss_books:
        b.step(FRI + 43 * 3600)
    assert all(b.state["pos"] is None for b in ss_books)
    drain(eng)

    # Check trades & charges in DB
    rows = [json.loads(d[0]) for d in sqlite3.connect(str(eng.dbpath)).execute("SELECT data FROM opt_trades").fetchall()]
    assert len(rows) == 8
    for rec in rows:
        ch = rec["charges"]
        assert ch["tds"] == 0.0
        assert ch["total_gst"] == pytest.approx(0.18 * ch["total_fee_base"], rel=1e-3, abs=1e-3)
        assert ch["pre_tax_net"] == pytest.approx(ch["gross_pnl"] - ch["total_charges"], abs=0.05)
        assert ch["est_tax_fo_31_2"] == pytest.approx(round(ch["pre_tax_net"] * 0.312, 2), abs=0.02)

    # Original options_payload must exclude Sweet Spot books; sweetspot_payload must include all 8 + charges
    opt_p = options_payload(eng, [orig_book] + ss_books)
    assert [x["live"]["book"] for x in opt_p["books"]] == ["be-btc-condor"]

    ss_p = sweetspot_payload(eng, ss_books)
    assert len(ss_p["books"]) == 8
    assert ss_p["portfolio"]["weekly_cap_pct"] == 12.0
    assert ss_p["portfolio"]["trades_count"] == 8
    assert ss_p["portfolio"]["charges"]["gst_18"] > 0
    assert ss_p["portfolio"]["charges"]["tds"] == 0.0


def test_updated_page_wired_into_static_cloud_and_server():
    cloud = (ROOT / "cloud.py").read_text()
    js = (ROOT / "static.js").read_text()
    srv = (ROOT / "scalper" / "server.py").read_text()
    assert '("updated.html", "updated.html")' in cloud and '"sweetspot.json"' in cloud
    assert '"/api/sweetspot"' in js and '"updated.html"' in js
    assert '"/updated"' in srv and '"/api/sweetspot"' in srv


def test_trade_charges_helper_backfills_legacy_trade():
    ch = trade_charges({"credit": 388.0, "owed": 1600.0, "qty": 1.126, "fees": 23.2575, "settle_fees": 11.6179, "net": -1399.59}, gst=0.18)
    assert ch["gross_pnl"] == pytest.approx(-1364.71, abs=0.02)
    assert ch["total_charges"] == pytest.approx(34.88, abs=0.02)
    assert ch["total_gst"] == pytest.approx(5.32, abs=0.02)
    assert ch["tds"] == 0.0

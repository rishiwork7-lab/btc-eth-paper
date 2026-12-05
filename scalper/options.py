"""ETH weekend option books, PAPER: the Friday-night condor (edge/research E2/E3) and the weekend trend spread (E5 O3).

Trend spread: the same Friday 18:00 UTC entry, Sunday 12:00 UTC expiry; if the ETH index is above its 20-day average, only the
put side (sell a put, buy the further put); otherwise only the call side. Same strike distances, size and 25% loss cap.

Friday-night condor rule (unchanged from the research):
- every Friday 18:00 UTC (23:30 IST), sell one ETH call and one ETH put expiring Saturday 12:00 UTC (17:30 IST), strikes at
  spot x (1 +/- 0.8 x ETH DVOL x sqrt(18 h / 8760));
- buy the call and put further out at 1.6 x the same distance (the wings), which caps the worst possible loss before entry;
- hold all four to expiry: no stop is needed, the wings are the stop.
Size: 7.5x notional per leg on the paper capital (the owner's choice, 2026-11-10). Backtest: ~47% a year, worst possible night
capped at ~21.5% of capital; that is not a promise (58 Fridays, t = 2.4).

Fills are strict: short legs sell at the live best bid, wings buy at the live best ask (no mid-price fills). Fees are Delta's
option fees from the product API (min of rate x notional and 3.5% of premium) plus 18% GST, on every leg, and again on any leg
settled in the money. Settlement uses Delta's published settlement price, or the 30-minute index average if not yet published.
A risk check refuses an entry whose worst possible loss exceeds 25% of capital, and any entry with stale or missing quotes."""
import json
import math
import os
import ssl
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone

from .engine import ist, utc

API = "https://api.india.delta.exchange"
CTX = ssl.create_default_context(cafile="/etc/ssl/cert.pem" if os.path.exists("/etc/ssl/cert.pem") else None)
RULE = {"weekday": 4, "hour": 18, "window_min": 10, "k_short": 0.8, "k_wing": 1.6, "hold_h": 18, "leverage": 7.5, "max_loss_pct": 25.0}
# Paper books. "fri-night" passed E2/E3. "weekend" (same entry, Sunday expiry) passed E4 on Delta's 13 months but LOST in the
# 5-year replay (E5 O1), so it no longer runs; its entry stays for its records. "trend-spread" passed E5 O3 (2026-11-11): the
# weekend timing, but only the side away from the 20-day trend is sold (a put spread above the average, a call spread below).
BOOKS = {"fri-night": {"name": "Friday night", "kind": "condor", "expiry_days": 1, "hold_h": 18, "state_key": "options", "test": "E2/E3: 57 Fridays, ~47%/yr, t 2.4"},
         "weekend": {"name": "Whole weekend", "kind": "condor", "expiry_days": 2, "hold_h": 42, "state_key": "options_weekend", "test": "E4: 50 weekends; retired after the E5 5-year replay"},
         "trend-spread": {"name": "Weekend trend spread", "kind": "spread", "expiry_days": 2, "hold_h": 42, "state_key": "options_trend",
                          "test": "E5 O3: 54 weekends, 96% won, t 3.8"}}
# R3 (owner's choice, 2026-11-11): the BTC Friday-night condor as one sleeve of the trend + carry + condor blend, sized
# 7.5 x 0.45 x 1.5 = 5.06x notional per leg on the shared $10,000 (edge/research/e12_r3_paper.py).
BOOKS["r3-btc-condor"] = {"name": "R3 · BTC Friday-night condor", "kind": "condor", "asset": "BTC", "leverage": 7.5 * 0.45 * 1.5, "expiry_days": 1,
                          "hold_h": 18, "state_key": "r3_btc_condor", "test": "BTC: E1 in-sample, 5-year replay t 1.87; R3 sleeve weight 0.45 x 1.5"}
# BE blend (owner, 2026-11-11: BTC and ETH only): both Friday-night condors, sized 7.5 x weight x 1.5 (edge/research/e13_be_paper.py).
BOOKS["be-btc-condor"] = {"name": "BTC Friday-night condor", "kind": "condor", "asset": "BTC", "leverage": 7.5 * 0.271 * 1.5, "expiry_days": 1, "hold_h": 18,
                          "state_key": "be_btc_condor", "test": "5-year replay t 1.87; BE weight 0.271 x 1.5"}
BOOKS["be-eth-condor"] = {"name": "ETH Friday-night condor", "kind": "condor", "asset": "ETH", "leverage": 7.5 * 0.175 * 1.5, "expiry_days": 1, "hold_h": 18,
                          "state_key": "be_eth_condor", "test": "E2/E3 passed on Delta's ETH prices; 5-year replay t 1.37; BE weight 0.175 x 1.5"}
# Owner, later on 2026-11-11: keep only the strong parts. BTC condor re-sized to 7.5 x 0.377 x 2.0; the ETH condor (Sharpe 0.58,
# losing 2023) was removed and stays here for its records only.
BOOKS["be-btc-condor"]["leverage"] = 7.5 * 0.377 * 2.0
BOOKS["be-btc-condor"]["test"] = "5-year replay t 1.87, no losing year; weight 0.377 x 2.0"
# Owner, 2026-11-11: add Analytical Trader's tighter ETH Friday strikes (ETH Consistent Strangles), WITH bought wings and small:
# short 0.57, wings 1.14 x DVOL x sqrt(T), 1.0x notional per leg (edge/research/e13_be_paper.py: real 13 months ~41%/yr for the
# whole account; 5-year replay of this part alone is weak, t 0.65).
BOOKS["be-eth-tight"] = {"name": "ETH Friday-night condor (tight)", "kind": "condor", "asset": "ETH", "leverage": 1.0, "expiry_days": 1, "hold_h": 18,
                         "k_short": 0.57, "k_wing": 1.14, "state_key": "be_eth_tight",
                         "test": "Their strikes + wings: Delta real ~41%/yr at 5x (t 2.42); 5-year replay t 0.65"}
RUNNING = ("be-btc-condor", "be-eth-tight")

# Sweet Spot updated portfolio (2026-12-06): full 8-sleeve E21 recipe (C3+C6 trend spreads + C2+C1 condors on BTC & ETH)
# capped at 12.0% combined weekly max-loss across all 8 books. 2020-26 backtest (-15% Delta haircut): 38.0% CAGR, 15.6% max DD,
# -11.5% worst week, Sharpe 2.78 (OOS 2023-26: 47.6% CAGR, 11.5% max DD, Sharpe 3.55). Kept separate from RUNNING above.
SWEETSPOT_CAP_PCT = 12.0
BOOKS["ss-c3-btc"] = {"name": "SS · Weekend trend spread (BTC)", "kind": "spread", "asset": "BTC", "leverage": 1.49, "expiry_days": 2, "hold_h": 42,
                      "k_short": 0.8, "k_wing": 1.6, "state_key": "ss_c3_btc", "group": "sweetspot",
                      "test": "E21 #1 BTC 42h trend spread (97.4% won, t 5.57)"}
BOOKS["ss-c3-eth"] = {"name": "SS · Weekend trend spread (ETH)", "kind": "spread", "asset": "ETH", "leverage": 1.76, "expiry_days": 2, "hold_h": 42,
                      "k_short": 0.8, "k_wing": 1.6, "state_key": "ss_c3_eth", "group": "sweetspot",
                      "test": "E21 #1 ETH 42h trend spread (96.1% won, t 5.54)"}
BOOKS["ss-c6-btc"] = {"name": "SS · Friday-night trend spread (BTC)", "kind": "spread", "asset": "BTC", "leverage": 1.93, "expiry_days": 1, "hold_h": 18,
                      "k_short": 0.8, "k_wing": 1.6, "state_key": "ss_c6_btc", "group": "sweetspot",
                      "test": "E21 #2 BTC 18h trend spread (94.4% won, t 5.46)"}
BOOKS["ss-c6-eth"] = {"name": "SS · Friday-night trend spread (ETH)", "kind": "spread", "asset": "ETH", "leverage": 1.82, "expiry_days": 1, "hold_h": 18,
                      "k_short": 0.8, "k_wing": 1.6, "state_key": "ss_c6_eth", "group": "sweetspot",
                      "test": "E21 #2 ETH 18h trend spread (93.9% won, t 5.74)"}
BOOKS["ss-c2-btc"] = {"name": "SS · Friday-night tight condor (BTC)", "kind": "condor", "asset": "BTC", "leverage": 1.42, "expiry_days": 1, "hold_h": 18,
                      "k_short": 0.57, "k_wing": 1.14, "state_key": "ss_c2_btc", "group": "sweetspot",
                      "test": "E21 #3 BTC tight condor (78.2% won, t 4.32)"}
BOOKS["ss-c2-eth"] = {"name": "SS · Friday-night tight condor (ETH)", "kind": "condor", "asset": "ETH", "leverage": 1.31, "expiry_days": 1, "hold_h": 18,
                      "k_short": 0.57, "k_wing": 1.14, "state_key": "ss_c2_eth", "group": "sweetspot",
                      "test": "E21 #3 ETH tight condor (78.1% won, t 4.25)"}
BOOKS["ss-c1-btc"] = {"name": "SS · Friday-night condor (BTC)", "kind": "condor", "asset": "BTC", "leverage": 1.22, "expiry_days": 1, "hold_h": 18,
                      "k_short": 0.8, "k_wing": 1.6, "state_key": "ss_c1_btc", "group": "sweetspot",
                      "test": "E21 #4 BTC condor (87.1% won, t 4.00)"}
BOOKS["ss-c1-eth"] = {"name": "SS · Friday-night condor (ETH)", "kind": "condor", "asset": "ETH", "leverage": 1.07, "expiry_days": 1, "hold_h": 18,
                      "k_short": 0.8, "k_wing": 1.6, "state_key": "ss_c1_eth", "group": "sweetspot",
                      "test": "E21 #4 ETH condor (84.6% won, t 4.92)"}
SS_RUNNING = ("ss-c3-btc", "ss-c3-eth", "ss-c6-btc", "ss-c6-eth", "ss-c2-btc", "ss-c2-eth", "ss-c1-btc", "ss-c1-eth")
QTY_STEP = {"ETH": 0.01, "BTC": 0.001}
# Delta's settlement index for options: the 30-minute average of these before expiry. (A product's own "settlement_price"
# is the OPTION's payout, "0" when it expires worthless; it must never be read as the underlying's price. Bug found
# 2026-11-21: both Friday condors were booked at BTC/ETH = 0, i.e. as full losses.)
INDEX = {"BTC": ".DEXBTUSD", "ETH": ".DEETHUSD"}


def get(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "eth-condor-paper"}), timeout=20, context=CTX) as r:
        return json.loads(r.read())


def next_entry(now: float) -> float:
    d = datetime.fromtimestamp(now, timezone.utc)
    t = d.replace(hour=RULE["hour"], minute=0, second=0, microsecond=0) + timedelta(days=(RULE["weekday"] - d.weekday()) % 7)
    if t.timestamp() + RULE["window_min"] * 60 <= now:
        t += timedelta(days=7)
    return t.timestamp()


def option_fee(px: float, qty: float, spot: float, rate: float, cap: float, gst: float) -> float:
    return (1 + gst) * min(rate * spot * qty, cap * px * qty)


def trade_charges(rec: dict, gst: float = 0.18) -> dict:
    """Explicit fee, 18% GST, 0% F&O TDS, and India F&O 31.2% (30% + 4% cess) tax breakdown for a settled trade."""
    if isinstance(rec.get("charges"), dict):
        return rec["charges"]
    entry_total = float(rec.get("fees") or 0.0)
    settle_total = float(rec.get("settle_fees") or 0.0)
    entry_base = round(entry_total / (1 + gst), 4)
    entry_gst = round(entry_total - entry_base, 4)
    settle_base = round(settle_total / (1 + gst), 4)
    settle_gst = round(settle_total - settle_base, 4)
    gross_pnl = round((float(rec.get("credit") or 0.0) - float(rec.get("owed") or 0.0)) * float(rec.get("qty") or 0.0), 2)
    pre_tax_net = round(float(rec.get("net") or 0.0), 2)
    est_tax = round(pre_tax_net * 0.312, 2)
    return {
        "gross_pnl": gross_pnl,
        "entry_fee_base": entry_base,
        "entry_gst": entry_gst,
        "settle_fee_base": settle_base,
        "settle_gst": settle_gst,
        "total_fee_base": round(entry_base + settle_base, 4),
        "total_gst": round(entry_gst + settle_gst, 4),
        "total_charges": round(entry_total + settle_total, 2),
        "tds": 0.0,
        "pre_tax_net": pre_tax_net,
        "est_tax_fo_31_2": est_tax,
        "after_tax_fo_31_2": round(pre_tax_net - est_tax, 2),
    }


def pick_strikes(listed: list[float], spot: float, hw_short: float, hw_wing: float) -> dict | None:
    """Nearest listed strikes to the targets; the wings must be strictly beyond the shorts."""
    if not listed:
        return None
    near = lambda x: min(listed, key=lambda k: abs(k - x))  # noqa: E731
    sc, sp = near(spot * (1 + hw_short)), near(spot * (1 - hw_short))
    wc = min((k for k in listed if k > sc), key=lambda k: abs(k - spot * (1 + hw_wing)), default=None)
    wp = min((k for k in listed if k < sp), key=lambda k: abs(k - spot * (1 - hw_wing)), default=None)
    if wc is None or wp is None or sc <= spot * 1.0005 or sp >= spot * 0.9995:
        return None
    return {"short_call": sc, "short_put": sp, "wing_call": wc, "wing_put": wp}


def pick_spread(listed: list[float], spot: float, hw_short: float, hw_wing: float, up: bool) -> dict | None:
    """Trend spread: above the 20-day average sell the put spread, below it the call spread (wing strictly further out)."""
    if not listed:
        return None
    near = lambda x: min(listed, key=lambda k: abs(k - x))  # noqa: E731
    if up:
        sp = near(spot * (1 - hw_short))
        wp = min((k for k in listed if k < sp), key=lambda k: abs(k - spot * (1 - hw_wing)), default=None)
        return None if wp is None or sp >= spot * 0.9995 else {"short_put": sp, "wing_put": wp}
    sc = near(spot * (1 + hw_short))
    wc = min((k for k in listed if k > sc), key=lambda k: abs(k - spot * (1 + hw_wing)), default=None)
    return None if wc is None or sc <= spot * 1.0005 else {"short_call": sc, "wing_call": wc}


def settle_value(legs: list[dict], price: float) -> float:
    """Value per unit owed (+) or received (-) at expiry for the short side of the condor."""
    v = 0.0
    for l in legs:
        intr = max(0.0, price - l["strike"]) if l["call"] else max(0.0, l["strike"] - price)
        v += intr if l["side"] == "sell" else -intr
    return v


class FridayCondor:
    def __init__(self, engine, capital: float = 10000.0, fetch=get, book: str = "fri-night"):
        self.eng, self.fetch, self.book = engine, fetch, book
        self.B = BOOKS[book]
        self.asset = self.B.get("asset", "ETH")
        self.lev = self.B.get("leverage", RULE["leverage"])
        self.step_q = QTY_STEP[self.asset]
        self.ks, self.kw = self.B.get("k_short", RULE["k_short"]), self.B.get("k_wing", RULE["k_wing"])
        self.gst = engine.C["gst"]
        self.state = {"cash": capital, "capital": capital, "last_entry_day": None, "pos": None, "events": []}
        r = None
        try:
            import sqlite3
            db = sqlite3.connect(str(engine.dbpath))
            r = db.execute("SELECT v FROM state WHERE k=?", (self.B["state_key"],)).fetchone()
            db.close()
        except Exception:
            pass
        if r:
            self.state.update(json.loads(r[0]))
        self.index_samples: list = []
        self.lock = threading.Lock()
        try:
            self.repair_bad_settlements()
        except Exception as e:  # network down: retried at the next start
            self._event(time.time(), "ERROR", f"settlement repair skipped: {type(e).__name__}: {e}")

    def repair_bad_settlements(self):
        """Re-settle trades that were booked at an impossible underlying price (the 2026-11-21 '0' bug), and correct cash."""
        import sqlite3
        db = sqlite3.connect(str(self.eng.dbpath), timeout=30)
        try:
            rows = db.execute("SELECT id, data FROM opt_trades").fetchall()
            for rid, data in rows:
                rec = json.loads(data)
                if rec.get("book") != self.book or not rec.get("spot") or rec.get("settle_price", 0) >= 0.5 * rec["spot"]:
                    continue
                price = self.index_settlement(rec["expiry_t"])
                if not price:
                    continue
                old_cash = (rec["credit"] - rec["owed"]) * rec["qty"] - rec["settle_fees"]
                owed, settle_fees, net, cash = self.settle_amounts(rec, price)
                self.state["cash"] += cash - old_cash
                was = rec["net"]
                rec |= {"settle_price": round(price, 2), "settle_source": "Delta index, 30-minute average before expiry (re-settled)",
                        "owed": round(owed, 4), "settle_fees": round(settle_fees, 4), "net": round(net, 2),
                        "net_pct": round(net / self.state["capital"] * 100, 3), "repaired": f"was booked at {self.asset} = 0, net {was:+.2f}"}
                db.execute("UPDATE opt_trades SET data=? WHERE id=?", (json.dumps(rec, default=str), rid))
                db.commit()
                self._event(time.time(), "REPAIR", f"the {rec['expiry_time'][:10]} expiry was wrongly settled at {self.asset} = 0 (net {was:+,.2f}); "
                            f"re-settled at {price:,.2f} from Delta's index: net {net:+,.2f}", {"net": net})
                self._save()
        finally:
            db.close()

    # ---- records (through the engine's single writer thread) ---------------------------------------------------------
    def _save(self):
        self.eng.out.put(("opt_state", (self.B["state_key"], json.dumps(self.state, default=str))))

    def _event(self, now, kind, text, extra=None):
        e = {"t": now, "time": utc(now), "time_ist": ist(now), "book": self.book, "kind": kind, "text": text} | (extra or {})
        self.state["events"] = (self.state["events"] + [e])[-200:]
        self.eng.out.put(("opt_event", e))

    # ---- market inputs ------------------------------------------------------------------------------------------------
    def spot(self) -> tuple[float | None, float]:
        i = self.eng.inst.get(f"{self.asset}USD")
        if i and i.index:
            return i.index, time.time() - i.index_rx
        try:
            return float(self.fetch(f"{API}/v2/tickers/{self.asset}USD")["result"]["spot_price"]), 0.0
        except Exception:
            return None, 1e9

    def dvol(self, entry_t: float) -> float | None:
        s = int(entry_t - 4 * 3600) * 1000
        rows = self.fetch(f"https://www.deribit.com/api/v2/public/get_volatility_index_data?currency={self.asset}&start_timestamp={s}&end_timestamp={int(entry_t) * 1000}&resolution=3600")["result"]["data"]
        want = int(entry_t // 3600 * 3600 - 3600) * 1000        # the hourly candle that closed at the entry hour
        for r in rows:
            if int(r[0]) == want:
                return float(r[4])
        return float(rows[-1][4]) if rows else None

    def trend_avg(self, now: float) -> float | None:
        """Average ETH index price at 00:00 UTC over the last 20 days (closes of the 20 completed daily candles)."""
        day0 = int(now // 86400 * 86400)
        # (was ".DE{asset}USD": right for ETH, but BTC's index is .DEXBTUSD, so a BTC trend book could never have entered)
        rows = self.fetch(f"{API}/v2/history/candles?resolution=1d&symbol={INDEX[self.asset]}&start={day0 - 21 * 86400}&end={day0}")["result"] or []
        closes = [float(r["close"]) for r in rows if day0 - 20 * 86400 <= int(r["time"]) <= day0 - 86400]
        return sum(closes) / 20 if len(closes) == 20 else None

    def chain(self, code: str) -> dict:
        rows = self.fetch(f"{API}/v2/tickers?contract_types=call_options,put_options&underlying_asset_symbols={self.asset}")["result"]
        return {r["symbol"]: r for r in rows if r["symbol"].endswith("-" + code)}

    # ---- the loop -----------------------------------------------------------------------------------------------------
    def loop(self):
        while True:
            try:
                self.step(time.time())
            except Exception as e:
                self._event(time.time(), "ERROR", f"{type(e).__name__}: {e}")
            time.sleep(15)

    def step(self, now: float):
        with self.lock:
            p = self.state["pos"]
            if p:
                if now >= p["expiry_t"] - 1800:
                    s, _ = self.spot()
                    if s:
                        self.index_samples.append((now, s))
                if now >= p["expiry_t"] + 120:
                    self.settle(now)
                elif now - p.get("marked_t", 0) >= 30:
                    self.mark(now)
                return
            if self.B.get("group") == "sweetspot":
                return                              # coordinated via step_sweetspot() so combined max loss fits the 12% cap
            day = utc(now)[:10]
            entry = next_entry(now)
            if entry <= now < entry + RULE["window_min"] * 60 and self.state["last_entry_day"] != day:
                self.state["last_entry_day"] = day
                self.enter(now)
                self._save()

    def plan_entry(self, now: float, ref_capital: float | None = None) -> tuple[dict | None, tuple | None]:
        """Fetch quotes, pick strikes, and compute unscaled quantities without mutating book state."""
        cap_base = ref_capital if ref_capital is not None else self.state["capital"]
        spot, age = self.spot()
        if not spot or age > 10:
            return None, (f"{self.asset} index is stale or missing ({age:.0f} s old); skipped this Friday", None)
        vol = self.dvol(now)
        if not vol:
            return None, (f"Deribit {self.asset} DVOL unavailable; skipped this Friday", None)
        expiry = datetime.fromtimestamp(now, timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0) + timedelta(days=self.B["expiry_days"])
        code = expiry.strftime("%d%m%y")
        ch = self.chain(code)
        T = self.B["hold_h"] / 8760
        hs, hw = self.ks * vol / 100 * math.sqrt(T), self.kw * vol / 100 * math.sqrt(T)
        calls = sorted(float(r["strike_price"]) for r in ch.values() if r["symbol"].startswith("C-"))
        puts = sorted(float(r["strike_price"]) for r in ch.values() if r["symbol"].startswith("P-"))
        trend = None
        if self.B["kind"] == "spread":
            avg = self.trend_avg(now)
            if not avg:
                return None, (f"20-day {self.asset} average unavailable (missing daily index candles); skipped this Friday", None)
            trend = {"avg20": round(avg, 2), "up": spot > avg}
            k = pick_spread(sorted(set(calls) & set(puts)), spot, hs, hw, spot > avg)
        else:
            k = pick_strikes(sorted(set(calls) & set(puts)), spot, hs, hw)
        if not k:
            return None, (f"no suitable listed strikes for the {code} expiry ({len(ch)} options listed)", None)
        sym = lambda kind, strike: f"{kind}-{self.asset}-{int(strike) if strike == int(strike) else strike}-{code}"  # noqa: E731
        spec = [x for x in (("short_call", "C", "sell"), ("short_put", "P", "sell"), ("wing_call", "C", "buy"), ("wing_put", "P", "buy")) if x[0] in k]
        legs = []
        for name, kind, side in spec:
            t = ch.get(sym(kind, k[name]))
            q = (t or {}).get("quotes") or {}
            px = float(q.get("best_bid") or 0) if side == "sell" else float(q.get("best_ask") or 0)
            if not t or px <= 0:
                return None, (f"no live {'bid' if side == 'sell' else 'ask'} for {sym(kind, k[name])}; strict fills forbid a mid-price fill", None)
            legs.append({"name": name, "symbol": t["symbol"], "strike": k[name], "call": kind == "C", "side": side, "px": px,
                         "mark": float(t.get("mark_price") or 0), "mark_iv": (t.get("quotes") or {}).get("mark_iv")})
        prod = self.fetch(f"{API}/v2/products/{legs[0]['symbol']}")["result"]
        rate, cap = float(prod["taker_commission_rate"]), float(prod["product_specs"].get("premium_commission_rate", 0.035))
        q = self.step_q
        raw_qty = round(math.floor(self.lev * cap_base / spot / q) * q, 6)
        credit = sum(l["px"] * (1 if l["side"] == "sell" else -1) for l in legs)
        width = max(k.get("wing_call", 0) - k.get("short_call", 0), k.get("short_put", 0) - k.get("wing_put", 0))
        unit_fees = sum(option_fee(l["px"], 1.0, spot, rate, cap, self.gst) for l in legs)
        raw_fees = sum(option_fee(l["px"], raw_qty, spot, rate, cap, self.gst) for l in legs)
        raw_max_loss = (width - credit) * raw_qty + raw_fees
        if credit <= 0:
            info = {"spot": spot, "dvol": vol, "code": code, "credit": round(credit, 4), "credit_bp": round(credit / spot * 1e4, 1),
                    "qty": raw_qty, "max_loss": round(raw_max_loss, 2), "max_loss_pct": round(raw_max_loss / cap_base * 100, 2),
                    "fees": round(raw_fees, 4), "legs": legs, "sized_down": None, "trend": trend}
            return None, (f"net credit {credit:.2f} is not positive at the live bid/ask", info)
        return {"spot": spot, "vol": vol, "expiry": expiry, "code": code, "k": k, "legs": legs, "rate": rate, "cap": cap,
                "raw_qty": raw_qty, "credit": credit, "width": width, "unit_fees": unit_fees, "raw_max_loss": raw_max_loss,
                "trend": trend, "cap_base": cap_base}, None

    def commit_entry(self, now: float, plan: dict, scale: float = 1.0, cap_pct: float | None = None,
                     portfolio_cap_pct: float | None = None):
        spot, vol, expiry, code = plan["spot"], plan["vol"], plan["expiry"], plan["code"]
        k, legs, rate, cap = plan["k"], plan["legs"], plan["rate"], plan["cap"]
        credit, width, unit_fees, cap_base = plan["credit"], plan["width"], plan["unit_fees"], plan["cap_base"]
        q = self.step_q
        qty = round(math.floor(plan["raw_qty"] * scale / q) * q, 6)
        sized_down = None
        if scale < 0.9999 and portfolio_cap_pct is not None:
            sized_down = f"size cut from {plan['raw_qty']:g} to {qty:g} {self.asset} by the {portfolio_cap_pct:g}% portfolio weekly risk cap"
        limit_pct = cap_pct if cap_pct is not None else RULE["max_loss_pct"]
        if credit > 0 and (width - credit + unit_fees) * qty > limit_pct / 100 * cap_base:
            fit = round(math.floor(limit_pct / 100 * cap_base / (width - credit + unit_fees) / q) * q, 6)
            sized_down = f"size cut from {qty:g} to {fit:g} {self.asset} so the worst possible loss stays within {limit_pct}% of capital"
            qty = fit
        fees = sum(option_fee(l["px"], qty, spot, rate, cap, self.gst) for l in legs)
        entry_fee_base = round(fees / (1 + self.gst), 4)
        entry_gst = round(fees - entry_fee_base, 4)
        max_loss = (width - credit) * qty + fees
        info = {"spot": spot, "dvol": vol, "code": code, "credit": round(credit, 4), "credit_bp": round(credit / spot * 1e4, 1),
                "qty": round(qty, 6), "max_loss": round(max_loss, 2), "max_loss_pct": round(max_loss / cap_base * 100, 2),
                "fees": round(fees, 4), "entry_fee_base": entry_fee_base, "entry_gst": entry_gst, "legs": legs,
                "sized_down": sized_down, "trend": plan["trend"], "portfolio_cap_pct": portfolio_cap_pct}
        if qty < q or max_loss > limit_pct / 100 * cap_base * 1.001:
            return self._event(now, "NO_TRADE", f"worst possible loss {max_loss:,.0f} is over {limit_pct}% of capital", info)
        self.state["cash"] -= fees
        self.state["pos"] = {"entry_t": now, "entry_time": utc(now), "entry_ist": ist(now), "expiry_t": expiry.timestamp(),
                             "expiry_time": utc(expiry.timestamp()), "rate": rate, "cap": cap, "marked_t": 0, "mark_pnl": None, **info}
        trend = plan["trend"]
        if trend:
            what = (f"{self.asset} {spot:,.2f} is {'above' if trend['up'] else 'below'} its 20-day average {trend['avg20']:,.2f}, so only the "
                    + (f"put side: sold the {k['short_put']:g} put and bought the {k['wing_put']:g} put" if trend["up"] else
                       f"call side: sold the {k['short_call']:g} call and bought the {k['wing_call']:g} call"))
        else:
            what = f"sold the {k['short_put']:g}/{k['short_call']:g} strangle and bought the {k['wing_put']:g}/{k['wing_call']:g} wings"
        self._event(now, "ENTER", f"{what}, "
                    f"{qty:g} {self.asset} each, for a net credit of {credit:.2f} per {self.asset} ({credit * qty:,.2f} total, {info['credit_bp']} bp of spot). "
                    f"{self.asset} {spot:,.2f}, DVOL {vol:.1f}. Worst possible loss {max_loss:,.2f} ({info['max_loss_pct']}% of capital); expires {expiry:%a %d %b} 17:30 IST."
                    + (f" ({sized_down})" if sized_down else ""), info)

    def enter(self, now: float):
        plan, skip = self.plan_entry(now)
        if skip:
            return self._event(now, "NO_TRADE", skip[0], skip[1])
        return self.commit_entry(now, plan)

    def mark(self, now: float):
        p = self.state["pos"]
        try:
            ch = self.chain(p["code"])
        except Exception:
            return
        cost_now = 0.0
        for l in p["legs"]:
            t = ch.get(l["symbol"])
            if not t:
                return
            l["mark_now"] = float(t.get("mark_price") or 0)
            cost_now += l["mark_now"] * (1 if l["side"] == "sell" else -1)
        p["mark_pnl"] = round((p["credit"] - cost_now) * p["qty"] - p["fees"], 4)
        p["marked_t"] = now
        self._save()

    def index_settlement(self, expiry_t: float) -> float | None:
        """Delta's settlement rule: mean of the index's 1-minute closes over the 30 minutes before expiry."""
        e = int(expiry_t)
        rows = self.fetch(f"{API}/v2/history/candles?resolution=1m&symbol={INDEX[self.asset]}&start={e - 1800}&end={e}")["result"] or []
        xs = [float(r["close"]) for r in rows if e - 1800 <= int(r["time"]) < e and float(r["close"]) > 0]
        return sum(xs) / len(xs) if len(xs) >= 25 else None

    def settle_amounts(self, p: dict, price: float) -> tuple[float, float, float, float]:
        """owed per unit, settlement fees, net P&L, and the cash that settlement adds."""
        owed = settle_value(p["legs"], price)
        settle_fees = sum(option_fee(max(0.0, (price - l["strike"]) if l["call"] else (l["strike"] - price)), p["qty"], price, p["rate"], p["cap"], self.gst)
                          for l in p["legs"])
        cash = (p["credit"] - owed) * p["qty"] - settle_fees
        return owed, settle_fees, cash - p["fees"], cash

    def settle(self, now: float):
        p = self.state["pos"]
        price, source = None, ""
        try:
            price = self.index_settlement(p["expiry_t"])
            source = "Delta index, 30-minute average before expiry"
        except Exception:
            price = None
        if price is None:
            xs = [s for t, s in self.index_samples if p["expiry_t"] - 1800 <= t <= p["expiry_t"] and s and s > 0]
            if len(xs) >= 10:
                price, source = sum(xs) / len(xs), "30-minute average of index samples taken live"
            elif now < p["expiry_t"] + 6 * 3600:
                return                      # wait for Delta's index candles
            else:
                s, _ = self.spot()
                if not s or s <= 0:
                    return
                price, source = s, "spot index 6 h after expiry (index candles unavailable)"
        if not price or price < 0.5 * p["spot"] or price > 2 * p["spot"]:
            return self._event(now, "ERROR", f"settlement price {price} rejected (entry spot {p['spot']}); will retry")
        owed, settle_fees, net, cash = self.settle_amounts(p, price)
        self.state["cash"] += cash
        rec = {k: v for k, v in p.items() if k not in ("legs",)} | {"book": self.book, "legs": p["legs"], "settle_price": round(price, 2), "settle_source": source,
                                                                    "owed": round(owed, 4), "settle_fees": round(settle_fees, 4), "net": round(net, 2),
                                                                    "net_pct": round(net / self.state["capital"] * 100, 3), "closed": utc(now)}
        rec["charges"] = trade_charges(rec, self.gst)
        self.eng.out.put(("opt_trade", rec))
        self.state["pos"] = None
        self.index_samples = []
        self._event(now, "SETTLE", f"expired with {self.asset} at {price:,.2f} ({source}): {'all legs worthless, full credit kept' if owed == 0 else f'paid {owed:.2f} per {self.asset}'}; "
                    f"net {net:+,.2f} ({rec['net_pct']:+.2f}% of capital) after fees & 18% GST", {"net": net, "charges": rec["charges"]})
        self._save()

    def view(self) -> dict:
        with self.lock:
            s = json.loads(json.dumps(self.state, default=str))
        now = time.time()
        s["next_entry_utc"] = utc(next_entry(now))
        s["next_entry_ist"] = datetime.fromtimestamp(next_entry(now) + 19800, timezone.utc).strftime("%a %d %b %H:%M IST")
        s["next_entry_in_h"] = round((next_entry(now) - now) / 3600, 1)
        s["rule"] = RULE | {"hold_h": self.B["hold_h"], "expiry_days": self.B["expiry_days"], "leverage": round(self.lev, 2), "asset": self.asset,
                            "k_short": self.ks, "k_wing": self.kw, "kind": self.B["kind"], "group": self.B.get("group", "base")}
        s["book"], s["book_name"], s["test"] = self.book, self.B["name"], self.B["test"]
        s["equity"] = s["cash"] + ((s["pos"] or {}).get("mark_pnl") or 0) + ((s["pos"] or {}).get("fees") or 0) if s["pos"] else s["cash"]
        return s


def step_sweetspot(ss_books: list, now: float, cap_pct: float = SWEETSPOT_CAP_PCT):
    """Step the 8 Sweet Spot option books together so combined weekly max loss stays <= cap_pct of current portfolio equity."""
    if not ss_books:
        return
    day = utc(now)[:10]
    entry = next_entry(now)
    in_win = entry <= now < entry + RULE["window_min"] * 60
    due = []
    for b in ss_books:
        if b.state["pos"]:
            b.step(now)
        elif in_win and b.state["last_entry_day"] != day:
            due.append(b)
    if not due:
        return
    base_cap = ss_books[0].state["capital"]
    ss_equity = max(100.0, base_cap + sum(b.state["cash"] - b.state["capital"] for b in ss_books))
    cache = {}
    ready, skips = [], []
    for b in due:
        orig_fetch = b.fetch
        def cached_fetch(url, _f=orig_fetch):
            if url not in cache:
                cache[url] = _f(url)
            return cache[url]
        with b.lock:
            b.fetch = cached_fetch
            try:
                plan, skip = b.plan_entry(now, ref_capital=ss_equity)
            except Exception as e:
                plan, skip = None, (f"{type(e).__name__}: {e}", None)
            finally:
                b.fetch = orig_fetch
        if plan:
            ready.append((b, plan))
        else:
            skips.append((b, skip))
    for b, skip in skips:
        with b.lock:
            b.state["last_entry_day"] = day
            b._event(now, "NO_TRADE", skip[0], skip[1])
            b._save()
    total_raw = sum(pl["raw_max_loss"] for _, pl in ready)
    limit = cap_pct / 100.0 * ss_equity
    scale = min(1.0, limit / total_raw) if total_raw > 0 else 1.0
    for b, pl in ready:
        with b.lock:
            b.state["last_entry_day"] = day
            b.commit_entry(now, pl, scale=scale, cap_pct=cap_pct, portfolio_cap_pct=cap_pct if scale < 0.9999 else None)
            b._save()

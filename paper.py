#!/usr/bin/env python3
"""
Paper-trading engine (simulation only — no accounts, no real orders, no API keys).

Books: size {1000, 12} x strategy {BH, DCA, MA, REB} x ratio {50/50, 70/30} x cash-yield {0%, Venus 4.77%}.
Data: Binance public daily klines (data-api.binance.vision, no key needed). Signals use COMPLETED
daily candles only; a signal from close t is executed at close t+1 (no lookahead).
Costs: 0.15% per trade leg (0.10% fee + 0.05% slippage). Minimum order 5 USDT (exchange reality);
undersized orders are rejected and logged as blocked (this is what the 12 USDT "realistic" books are for).
State: state.json (rewritten each run). Events: paper-ledger.jsonl (append-only).
Optional config: copy config.example.json to config.json next to this script to override defaults.
Usage: python3 paper.py init | update | report
"""
import json, os, sys, urllib.request, datetime as dt

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "state.json")
LEDGER = os.path.join(HERE, "paper-ledger.jsonl")
CONFIG = os.path.join(HERE, "config.json")
BASE = "https://data-api.binance.vision"
COST = 0.0015
MIN_ORDER = 5.0
VENUS_APY = 0.0477
MA_FAST = 20
MA_SLOW = 60
SIZES = [1000.0, 12.0]
RATIOS = {"50/50": 0.5, "70/30": 0.7}   # BTC weight
STRATS = ["BH", "DCA", "MA", "REB"]
YIELDS = ["c0", "cv"]                    # cash at 0% / cash at Venus APY
REB_THRESHOLD = 0.05                     # 5pp drift triggers rebalance
DCA_PERIODS = 12
DCA_INTERVAL_DAYS = 30

HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
           "Accept": "application/json",
           "Accept-Language": "en-US,en;q=0.9",
           "Connection": "keep-alive"}


def load_config():
    """Override the defaults above from config.json if it exists. Unknown keys are ignored."""
    if not os.path.exists(CONFIG):
        return
    try:
        with open(CONFIG) as f:
            cfg = json.load(f)
    except (OSError, ValueError) as e:
        print(f"warning: ignoring unreadable config.json ({e}); using defaults", file=sys.stderr)
        return
    g = globals()
    for key in ("COST", "MIN_ORDER", "VENUS_APY", "MA_FAST", "MA_SLOW",
                "REB_THRESHOLD", "DCA_PERIODS", "DCA_INTERVAL_DAYS"):
        if key in cfg:
            g[key] = cfg[key]
    if "SIZES" in cfg:
        g["SIZES"] = [float(x) for x in cfg["SIZES"]]
    if "RATIOS" in cfg:
        g["RATIOS"] = {k: float(v) for k, v in cfg["RATIOS"].items()}
    if "STRATS" in cfg:
        g["STRATS"] = list(cfg["STRATS"])
    if "YIELDS" in cfg:
        g["YIELDS"] = list(cfg["YIELDS"])


load_config()
DAILY_RATE = (1 + VENUS_APY) ** (1 / 365) - 1


def fetch_closes(symbol, days=260):
    start_ms = int((dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).timestamp() * 1000)
    url = f"{BASE}/api/v3/klines?symbol={symbol}&interval=1d&startTime={start_ms}&limit=1000"
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=30) as r:
        rows = json.loads(r.read())
    today_utc = dt.datetime.now(dt.timezone.utc).date().isoformat()
    out = {}
    for k in rows:
        d = dt.datetime.fromtimestamp(k[0] / 1000, tz=dt.timezone.utc).date().isoformat()
        if d < today_utc:  # completed candles only
            out[d] = float(k[4])
    return out

def fetch_price(symbol):
    url = f"{BASE}/api/v3/ticker/price?symbol={symbol}"
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=30) as r:
        return float(json.loads(r.read())["price"])

def log_event(ev):
    ev["ts"] = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    with open(LEDGER, "a") as f:
        f.write(json.dumps(ev) + "\n")

def sma(vals, n):
    return sum(vals[-n:]) / n if len(vals) >= n else None

def new_book(size, strat, ratio_name, yld):
    b = {"size": size, "strategy": strat, "ratio": ratio_name, "yield": yld,
         "cash": size, "btc": 0.0, "eth": 0.0,
         "sleeves": {"BTC": {"qty": 0.0, "cash": 0.0}, "ETH": {"qty": 0.0, "cash": 0.0}},
         "trades": 0, "fees": 0.0, "blocked": 0, "signals": 0,
         "peak": size, "mdd": 0.0, "pending": [], "dca_done": 0,
         "start_date": None, "equity": size}
    if strat == "MA":
        b["cash"] = 0.0
        w = RATIOS[ratio_name]
        b["sleeves"]["BTC"]["cash"] = size * w
        b["sleeves"]["ETH"]["cash"] = size * (1 - w)
    return b

def book_id(b):
    return f"{int(b['size'])}U-{b['strategy']}-{b['ratio']}-{b['yield']}"

def equity(b, pb, pe):
    if b["strategy"] == "MA":
        return (b["sleeves"]["BTC"]["qty"] * pb + b["sleeves"]["BTC"]["cash"]
                + b["sleeves"]["ETH"]["qty"] * pe + b["sleeves"]["ETH"]["cash"])
    return b["cash"] + b["btc"] * pb + b["eth"] * pe

def buy_amount(b, asset, amount, price, sleeve=None):
    """Spend `amount` quote currency buying asset. Returns True if executed."""
    if amount < MIN_ORDER:
        b["blocked"] += 1
        log_event({"event": "blocked_min_order", "book": book_id(b), "asset": asset,
                   "amount": round(amount, 4), "min_order": MIN_ORDER})
        return False
    fee = amount * COST
    qty = amount * (1 - COST) / price
    b["trades"] += 1
    b["fees"] += fee
    if sleeve is not None:
        s = b["sleeves"][sleeve]
        s["cash"] -= amount
        s["qty"] += qty
    else:
        b["cash"] -= amount
        if asset == "BTC":
            b["btc"] += qty
        else:
            b["eth"] += qty
    log_event({"event": "buy", "book": book_id(b), "asset": asset, "amount": round(amount, 4),
               "qty": qty, "price": price, "fee": round(fee, 4)})
    return True

def sell_all(b, asset, price, sleeve=None):
    if sleeve is not None:
        s = b["sleeves"][sleeve]
        qty = s["qty"]
        if qty <= 0:
            return False
        proceeds = qty * price
        if proceeds < MIN_ORDER:
            b["blocked"] += 1
            log_event({"event": "blocked_min_order", "book": book_id(b), "asset": asset,
                       "amount": round(proceeds, 4), "side": "sell", "min_order": MIN_ORDER})
            return False
        fee = proceeds * COST
        s["qty"] = 0.0
        s["cash"] += proceeds * (1 - COST)
    else:
        qty = b["btc"] if asset == "BTC" else b["eth"]
        if qty <= 0:
            return False
        proceeds = qty * price
        if proceeds < MIN_ORDER:
            b["blocked"] += 1
            log_event({"event": "blocked_min_order", "book": book_id(b), "asset": asset,
                       "amount": round(proceeds, 4), "side": "sell", "min_order": MIN_ORDER})
            return False
        fee = proceeds * COST
        if asset == "BTC":
            b["btc"] = 0.0
        else:
            b["eth"] = 0.0
        b["cash"] += proceeds * (1 - COST)
    b["trades"] += 1
    b["fees"] += fee
    log_event({"event": "sell", "book": book_id(b), "asset": asset, "qty": qty,
               "price": price, "fee": round(fee, 4)})
    return True

def ma_signal(closes, asset):
    vals = closes[asset]
    s_fast, s_slow = sma(vals, MA_FAST), sma(vals, MA_SLOW)
    if s_fast is None or s_slow is None:
        return None
    return s_fast > s_slow  # True = hold asset, False = hold cash

def init_state():
    closes = {"BTC": fetch_closes("BTCUSDT"), "ETH": fetch_closes("ETHUSDT")}
    dates = sorted(set(closes["BTC"]) & set(closes["ETH"]))
    last = dates[-1]
    pb, pe = closes["BTC"][last], closes["ETH"][last]
    series = {"BTC": [closes["BTC"][d] for d in dates], "ETH": [closes["ETH"][d] for d in dates]}
    books = []
    for size in SIZES:
        for strat in STRATS:
            for rn in RATIOS:
                for yld in YIELDS:
                    b = new_book(size, strat, rn, yld)
                    b["start_date"] = last
                    w = RATIOS[rn]
                    if strat in ("BH", "REB"):
                        buy_amount(b, "BTC", size * w, pb)
                        buy_amount(b, "ETH", size * (1 - w), pe)
                    elif strat == "DCA":
                        inst = size / DCA_PERIODS
                        buy_amount(b, "BTC", inst * w, pb)
                        buy_amount(b, "ETH", inst * (1 - w), pe)
                        b["dca_done"] = 1
                    elif strat == "MA":
                        for asset, price in (("BTC", pb), ("ETH", pe)):
                            sig = ma_signal(series, asset)
                            b["signals"] += 1
                            log_event({"event": "ma_initial_signal", "book": book_id(b),
                                       "asset": asset, "hold_asset": bool(sig), "date": last})
                            if sig:
                                amt = b["sleeves"][asset]["cash"]
                                buy_amount(b, asset, amt, price, sleeve=asset)
                    b["equity"] = equity(b, pb, pe)
                    books.append(b)
    st = {"created": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
          "last_processed": last, "dates_tail": dates[-90:],
          "closes_tail": {"BTC": series["BTC"][-90:], "ETH": series["ETH"][-90:]},
          "books": books}
    with open(STATE, "w") as f:
        json.dump(st, f, indent=1)
    log_event({"event": "init", "date": last, "btc_close": pb, "eth_close": pe, "books": len(books)})
    return st

def accrue(b):
    if b["yield"] != "cv":
        return
    if b["strategy"] == "MA":
        for s in b["sleeves"].values():
            s["cash"] *= (1 + DAILY_RATE)
    else:
        b["cash"] *= (1 + DAILY_RATE)

def process_day(st, date, pb, pe):
    series = {"BTC": st["closes_tail"]["BTC"] + [pb], "ETH": st["closes_tail"]["ETH"] + [pe]}
    for b in st["books"]:
        accrue(b)
        # 1) execute pending actions from yesterday's signals at today's close
        for act in b["pending"]:
            if act["type"] == "ma_set":
                asset, price = act["asset"], (pb if act["asset"] == "BTC" else pe)
                s = b["sleeves"][asset]
                if act["to_asset"] and s["qty"] == 0 and s["cash"] > 0:
                    buy_amount(b, asset, s["cash"], price, sleeve=asset)
                elif not act["to_asset"] and s["qty"] > 0:
                    sell_all(b, asset, price, sleeve=asset)
            elif act["type"] == "rebalance":
                do_rebalance(b, pb, pe)
        b["pending"] = []
        # 2) today's decisions
        if b["strategy"] == "MA":
            for asset in ("BTC", "ETH"):
                sig = ma_signal(series, asset)
                if sig is None:
                    continue
                held = b["sleeves"][asset]["qty"] > 0
                if sig != held:
                    b["signals"] += 1
                    b["pending"].append({"type": "ma_set", "asset": asset, "to_asset": sig})
                    log_event({"event": "ma_signal", "book": book_id(b), "asset": asset,
                               "to_asset": sig, "date": date})
        elif b["strategy"] == "REB":
            eq = equity(b, pb, pe)
            if eq > 0:
                w_now = (b["btc"] * pb) / eq
                if abs(w_now - RATIOS[b["ratio"]]) > REB_THRESHOLD:
                    b["signals"] += 1
                    b["pending"].append({"type": "rebalance"})
                    log_event({"event": "reb_signal", "book": book_id(b), "date": date,
                               "btc_weight": round(w_now, 4)})
        elif b["strategy"] == "DCA":
            start = dt.date.fromisoformat(b["start_date"])
            elapsed = (dt.date.fromisoformat(date) - start).days
            due = min(DCA_PERIODS, elapsed // DCA_INTERVAL_DAYS + 1)
            while b["dca_done"] < due:
                inst = b["size"] / DCA_PERIODS
                w = RATIOS[b["ratio"]]
                buy_amount(b, "BTC", inst * w, pb)
                buy_amount(b, "ETH", inst * (1 - w), pe)
                b["dca_done"] += 1
                log_event({"event": "dca_installment", "book": book_id(b),
                           "n": b["dca_done"], "date": date})
        # 3) mark-to-market / drawdown
        b["equity"] = equity(b, pb, pe)
        b["peak"] = max(b["peak"], b["equity"])
        b["mdd"] = min(b["mdd"], b["equity"] / b["peak"] - 1.0)
    st["dates_tail"] = (st["dates_tail"] + [date])[-90:]
    st["closes_tail"]["BTC"] = series["BTC"][-90:]
    st["closes_tail"]["ETH"] = series["ETH"][-90:]
    st["last_processed"] = date

def do_rebalance(b, pb, pe):
    eq = equity(b, pb, pe)
    w = RATIOS[b["ratio"]]
    tgt_btc, tgt_eth = eq * w, eq * (1 - w)
    cur_btc, cur_eth = b["btc"] * pb, b["eth"] * pe
    # sell overweight first, then buy underweight with available cash
    if cur_btc > tgt_btc:
        excess_val = cur_btc - tgt_btc
        qty = excess_val / pb
        proceeds = excess_val
        if proceeds >= MIN_ORDER:
            fee = proceeds * COST
            b["btc"] -= qty
            b["cash"] += proceeds * (1 - COST)
            b["trades"] += 1
            b["fees"] += fee
            log_event({"event": "reb_sell", "book": book_id(b), "asset": "BTC",
                       "amount": round(proceeds, 4), "fee": round(fee, 4)})
        else:
            b["blocked"] += 1
    if cur_eth > tgt_eth:
        excess_val = cur_eth - tgt_eth
        qty = excess_val / pe
        proceeds = excess_val
        if proceeds >= MIN_ORDER:
            fee = proceeds * COST
            b["eth"] -= qty
            b["cash"] += proceeds * (1 - COST)
            b["trades"] += 1
            b["fees"] += fee
            log_event({"event": "reb_sell", "book": book_id(b), "asset": "ETH",
                       "amount": round(proceeds, 4), "fee": round(fee, 4)})
        else:
            b["blocked"] += 1
    if cur_btc < tgt_btc:
        buy_amount(b, "BTC", min(tgt_btc - cur_btc, b["cash"]), pb)
    if cur_eth < tgt_eth:
        buy_amount(b, "ETH", min(tgt_eth - cur_eth, b["cash"]), pe)

def update_state():
    with open(STATE) as f:
        st = json.load(f)
    closes = {"BTC": fetch_closes("BTCUSDT"), "ETH": fetch_closes("ETHUSDT")}
    dates = sorted(set(closes["BTC"]) & set(closes["ETH"]))
    new_dates = [d for d in dates if d > st["last_processed"]]
    for d in new_dates:
        process_day(st, d, closes["BTC"][d], closes["ETH"][d])
    with open(STATE, "w") as f:
        json.dump(st, f, indent=1)
    log_event({"event": "update", "new_days": new_dates})
    return st, new_dates

def report(st):
    pb, pe = fetch_price("BTCUSDT"), fetch_price("ETHUSDT")
    lines = [f"Paper books (live valuation BTC ${pb:,.2f} / ETH ${pe:,.2f}; processed through {st['last_processed']})",
             f"{'book':28s} {'equity':>10s} {'return':>8s} {'mdd':>8s} {'trades':>6s} {'fees':>8s} {'blocked':>7s}"]
    for b in sorted(st["books"], key=lambda x: (x["size"], x["strategy"], x["ratio"], x["yield"])):
        eq = equity(b, pb, pe)
        lines.append(f"{book_id(b):28s} {eq:10.2f} {eq / b['size'] - 1:+8.2%} {b['mdd']:8.2%} "
                     f"{b['trades']:6d} {b['fees']:8.3f} {b['blocked']:7d}")
    return "\n".join(lines)

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "report"
    if cmd == "init":
        st = init_state()
        print(f"initialized {len(st['books'])} books at {st['last_processed']}")
        print(report(st))
    elif cmd == "update":
        st, nd = update_state()
        print(f"processed new days: {nd}")
        print(report(st))
    else:
        with open(STATE) as f:
            print(report(json.load(f)))

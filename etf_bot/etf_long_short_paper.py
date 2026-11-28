#!/usr/bin/env python3
"""
etf_long_short_paper.py - ETF-Bot fuer Alpaca PAPER Trading (Spielgeld)

Setzt auf steigende UND fallende Kurse:
  LONG  wenn Kurs > SMA200  und SMA20 > SMA50   (Aufwaertstrend)
  SHORT wenn Kurs < SMA200  und SMA20 < SMA50   (Abwaertstrend)
  FLAT  sonst (kein klarer Trend -> Cash)

Regeln:
  - Signale aus Tageskerzen, Umschichtung hoechstens 1x pro Handelstag
  - gleiche Gewichtung: max. 10 % des Kontos je ETF, max. 60 % insgesamt
  - Stop-Loss 5 % gegen die Position, alle 15 Minuten geprueft
  - nur Paper-Endpoint, Live ist absichtlich nicht vorgesehen

Start:
  set -a; source .env; set +a          # ALPACA_API_KEY / ALPACA_SECRET_KEY
  python3 etf_long_short_paper.py --selftest   # Test ohne Netz
  python3 etf_long_short_paper.py --once --dry-run   # ein Durchlauf, keine Orders, kein State
  nohup python3 etf_long_short_paper.py > /dev/null 2>&1 &   # Dauerbetrieb

Ehrlicher Hinweis: Trendfolge-Regeln dieser Art haben in den eigenen Backtests
keinen gesicherten Vorteil gegen Kaufen-und-Halten gezeigt. Dieser Bot ist ein
Paper-Test, keine Gewinnstrategie.
"""

import argparse
import fcntl
import json
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# ------------------------------------------------------------ Einstellungen
WATCHLIST = ["SPY", "QQQ", "IWM", "DIA", "TLT", "GLD"]
SMA_FAST, SMA_MID, SMA_SLOW = 20, 50, 200
MAX_PCT_PER_ETF = 0.10          # 10 % des Kontowerts je ETF
MAX_GROSS_PCT = 0.60            # Summe long + short hoechstens 60 %
STOP_LOSS_PCT = 0.05            # 5 % gegen die Position
LOOP_SECONDS = 15 * 60          # alle 15 Minuten
PAPER_URL = "https://paper-api.alpaca.markets"

STATE_FILE = os.path.join(BASE_DIR, "etf_bot_state.json")
STATUS_FILE = os.path.join(BASE_DIR, "etf_bot_status.json")
LOG_FILE = os.path.join(BASE_DIR, "etf_bot.log")
LOCK_FILE = os.path.join(BASE_DIR, "etf_bot.lock")

log = logging.getLogger("etf_bot")


def setup_logging():
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = RotatingFileHandler(LOG_FILE, maxBytes=5_000_000, backupCount=5)
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(fh)
    log.addHandler(sh)


# ------------------------------------------------------------ Signal (rein, ohne Netz)
def sma(values, n):
    if len(values) < n:
        return None
    return sum(values[-n:]) / n


def trend_signal(closes):
    """+1 long, -1 short, 0 flat. closes = Liste Tagesschlusskurse, aelteste zuerst."""
    if len(closes) < SMA_SLOW:
        return 0
    price = closes[-1]
    s20, s50, s200 = sma(closes, SMA_FAST), sma(closes, SMA_MID), sma(closes, SMA_SLOW)
    if price > s200 and s20 > s50:
        return 1
    if price < s200 and s20 < s50:
        return -1
    return 0


def target_qty(signal, equity, price, n_active):
    """Ganze Stueck (Shorts brauchen ganze Aktien). Positiv long, negativ short."""
    if signal == 0 or price <= 0 or n_active == 0:
        return 0
    pct = min(MAX_PCT_PER_ETF, MAX_GROSS_PCT / n_active)
    qty = int((equity * pct) // price)
    return qty * signal


def stop_hit(side_qty, entry, price):
    if side_qty > 0:
        return price <= entry * (1 - STOP_LOSS_PCT)
    if side_qty < 0:
        return price >= entry * (1 + STOP_LOSS_PCT)
    return False


# ------------------------------------------------------------ Zustand
def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def acquire_lock():
    """Verhindert eine zweite Instanz (ein Bot pro Paper-Konto).

    flock statt "Datei existiert": nach einem Absturz gibt das Betriebssystem
    den Lock frei, eine liegengebliebene etf_bot.lock blockiert also nichts.
    Das Datei-Objekt muss offen bleiben, solange der Bot laeuft.
    """
    f = open(LOCK_FILE, "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


# ------------------------------------------------------------ Alpaca
def connect():
    import alpaca_trade_api as tradeapi
    key = os.getenv("ALPACA_PAPER_API_KEY") or os.getenv("ALPACA_API_KEY")
    secret = os.getenv("ALPACA_PAPER_SECRET_KEY") or os.getenv("ALPACA_SECRET_KEY")
    if not key or not secret:
        sys.exit("ALPACA_API_KEY / ALPACA_SECRET_KEY fehlen (set -a; source .env; set +a)")
    return tradeapi.REST(key, secret, PAPER_URL, api_version="v2")


def daily_closes(api, symbol):
    start = (datetime.now(timezone.utc) - timedelta(days=400)).isoformat()
    bars = api.get_bars(symbol, "1Day", start=start, feed="iex").df
    if bars is None or bars.empty:
        return []
    return [float(c) for c in bars["close"].tolist()]


def last_price(api, symbol):
    try:
        return float(api.get_latest_trade(symbol, feed="iex").price)
    except Exception as e:
        log.warning("%s: kein aktueller Kurs (%s)", symbol, e)
        return None


def current_positions(api):
    out = {}
    for p in api.list_positions():
        out[p.symbol] = {"qty": int(float(p.qty)), "entry": float(p.avg_entry_price)}
    return out


def open_order_symbols(api):
    """Symbole mit noch nicht ausgefuehrten Orders. None, wenn nicht abrufbar.

    Ohne diese Pruefung wuerde z. B. eine haengende Stop-Order alle 15 Minuten
    erneut gesendet - aus einem Long wird so ein Short.
    """
    try:
        return {o.symbol for o in api.list_orders(status="open")}
    except Exception as e:
        log.error("Offene Orders nicht abrufbar (%s)", e)
        return None


def has_open_order(api, symbol):
    """Fail-safe: im Zweifel (Fehler beim Abruf) gilt die Order als offen."""
    try:
        return len(api.list_orders(status="open", symbols=[symbol])) > 0
    except Exception as e:
        log.error("%s: offene Orders nicht abrufbar (%s)", symbol, e)
        return True


def send_order(api, symbol, delta, dry_run):
    """delta > 0 kaufen, delta < 0 verkaufen/leerverkaufen."""
    if delta == 0:
        return
    side = "buy" if delta > 0 else "sell"
    qty = abs(delta)
    if dry_run:
        log.info("[DRY-RUN] %s %d %s", side, qty, symbol)
        return
    try:
        api.submit_order(symbol=symbol, qty=qty, side=side, type="market", time_in_force="day")
        log.info("ORDER %s %d %s", side, qty, symbol)
    except Exception as e:
        log.error("Order %s %d %s abgelehnt: %s", side, qty, symbol, e)


def move_to(api, symbol, have, want, dry_run):
    """Alpaca erlaubt keinen direkten Wechsel long->short in einer Order: erst schliessen.

    True = fertig, False = Schliess-Order noch offen, Gegenseite wartet auf
    den naechsten Durchlauf.
    """
    if have == want:
        return True
    if have != 0 and (want == 0 or (have > 0) != (want > 0)):
        send_order(api, symbol, -have, dry_run)
        have = 0
        if want != 0 and not dry_run:
            time.sleep(3)
            if has_open_order(api, symbol):
                log.warning("%s: Schliess-Order noch offen -> Gegenseite im naechsten Durchlauf", symbol)
                return False
    send_order(api, symbol, want - have, dry_run)
    return True


# ------------------------------------------------------------ Ein Durchlauf
def run_cycle(api, dry_run):
    clock = api.get_clock()
    if not clock.is_open:
        log.info("Markt geschlossen, naechste Oeffnung %s", clock.next_open)
        return

    account = api.get_account()
    equity = float(account.equity)
    positions = current_positions(api)
    open_syms = open_order_symbols(api)
    if open_syms is None:
        log.error("Offene Orders nicht abrufbar -> in diesem Durchlauf keine Orders")
        return
    state = load_json(STATE_FILE, {})
    today = datetime.now(timezone.utc).date().isoformat()
    status = {"time": datetime.now(timezone.utc).isoformat(), "equity": equity, "symbols": {}}

    # 1) Stop-Loss bei jedem Durchlauf
    for sym, pos in positions.items():
        if sym not in WATCHLIST:
            continue
        price = last_price(api, sym)
        if price and stop_hit(pos["qty"], pos["entry"], price):
            state.setdefault("stopped", {})[sym] = today   # heute nicht wieder einsteigen
            if sym in open_syms:
                log.warning("STOP-LOSS %s: offene Order vorhanden, Stop-Loss wartet", sym)
                continue
            log.info("STOP-LOSS %s qty=%d entry=%.2f jetzt=%.2f", sym, pos["qty"], pos["entry"], price)
            send_order(api, sym, -pos["qty"], dry_run)
            open_syms.add(sym)   # Umschichtung darf diese Order nicht kreuzen

    # 2) Umschichtung hoechstens einmal pro Handelstag
    if state.get("last_rebalance") == today:
        log.info("Heute schon umgeschichtet, nur Stop-Loss geprueft")
        if not dry_run:
            save_json(STATE_FILE, state)
        return

    signals, prices = {}, {}
    for sym in WATCHLIST:
        closes = daily_closes(api, sym)
        signals[sym] = trend_signal(closes)
        prices[sym] = last_price(api, sym) or (closes[-1] if closes else 0)
        if state.get("stopped", {}).get(sym) == today:
            signals[sym] = 0

    n_active = sum(1 for s in signals.values() if s != 0)
    pending = False
    for sym in WATCHLIST:
        sig = signals[sym]
        if sym in open_syms:
            log.warning("%s: offene Order vorhanden -> Umschichtung wartet", sym)
            pending = True
            continue
        want = target_qty(sig, equity, prices[sym], n_active)
        if want < 0:
            asset = api.get_asset(sym)
            if not (asset.shortable and asset.easy_to_borrow):
                log.info("%s nicht leerverkaufbar -> flat", sym)
                want = 0
        have = positions.get(sym, {}).get("qty", 0)
        log.info("%s Signal=%+d Kurs=%.2f haben=%d wollen=%d", sym, sig, prices[sym], have, want)
        if not move_to(api, sym, have, want, dry_run):
            pending = True
        status["symbols"][sym] = {"signal": sig, "price": prices[sym], "have": have, "target": want}

    # Wartet noch etwas auf eine offene Order, versucht es der naechste Durchlauf
    # erneut (Positionen werden neu gelesen, bei have == want passiert nichts).
    if pending:
        log.warning("Umschichtung unvollstaendig (offene Orders), naechster Durchlauf versucht es erneut")
    else:
        state["last_rebalance"] = today
    if dry_run:
        # Kein State im Dry-Run: sonst gilt der Tag als umgeschichtet und der
        # echte Bot schichtet heute nicht mehr um (frueherer Fehler).
        log.info("[DRY-RUN] State/Status nicht geschrieben")
        return
    save_json(STATE_FILE, state)
    save_json(STATUS_FILE, status)


# ------------------------------------------------------------ Selbsttest
def selftest():
    up = [100 + i * 0.5 for i in range(260)]
    down = [230 - i * 0.5 for i in range(260)]
    side = [100 + (1 if i % 2 else -1) for i in range(260)]
    assert trend_signal(up) == 1, "Aufwaertstrend nicht erkannt"
    assert trend_signal(down) == -1, "Abwaertstrend nicht erkannt"
    assert trend_signal(side) == 0, "Seitwaertsmarkt nicht flat"
    assert trend_signal(up[:150]) == 0, "zu wenig Daten muss flat sein"
    assert target_qty(1, 100_000, 500, 6) == 20          # 10 % von 100k / 500
    assert target_qty(-1, 100_000, 500, 6) == -20
    assert target_qty(1, 100_000, 500, 0) == 0
    assert target_qty(1, 100_000, 500, 10) == 12         # 60 %/10 = 6 % -> 12 Stueck
    assert stop_hit(10, 100, 94.9) and not stop_hit(10, 100, 96)
    assert stop_hit(-10, 100, 105.1) and not stop_hit(-10, 100, 104)
    selftest_open_orders()
    print("Selbsttest bestanden (Signal, Positionsgroesse, Stop-Loss long/short, offene Orders, Dry-Run, Lock)")


def selftest_open_orders():
    """run_cycle mit einer Fake-API: offene Orders duerfen keine neuen Orders ausloesen."""
    import tempfile
    from types import SimpleNamespace as NS

    global STATE_FILE, STATUS_FILE
    real_state, real_status, real_sleep = STATE_FILE, STATUS_FILE, time.sleep
    tmp = tempfile.mkdtemp(prefix="etf_selftest_")
    STATE_FILE = os.path.join(tmp, "state.json")
    STATUS_FILE = os.path.join(tmp, "status.json")
    time.sleep = lambda s: None

    class FakeApi:
        def __init__(self, positions, open_orders=(), closes=None, fail_orders=False,
                     close_stays_open=False):
            self.positions = positions          # {sym: (qty, entry)}
            self.open_orders = set(open_orders)
            self.closes = closes or [100 + i * 0.5 for i in range(260)]   # Aufwaertstrend
            self.fail_orders = fail_orders
            self.close_stays_open = close_stays_open
            self.submitted = []

        def get_clock(self):
            return NS(is_open=True, next_open=None)

        def get_account(self):
            return NS(equity="100000")

        def list_positions(self):
            return [NS(symbol=s, qty=str(q), avg_entry_price=str(e))
                    for s, (q, e) in self.positions.items()]

        def list_orders(self, status="open", symbols=None):
            if self.fail_orders:
                raise RuntimeError("Netzfehler")
            syms = self.open_orders if symbols is None else self.open_orders & set(symbols)
            return [NS(symbol=s) for s in syms]

        def get_bars(self, symbol, tf, start=None, feed=None):
            import pandas as pd
            return NS(df=pd.DataFrame({"close": self.closes}))

        def get_latest_trade(self, symbol, feed=None):
            return NS(price=self.closes[-1])

        def get_asset(self, symbol):
            return NS(shortable=True, easy_to_borrow=True)

        def submit_order(self, symbol, qty, side, type, time_in_force):
            self.submitted.append((symbol, side, qty))
            if self.close_stays_open:
                self.open_orders.add(symbol)

    def fresh():
        for p in (STATE_FILE, STATUS_FILE):
            if os.path.exists(p):
                os.remove(p)

    try:
        price = 100 + 259 * 0.5
        # 1) Stop-Bedingung fuer SPY, aber SPY hat schon eine offene Order -> nichts fuer SPY
        fresh()
        api = FakeApi({"SPY": (10, price / 0.9)}, open_orders={"SPY"})
        run_cycle(api, dry_run=False)
        assert not [o for o in api.submitted if o[0] == "SPY"], "Stop trotz offener Order gesendet"
        assert "last_rebalance" not in load_json(STATE_FILE, {}), "Umschichtung trotz offener Order abgehakt"

        # 2) Offene Orders nicht abrufbar -> gar keine Orders, kein State
        fresh()
        api = FakeApi({"SPY": (10, price / 0.9)}, fail_orders=True)
        run_cycle(api, dry_run=False)
        assert api.submitted == [], "Orders trotz Fehler beim Abruf offener Orders"
        assert load_json(STATE_FILE, {}) == {}, "State trotz Abruffehler geschrieben"

        # 3) Keine offenen Orders -> Umschichtung kauft alle 6 ETFs und hakt den Tag ab
        fresh()
        api = FakeApi({})
        run_cycle(api, dry_run=False)
        assert len(api.submitted) == len(WATCHLIST), api.submitted
        assert "last_rebalance" in load_json(STATE_FILE, {})

        # 4) Short -> Long, Schliess-Order bleibt offen -> keine Gegen-Order, Tag nicht abgehakt
        fresh()
        api = FakeApi({"QQQ": (-10, price)}, close_stays_open=True)
        run_cycle(api, dry_run=False)
        qqq = [o for o in api.submitted if o[0] == "QQQ"]
        assert qqq == [("QQQ", "buy", 10)], qqq
        assert "last_rebalance" not in load_json(STATE_FILE, {})

        # 5) Dry-Run: keine Orders, kein State, kein Status
        fresh()
        api = FakeApi({"SPY": (10, price / 0.9)})
        run_cycle(api, dry_run=True)
        assert api.submitted == [], "Dry-Run hat Orders gesendet"
        assert not os.path.exists(STATE_FILE) and not os.path.exists(STATUS_FILE), "Dry-Run hat State geschrieben"

        # 6) Lock: zweite Instanz bekommt ihn nicht
        global LOCK_FILE
        real_lock = LOCK_FILE
        LOCK_FILE = os.path.join(tmp, "test.lock")
        try:
            first = acquire_lock()
            assert first is not None, "erster Lock fehlgeschlagen"
            assert acquire_lock() is None, "zweite Instanz bekam den Lock"
            first.close()
            again = acquire_lock()
            assert again is not None, "Lock nach Freigabe nicht wieder erhaeltlich"
            again.close()
        finally:
            LOCK_FILE = real_lock
    finally:
        STATE_FILE, STATUS_FILE, time.sleep = real_state, real_status, real_sleep


def main():
    ap = argparse.ArgumentParser(description="ETF Long/Short Paper-Bot (Alpaca)")
    ap.add_argument("--once", action="store_true", help="nur ein Durchlauf")
    ap.add_argument("--dry-run", action="store_true", help="keine Orders senden, nur loggen")
    ap.add_argument("--selftest", action="store_true", help="Test ohne Netz")
    args = ap.parse_args()

    if args.selftest:
        selftest()
        return

    # Dry-Run sendet nichts und schreibt keinen State -> darf neben dem Bot laufen.
    lock = None if args.dry_run else acquire_lock()
    if lock is None and not args.dry_run:
        sys.exit("ETF-Bot laeuft schon (etf_bot.lock gesperrt) - pgrep -af etf_long_short_paper")
    setup_logging()
    api = connect()
    log.info("ETF-Bot startet (PAPER%s), Watchlist %s", ", DRY-RUN" if args.dry_run else "", WATCHLIST)
    while True:
        try:
            run_cycle(api, args.dry_run)
        except Exception as e:
            log.exception("Fehler im Durchlauf: %s", e)
        if args.once:
            break
        time.sleep(LOOP_SECONDS)


if __name__ == "__main__":
    main()

"""
test_trader_fixes.py
--------------------
Regressionstests fuer die Sicherheitslogik in trader.py und signals.py.
Laeuft komplett ohne Netz und ohne Alpaca-Konto: der Alpaca-Client wird durch
einen steuerbaren Ersatz ersetzt, die Signal-Funktionen werden fest vorgegeben.

Aufruf im Ordner, in dem trader.py und signals.py liegen:
    python3 test_trader_fixes.py

Getestet wird jeweils der Fehler, der vorher zu unkontrollierten Orders bzw.
zu Orders zur falschen Tageszeit gefuehrt hat - nicht die Handelsstrategie.
"""
import os
import sys
import json
import glob
import types

# --- Alpaca-Bibliothek durch einen Ersatz ersetzen, BEVOR trader.py importiert
# wird. So laeuft der Test auch auf einem Rechner ohne alpaca-trade-api.
_rest = types.ModuleType("alpaca_trade_api.rest")


class APIError(Exception):
    def __init__(self, msg, status_code=None):
        super().__init__(msg)
        self._status = status_code

    @property
    def status_code(self):
        return self._status


_rest.APIError = APIError
_pkg = types.ModuleType("alpaca_trade_api")
_pkg.rest = _rest
_pkg.APIError = APIError


class _TimeFrame:
    Hour = "1Hour"


class _REST:
    def __init__(self, *a, **k):
        pass


_pkg.TimeFrame = _TimeFrame
_pkg.REST = _REST
sys.modules["alpaca_trade_api"] = _pkg
sys.modules["alpaca_trade_api.rest"] = _rest

os.environ.setdefault("ALPACA_API_KEY", "test")
os.environ.setdefault("ALPACA_SECRET_KEY", "test")
os.environ.setdefault("ALPHAVANTAGE_API_KEY", "test")

import pandas as pd

# In einem Unterordner arbeiten, damit die echten Status-/Cache-Dateien des
# laufenden Bots nicht angefasst werden.
_here = os.path.dirname(os.path.abspath(__file__))
_sandbox = os.path.join(_here, "_test_sandbox")
os.makedirs(_sandbox, exist_ok=True)
os.chdir(_sandbox)
sys.path.insert(0, _here)

import trader

# Alle Zustandsdateien in den Sandbox-Ordner umbiegen.
for _name in ("POSITIONS_FILE", "COOLDOWN_FILE", "STATUS_FILE", "CONFIG_FILE"):
    setattr(trader, _name, os.path.join(_sandbox, os.path.basename(getattr(trader, _name))))

ORDERS = []


class FakeBars:
    def __init__(self, df):
        self.df = df


def make_bars(n=80, price=100.0):
    return FakeBars(pd.DataFrame({"close": [price] * n}))


class FakeClock:
    is_open = True


class FakeApi:
    """Steuerbarer Ersatz fuer den Alpaca-Client."""
    def __init__(self):
        self.position_qty = None      # None = keine Position (404)
        self.position_error = False   # True = Netzfehler bei get_position
        self.open_orders = []
        self.bars = make_bars()

    def get_account(self):
        class A:
            equity = "100000"
            last_equity = "100000"
            cash = "100000"
        return A()

    def get_clock(self):
        return FakeClock()

    def get_bars(self, *a, **k):
        return self.bars

    def get_crypto_bars(self, *a, **k):
        return self.bars

    def get_position(self, symbol):
        if self.position_error:
            raise APIError("connection reset", status_code=500)
        if self.position_qty is None:
            raise APIError("position does not exist", status_code=404)

        class P:
            pass
        p = P()
        p.qty = str(self.position_qty)
        return p

    def list_orders(self, status=None, symbols=None):
        return self.open_orders

    def submit_order(self, **kw):
        ORDERS.append(kw)


fake = FakeApi()
trader.api = fake

# Signale fest vorgeben, damit nur die Entscheidungslogik getestet wird.
SIG = {"sentiment": 0.0, "event": 0.0, "insider": 0.0, "analyst": 0.0, "macro": 0.0}
trader.get_news_scores = lambda s: (SIG["sentiment"], SIG["event"])
trader.get_insider_analyst_scores = lambda s: (SIG["insider"], SIG["analyst"])
trader.get_macro_score = lambda: SIG["macro"]
trader.get_earnings_position_factor = lambda s: (1.0, -1)


def reset(qty=None, error=False, orders=None, bars=None, sentiment=0.0):
    ORDERS.clear()
    fake.position_qty = qty
    fake.position_error = error
    fake.open_orders = orders or []
    fake.bars = bars if bars is not None else make_bars()
    SIG["sentiment"] = sentiment
    for f in ("bot_positions.json", "bot_cooldown.json"):
        if os.path.exists(f):
            os.remove(f)


def decision_of(symbol):
    return trader.bot_status["symbols"][symbol]["decision"]


results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))


# --- 1: normaler Kauf funktioniert weiterhin -------------------------------
reset(qty=None, sentiment=1.0)
trader.evaluate_and_trade("AAPL", is_crypto=False, session="regular")
check("Neue Long-Position wird eroeffnet",
      len(ORDERS) == 1 and decision_of("AAPL") == "buy",
      f"orders={len(ORDERS)}, decision={decision_of('AAPL')}")

# --- 2: Fix 1 - kein Nachkauf auf bestehende Long-Position -----------------
reset(qty=5, sentiment=1.0)
trader.evaluate_and_trade("AAPL", is_crypto=False, session="regular")
check("Kein Nachkauf bei bestehender Long-Position (Pyramiding)",
      len(ORDERS) == 0 and decision_of("AAPL") == "hold_long",
      f"orders={len(ORDERS)}, decision={decision_of('AAPL')}")

# --- 2b: kein Aufstocken einer Short-Position ------------------------------
reset(qty=-5, sentiment=-1.0)
trader.evaluate_and_trade("AAPL", is_crypto=False, session="regular")
check("Keine Aufstockung bei bestehender Short-Position",
      len(ORDERS) == 0 and decision_of("AAPL") == "hold_short",
      f"orders={len(ORDERS)}, decision={decision_of('AAPL')}")

# --- 3: Fix 2 - kein Handel bei Kurs 0 -------------------------------------
reset(qty=None, sentiment=1.0, bars=FakeBars(pd.DataFrame({"close": []})))
trader.evaluate_and_trade("AAPL", is_crypto=False, session="regular")
no_entry = not os.path.exists("bot_positions.json")
check("Kurs 0 -> keine Order, kein Positions-Eintrag",
      len(ORDERS) == 0 and decision_of("AAPL") == "skipped_no_price" and no_entry,
      f"orders={len(ORDERS)}, decision={decision_of('AAPL')}, positions_file={not no_entry}")

# --- 3b: set_position_entry weist Einstiegskurs 0 ab -----------------------
reset()
trader.set_position_entry("ZZZ", "long", 0.0)
check("set_position_entry(0.0) wird abgelehnt", not os.path.exists("bot_positions.json"))

# --- 4: Fix 6 - Positionsabfrage-Fehler blockiert den Handel ---------------
reset(qty=None, error=True, sentiment=1.0)
trader.evaluate_and_trade("AAPL", is_crypto=False, session="regular")
check("Fehler bei Positionsabfrage -> keine Order",
      len(ORDERS) == 0 and decision_of("AAPL") == "skipped_position_unknown",
      f"orders={len(ORDERS)}, decision={decision_of('AAPL')}")

# --- 5: Fix 5 - offene Order blockiert eine zweite -------------------------
reset(qty=None, orders=["offene order"], sentiment=1.0)
trader.evaluate_and_trade("AAPL", is_crypto=False, session="regular")
check("Offene Order -> keine zweite Order",
      len(ORDERS) == 0 and decision_of("AAPL") == "blocked",
      f"orders={len(ORDERS)}, decision={decision_of('AAPL')}")

# --- 6: Fix 9 - Stop-Loss loest aus, danach Sperrfrist ---------------------
reset(qty=10, sentiment=1.0)
trader.set_position_entry("AAPL", "long", 200.0)   # Kurs 100 = -50 %
trader.evaluate_and_trade("AAPL", is_crypto=False, session="regular")
sl_ok = len(ORDERS) == 1 and decision_of("AAPL") == "stop_loss_sell"
cooldown_set = trader.in_cooldown("AAPL")
check("Stop-Loss schliesst Position und setzt Sperrfrist", sl_ok and cooldown_set,
      f"orders={len(ORDERS)}, decision={decision_of('AAPL')}, cooldown={cooldown_set}")

ORDERS.clear()
fake.position_qty = None
trader.evaluate_and_trade("AAPL", is_crypto=False, session="regular")
check("Sperrfrist verhindert sofortigen Wiedereinstieg",
      len(ORDERS) == 0 and decision_of("AAPL") == "blocked",
      f"orders={len(ORDERS)}, decision={decision_of('AAPL')}")

# --- 7: Fix 3 - Krypto-Ticker fuer Alpha Vantage ---------------------------
import signals
check("av_news_ticker: Krypto bekommt CRYPTO:-Praefix",
      signals.av_news_ticker("BTC", True) == "CRYPTO:BTC", signals.av_news_ticker("BTC", True))
check("av_news_ticker: Aktie bleibt unveraendert",
      signals.av_news_ticker("AAPL", False) == "AAPL", signals.av_news_ticker("AAPL", False))
check("av_news_ticker: kein doppeltes Praefix",
      signals.av_news_ticker("CRYPTO:BTC", True) == "CRYPTO:BTC")

# Sentiment-Matching: der Feed nennt den Ticker als "CRYPTO:LTC"
feed = [{"ticker_sentiment": [{"ticker": "CRYPTO:LTC", "ticker_sentiment_score": "0.4"}]}]
old = signals.compute_sentiment_score(feed, "LTC")
new = signals.compute_sentiment_score(feed, signals.av_news_ticker("LTC", True))
check("Sentiment-Score trifft jetzt auf den Krypto-Feed",
      old == 0.0 and abs(new - 0.4) < 1e-9, f"alt={old}, neu={new}")

# --- 8: Makro-Mittelwert nur ueber vorhandene Serien -----------------------
calls = {"n": 0}
series_fed = [{"value": "4.00"}, {"value": "5.00"}]  # -20 % -> invertiert +1.0


def fake_fetch(function, api_key, interval="monthly", **kw):
    calls["n"] += 1
    return series_fed if function == "FEDERAL_FUNDS_RATE" else []


signals.fetch_macro_series = fake_fetch
macro = signals.get_macro_score("k", {})
check("Makro-Score mittelt nur vorhandene Serien", abs(macro - 1.0) < 1e-9, f"score={macro}")


# --- 9: Fix 4 - Markt-Session aus dem Handelskalender ----------------------
import datetime as _dt
from zoneinfo import ZoneInfo
ET = ZoneInfo("America/New_York")


class FakeCalendar:
    """Regulaerer Handelstag 09:30-16:00 ET, Extended 04:00-20:00 ET."""
    def __init__(self, day, with_session=True):
        self.date = pd.Timestamp(day)
        self.open = _dt.time(9, 30)
        self.close = _dt.time(16, 0)
        self._raw = {"date": day.isoformat(), "open": "09:30", "close": "16:00"}
        if with_session:
            self.session_open = _dt.time(4, 0)
            self.session_close = _dt.time(20, 0)
            self._raw["session_open"] = "0400"
            self._raw["session_close"] = "2000"


def session_at(hour, minute=0, weekday_offset=0, is_open=False, trading_day=True,
               with_session=True):
    """Setzt die Uhr auf einen Zeitpunkt (ET) und fragt get_market_session()."""
    base = _dt.date(2026, 9, 14) + _dt.timedelta(days=weekday_offset)  # Montag
    ts = pd.Timestamp(_dt.datetime(base.year, base.month, base.day, hour, minute), tz=ET)

    class C:
        pass
    c = C()
    c.is_open = is_open
    c.timestamp = ts
    fake.get_clock = lambda: c
    cal = [FakeCalendar(base, with_session)] if trading_day else []
    fake.get_calendar = lambda start=None, end=None: cal
    trader._calendar_cache["date"] = None
    return trader.get_market_session()


check("Pre-Market 05:00 ET -> extended", session_at(5) == "extended", session_at(5))
check("Pre-Market 08:00 ET -> extended", session_at(8) == "extended", session_at(8))
check("Regulaer (is_open) -> regular", session_at(11, is_open=True) == "regular")
check("After-Hours 17:00 ET -> extended (vorher faelschlich closed)",
      session_at(17) == "extended", session_at(17))
check("After-Hours 19:59 ET -> extended", session_at(19, 59) == "extended", session_at(19, 59))
check("22:00 ET -> closed (vorher faelschlich extended)",
      session_at(22) == "closed", session_at(22))
check("03:00 ET -> closed", session_at(3) == "closed", session_at(3))
check("Samstag 10:00 ET -> closed (vorher extended)",
      session_at(10, weekday_offset=5, trading_day=False) == "closed",
      session_at(10, weekday_offset=5, trading_day=False))
check("Feiertag -> closed", session_at(11, trading_day=False) == "closed")
check("Ohne session_open im Kalender: Fallback 04:00/20:00 greift",
      session_at(5, with_session=False) == "extended" and session_at(21, with_session=False) == "closed")


def broken_clock():
    raise RuntimeError("Alpaca nicht erreichbar")


fake.get_clock = broken_clock
check("Clock-Fehler -> closed", trader.get_market_session() == "closed")
fake.get_clock = lambda: FakeClock()

# --- News-Gewichte 0 -> keine News-Abfrage (spart Alpha-Vantage-Budget) ----
news_calls = {"n": 0}


def counting_news(s):
    news_calls["n"] += 1
    return 1.0, 1.0


trader.get_news_scores = counting_news
reset(qty=None)
with open(trader.CONFIG_FILE, "w") as f:
    json.dump({"weight_sentiment": 0.0, "weight_event": 0.0}, f)
trader.evaluate_and_trade("AAPL", is_crypto=False, session="regular")
st = trader.bot_status["symbols"]["AAPL"]
check("News-Gewichte 0 -> News werden nicht abgefragt, Scores 0",
      news_calls["n"] == 0 and st.get("sentiment_score") == 0.0 and st.get("event_score") == 0.0,
      f"abfragen={news_calls['n']}, status={ {k: st.get(k) for k in ('sentiment_score', 'event_score')} }")

with open(trader.CONFIG_FILE, "w") as f:
    json.dump({"weight_sentiment": 0.2, "weight_event": 0.0}, f)
trader.evaluate_and_trade("AAPL", is_crypto=False, session="regular")
check("Ein News-Gewicht > 0 -> News werden weiter abgefragt", news_calls["n"] == 1,
      f"abfragen={news_calls['n']}")
os.remove(trader.CONFIG_FILE)

print()
failed = [r for r in results if not r[1]]
print(f"{len(results) - len(failed)}/{len(results)} Tests bestanden")
sys.exit(1 if failed else 0)

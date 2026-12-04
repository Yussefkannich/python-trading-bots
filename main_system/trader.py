"""
trader.py
------------------
Eigenstaendiger 24/7-Hintergrund-Bot (kein Streamlit).
Laeuft in einer Endlos-Schleife, prueft alle 5 Minuten Kurse und trifft
vollautomatisch (ohne Bestaetigung) Kauf-/Verkaufsentscheidungen basierend
auf einem gewichteten Score aus sechs Signalen:

    1. SMA-Signal              (kurzfristiger vs. langfristiger gleitender Durchschnitt)
    2. Sentiment-Signal         (Alpha Vantage NEWS_SENTIMENT)
    3. Event-Signal             (Keyword-Erkennung in News: M&A, Earnings, etc.)
    4. Insider-/Congress-Signal (Alpha Vantage INSIDER_TRANSACTIONS + CONGRESS_TRADES)
    5. Analysten-Signal         (Alpha Vantage EARNINGS_ESTIMATES, EPS-Revision)
    6. Makro-Signal             (Fed Funds Rate/CPI/Arbeitslosenquote - wirkt als
                                  Ueberlagerung gleich auf alle Symbole)

Zusaetzlich reduziert der Earnings-Kalender die Positionsgroesse automatisch,
wenn fuer ein Symbol in Kuerze Earnings anstehen (siehe calculate_dynamic_qty).

Da Preis-Checks (alle 5 Min) viel haeufiger noetig sind als News-Checks,
werden Sentiment/Event NUR alle NEWS_CHECK_INTERVAL Sekunden neu abgefragt
und zwischengespeichert (Cache), um das Alpha-Vantage-Rate-Limit zu schonen.

Zusaetzlich schreibt der Bot nach jedem Zyklus den aktuellen Status
(Kurs, Signale, Score, letzte Entscheidung) pro Symbol in STATUS_FILE
(bot_status.json), damit monitor.py (separates Streamlit-Dashboard)
das live mitlesen kann, ohne selbst auf die APIs zuzugreifen.

Die eigentliche Signal-Berechnung (SMA/Sentiment/Event/Insider/Analyst/Makro)
kommt jetzt aus dem gemeinsamen Modul signals.py (muss im selben Ordner
liegen), damit andere Bot-Module (kraken_worker.py, ib_worker.py, ...)
dieselbe, getestete Logik nutzen koennen, ohne Code zu duplizieren.
trader.py haelt dafuer nur noch seine eigenen Caches (news/insider/analyst/
macro/earnings) und ruft die jeweiligen signals.get_*()-Funktionen mit
seinen eigenen Alpaca-Kursdaten bzw. Tickern auf.

Benoetigte Umgebungsvariablen (z.B. in einer .env Datei oder im Terminal setzen):
    ALPACA_API_KEY
    ALPACA_SECRET_KEY
    ALPACA_BASE_URL          (default: https://paper-api.alpaca.markets)
    ALPHAVANTAGE_API_KEY
    BENZINGA_API_KEY          (optional - Bot laeuft auch ohne, ueberspringt Benzinga dann)

Benoetigte Pakete:
    pip install alpaca-trade-api requests pandas numpy
Benoetigte Datei im selben Ordner:
    signals.py
"""

import os
import time
import json
import logging
from datetime import datetime, timedelta, timezone


def _load_dotenv(path):
    """
    Laedt KEY=VALUE-Zeilen aus .env in os.environ (ohne Zusatzpaket).
    Bereits gesetzte Variablen (z.B. per `source .env` exportiert) gewinnen.
    Kommentare (#), Leerzeilen, ein fuehrendes `export ` und Anfuehrungszeichen
    um den Wert werden beruecksichtigt. Werte werden nie ausgegeben.
    """
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[len("export "):].lstrip()
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            elif " #" in value:
                value = value.split(" #", 1)[0].rstrip()
            if key:
                os.environ.setdefault(key, value)


_load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

import requests
import pandas as pd
import numpy as np
import alpaca_trade_api as tradeapi
from alpaca_trade_api.rest import APIError

import signals

# ============================================================
# KONFIGURATION
# ============================================================

# --- Watchlists -------------------------------------------------
# Aktien: normale Ticker-Symbole, koennen auch im Pre-/After-Market gehandelt werden
STOCK_WATCHLIST = ["AAPL", "MSFT", "NVDA"]

# Krypto: Alpaca-Format "BASIS/QUOTE", 24/7 handelbar, kein Extended-Hours-Thema
CRYPTO_WATCHLIST = ["BTC/USD", "ETH/USD", "LTC/USD", "LINK/USD", "AVAX/USD"]

# --- Intervalle ---------------------------------------------------
PRICE_CHECK_INTERVAL = 5 * 60      # 5 Minuten: Kurs pruefen & Entscheidung treffen
NEWS_CHECK_INTERVAL = 30 * 60      # 30 Minuten: Sentiment/Event neu abfragen (Rate-Limit!)

# --- Positionsgroesse ----------------------------------------------
TRADE_QTY_STOCK = 1                # Stueckzahl pro Order (Aktien)
TRADE_QTY_CRYPTO = 0.001           # Menge pro Order (Krypto)

# --- SMA-Parameter ---------------------------------------------------
SMA_SHORT = 20
SMA_LONG = 50

# --- Gewichtung der Signale (Summe von SMA/Sentiment/Event/Insider/Analyst
# sollte 1.0 ergeben; Makro wirkt separat als Ueberlagerung obendrauf, siehe
# unten). Werden bei jedem Zyklus aus CONFIG_FILE (bot_config.json) neu
# eingelesen, damit die Slider in monitor.py live wirken. Diese Konstanten
# hier sind nur der Fallback, falls bot_config.json (noch) nicht existiert
# oder kaputt ist.
DEFAULT_WEIGHT_SMA = 0.30
DEFAULT_WEIGHT_SENTIMENT = 0.20
DEFAULT_WEIGHT_EVENT = 0.15
DEFAULT_WEIGHT_INSIDER = 0.15
DEFAULT_WEIGHT_ANALYST = 0.20
DEFAULT_WEIGHT_MACRO = 0.15  # separate Ueberlagerung, nicht Teil der Normalisierung

# Score-Schwellenwerte fuer die Handelsentscheidung (Score liegt zwischen -1 und +1).
# Die urspruenglichen 0.3 waren zu hoch fuer die tatsaechlich auftretenden Score-
# Groessenordnungen (meist 0.0-0.3) -> Bot hat quasi nie gehandelt. Auf 0.15 gesenkt.
BUY_THRESHOLD = 0.15
SELL_THRESHOLD = -0.15

# Erlaubt Leerverkauf (Short-Selling) bei Aktien, wenn kein Bestand vorhanden ist,
# damit auch bei fallenden Kursen gehandelt werden kann. Erfordert ein Alpaca-
# Margin-Konto (Paper-Trading-Konten haben i.d.R. Margin standardmaessig aktiv).
# Gilt NICHT fuer Krypto - Alpaca unterstuetzt dort kein Short-Selling.
ALLOW_SHORT_SELLING = True

# --- Risikomanagement -----------------------------------------------
# Maximale Positionsgroesse beim OEFFNEN einer neuen Position (long ODER short),
# als Anteil des aktuellen Kontowerts (Equity). Ersetzt die bisherigen festen
# TRADE_QTY_*-Werte beim Eroeffnen; beim Reduzieren/Schliessen einer Position
# wird weiterhin die bestehende Positionsgroesse verwendet.
MAX_POSITION_PCT_OF_EQUITY = 0.05  # 5% des Kontowerts pro Position

# Stop-Loss: schliesst eine offene Position automatisch, sobald sich der Kurs
# um diesen Prozentsatz gegen die Position bewegt hat - unabhaengig vom Score.
# Wichtig v.a. bei Short-Positionen, da deren Verlustrisiko theoretisch
# unbegrenzt ist (der Kurs kann beliebig steigen).
STOP_LOSS_PCT = 0.05  # 5% Kursbewegung gegen die Position

# Datei, in der pro Symbol Einstiegskurs/Seite der aktuell offenen Position
# gespeichert wird (fuer die Stop-Loss-Pruefung und Positionsgroessen-Berechnung).
POSITIONS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot_positions.json")

# Aufstocken einer bereits offenen Position ("Pyramiding"). Auf False bedeutet:
# solange eine Position in Signalrichtung besteht, wird NICHT nachgekauft.
#
# Vorher fehlte diese Bremse komplett: der Kauf-Zweig pruefte nur auf eine
# bestehende SHORT-Position, jede bereits offene LONG-Position fiel in den
# else-Zweig und wurde erneut gekauft. Bei einem Score, der ueber der Schwelle
# bleibt, kaufte der Bot also alle PRICE_CHECK_INTERVAL Sekunden weitere
# MAX_POSITION_PCT_OF_EQUITY dazu (5 % -> nach einer Stunde ueber 60 % der
# Equity in einem Symbol). Zusaetzlich ueberschrieb jeder Nachkauf ueber
# set_position_entry() den Einstiegskurs mit dem aktuellen Kurs, wodurch der
# Stop-Loss-Referenzpunkt mitwanderte und praktisch nie ausloeste.
ALLOW_PYRAMIDING = False

# Sperrfrist nach einem ausgeloesten Stop-Loss: in dieser Zeit wird fuer das
# Symbol keine neue Position eroeffnet. Ohne die Sperre steht der Score im
# naechsten Zyklus (5 Minuten spaeter) meist unveraendert ueber der Schwelle
# und der Bot laeuft sofort wieder in dieselbe Position - der Stop-Loss wird
# dadurch zur Gebuehrenmaschine.
STOP_LOSS_COOLDOWN_SECONDS = 60 * 60  # 1 Stunde

# Erlaubt Handel im Pre-/After-Market fuer Aktien (nicht fuer Krypto noetig)
ALLOW_EXTENDED_HOURS = True

# Alle Status-/Config-Dateien liegen IMMER im selben Ordner wie dieses
# Skript selbst - unabhaengig davon, aus welchem Arbeitsverzeichnis
# trader.py/ib_worker.py/monitor.py jeweils gestartet werden. Vorher wurden
# rein relative Pfade genutzt ("bot_status.json"), die je nach Start-Ordner
# (Terminal-cwd) auf unterschiedliche Dateien zeigen konnten - das war die
# Ursache dafuer, dass monitor.py teils "Gewichte konnten nicht gespeichert
# werden" meldete bzw. Aenderungen nie bei trader.py ankamen.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Wohin der Live-Status fuer monitor.py geschrieben wird
STATUS_FILE = os.path.join(BASE_DIR, "bot_status.json")

# Von monitor.py (Sidebar-Slider) live geschriebene Gewichte - wird bei
# jedem Zyklus neu eingelesen (siehe load_weights()).
CONFIG_FILE = os.path.join(BASE_DIR, "bot_config.json")

# Geteiltes Tages-Request-Budget fuer Alpha Vantage (Free-Tier-Limit: 25/Tag).
# 20 als Sicherheitsmarge, damit auch bei mehreren gleichzeitig laufenden
# Bot-Modulen (ib_worker.py, kraken_worker.py, ...) mit demselben API-Key
# nicht versehentlich das echte Limit gerissen wird. Wird von signals.py
# ueber alle Alpha-Vantage-Aufrufe (News/Insider/Analyst/Makro/Earnings-
# Kalender) hinweg gemeinsam gefuehrt.
AV_BUDGET_FILE = os.path.join(BASE_DIR, "av_request_budget.json")
AV_MAX_REQUESTS_PER_DAY = 20

# Persistente Dateien fuer alle Signal-Caches (ueberleben Neustarts von
# trader.py). Vorher wurde NUR der Makro-Cache persistiert - Insider-/
# Analyst-/News-/Earnings-Caches gingen bei jedem Neustart verloren und
# mussten komplett neu abgefragt werden, was bei knappem Tagesbudget dazu
# fuehrt, dass nach einem Neustart alle Scores wieder auf 0.0 zurueckfallen,
# obwohl an dem Tag schon gueltige Werte geholt worden waren.
MACRO_CACHE_FILE = os.path.join(BASE_DIR, "macro_cache.json")
# Sperrfristen nach Stop-Loss: {symbol: ISO-Zeitstempel bis wann gesperrt}.
# Bewusst eine EIGENE Datei und nicht in bot_positions.json - die wird von
# mehreren Workern beschrieben, diese hier nur von trader.py.
COOLDOWN_FILE = os.path.join(BASE_DIR, "bot_cooldown.json")
NEWS_CACHE_FILE = os.path.join(BASE_DIR, "news_cache.json")
INSIDER_CACHE_FILE = os.path.join(BASE_DIR, "insider_cache.json")
ANALYST_CACHE_FILE = os.path.join(BASE_DIR, "analyst_cache.json")
EARNINGS_CACHE_FILE = os.path.join(BASE_DIR, "earnings_cache.json")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("trading_worker")

# ============================================================
# API-CLIENTS
# ============================================================

ALPACA_API_KEY = os.environ.get("ALPACA_API_KEY")
ALPACA_SECRET_KEY = os.environ.get("ALPACA_SECRET_KEY")
ALPACA_BASE_URL = os.environ.get("ALPACA_BASE_URL", "https://paper-api.alpaca.markets")
ALPHAVANTAGE_API_KEY = os.environ.get("ALPHAVANTAGE_API_KEY")
BENZINGA_API_KEY = os.environ.get("BENZINGA_API_KEY")  # optional - Bot laeuft auch ohne

if not ALPACA_API_KEY or not ALPACA_SECRET_KEY:
    raise EnvironmentError("ALPACA_API_KEY / ALPACA_SECRET_KEY sind nicht gesetzt.")
if not ALPHAVANTAGE_API_KEY:
    raise EnvironmentError("ALPHAVANTAGE_API_KEY ist nicht gesetzt.")
if not BENZINGA_API_KEY:
    log.warning("BENZINGA_API_KEY nicht gesetzt -> Benzinga-News werden uebersprungen (optional).")

api = tradeapi.REST(ALPACA_API_KEY, ALPACA_SECRET_KEY, ALPACA_BASE_URL, api_version="v2")

# Alle Signal-Caches werden beim Start aus ihrer jeweiligen *_CACHE_FILE
# geladen (falls vorhanden), damit ein Neustart guenstige, bereits gueltige
# Werte nicht verwirft - und nach jedem Update wieder auf diese Dateien
# zurueckgeschrieben (siehe die jeweiligen get_*()-Wrapper unten).

# Cache fuer Sentiment/Event-Scores: {symbol: {"sentiment": .., "event": .., "timestamp": datetime}}
news_cache = signals.load_ticker_cache(NEWS_CACHE_FILE)
# Cache fuer Insider-/Congress-Score: {symbol: {"score": .., "timestamp": datetime}}
insider_cache = signals.load_ticker_cache(INSIDER_CACHE_FILE)
# Cache fuer Analysten-Score: {symbol: {"score": .., "timestamp": datetime}}
analyst_cache = signals.load_ticker_cache(ANALYST_CACHE_FILE)
# Cache fuer Makro-Score: {"score": .., "timestamp": datetime} - EIN Wert fuer alle Symbole.
macro_cache = signals.load_json_cache(MACRO_CACHE_FILE)
# Cache fuer den Earnings-Kalender: {"rows": [...], "timestamp": datetime} - einmal pro
# Ablaufzeit fuer ALLE Symbole gemeinsam abgerufen (ein API-Call statt einem pro Ticker)
earnings_cache = signals.load_json_cache(EARNINGS_CACHE_FILE)

# In-Memory-Status, wird nach jedem Zyklus komplett in STATUS_FILE geschrieben
bot_status = {
    "last_update": None,
    "symbols": {},
}


# ============================================================
# STATUS-EXPORT (fuer monitor.py)
# ============================================================

def update_status(symbol: str, price: float, sma_signal: float, sentiment_score: float,
                   event_score: float, insider_score: float, analyst_score: float,
                   macro_score: float, days_to_earnings: int, total_score: float,
                   decision: str):
    """Aktualisiert den In-Memory-Status fuer ein Symbol."""
    bot_status["symbols"][symbol] = {
        "price": price,
        "sma_signal": round(sma_signal, 3),
        "sentiment_score": round(sentiment_score, 3),
        "event_score": round(event_score, 3),
        "insider_score": round(insider_score, 3),
        "analyst_score": round(analyst_score, 3),
        "macro_score": round(macro_score, 3),
        "days_to_earnings": days_to_earnings,
        "total_score": round(total_score, 3),
        "decision": decision,
        "timestamp": datetime.now().isoformat(),
    }


def get_account_info():
    """
    Liefert Kontostand & Tages-P&L direkt vom Alpaca-Konto (Paper Trading).
    equity        = aktueller Gesamtwert des Kontos (Cash + offene Positionen)
    last_equity   = Kontowert zum Schluss des letzten Handelstages
    day_pnl       = equity - last_equity (absolut, in USD)
    day_pnl_pct   = dasselbe in Prozent
    """
    try:
        acct = api.get_account()
        equity = float(acct.equity)
        last_equity = float(acct.last_equity)
        cash = float(acct.cash)
        day_pnl = equity - last_equity
        day_pnl_pct = (day_pnl / last_equity * 100) if last_equity else 0.0
        return {
            "equity": round(equity, 2),
            "cash": round(cash, 2),
            "day_pnl": round(day_pnl, 2),
            "day_pnl_pct": round(day_pnl_pct, 2),
            "currency": "USD",
        }
    except Exception as e:
        log.error(f"Fehler beim Abrufen der Alpaca-Account-Infos: {e}")
        return None


def write_status_file():
    """
    Schreibt den Status unter dem eigenen Bereich "us_crypto" in STATUS_FILE,
    ohne den Bereich "xetra" (von ib_worker.py) zu ueberschreiben.
    Beide Worker teilen sich dieselbe Datei, jeder nur seinen eigenen Schluessel.
    """
    bot_status["last_update"] = datetime.now().isoformat()
    bot_status["account"] = get_account_info()

    full_status = {}
    if os.path.exists(STATUS_FILE):
        try:
            with open(STATUS_FILE, "r") as f:
                full_status = json.load(f)
        except Exception:
            full_status = {}

    full_status["us_crypto"] = bot_status

    try:
        # Erst in eine Temp-Datei schreiben, dann umbenennen -> verhindert,
        # dass monitor.py eine halb geschriebene Datei einliest.
        tmp_file = STATUS_FILE + ".tmp"
        with open(tmp_file, "w") as f:
            json.dump(full_status, f, indent=2)
        os.replace(tmp_file, STATUS_FILE)
    except Exception as e:
        log.error(f"Fehler beim Schreiben von {STATUS_FILE}: {e}")


# ============================================================
# SMA-SIGNAL
# ============================================================

def get_sma_signal(symbol: str, is_crypto: bool) -> tuple[float, float]:
    """
    Liefert (signal, letzter_kurs). Holt die Kursreihe von Alpaca (broker-
    spezifisch, bleibt daher hier in trader.py) und uebergibt sie an
    signals.get_sma_signal() fuer die eigentliche Berechnung (geteilt mit
    allen anderen Bot-Modulen).
    """
    try:
        # Explizites Zeitfenster statt "limit", da Alpaca bei limit= je nach
        # Endpoint/Account manchmal nur die letzten paar Live-Bars liefert.
        # 60 Tage Stunden-Bars sind mehr als genug fuer SMA_LONG=50.
        #
        # WICHTIG: start/end muessen volle Zeitstempel (mit Uhrzeit) sein, kein
        # reines Datum. Ein reines Datum wie "2026-08-30" wird von Alpaca als
        # Mitternacht UTC an diesem Tag interpretiert - end="heutiges Datum"
        # schneidet dadurch ALLE Bars des laufenden Tages ab, und der "letzte"
        # Kurs bleibt bis Mitternacht eingefroren, egal wie oft man abfragt
        # (das war die Ursache fuer identische BTC/ETH-Kurse ueber mehrere
        # 5-Minuten-Zyklen hinweg).
        end = datetime.now(timezone.utc)
        start = end - timedelta(days=60)
        start_str = start.strftime("%Y-%m-%dT%H:%M:%S") + "Z"
        end_str = end.strftime("%Y-%m-%dT%H:%M:%S") + "Z"

        if is_crypto:
            bars = api.get_crypto_bars(
                symbol, tradeapi.TimeFrame.Hour,
                start=start_str, end=end_str,
            ).df
        else:
            bars = api.get_bars(
                symbol, tradeapi.TimeFrame.Hour,
                start=start_str, end=end_str,
                feed="iex",
            ).df

        if bars.empty:
            log.warning(f"[{symbol}] Keine Kursdaten von Alpaca erhalten (0 Bars).")
            return 0.0, 0.0

        closes = bars["close"]
        last_price = float(closes.iloc[-1])

        if len(bars) < SMA_LONG:
            log.warning(f"[{symbol}] Nur {len(bars)}/{SMA_LONG} Bars vorhanden -> SMA-Signal neutral, Kurs aber gueltig.")
            return 0.0, last_price

        signal = signals.get_sma_signal(closes, short=SMA_SHORT, long=SMA_LONG)
        return signal, last_price

    except Exception as e:
        log.error(f"[{symbol}] Fehler bei SMA-Berechnung: {e}")
        return 0.0, 0.0


# ============================================================
# SENTIMENT- & EVENT-SIGNAL (gemeinsam ueber Alpha Vantage News)
# ============================================================

def get_news_scores(symbol: str) -> tuple[float, float]:
    """
    Gibt (sentiment_score, event_score) zurueck. Duenner Wrapper um
    signals.get_news_scores(): trader.py wandelt nur "BTC/USD" -> "BTC" um
    (Alpaca-Format) und uebergibt seinen eigenen news_cache. Caching-Logik
    und die eigentliche Abfrage/Berechnung liegen komplett in signals.py.

    is_crypto wird mit durchgereicht, weil Alpha Vantage Krypto-Ticker im
    NEWS_SENTIMENT-Endpunkt als "CRYPTO:BTC" erwartet. Mit dem blossen "BTC"/
    "LTC"/"LINK" wurden bisher die gleichnamigen AKTIEN bewertet - LTC ist
    LTC Properties Inc (REIT), LINK ist Interlink Electronics. Die Krypto-
    Sentiment-Werte stammten also aus News zu voellig unbeteiligten Unternehmen.
    """
    base_symbol = symbol.split("/")[0]  # z.B. "BTC/USD" -> "BTC"
    is_crypto = "/" in symbol
    result = signals.get_news_scores(
        base_symbol, ALPHAVANTAGE_API_KEY, BENZINGA_API_KEY,
        news_cache, cache_seconds=NEWS_CHECK_INTERVAL,
        budget_file=AV_BUDGET_FILE, max_per_day=AV_MAX_REQUESTS_PER_DAY,
        is_crypto=is_crypto,
    )
    signals.save_ticker_cache(NEWS_CACHE_FILE, news_cache)
    return result


def get_insider_analyst_scores(symbol: str) -> tuple[float, float]:
    """
    Gibt (insider_score, analyst_score) zurueck. Duenne Wrapper um
    signals.get_insider_congress_score() / signals.get_analyst_score().
    Bei Krypto (kein Ticker im Aktien-/SEC-Sinn) werden beide neutral (0.0)
    zurueckgegeben, da Alpha Vantage dafuer keine Insider-/Analystendaten hat.
    """
    if "/" in symbol:  # Krypto-Format wie "BTC/USD" -> keine Insider-/Analystendaten
        return 0.0, 0.0

    insider = signals.get_insider_congress_score(
        symbol, ALPHAVANTAGE_API_KEY, insider_cache,
        budget_file=AV_BUDGET_FILE, max_per_day=AV_MAX_REQUESTS_PER_DAY,
    )
    signals.save_ticker_cache(INSIDER_CACHE_FILE, insider_cache)
    analyst = signals.get_analyst_score(
        symbol, ALPHAVANTAGE_API_KEY, analyst_cache,
        budget_file=AV_BUDGET_FILE, max_per_day=AV_MAX_REQUESTS_PER_DAY,
    )
    signals.save_ticker_cache(ANALYST_CACHE_FILE, analyst_cache)
    return insider, analyst


def get_macro_score() -> float:
    """
    Duenner Wrapper um signals.get_macro_score() - gilt gleich fuer alle Symbole.
    Nutzt das geteilte Tages-Budget (AV_BUDGET_FILE) und schreibt den
    Makro-Cache nach jedem Aufruf persistent nach MACRO_CACHE_FILE, damit er
    einen Neustart von trader.py uebersteht.
    """
    score = signals.get_macro_score(
        ALPHAVANTAGE_API_KEY, macro_cache,
        budget_file=AV_BUDGET_FILE, max_per_day=AV_MAX_REQUESTS_PER_DAY,
    )
    signals.save_json_cache(MACRO_CACHE_FILE, macro_cache)
    return score


def get_earnings_position_factor(symbol: str) -> tuple[float, int]:
    """
    Gibt (factor, days_to_earnings) zurueck. factor ist 1.0 normal, oder
    reduziert (Default 0.3), wenn Earnings in <= 3 Tagen anstehen.
    days_to_earnings ist -1, wenn kein Termin gefunden wurde (z.B. bei Krypto).
    """
    if "/" in symbol:  # Krypto hat keine Earnings
        return 1.0, -1

    days = signals.get_days_until_earnings(
        symbol, ALPHAVANTAGE_API_KEY, earnings_cache,
        budget_file=AV_BUDGET_FILE, max_per_day=AV_MAX_REQUESTS_PER_DAY,
    )
    factor = signals.get_earnings_position_factor(
        symbol, ALPHAVANTAGE_API_KEY, earnings_cache,
        budget_file=AV_BUDGET_FILE, max_per_day=AV_MAX_REQUESTS_PER_DAY,
    )
    signals.save_json_cache(EARNINGS_CACHE_FILE, earnings_cache)
    return factor, days


# ============================================================
# MARKT-STATUS (fuer Extended Hours bei Aktien)
# ============================================================

# Fallback-Fenster, falls die Alpaca-Kalenderantwort keine session_open/
# session_close enthaelt: das US-Pre-Market beginnt 5,5 Stunden vor der
# regulaeren Eroeffnung (04:00 ET), After-Hours endet 4 Stunden nach dem
# Schluss (20:00 ET).
PRE_MARKET_MINUTES = 330
AFTER_MARKET_MINUTES = 240

# Der Handelskalender aendert sich pro Tag genau einmal - einmal abrufen reicht.
_calendar_cache = {"date": None, "entry": None}


def _get_todays_calendar(day):
    """
    Kalendereintrag fuer den uebergebenen Tag (datetime.date) oder None, wenn
    die Boerse an dem Tag gar nicht oeffnet (Wochenende/Feiertag) bzw. der
    Kalender nicht abrufbar ist. Fehler werden NICHT gecacht.
    """
    if _calendar_cache["date"] == day:
        return _calendar_cache["entry"]
    try:
        iso = day.isoformat()
        entry = None
        for cal in api.get_calendar(start=iso, end=iso):
            if cal.date.date() == day:
                entry = cal
                break
    except Exception as e:
        log.error(f"Fehler beim Abrufen des Handelskalenders: {e}")
        return None
    _calendar_cache["date"] = day
    _calendar_cache["entry"] = entry
    return entry


def get_market_session():
    """
    Gibt zurueck: "regular", "extended" oder "closed".
    Krypto ignoriert diese Funktion (immer handelbar).

    Die Zeitfenster kommen aus dem Alpaca-Handelskalender, nicht mehr aus fest
    verdrahteten Stunden. Die alte Variante

        now = clock.timestamp
        if 8 <= hour < 13 or 20 <= hour < 24:   # "in UTC"

    war gleich doppelt falsch: clock.timestamp behaelt den Offset aus der
    API-Antwort (-04:00/-05:00), .hour ist also New Yorker ORTSZEIT und nicht
    UTC. Damit galt das echte After-Hours-Fenster 16:00-20:00 ET als "closed"
    (Aktien wurden uebersprungen), waehrend 20:00-24:00 ET - wo gar nichts mehr
    handelbar ist - als "extended" galt und Limit-Orders ins Leere liefen.
    Ausserdem fehlte jede Wochenend-/Feiertagspruefung: samstags um 10:00 ET
    meldete die Funktion "extended". Der Kalender deckt beides mit ab, weil
    er an handelsfreien Tagen schlicht keinen Eintrag liefert.
    """
    try:
        clock = api.get_clock()
    except Exception as e:
        log.error(f"Fehler beim Abrufen des Markt-Status: {e}")
        return "closed"

    if clock.is_open:
        return "regular"

    now = clock.timestamp  # tz-bewusst, in der Zeitzone der Boerse
    cal = _get_todays_calendar(now.date())
    if cal is None:
        log.info("Kein Handelstag laut Alpaca-Kalender (Wochenende/Feiertag) oder Kalender nicht abrufbar -> closed.")
        return "closed"

    def at(t):
        """Uhrzeit t auf das heutige Datum in der Boersen-Zeitzone legen."""
        return pd.Timestamp(datetime.combine(now.date(), t), tz=now.tz)

    regular_open = at(cal.open)
    regular_close = at(cal.close)

    raw = getattr(cal, "_raw", {}) or {}
    if "session_open" in raw and "session_close" in raw:
        # Alpaca liefert die Extended-Hours-Grenzen direkt mit ("0400"/"2000").
        extended_start = at(cal.session_open)
        extended_end = at(cal.session_close)
    else:
        extended_start = regular_open - timedelta(minutes=PRE_MARKET_MINUTES)
        extended_end = regular_close + timedelta(minutes=AFTER_MARKET_MINUTES)

    if extended_start <= now < regular_open or regular_close <= now < extended_end:
        return "extended"
    return "closed"


# ============================================================
# HANDELSENTSCHEIDUNG & ORDER-AUSFUEHRUNG
# ============================================================

class PositionLookupError(Exception):
    """Positionsstand konnte nicht ermittelt werden (Netz-/API-Fehler)."""


def get_current_position_qty(symbol: str) -> float:
    """
    Liefert die aktuelle Stueckzahl (negativ bei Short, 0.0 wenn keine Position
    existiert) und wirft PositionLookupError, wenn die ABFRAGE fehlgeschlagen ist.

    Vorher fing diese Funktion jede Exception ab und gab 0.0 zurueck. Damit war
    "es gibt keine Position" nicht von "Alpaca ist gerade nicht erreichbar" zu
    unterscheiden - bei einem Netzwerkfehler haette der Bot eine zweite Position
    auf eine bestehende eroeffnet oder eine vorhandene nicht geschlossen.
    Alpaca meldet eine nicht existierende Position mit HTTP 404; nur dieser Fall
    bedeutet wirklich "keine Position".
    """
    try:
        position = api.get_position(symbol.replace("/", ""))
        return float(position.qty)
    except APIError as e:
        if getattr(e, "status_code", None) == 404 or "position does not exist" in str(e).lower():
            return 0.0
        raise PositionLookupError(f"APIError bei get_position({symbol}): {e}") from e
    except Exception as e:
        raise PositionLookupError(f"Fehler bei get_position({symbol}): {e}") from e


def has_open_order(symbol: str) -> bool:
    """
    True, wenn fuer das Symbol noch eine unausgefuehrte Order offen ist.

    Ohne diese Pruefung legt jeder Zyklus eine weitere Order nach, solange eine
    Limit-Order (Extended Hours, time_in_force="day") noch nicht gefuellt ist -
    get_current_position_qty() steht dabei ja weiterhin auf 0. Bei einem Fehler
    wird bewusst True zurueckgegeben: im Zweifel lieber eine Order zu wenig.
    """
    alpaca_symbol = symbol.replace("/", "")
    try:
        return len(api.list_orders(status="open", symbols=[alpaca_symbol])) > 0
    except Exception as e:
        log.error(f"[{symbol}] Offene Orders nicht abrufbar: {e} -> es wird vorsichtshalber keine neue Order gesendet.")
        return True


# ============================================================
# POSITIONS-STATE (Einstiegskurs pro Symbol, fuer Stop-Loss)
# ============================================================

def load_positions() -> dict:
    if os.path.exists(POSITIONS_FILE):
        try:
            with open(POSITIONS_FILE, "r") as f:
                return json.load(f)
        except Exception as e:
            log.error(f"Fehler beim Lesen von {POSITIONS_FILE}: {e}")
    return {}


def save_positions(positions: dict):
    try:
        tmp_file = POSITIONS_FILE + ".tmp"
        with open(tmp_file, "w") as f:
            json.dump(positions, f, indent=2)
        os.replace(tmp_file, POSITIONS_FILE)
    except Exception as e:
        log.error(f"Fehler beim Schreiben von {POSITIONS_FILE}: {e}")


def set_position_entry(symbol: str, side: str, entry_price: float):
    """
    side: 'long' oder 'short'. Wird beim OEFFNEN einer neuen Position aufgerufen.

    Ein Einstiegskurs <= 0 wird abgelehnt: check_stop_loss() steigt bei
    entry_price <= 0 aus, eine so eingetragene Position haette also dauerhaft
    keinen Stop-Loss. In bot_positions.json stand genau so ein Eintrag
    ("ALV": entry_price 0.0), nachdem die Kursabfrage fehlgeschlagen war.
    """
    if not entry_price or entry_price <= 0:
        log.error(f"[{symbol}] Einstiegskurs {entry_price} ungueltig -> Position wird NICHT gespeichert. "
                  f"Ohne gueltigen Einstiegskurs gibt es keinen Stop-Loss.")
        return
    positions = load_positions()
    positions[symbol] = {"side": side, "entry_price": entry_price}
    save_positions(positions)


def clear_position_entry(symbol: str):
    positions = load_positions()
    if symbol in positions:
        del positions[symbol]
        save_positions(positions)


def load_cooldowns() -> dict:
    if os.path.exists(COOLDOWN_FILE):
        try:
            with open(COOLDOWN_FILE, "r") as f:
                return json.load(f)
        except Exception as e:
            log.error(f"Fehler beim Lesen von {COOLDOWN_FILE}: {e}")
    return {}


def set_cooldown(symbol: str, seconds: int = STOP_LOSS_COOLDOWN_SECONDS):
    cooldowns = load_cooldowns()
    until = datetime.now() + timedelta(seconds=seconds)
    cooldowns[symbol] = until.isoformat()
    try:
        tmp_file = COOLDOWN_FILE + ".tmp"
        with open(tmp_file, "w") as f:
            json.dump(cooldowns, f, indent=2)
        os.replace(tmp_file, COOLDOWN_FILE)
    except Exception as e:
        log.error(f"Fehler beim Schreiben von {COOLDOWN_FILE}: {e}")


def in_cooldown(symbol: str) -> bool:
    """True, solange die Sperrfrist nach einem Stop-Loss fuer das Symbol laeuft."""
    entry = load_cooldowns().get(symbol)
    if not entry:
        return False
    try:
        return datetime.now() < datetime.fromisoformat(entry)
    except Exception:
        return False


def check_stop_loss(symbol: str, current_price: float) -> bool:
    """
    Prueft, ob die aktuell gespeicherte Position (falls vorhanden) den
    Stop-Loss-Schwellenwert erreicht hat. Gibt True zurueck, wenn die Position
    JETZT geschlossen werden sollte.
    """
    positions = load_positions()
    pos = positions.get(symbol)
    if not pos or not current_price:
        return False

    entry_price = pos["entry_price"]
    if entry_price <= 0:
        return False

    change_pct = (current_price - entry_price) / entry_price

    if pos["side"] == "long" and change_pct <= -STOP_LOSS_PCT:
        return True
    if pos["side"] == "short" and change_pct >= STOP_LOSS_PCT:
        return True
    return False


def calculate_dynamic_qty(symbol: str, price: float, is_crypto: bool,
                           earnings_factor: float = 1.0) -> float:
    """
    Berechnet die Positionsgroesse beim OEFFNEN einer neuen Position (long
    oder short) als Anteil (MAX_POSITION_PCT_OF_EQUITY) des Kontowerts,
    multipliziert mit earnings_factor (reduziert die Groesse automatisch,
    wenn fuer das Symbol in Kuerze Earnings anstehen - siehe signals.py).
    Faellt auf die alten festen TRADE_QTY_*-Werte zurueck, wenn der
    Kontowert nicht abrufbar ist oder der Kurs 0 ist.
    """
    fallback = TRADE_QTY_CRYPTO if is_crypto else TRADE_QTY_STOCK
    if not price:
        return fallback

    account = get_account_info()
    if not account:
        return fallback

    budget = account["equity"] * MAX_POSITION_PCT_OF_EQUITY * earnings_factor
    qty = budget / price

    if is_crypto:
        qty = round(qty, 6)
        return qty if qty > 0 else fallback
    else:
        qty = float(int(qty))  # Aktien nur in ganzen Stueckzahlen
        return qty if qty >= 1 else fallback


def place_order(symbol: str, side: str, qty: float, extended_hours: bool, price: float = None):
    """
    Fuehrt eine Order aus. Drei Faelle:
      - Extended Hours (Pre-/After-Market, nur Aktien): Alpaca verlangt zwingend
        Limit-Orders mit time_in_force="day" - Market-Orders werden dort
        abgelehnt ("extended hours order must be DAY or GTC limit orders").
        price wird als Limit verwendet, mit kleinem Aufschlag/Abschlag (0.1%),
        um die Fuellwahrscheinlichkeit zu erhoehen, ohne den Kurs deutlich zu
        verfehlen.
      - Krypto (24/7 handelbar, kein Extended-Hours-Konzept): Alpaca akzeptiert
        fuer Krypto-Orders NUR time_in_force "gtc" oder "ioc" - "day" wird mit
        "invalid crypto time_in_force" abgelehnt. Bleibt bei Market-Orders,
        nutzt aber "gtc" statt "day".
      - Regulaere Aktien-Handelszeiten: Market-Order mit time_in_force="day"
        wie bisher.
    """
    is_crypto = "/" in symbol
    alpaca_symbol = symbol.replace("/", "")  # Alpaca erwartet z.B. "BTCUSD" fuer Orders
    try:
        if extended_hours:
            if not price or price <= 0:
                log.error(f"[{symbol}] Extended-Hours-Order abgebrochen: kein gueltiger Kurs fuer Limit-Preis vorhanden.")
                return
            limit_price = round(price * 1.001, 2) if side == "buy" else round(price * 0.999, 2)
            api.submit_order(
                symbol=alpaca_symbol,
                qty=qty,
                side=side,
                type="limit",
                limit_price=limit_price,
                time_in_force="day",
                extended_hours=True,
            )
            log.info(f"[{symbol}] Order ausgefuehrt: {side.upper()} {qty} @ Limit {limit_price} (extended_hours=True)")
        elif is_crypto:
            api.submit_order(
                symbol=alpaca_symbol,
                qty=qty,
                side=side,
                type="market",
                time_in_force="gtc",
            )
            log.info(f"[{symbol}] Order ausgefuehrt: {side.upper()} {qty} (Krypto, time_in_force=gtc)")
        else:
            api.submit_order(
                symbol=alpaca_symbol,
                qty=qty,
                side=side,
                type="market",
                time_in_force="day",
                extended_hours=False,
            )
            log.info(f"[{symbol}] Order ausgefuehrt: {side.upper()} {qty} (extended_hours=False)")
    except Exception as e:
        log.error(f"[{symbol}] Fehler bei Order-Ausfuehrung: {e}")


# ============================================================
# GEWICHTE (aus monitor.py Sidebar, ueber bot_config.json)
# ============================================================

def load_weights() -> tuple[float, float, float, float, float, float]:
    """
    Liest die aktuellen Gewichte (SMA/Sentiment/Event/Insider/Analyst/Makro)
    aus CONFIG_FILE. SMA/Sentiment/Event/Insider/Analyst werden gemeinsam auf
    Summe 1.0 normalisiert; Makro wirkt separat als Ueberlagerung (eigener
    Wert, KEINE Normalisierung mit den anderen fuenf) und wird daher als
    eigener Rueckgabewert unveraendert durchgereicht. Bei fehlender/kaputter
    Datei -> Fallback auf die DEFAULT_WEIGHT_*-Konstanten.
    """
    w_sma, w_sentiment, w_event = DEFAULT_WEIGHT_SMA, DEFAULT_WEIGHT_SENTIMENT, DEFAULT_WEIGHT_EVENT
    w_insider, w_analyst, w_macro = DEFAULT_WEIGHT_INSIDER, DEFAULT_WEIGHT_ANALYST, DEFAULT_WEIGHT_MACRO

    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r") as f:
                cfg = json.load(f)
            w_sma = float(cfg.get("weight_sma", DEFAULT_WEIGHT_SMA))
            w_sentiment = float(cfg.get("weight_sentiment", DEFAULT_WEIGHT_SENTIMENT))
            w_event = float(cfg.get("weight_event", DEFAULT_WEIGHT_EVENT))
            w_insider = float(cfg.get("weight_insider", DEFAULT_WEIGHT_INSIDER))
            w_analyst = float(cfg.get("weight_analyst", DEFAULT_WEIGHT_ANALYST))
            w_macro = float(cfg.get("weight_macro", DEFAULT_WEIGHT_MACRO))
        except Exception as e:
            log.error(f"Fehler beim Lesen von {CONFIG_FILE}: {e} -> Fallback auf Default-Gewichte.")
            w_sma, w_sentiment, w_event = DEFAULT_WEIGHT_SMA, DEFAULT_WEIGHT_SENTIMENT, DEFAULT_WEIGHT_EVENT
            w_insider, w_analyst, w_macro = DEFAULT_WEIGHT_INSIDER, DEFAULT_WEIGHT_ANALYST, DEFAULT_WEIGHT_MACRO

    total = w_sma + w_sentiment + w_event + w_insider + w_analyst
    if total > 0:
        w_sma, w_sentiment, w_event, w_insider, w_analyst = (
            w_sma / total, w_sentiment / total, w_event / total,
            w_insider / total, w_analyst / total,
        )
    else:
        log.warning(f"{CONFIG_FILE}: Gewichtssumme (ohne Makro) 0 -> Fallback auf Default-Gewichte.")
        w_sma, w_sentiment, w_event = DEFAULT_WEIGHT_SMA, DEFAULT_WEIGHT_SENTIMENT, DEFAULT_WEIGHT_EVENT
        w_insider, w_analyst = DEFAULT_WEIGHT_INSIDER, DEFAULT_WEIGHT_ANALYST

    return w_sma, w_sentiment, w_event, w_insider, w_analyst, w_macro


def evaluate_and_trade(symbol: str, is_crypto: bool, session: str):
    """
    Trifft fuer EIN Symbol die komplette Handelsentscheidung eines Zyklus.
    Wird von run() alle PRICE_CHECK_INTERVAL Sekunden je Symbol aufgerufen.

    Ablauf:
      1. Kurs und SMA-Signal von Alpaca holen (get_sma_signal). Ohne gueltigen
         Kurs wird das Symbol uebersprungen, noch bevor News abgefragt werden.
      2. Die uebrigen Signale holen (Sentiment, Event, Insider, Analyst, Makro)
         und mit den Gewichten aus load_weights() zu einem Score von -1 bis +1
         verrechnen.
      3. Aktuelle Position bei Alpaca abfragen. Ist sie unbekannt, wird nicht
         gehandelt.
      4. Entscheiden, in dieser Reihenfolge:
           - Stop-Loss ausgeloest -> Position schliessen, Sperrfrist setzen
           - Score >= BUY_THRESHOLD  -> Short eindecken oder long gehen
           - Score <= SELL_THRESHOLD -> Long verkaufen oder short gehen
             (kein Short bei Krypto oder wenn ALLOW_SHORT_SELLING=False)
           - sonst halten
         Eine bestehende Position wird nicht aufgestockt (ALLOW_PYRAMIDING).
         Eine neue Position wird nur eroeffnet, wenn keine Sperrfrist laeuft
         und keine Order offen ist.
      5. Ergebnis mit update_status() fuer das Dashboard festhalten.

    Parameter:
      symbol    : z.B. "AAPL" oder "BTC/USD"
      is_crypto : True fuer Krypto (24/7, kein Short-Selling)
      session   : "regular", "extended" oder "crypto" (aus get_market_session);
                  bei "extended" gehen Aktien-Orders als Extended-Hours-Order raus.

    Gibt nichts zurueck. Orders werden direkt ueber place_order() gesendet.
    """
    weight_sma, weight_sentiment, weight_event, weight_insider, weight_analyst, weight_macro = load_weights()

    sma_signal, price = get_sma_signal(symbol, is_crypto)

    # Ohne gueltigen Kurs wird das Symbol in diesem Zyklus komplett ausgelassen.
    # get_sma_signal() gibt bei JEDEM Fehler (0.0, 0.0) zurueck. Vorher lief die
    # Funktion danach weiter: Sentiment/Event/Makro konnten den Score ueber die
    # Schwelle heben, calculate_dynamic_qty() fiel auf die feste TRADE_QTY_*
    # zurueck, die Market-Order ging raus - und set_position_entry() schrieb
    # entry_price 0.0, womit die Position dauerhaft ohne Stop-Loss lief.
    # Der Abbruch steht bewusst VOR den News-Abfragen, das spart zusaetzlich
    # Alpha-Vantage-Tagesbudget.
    if not price or price <= 0:
        log.error(f"[{symbol}] Kein gueltiger Kurs von Alpaca erhalten -> Symbol in diesem Zyklus uebersprungen.")
        update_status(symbol, 0.0, sma_signal, 0.0, 0.0, 0.0, 0.0, 0.0, -1, 0.0, "skipped_no_price")
        return

    # Sind beide News-Gewichte 0 (bot_config.json), wird die News-Abfrage
    # gar nicht erst gestellt. Sonst verbraucht sie weiter das knappe
    # Alpha-Vantage-Tagesbudget (seit NEWS_SENTIMENT Premium ist, sogar ohne
    # Ergebnis), das Insider/Analyst/Makro dann fehlt. Die Scores werden auf
    # 0.0 gesetzt, damit Log und Dashboard keine alten Cache-Werte zeigen.
    if weight_sentiment == 0 and weight_event == 0:
        sentiment_score, event_score = 0.0, 0.0
    else:
        sentiment_score, event_score = get_news_scores(symbol)
    insider_score, analyst_score = get_insider_analyst_scores(symbol)
    macro_score = get_macro_score()
    earnings_factor, days_to_earnings = get_earnings_position_factor(symbol)

    total_score = (
        weight_sma * sma_signal
        + weight_sentiment * sentiment_score
        + weight_event * event_score
        + weight_insider * insider_score
        + weight_analyst * analyst_score
        + weight_macro * macro_score
    )
    total_score = float(np.clip(total_score, -1, 1))

    log.info(
        f"[{symbol}] Kurs={price:.2f} SMA={sma_signal:.2f} Sentiment={sentiment_score:.2f} "
        f"Event={event_score:.2f} Insider={insider_score:.2f} Analyst={analyst_score:.2f} "
        f"Makro={macro_score:.2f} EarningsIn={days_to_earnings}d -> Score={total_score:.2f}"
    )

    try:
        current_qty = get_current_position_qty(symbol)
    except PositionLookupError as e:
        log.error(f"[{symbol}] Positionsstand unbekannt ({e}) -> keine Handelsentscheidung in diesem Zyklus.")
        update_status(symbol, price, sma_signal, sentiment_score, event_score,
                      insider_score, analyst_score, macro_score, days_to_earnings,
                      total_score, "skipped_position_unknown")
        return

    extended_hours = (not is_crypto) and session == "extended"

    def may_open_new_position() -> bool:
        """Gemeinsame Vorbedingungen fuer das OEFFNEN einer Position (long wie short)."""
        if in_cooldown(symbol):
            log.info(f"[{symbol}] Sperrfrist nach Stop-Loss laeuft noch -> keine neue Position.")
            return False
        if has_open_order(symbol):
            log.info(f"[{symbol}] Es ist noch eine Order offen -> keine weitere Order.")
            return False
        return True

    decision = "hold"

    # --- Stop-Loss hat Vorrang vor der Score-Entscheidung ---------------
    if current_qty != 0 and check_stop_loss(symbol, price):
        if current_qty > 0:
            place_order(symbol, "sell", current_qty, extended_hours, price)
            decision = "stop_loss_sell"
        else:
            place_order(symbol, "buy", abs(current_qty), extended_hours, price)
            decision = "stop_loss_cover"
        clear_position_entry(symbol)
        set_cooldown(symbol)
        log.warning(f"[{symbol}] STOP-LOSS ausgeloest -> Position geschlossen ({decision}), "
                    f"Sperrfrist {STOP_LOSS_COOLDOWN_SECONDS // 60} Minuten.")

    elif total_score >= BUY_THRESHOLD:
        if current_qty < 0:
            # Vorhandene Short-Position eindecken (Rueckkauf). Bewusst nur
            # eindecken, nicht zusaetzlich long gehen, um die Positionsgroesse
            # in einem Zyklus nicht zu verdoppeln.
            cover_qty = abs(current_qty)
            place_order(symbol, "buy", cover_qty, extended_hours, price)
            clear_position_entry(symbol)
            decision = "cover_short"
        elif current_qty > 0 and not ALLOW_PYRAMIDING:
            # Long-Position besteht bereits - NICHT nachkaufen. Siehe Kommentar
            # bei ALLOW_PYRAMIDING: hier lief vorher der unbegrenzte Aufbau.
            log.info(f"[{symbol}] Score ueber Kaufschwelle, Long-Position besteht bereits "
                     f"(qty={current_qty}) -> kein Nachkauf (ALLOW_PYRAMIDING=False).")
            decision = "hold_long"
        elif not may_open_new_position():
            decision = "blocked"
        else:
            qty = calculate_dynamic_qty(symbol, price, is_crypto, earnings_factor)
            place_order(symbol, "buy", qty, extended_hours, price)
            set_position_entry(symbol, "long", price)
            decision = "buy"
    elif total_score <= SELL_THRESHOLD:
        if current_qty > 0:
            # Vorhandene Long-Position vollstaendig verkaufen.
            place_order(symbol, "sell", current_qty, extended_hours, price)
            clear_position_entry(symbol)
            decision = "sell"
        elif current_qty < 0 and not ALLOW_PYRAMIDING:
            # Short-Position besteht bereits - nicht weiter aufstocken.
            log.info(f"[{symbol}] Score unter Verkaufsschwelle, Short-Position besteht bereits "
                     f"(qty={current_qty}) -> keine Aufstockung (ALLOW_PYRAMIDING=False).")
            decision = "hold_short"
        elif is_crypto:
            # Kein Short-Selling bei Krypto - Alpaca unterstuetzt das nicht.
            log.info(f"[{symbol}] Score negativ, aber kein Short-Selling bei Krypto moeglich.")
        elif not ALLOW_SHORT_SELLING:
            log.info(f"[{symbol}] Score negativ, Short-Selling aber deaktiviert (ALLOW_SHORT_SELLING=False).")
        elif not may_open_new_position():
            decision = "blocked"
        else:
            # Leerverkauf eroeffnen ("sell to open"), um auch von fallenden
            # Kursen zu profitieren. Erfordert Margin-Konto bei Alpaca.
            qty = calculate_dynamic_qty(symbol, price, is_crypto, earnings_factor)
            place_order(symbol, "sell", qty, extended_hours, price)
            set_position_entry(symbol, "short", price)
            decision = "short"
    else:
        log.info(f"[{symbol}] Kein Handel (Score im neutralen Bereich).")

    update_status(symbol, price, sma_signal, sentiment_score, event_score,
                  insider_score, analyst_score, macro_score, days_to_earnings,
                  total_score, decision)


# ============================================================
# HAUPTSCHLEIFE
# ============================================================

def run():
    log.info("trader.py gestartet. Watchlist Aktien: %s | Krypto: %s",
              STOCK_WATCHLIST, CRYPTO_WATCHLIST)

    while True:
        cycle_start = time.time()
        session = get_market_session()
        log.info(f"--- Neuer Zyklus | Markt-Session: {session} ---")

        # Aktien nur handeln, wenn regulaer offen ODER Extended-Hours erlaubt & aktiv
        # Jedes Symbol einzeln absichern: eine unerwartete Exception (z.B. aus
        # signals.py bei unerwarteter API-Antwort) hat vorher die gesamte
        # Endlosschleife beendet - der Bot stand dann still, waehrend offene
        # Positionen ohne Stop-Loss-Ueberwachung weiterliefen.
        if session == "regular" or (session == "extended" and ALLOW_EXTENDED_HOURS):
            for symbol in STOCK_WATCHLIST:
                try:
                    evaluate_and_trade(symbol, is_crypto=False, session=session)
                except Exception:
                    log.exception(f"[{symbol}] Unerwarteter Fehler -> Symbol in diesem Zyklus uebersprungen.")
        else:
            log.info("Markt geschlossen und Extended-Hours nicht aktiv -> Aktien werden uebersprungen.")

        # Krypto ist immer handelbar (24/7)
        for symbol in CRYPTO_WATCHLIST:
            try:
                evaluate_and_trade(symbol, is_crypto=True, session="crypto")
            except Exception:
                log.exception(f"[{symbol}] Unerwarteter Fehler -> Symbol in diesem Zyklus uebersprungen.")

        write_status_file()

        elapsed = time.time() - cycle_start
        sleep_time = max(0, PRICE_CHECK_INTERVAL - elapsed)
        log.info(f"Zyklus beendet in {elapsed:.1f}s. Warte {sleep_time:.0f}s bis zum naechsten Zyklus.\n")
        time.sleep(sleep_time)


if __name__ == "__main__":
    run()

"""
signals.py
------------------
Gemeinsames Signal-Modul fuer ALLE Trading-Bot-Module (trader.py, ib_worker.py,
kraken_worker.py, forex_worker.py, commodities_worker.py, options_worker.py, ...).

Ziel: Jedes Modul importiert nur die Funktionen, die es braucht, und ruft sie
mit seinen eigenen Daten auf. Nichts hier ist an einen bestimmten Broker
(Alpaca/Kraken/IBKR) gebunden - die Funktionen nehmen fertige Kursreihen
(pandas Series) bzw. Ticker-Strings entgegen und geben reine Zahlen zurueck.

Enthaltene Signalgruppen:
    1. SMA-Signal              (kurz- vs. langfristiger gleitender Durchschnitt)
    2. Sentiment-Signal         (Alpha Vantage NEWS_SENTIMENT)
    3. Event-Signal             (Keyword-Erkennung in News: M&A, Earnings, etc.)
    4. Insider-/Congress-Signal (Alpha Vantage INSIDER_TRANSACTIONS + CONGRESS_TRADES)
    5. Analysten-Signal         (Alpha Vantage EARNINGS_ESTIMATES, EPS-Revision)
    6. Makro-Signal             (Fed Funds Rate / CPI / Arbeitslosenquote - wirkt
                                  auf ALLE Symbole gleich, kein Ticker noetig)
    7. Earnings-Kalender-Check  (reduziert Positionsgroesse vor Earnings)

Alle Scores liegen im Bereich -1 (stark negativ) bis +1 (stark positiv), bzw.
0.0..1.0 fuer den Earnings-Naehe-Faktor. 0.0 bedeutet immer "neutral/keine Daten".

Caching: Alle Alpha-Vantage-Abfragen (News, Insider, Analyst, Makro) nutzen
gemeinsame Cache-Dicts mit Ablaufzeit, damit sich mehrere Bot-Module NICHT
gegenseitig das (kostenlose) Rate-Limit wegfressen, wenn sie zufaellig
gleichzeitig laufen und denselben Ticker beobachten. Jedes Modul haelt dazu
einfach eine eigene Instanz dieser Caches im Speicher (siehe Beispiel unten).

Benoetigte Pakete:
    pip install requests pandas numpy

Minimalbeispiel fuer ein neues Modul (z.B. forex_worker.py):

    import signals

    news_cache = {}
    macro_cache = {"score": 0.0, "timestamp": None}

    sma = signals.get_sma_signal(closes_series, short=20, long=50)
    sentiment, event = signals.get_news_scores(
        "EURUSD", ALPHAVANTAGE_API_KEY, BENZINGA_API_KEY, news_cache,
    )
    macro = signals.get_macro_score(ALPHAVANTAGE_API_KEY, macro_cache)

    total = 0.5 * sma + 0.3 * sentiment + 0.2 * event + 0.15 * macro
"""

import os
import json
import time
import logging
from datetime import datetime, timedelta

import requests
import numpy as np
import pandas as pd

log = logging.getLogger("signals")

# ============================================================
# ALLGEMEINE KONSTANTEN
# ============================================================

ALPHAVANTAGE_URL = "https://www.alphavantage.co/query"

# Alpha Vantage Free-Tier erlaubt nur 1 Request/Sekunde (unabhaengig vom
# 25/Tag-Tageslimit). Ein einzelner Handelszyklus feuert pro Symbol mehrere
# Anfragen kurz hintereinander (Insider, Analyst, Makro x3, ...) - ohne
# Wartezeit dazwischen werden fast alle davon vom Rate-Limit abgewiesen.
# _throttle() sorgt dafuer, dass zwischen zwei tatsaechlich gesendeten
# Anfragen (innerhalb dieses Prozesses) mindestens MIN_REQUEST_INTERVAL
# Sekunden liegen.
MIN_REQUEST_INTERVAL = 1.1  # Sekunden, kleine Sicherheitsmarge ueber 1/Sek.
_last_request_time = {"ts": 0.0}


def _throttle():
    elapsed = time.time() - _last_request_time["ts"]
    if elapsed < MIN_REQUEST_INTERVAL:
        time.sleep(MIN_REQUEST_INTERVAL - elapsed)
    _last_request_time["ts"] = time.time()


# ============================================================
# GETEILTES TAGES-REQUEST-BUDGET + RATE-LIMIT-ERKENNUNG
# ============================================================
# Mehrere Bot-Module (trader.py, ib_worker.py, kraken_worker.py, ...) teilen
# sich oft denselben Alpha-Vantage-API-Key und dessen Free-Tier-Tageslimit
# (25 Requests/Tag). Wird budget_file uebergeben, zaehlt _alphavantage_get()
# jede tatsaechlich gesendete Anfrage darin mit (Datei-basiert, damit es auch
# ueber mehrere Prozesse/Neustarts hinweg gilt) und verweigert weitere
# Anfragen, sobald max_per_day erreicht ist - statt das Limit zu reissen und
# von der API nur noch Rate-Limit-Meldungen statt echter Daten zu bekommen.
# Wird budget_file NICHT uebergeben (None), ist das Budget deaktiviert und
# jede Anfrage wird wie bisher direkt durchgelassen.

def _load_budget(budget_file: str) -> dict:
    today = datetime.now().strftime("%Y-%m-%d")
    if os.path.exists(budget_file):
        try:
            with open(budget_file, "r") as f:
                data = json.load(f)
            if data.get("date") == today:
                return data
        except Exception:
            pass
    return {"date": today, "count": 0}


def _save_budget(budget_file: str, data: dict):
    try:
        tmp = budget_file + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, budget_file)
    except Exception as e:
        log.error(f"Fehler beim Schreiben von {budget_file}: {e}")


def _budget_allows_request(budget_file: str, max_per_day: int) -> bool:
    """Prueft und erhoeht (bei Erlaubnis) den geteilten Tages-Request-Zaehler.
    True = Anfrage erlaubt und bereits mitgezaehlt. False = Tagesbudget
    erschoepft, Anfrage sollte NICHT gesendet werden."""
    if not budget_file or not max_per_day:
        return True  # kein Budget konfiguriert -> immer erlauben
    data = _load_budget(budget_file)
    if data["count"] >= max_per_day:
        log.warning(
            f"Alpha-Vantage-Tagesbudget erreicht ({data['count']}/{max_per_day}) "
            f"- Anfrage uebersprungen, alter Cache-Wert bleibt bestehen."
        )
        return False
    data["count"] += 1
    _save_budget(budget_file, data)
    return True


def _alphavantage_get(params: dict, budget_file: str = None, max_per_day: int = None,
                       timeout: int = 15):
    """
    Gemeinsamer Wrapper fuer alle Alpha-Vantage-JSON-Requests:
      - respektiert optional das geteilte Tages-Request-Budget (siehe oben)
      - erkennt Rate-Limit-/Hinweis-Antworten ("Note" bzw. "Information" statt
        echter Daten im JSON, das Standardverhalten der Alpha-Vantage-API bei
        ueberschrittenem Limit) und loggt sie klar, statt sie still als leere
        Daten (und damit als neutralen 0.0-Score) durchzureichen.
    Gibt das geparste JSON-Dict zurueck, oder None bei Budget-Sperre/Rate-Limit/Fehler.
    """
    if not _budget_allows_request(budget_file, max_per_day):
        return None
    _throttle()
    try:
        resp = requests.get(ALPHAVANTAGE_URL, params=params, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict) and ("Note" in data or "Information" in data):
            msg = data.get("Note") or data.get("Information")
            log.warning(f"Alpha Vantage Rate-Limit/Hinweis (function={params.get('function')}): {msg}")
            return None
        return data
    except Exception as e:
        log.error(f"Fehler bei Alpha-Vantage-Anfrage (function={params.get('function')}): {e}")
        return None


# ============================================================
# PERSISTENTE CACHE-DATEIEN (ueberleben Neustarts)
# ============================================================
# Fuer Caches ohne Ticker-Key (aktuell: macro_cache, Format
# {"score": float, "timestamp": datetime}). Speichert/laedt als JSON-Datei,
# damit z.B. der Makro-Score nach einem Neustart nicht auf 0.0 zurueckfaellt.

def load_json_cache(path: str) -> dict:
    """Laedt ein Cache-Dict aus einer JSON-Datei (wandelt 'timestamp' zurueck
    in ein datetime-Objekt). Gibt {} zurueck, wenn die Datei fehlt/ungueltig ist."""
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, "r") as f:
            raw = json.load(f)
        if raw.get("timestamp"):
            raw["timestamp"] = datetime.fromisoformat(raw["timestamp"])
        return raw
    except Exception as e:
        log.error(f"Fehler beim Laden von {path}: {e}")
        return {}


def save_json_cache(path: str, cache: dict):
    """Speichert ein Cache-Dict (mit 'timestamp' als datetime-Objekt) als JSON-Datei."""
    if not path:
        return
    try:
        out = dict(cache)
        if isinstance(out.get("timestamp"), datetime):
            out["timestamp"] = out["timestamp"].isoformat()
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(out, f)
        os.replace(tmp, path)
    except Exception as e:
        log.error(f"Fehler beim Speichern von {path}: {e}")


def load_ticker_cache(path: str) -> dict:
    """
    Laedt einen ticker-keyed Cache ({ticker: {..., 'timestamp': ...}}, wie
    news_cache/insider_cache/analyst_cache) aus einer JSON-Datei und wandelt
    jeden 'timestamp'-Wert zurueck in ein datetime-Objekt.
    """
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, "r") as f:
            raw = json.load(f)
        for entry in raw.values():
            if isinstance(entry, dict) and entry.get("timestamp"):
                entry["timestamp"] = datetime.fromisoformat(entry["timestamp"])
        return raw
    except Exception as e:
        log.error(f"Fehler beim Laden von {path}: {e}")
        return {}


def save_ticker_cache(path: str, cache: dict):
    """Speichert einen ticker-keyed Cache als JSON-Datei (siehe load_ticker_cache)."""
    if not path:
        return
    try:
        out = {}
        for ticker, entry in cache.items():
            entry_copy = dict(entry)
            if isinstance(entry_copy.get("timestamp"), datetime):
                entry_copy["timestamp"] = entry_copy["timestamp"].isoformat()
            out[ticker] = entry_copy
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(out, f)
        os.replace(tmp, path)
    except Exception as e:
        log.error(f"Fehler beim Speichern von {path}: {e}")

# Keywords fuer die einfache Event-Erkennung in News-Titeln/Snippets.
# Kann pro Modul bei Bedarf ueberschrieben/erweitert werden (Parameter
# event_keywords in compute_event_score / get_news_scores).
DEFAULT_EVENT_KEYWORDS = {
    "merger": 0.8,
    "acquisition": 0.8,
    "acquire": 0.8,
    "takeover": 0.7,
    "buyout": 0.7,
    "earnings beat": 0.6,
    "earnings miss": -0.6,
    "guidance cut": -0.7,
    "guidance raised": 0.6,
    "bankruptcy": -0.9,
    "lawsuit": -0.5,
    "investigation": -0.5,
    "partnership": 0.4,
    "recall": -0.5,
}

# Wie lange Insider-/Analyst-/Makro-Daten gecacht werden, bevor sie neu
# abgefragt werden (in Sekunden). Diese Daten aendern sich selten, daher
# deutlich laenger als der News-Cache.
INSIDER_CACHE_SECONDS = 6 * 60 * 60      # 6 Stunden
ANALYST_CACHE_SECONDS = 12 * 60 * 60     # 12 Stunden
MACRO_CACHE_SECONDS = 24 * 60 * 60       # 24 Stunden
EARNINGS_CACHE_SECONDS = 12 * 60 * 60    # 12 Stunden


# ============================================================
# 1. SMA-SIGNAL
# ============================================================

def get_sma_signal(closes: pd.Series, short: int = 20, long: int = 50,
                    scale: float = 10.0) -> float:
    """
    Erwartet eine pandas Series mit Schlusskursen (aeltester Kurs zuerst).
    Liefert ein Signal zwischen -1 (starker Verkauf) und +1 (starker Kauf),
    basierend auf der relativen Abweichung von kurzem zu langem SMA.

    Gibt 0.0 zurueck, wenn nicht genug Datenpunkte vorhanden sind
    (neutral, kein Fehler) - der Kurs selbst bleibt in dem Fall trotzdem gueltig,
    das muss der Aufrufer separat behandeln (siehe trader.py-Beispiel).
    """
    if closes is None or len(closes) < long:
        return 0.0

    sma_short = closes.rolling(short).mean().iloc[-1]
    sma_long = closes.rolling(long).mean().iloc[-1]

    if not sma_long or pd.isna(sma_long) or sma_long == 0:
        return 0.0

    diff_pct = (sma_short - sma_long) / sma_long
    return float(np.clip(diff_pct * scale, -1, 1))


# ============================================================
# 2. + 3. SENTIMENT- & EVENT-SIGNAL (Alpha Vantage News + optional Benzinga)
# ============================================================

def fetch_alphavantage_news(ticker: str, api_key: str, limit: int = 20,
                             budget_file: str = None, max_per_day: int = None):
    """
    Holt News + fertigen Sentiment-Score von Alpha Vantage NEWS_SENTIMENT.
    Gibt None zurueck, wenn die Anfrage fehlgeschlagen ist (Budget/Rate-Limit/
    Fehler) - das ist bewusst von einer erfolgreichen, aber leeren Liste (echt
    keine News) unterscheidbar, damit der Aufrufer bei einem Fehlschlag nicht
    faelschlich "keine News" annimmt und einen guten Cache-Wert ueberschreibt.
    """
    params = {
        "function": "NEWS_SENTIMENT",
        "tickers": ticker,
        "apikey": api_key,
        "limit": limit,
    }
    data = _alphavantage_get(params, budget_file=budget_file, max_per_day=max_per_day)
    if data is None:
        return None
    return data.get("feed", [])


def fetch_benzinga_news(ticker: str, api_key: str, limit: int = 20) -> list:
    """
    Holt zusaetzliche News von der Benzinga Basic News API (Free-Tier:
    Titel + Teaser, kein fertiger Sentiment-Score). Gibt leere Liste zurueck,
    wenn kein api_key uebergeben wurde (Benzinga ist optional).
    Rueckgabeformat identisch zu fetch_alphavantage_news(): Liste von Dicts
    mit "title" und "summary".
    """
    if not api_key:
        log.info(f"[{ticker}] Benzinga uebersprungen: kein BENZINGA_API_KEY gesetzt.")
        return []

    url = "https://api.benzinga.com/api/v2/news"
    params = {"token": api_key, "tickers": ticker, "pageSize": limit}
    headers = {"accept": "application/json"}
    try:
        resp = requests.get(url, params=params, headers=headers, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        items = [
            {"title": item.get("title", ""), "summary": item.get("teaser", "")}
            for item in data
        ]
        log.info(f"[{ticker}] Benzinga abgefragt: {len(items)} News-Eintraege erhalten.")
        return items
    except Exception as e:
        log.error(f"[{ticker}] Fehler beim Abrufen der News (Benzinga): {e}")
        return []


def compute_sentiment_score(feed: list, ticker: str) -> float:
    """Mittelt den ticker-spezifischen Sentiment-Score aus dem Alpha-Vantage-Feed."""
    scores = []
    for item in feed:
        for ts in item.get("ticker_sentiment", []):
            if ts.get("ticker") == ticker:
                try:
                    scores.append(float(ts.get("ticker_sentiment_score", 0)))
                except (ValueError, TypeError):
                    continue
    if not scores:
        return 0.0
    return float(np.clip(np.mean(scores), -1, 1))


def compute_event_score(feed: list, event_keywords: dict = None) -> float:
    """Durchsucht Titel + Zusammenfassung der News nach Event-Keywords."""
    if not feed:
        return 0.0
    keywords = event_keywords or DEFAULT_EVENT_KEYWORDS

    total = 0.0
    hits = 0
    for item in feed:
        text = (item.get("title", "") + " " + item.get("summary", "")).lower()
        for keyword, weight in keywords.items():
            if keyword in text:
                total += weight
                hits += 1

    if hits == 0:
        return 0.0
    return float(np.clip(total / hits, -1, 1))


def av_news_ticker(ticker: str, is_crypto: bool = False) -> str:
    """
    Uebersetzt einen Ticker in die Schreibweise, die der Alpha-Vantage-
    Endpunkt NEWS_SENTIMENT erwartet. Aktien bleiben unveraendert, Krypto
    bekommt das Praefix "CRYPTO:" (also "BTC" -> "CRYPTO:BTC").

    Ohne dieses Praefix loest Alpha Vantage das Kuerzel als AKTIENTICKER auf.
    Fuer die Krypto-Watchlist hiess das konkret: LTC -> LTC Properties Inc
    (Pflegeimmobilien-REIT), LINK -> Interlink Electronics, waehrend AVAX (kein
    Aktienticker) bei 0.0 blieb. Die Sentiment- und Event-Scores der Krypto-
    Symbole stammten damit aus News zu voellig unbeteiligten Unternehmen.
    Zusaetzlich vergleicht compute_sentiment_score() gegen dasselbe Kuerzel,
    und im Feed steht bei Krypto ebenfalls "CRYPTO:BTC" - beide Seiten muessen
    also dieselbe Schreibweise verwenden.
    """
    if is_crypto and not ticker.startswith("CRYPTO:"):
        return f"CRYPTO:{ticker}"
    return ticker


def get_news_scores(ticker: str, alphavantage_key: str, benzinga_key: str,
                     cache: dict, cache_seconds: int = 30 * 60,
                     event_keywords: dict = None,
                     budget_file: str = None, max_per_day: int = None,
                     is_crypto: bool = False) -> tuple:
    """
    Gibt (sentiment_score, event_score) zurueck. Nutzt das uebergebene
    cache-Dict (vom Aufrufer verwaltet, z.B. ein Modul-globales {} pro Bot),
    um Alpha-Vantage-Anfragen nicht bei jedem Zyklus zu wiederholen.

    Benzinga wird UNABHAENGIG von Alpha Vantage abgefragt - es unterliegt
    keinem gemeinsamen Tagesbudget mit Alpha Vantage, kann also auch dann noch
    News liefern, wenn das AV-Tagesbudget bereits erschoepft ist. Ist AV
    ausgefallen/budget-blockiert, aber Benzinga liefert Daten, wird der
    Event-Score trotzdem aus den Benzinga-News berechnet (Keyword-Matching
    braucht keinen AV-Sentiment-Wert); nur der Sentiment-Score (der einen
    fertigen AV-Wert braucht) faellt in dem Fall auf den alten Cache-Wert
    zurueck, statt faelschlich auf 0.0 gesetzt zu werden.

    cache-Format: {ticker: {"sentiment": float, "event": float, "timestamp": datetime}}
    Als Cache-Schluessel dient die Alpha-Vantage-Schreibweise (bei Krypto also
    "CRYPTO:BTC"), damit Krypto- und gleichnamige Aktien-Eintraege sich nicht
    gegenseitig ueberschreiben.
    """
    now = datetime.now()
    av_ticker = av_news_ticker(ticker, is_crypto)
    cached = cache.get(av_ticker)
    if cached and (now - cached["timestamp"]).total_seconds() < cache_seconds:
        return cached["sentiment"], cached["event"]

    av_feed = fetch_alphavantage_news(av_ticker, alphavantage_key,
                                       budget_file=budget_file, max_per_day=max_per_day)
    # Benzinga ist ein Aktien-News-Dienst und wuerde bei "BTC"/"LTC"/"LINK"
    # dieselben falschen Aktientreffer liefern -> fuer Krypto ueberspringen.
    benzinga_feed = [] if is_crypto else fetch_benzinga_news(ticker, benzinga_key)

    if av_feed is None:
        if not benzinga_feed:
            # Beide Quellen liefern nichts Neues - alten Cache-Wert behalten
            # statt faelschlich neutrale 0.0-Werte zu berechnen/cachen.
            log.info(f"[{ticker}] AV fehlgeschlagen und Benzinga leer -> alter Cache-Wert bleibt bestehen.")
            if cached:
                return cached["sentiment"], cached["event"]
            return 0.0, 0.0
        # AV ausgefallen, aber Benzinga hat News geliefert: Event-Score daraus
        # berechnen (neue Info!), Sentiment-Score braucht den fertigen
        # AV-Wert und bleibt daher beim alten Cache-Wert (bzw. 0.0, falls es
        # noch nie einen gab).
        log.info(f"[{ticker}] AV fehlgeschlagen, Benzinga-Fallback aktiv ({len(benzinga_feed)} News) -> Event-Score neu berechnet.")
        sentiment = cached["sentiment"] if cached else 0.0
        event = compute_event_score(benzinga_feed, event_keywords)
        cache[av_ticker] = {"sentiment": sentiment, "event": event, "timestamp": now}
        return sentiment, event

    # Der Vergleichs-Ticker muss derselbe sein, der auch abgefragt wurde:
    # im Feed steht bei Krypto "CRYPTO:BTC", nicht "BTC".
    sentiment = compute_sentiment_score(av_feed, av_ticker)
    event = compute_event_score(av_feed + benzinga_feed, event_keywords)

    cache[av_ticker] = {"sentiment": sentiment, "event": event, "timestamp": now}
    return sentiment, event


# ============================================================
# 4. INSIDER-/CONGRESS-SIGNAL
# ============================================================

def fetch_insider_transactions(ticker: str, api_key: str,
                                budget_file: str = None, max_per_day: int = None):
    """Holt Insider-Trades (Alpha Vantage INSIDER_TRANSACTIONS). None = Anfrage fehlgeschlagen."""
    params = {"function": "INSIDER_TRANSACTIONS", "symbol": ticker, "apikey": api_key}
    data = _alphavantage_get(params, budget_file=budget_file, max_per_day=max_per_day)
    if data is None:
        return None
    return data.get("data", [])


def fetch_congress_trades(ticker: str, api_key: str,
                           budget_file: str = None, max_per_day: int = None):
    """Holt Trades von US-Kongressabgeordneten (Alpha Vantage CONGRESS_TRADES). None = Anfrage fehlgeschlagen."""
    params = {"function": "CONGRESS_TRADES", "symbol": ticker, "apikey": api_key}
    data = _alphavantage_get(params, budget_file=budget_file, max_per_day=max_per_day)
    if data is None:
        return None
    return data.get("data", [])


def _compute_buy_sell_ratio_score(transactions: list, buy_field: str = "acquisition_or_disposal",
                                   buy_value: str = "A", sell_value: str = "D",
                                   window_days: int = 90) -> float:
    """
    Gemeinsame Hilfsfunktion fuer Insider- und Congress-Trades: zaehlt Kaeufe (A)
    vs. Verkaeufe (D) innerhalb der letzten window_days Tage und bildet daraus
    ein Signal zwischen -1 (nur Verkaeufe) und +1 (nur Kaeufe). 0.0 bei fehlenden
    oder zu wenigen Daten.
    """
    if not transactions:
        return 0.0

    cutoff = datetime.now() - timedelta(days=window_days)
    buys, sells = 0, 0
    for tx in transactions:
        date_str = tx.get("transaction_date") or tx.get("date", "")
        try:
            tx_date = datetime.strptime(date_str, "%Y-%m-%d")
        except ValueError:
            continue
        if tx_date < cutoff:
            continue
        action = tx.get(buy_field, "")
        if action == buy_value:
            buys += 1
        elif action == sell_value:
            sells += 1

    total = buys + sells
    if total == 0:
        return 0.0
    return float(np.clip((buys - sells) / total, -1, 1))


def get_insider_congress_score(ticker: str, api_key: str, cache: dict,
                                cache_seconds: int = INSIDER_CACHE_SECONDS,
                                window_days: int = 90,
                                budget_file: str = None, max_per_day: int = None) -> float:
    """
    Kombiniertes Insider-/Congress-Signal (Durchschnitt beider Teil-Scores).
    Nutzt ein vom Aufrufer verwaltetes cache-Dict wie get_news_scores().
    """
    now = datetime.now()
    cached = cache.get(ticker)
    if cached and (now - cached["timestamp"]).total_seconds() < cache_seconds:
        return cached["score"]

    insider_tx = fetch_insider_transactions(ticker, api_key, budget_file=budget_file, max_per_day=max_per_day)
    congress_tx = fetch_congress_trades(ticker, api_key, budget_file=budget_file, max_per_day=max_per_day)

    if insider_tx is None and congress_tx is None:
        # Beide Anfragen fehlgeschlagen (Budget/Rate-Limit/Fehler) - alten
        # Cache-Wert behalten statt faelschlich einen neutralen 0.0-Score
        # zu berechnen/cachen.
        if cached:
            return cached["score"]
        return 0.0
    insider_tx = insider_tx or []
    congress_tx = congress_tx or []

    # Nur Kaeufe zaehlen (Variante B, 03.12.2026):
    # Alpha Vantage liefert die SEC-Form-4-Codes. P = Kauf an der Boerse mit
    # eigenem Geld, S = Verkauf, A/M/F/G = Gehaltsaktien, Umwandlung, Steuer,
    # Schenkung. Frueher zaehlte "A" als Kauf und Verkaeufe wurden unter "D"
    # gesucht, das es nicht gibt - daher stand Insider bei allen Aktien auf 1.0.
    # Planmaessige Verkaeufe sagen wenig aus, also werden sie ignoriert:
    # ein echter Kauf ergibt +1, sonst 0. sell_value=None zaehlt keine Verkaeufe.
    insider_score = _compute_buy_sell_ratio_score(
        insider_tx, buy_value="P", sell_value=None, window_days=window_days,
    )
    congress_score = _compute_buy_sell_ratio_score(
        congress_tx, buy_field="transaction_type", buy_value="Purchase",
        sell_value=None, window_days=window_days,
    )

    score = float(np.clip((insider_score + congress_score) / 2, -1, 1))
    cache[ticker] = {"score": score, "timestamp": now}
    return score


# ============================================================
# 5. ANALYSTEN-SIGNAL (EPS-Schaetzungsrevision)
# ============================================================

def fetch_earnings_estimates(ticker: str, api_key: str,
                              budget_file: str = None, max_per_day: int = None):
    """Holt Analysten-EPS-Schaetzungen (Alpha Vantage EARNINGS_ESTIMATES). None = Anfrage fehlgeschlagen."""
    params = {"function": "EARNINGS_ESTIMATES", "symbol": ticker, "apikey": api_key}
    return _alphavantage_get(params, budget_file=budget_file, max_per_day=max_per_day)


def get_analyst_score(ticker: str, api_key: str, cache: dict,
                       cache_seconds: int = ANALYST_CACHE_SECONDS,
                       budget_file: str = None, max_per_day: int = None) -> float:
    """
    Signal aus der Richtung der juengsten EPS-Schaetzungsrevision:
    positiv, wenn Analysten ihre Schaetzung fuer das naechste Quartal zuletzt
    angehoben haben, negativ bei Kuerzung. 0.0 bei fehlenden Daten.
    Nutzt ein vom Aufrufer verwaltetes cache-Dict wie get_news_scores().
    """
    now = datetime.now()
    cached = cache.get(ticker)
    if cached and (now - cached["timestamp"]).total_seconds() < cache_seconds:
        return cached["score"]

    data = fetch_earnings_estimates(ticker, api_key, budget_file=budget_file, max_per_day=max_per_day)
    if data is None:
        # Anfrage fehlgeschlagen (Budget/Rate-Limit/Fehler) - alten Cache-Wert
        # behalten statt faelschlich einen neutralen 0.0-Score zu cachen.
        if cached:
            return cached["score"]
        return 0.0
    estimates = data.get("estimates", []) if isinstance(data, dict) else []

    score = 0.0
    if estimates:
        try:
            # Alpha Vantage liefert Jahres- und Quartalsschaetzungen gemischt,
            # neueste zuerst. Gebraucht wird das naechste noch offene Quartal.
            # Feldnamen laut echter API-Antwort: eps_estimate_average(_7_days_ago).
            heute = now.strftime("%Y-%m-%d")
            quartale = [e for e in estimates
                        if "quarter" in str(e.get("horizon", "")).lower()
                        and str(e.get("date", "")) >= heute]
            if quartale:
                naechstes = min(quartale, key=lambda e: e["date"])
                current_est = float(naechstes.get("eps_estimate_average") or 0)
                est_7d_ago = float(naechstes.get("eps_estimate_average_7_days_ago") or 0)
                if est_7d_ago != 0:
                    diff_pct = (current_est - est_7d_ago) / abs(est_7d_ago)
                    score = float(np.clip(diff_pct * 5, -1, 1))
        except (ValueError, TypeError, KeyError):
            score = 0.0

    cache[ticker] = {"score": score, "timestamp": now}
    return score


# ============================================================
# 6. MAKRO-SIGNAL (wirkt auf ALLE Symbole gleich, kein Ticker noetig)
# ============================================================

def fetch_macro_series(function: str, api_key: str, interval: str = "monthly",
                        budget_file: str = None, max_per_day: int = None) -> list:
    """Generischer Abruf fuer Alpha-Vantage-Makro-Endpoints (CPI, UNEMPLOYMENT, ...)."""
    params = {"function": function, "apikey": api_key}
    if function in ("CPI", "FEDERAL_FUNDS_RATE"):
        params["interval"] = interval
    data = _alphavantage_get(params, budget_file=budget_file, max_per_day=max_per_day)
    return data.get("data", []) if data else []


def get_macro_score(api_key: str, cache: dict,
                     cache_seconds: int = MACRO_CACHE_SECONDS,
                     budget_file: str = None, max_per_day: int = None) -> float:
    """
    Ueberlagerungs-Signal aus Fed Funds Rate, CPI und Arbeitslosenquote:
    steigende Zinsen/Inflation/Arbeitslosigkeit wirken negativ auf das
    Gesamt-Signal, fallende positiv. Ein Ticker wird NICHT benoetigt - das
    Ergebnis gilt gleichermassen fuer alle beobachteten Symbole.
    cache-Format: {"score": float, "timestamp": datetime} (kein Ticker-Key).

    Wichtig: wenn ALLE drei Teil-Abfragen fehlschlagen (Budget erschoepft,
    Rate-Limit, Netzwerkfehler), wird der bestehende cache-Wert NICHT durch
    eine falsche neutrale 0.0 ueberschrieben und der Timestamp NICHT erneuert -
    sonst wuerde ein einzelner Fehlschlag den Score fuer eine volle
    cache_seconds-Periode faelschlich auf "neutral" einfrieren.
    """
    now = datetime.now()
    if cache.get("timestamp") and (now - cache["timestamp"]).total_seconds() < cache_seconds:
        return cache.get("score", 0.0)

    def trend_score(series: list, value_field: str = "value", invert: bool = True) -> float:
        if len(series) < 2:
            return 0.0
        try:
            latest = float(series[0][value_field])
            previous = float(series[1][value_field])
        except (ValueError, KeyError, IndexError):
            return 0.0
        if previous == 0:
            return 0.0
        change_pct = (latest - previous) / abs(previous)
        raw = np.clip(change_pct * 20, -1, 1)
        return float(-raw if invert else raw)

    fed_rate = fetch_macro_series("FEDERAL_FUNDS_RATE", api_key, budget_file=budget_file, max_per_day=max_per_day)
    cpi = fetch_macro_series("CPI", api_key, budget_file=budget_file, max_per_day=max_per_day)
    unemployment = fetch_macro_series("UNEMPLOYMENT", api_key, budget_file=budget_file, max_per_day=max_per_day)

    if not fed_rate and not cpi and not unemployment:
        log.warning("Makro-Daten aktuell nicht verfuegbar (Budget/Rate-Limit/Fehler) - alter Cache-Wert bleibt bestehen.")
        return cache.get("score", 0.0)

    # Nur Teilserien mitteln, die tatsaechlich Daten geliefert haben. Die
    # bisherige Zeile "valid_scores = [s for s in (...)]" filterte nichts:
    # fehlgeschlagene Serien gingen als 0.0 in den Mittelwert ein und
    # verwaesserten ihn (z.B. Fed-Score -1.0 bei zwei fehlenden Serien ->
    # -0.33 statt -1.0), obwohl der Variablenname etwas anderes andeutet.
    valid_scores = []
    for series in (fed_rate, cpi, unemployment):
        if series:
            valid_scores.append(trend_score(series))

    score = float(np.clip(np.mean(valid_scores), -1, 1)) if valid_scores else 0.0

    cache["score"] = score
    cache["timestamp"] = now
    return score


# ============================================================
# 7. EARNINGS-KALENDER (Positionsgroesse VOR Earnings reduzieren)
# ============================================================

def fetch_earnings_calendar(api_key: str, horizon: str = "3month",
                             budget_file: str = None, max_per_day: int = None) -> list:
    """
    Holt die kommenden Earnings-Termine (Alpha Vantage EARNINGS_CALENDAR, CSV-Format).
    Gibt eine Liste von Dicts mit mind. "symbol" und "reportDate" zurueck.
    Nutzt (im Gegensatz zu den JSON-Endpoints) nicht _alphavantage_get(), da
    diese Antwort CSV statt JSON ist - respektiert das Tages-Budget aber genauso.
    """
    if not _budget_allows_request(budget_file, max_per_day):
        return []
    _throttle()
    params = {"function": "EARNINGS_CALENDAR", "horizon": horizon, "apikey": api_key}
    try:
        resp = requests.get(ALPHAVANTAGE_URL, params=params, timeout=15)
        resp.raise_for_status()
        lines = resp.text.strip().splitlines()
        if len(lines) < 2:
            return []
        header = lines[0].split(",")
        rows = []
        for line in lines[1:]:
            values = line.split(",")
            if len(values) == len(header):
                rows.append(dict(zip(header, values)))
        return rows
    except Exception as e:
        log.error(f"Fehler beim Abrufen des Earnings-Kalenders: {e}")
        return []


def get_days_until_earnings(ticker: str, api_key: str, cache: dict,
                             cache_seconds: int = EARNINGS_CACHE_SECONDS,
                             budget_file: str = None, max_per_day: int = None) -> int:
    """
    Gibt die Anzahl Tage bis zum naechsten Earnings-Termin fuer ticker zurueck,
    oder -1, wenn kein Termin in den naechsten 3 Monaten gefunden wurde.
    Der komplette Kalender wird nur einmal pro cache_seconds abgerufen und
    fuer ALLE Ticker gemeinsam genutzt (ein API-Call statt einem pro Symbol).
    cache-Format: {"rows": list, "timestamp": datetime}.
    """
    now = datetime.now()
    if not (cache.get("timestamp") and
            (now - cache["timestamp"]).total_seconds() < cache_seconds):
        rows = fetch_earnings_calendar(api_key, budget_file=budget_file, max_per_day=max_per_day)
        if rows or not cache.get("rows"):
            # Nur ueberschreiben, wenn wir etwas bekommen haben, oder noch nie
            # etwas hatten - ein Budget-/Rate-Limit-Fehlschlag soll eine
            # vorhandene Kalender-Liste nicht durch eine leere ersetzen.
            cache["rows"] = rows
            cache["timestamp"] = now

    for row in cache.get("rows", []):
        if row.get("symbol", "").upper() == ticker.upper():
            try:
                report_date = datetime.strptime(row["reportDate"], "%Y-%m-%d")
                return max(0, (report_date - now).days)
            except (ValueError, KeyError):
                continue
    return -1


def get_earnings_position_factor(ticker: str, api_key: str, cache: dict,
                                  days_threshold: int = 3,
                                  reduced_factor: float = 0.3,
                                  budget_file: str = None, max_per_day: int = None) -> float:
    """
    Liefert einen Multiplikator fuer die Positionsgroesse: 1.0 normal,
    reduced_factor (Default 0.3 = 30%), wenn Earnings in <= days_threshold
    Tagen anstehen. So einbinden: qty = normal_qty * get_earnings_position_factor(...)
    """
    days = get_days_until_earnings(ticker, api_key, cache, budget_file=budget_file, max_per_day=max_per_day)
    if 0 <= days <= days_threshold:
        return reduced_factor
    return 1.0

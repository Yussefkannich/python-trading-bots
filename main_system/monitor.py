"""
monitor.py
----------
Separates Streamlit-Dashboard, das NUR die von trader.py geschriebene
bot_status.json ausliest und anzeigt. Kein eigener API-Zugriff (weder
Alpaca noch Alpha Vantage) -> laeuft komplett unabhaengig vom Worker
und kann beliebig oft neu geladen/geschlossen werden, ohne den Bot
zu beeinflussen.

Start (im selben Ordner, in dem trader.py laeuft und bot_status.json
erzeugt):
    streamlit run monitor.py

--------------------------------------------------------------------------
AENDERUNGEN GEGENUEBER DER VORVERSION
--------------------------------------------------------------------------
1) FEHLENDE SIGNALE (Anzeige unvollstaendig)
   trader.py schreibt seit dem Ausbau auch insider_score, analyst_score,
   macro_score und days_to_earnings in bot_status.json - das Dashboard
   zeigte davon nichts. Die Haelfte der Signale, die eine Entscheidung
   ausloesen, war unsichtbar. Jetzt eigene Spalten plus Detailkarten.

2) GEWICHTE WURDEN VERFAELSCHT (echter Fehler)
   Die Sidebar kannte nur SMA/Sentiment/Event und normalisierte diese drei
   auf Summe 1.0. trader.py rechnet aber mit FUENF Gewichten (zusaetzlich
   Insider und Analyst) und normalisiert die ebenfalls auf 1.0. Fuer die
   beiden fehlenden Schluessel setzte es seine Defaults ein - Summe also
   1.0 + 0.15 + 0.20 = 1.35, danach erneut normalisiert. Aus einem
   eingestellten SMA-Gewicht von 0.50 wurden so tatsaechlich 0.37. Die
   Slider zeigten Werte an, mit denen der Bot nie gerechnet hat.
   Jetzt schreibt die Sidebar alle sechs Schluessel und normalisiert nach
   derselben Regel wie trader.py (fuenf Gewichte auf 1.0, Makro separat).

3) CONFIG WURDE IM SEKUNDENTAKT UEBERSCHRIEBEN (echter Fehler)
   save_weights() lief bei JEDEM Rerun, also alle 15 Sekunden - auch wenn
   niemand einen Slider angefasst hatte. Damit wurde bot_config.json
   dauerhaft neu geschrieben und ein von aussen (oder von einem anderen
   Modul) gesetzter Wert sofort wieder ueberbuegelt. Jetzt wird nur noch
   gespeichert, wenn sich tatsaechlich etwas geaendert hat.

4) SCHWARZER BILDSCHIRM IM BROWSER
   Die Endlosschleife aus time.sleep() + st.rerun() am Dateiende blockiert
   den Streamlit-Server-Thread zwischen den Durchlaeufen. Jetzt uebernimmt
   st.fragment(run_every=...) die Aktualisierung - nur der Statusbereich
   wird neu gezeichnet, die Sidebar bleibt bedienbar.
"""

import json
import os
from datetime import datetime

import streamlit as st
import pandas as pd

# Alle Status-/Config-Dateien liegen IMMER im selben Ordner wie dieses
# Skript selbst - unabhaengig davon, aus welchem Arbeitsverzeichnis
# "streamlit run monitor.py" gestartet wird.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATUS_FILE = os.path.join(BASE_DIR, "bot_status.json")
CONFIG_FILE = os.path.join(BASE_DIR, "bot_config.json")
AUTO_REFRESH_SECONDS = 15

# Muessen mit den DEFAULT_WEIGHT_*-Konstanten in trader.py uebereinstimmen.
DEFAULT_WEIGHTS = {
    "weight_sma": 0.30,
    "weight_sentiment": 0.20,
    "weight_event": 0.15,
    "weight_insider": 0.15,
    "weight_analyst": 0.20,
    "weight_macro": 0.15,   # separate Ueberlagerung, NICHT Teil der Normalisierung
}

# Die fuenf Gewichte, die trader.py gemeinsam auf Summe 1.0 normalisiert.
NORMALIZED_KEYS = ["weight_sma", "weight_sentiment", "weight_event",
                   "weight_insider", "weight_analyst"]

st.set_page_config(page_title="Trading Bot – Live-Status", page_icon="📡", layout="wide")
st.title("📡 Trading Bot – Live-Status")


# ============================================================
# GEWICHTE - Sidebar, schreibt bot_config.json
# ============================================================

def load_weights() -> dict:
    """Laedt die gespeicherten Gewichte aus bot_config.json, mit Defaults als Fallback."""
    weights = dict(DEFAULT_WEIGHTS)
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r") as f:
                cfg = json.load(f)
            for key in weights:
                if key in cfg:
                    weights[key] = float(cfg[key])
        except Exception:
            pass
    return weights


def save_weights(weights: dict):
    """
    Schreibt alle sechs Gewichte nach bot_config.json, damit trader.py sie im
    naechsten Zyklus liest. Gibt (True, None) oder (False, <Fehlertext>) zurueck.
    """
    try:
        payload = dict(weights)
        payload["updated_at"] = datetime.now().isoformat()
        tmp_file = CONFIG_FILE + ".tmp"
        with open(tmp_file, "w") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp_file, CONFIG_FILE)
        return True, None
    except Exception as e:
        return False, str(e)


st.sidebar.title("⚖️ Signal-Gewichtung")
st.sidebar.caption(
    "Steuert, wie stark die einzelnen Signale in trader.py gewichtet werden. "
    "Wird in bot_config.json gespeichert und im naechsten 5-Minuten-Zyklus "
    "uebernommen."
)

_loaded = load_weights()

slider_values = {
    "weight_sma": st.sidebar.slider("Gewicht SMA", 0.0, 1.0, _loaded["weight_sma"], step=0.05),
    "weight_sentiment": st.sidebar.slider("Gewicht Sentiment", 0.0, 1.0, _loaded["weight_sentiment"], step=0.05),
    "weight_event": st.sidebar.slider("Gewicht Event", 0.0, 1.0, _loaded["weight_event"], step=0.05),
    "weight_insider": st.sidebar.slider("Gewicht Insider/Congress", 0.0, 1.0, _loaded["weight_insider"], step=0.05),
    "weight_analyst": st.sidebar.slider("Gewicht Analyst", 0.0, 1.0, _loaded["weight_analyst"], step=0.05),
}

st.sidebar.markdown("---")
st.sidebar.caption(
    "Makro wirkt in trader.py als **Ueberlagerung** auf alle Symbole gleich "
    "und wird NICHT mit den fuenf Signalen oben normalisiert - der Wert gilt "
    "so, wie er hier steht."
)
slider_values["weight_macro"] = st.sidebar.slider(
    "Gewicht Makro (Ueberlagerung)", 0.0, 1.0, _loaded["weight_macro"], step=0.05
)

# --- Normalisierung exakt wie in trader.py.load_weights() -------------------
# Dort werden die FUENF Gewichte gemeinsam auf Summe 1.0 skaliert, damit
# BUY_THRESHOLD/SELL_THRESHOLD immer auf derselben Score-Skala (-1..+1)
# greifen. Makro bleibt unveraendert.
_sum = sum(slider_values[k] for k in NORMALIZED_KEYS)

normalized = dict(slider_values)
if _sum > 0:
    for k in NORMALIZED_KEYS:
        normalized[k] = slider_values[k] / _sum
else:
    for k in NORMALIZED_KEYS:
        normalized[k] = DEFAULT_WEIGHTS[k]
    st.sidebar.warning("Alle fuenf Gewichte auf 0 -> Standard-Gewichte werden gespeichert.")

if abs(_sum - 1.0) > 0.01 and _sum > 0:
    st.sidebar.info(
        f"Slider-Summe: {_sum:.2f} -> wird auf 1.0 normalisiert. Gespeichert wird "
        + ", ".join(f"{k.replace('weight_', '')}={normalized[k]:.2f}" for k in NORMALIZED_KEYS)
    )

# Nur schreiben, wenn sich wirklich etwas geaendert hat. Vorher lief das bei
# jedem Rerun (alle 15s) und hat bot_config.json dauerhaft ueberschrieben.
_changed = any(
    abs(normalized[k] - _loaded.get(k, DEFAULT_WEIGHTS[k])) > 1e-9
    for k in DEFAULT_WEIGHTS
)

if _changed:
    _ok, _err = save_weights(normalized)
    if _ok:
        st.sidebar.success("✅ Gespeichert – trader.py uebernimmt die Werte im naechsten Zyklus.")
    else:
        st.sidebar.error(f"⚠️ Gewichte konnten nicht gespeichert werden: {_err}")
else:
    st.sidebar.caption("Unveraendert – bot_config.json wurde nicht angefasst.")

st.sidebar.caption(f"Config-Datei: `{CONFIG_FILE}`")

st.caption(f"Lese Statusdatei: `{os.path.abspath(STATUS_FILE)}`")


# ============================================================
# ANZEIGE
# ============================================================

MARKET_LABELS = {
    "us_crypto": "🇺🇸 US-Aktien & Krypto (Alpaca)",
    "xetra": "🇩🇪 Xetra (Interactive Brokers)",
}

# Spalten der Uebersichtstabelle: Anzeigename -> (Schluessel in bot_status.json, Default)
SIGNAL_COLUMNS = [
    ("SMA", "sma_signal", 0.0),
    ("Sentiment", "sentiment_score", 0.0),
    ("Event", "event_score", 0.0),
    ("Insider", "insider_score", 0.0),
    ("Analyst", "analyst_score", 0.0),
    ("Makro", "macro_score", 0.0),
]


def highlight_decision(val):
    if val in ("buy", "cover_short"):
        return "background-color: #d4f4dd; color: #1a7a34; font-weight: bold;"
    if val in ("sell", "short"):
        return "background-color: #fbdada; color: #a3231f; font-weight: bold;"
    if val in ("stop_loss_sell", "stop_loss_cover"):
        # Stop-Loss ist keine normale Entscheidung, sondern eine Notbremse -
        # deshalb deutlich abgesetzt von buy/sell.
        return "background-color: #f8d7da; color: #721c24; font-weight: bold; border: 1px solid #721c24;"
    if val == "watch":
        return "background-color: #fff3cd; color: #8a6400; font-weight: bold;"
    return ""


def format_earnings(days) -> str:
    """days_to_earnings: -1 = kein Termin bekannt (u.a. immer bei Krypto)."""
    try:
        days = int(days)
    except (TypeError, ValueError):
        return "–"
    if days < 0:
        return "–"
    if days == 0:
        return "heute ⚠️"
    if days <= 3:
        # trader.py reduziert die Positionsgroesse in diesem Fenster auf 30%.
        return f"{days} T ⚠️"
    return f"{days} T"


def render_table_and_cards(section_rows: list):
    display_rows = [{k: v for k, v in r.items() if k != "_discovered"} for r in section_rows]
    df = pd.DataFrame(display_rows).sort_values("Symbol").reset_index(drop=True)

    st.dataframe(
        df.style.map(highlight_decision, subset=["Entscheidung"]),
        width="stretch",
        hide_index=True,
    )

    st.subheader("Details pro Symbol")
    cols = st.columns(len(display_rows)) if display_rows else []
    for col, row in zip(cols, display_rows):
        with col:
            st.metric(label=row["Symbol"], value=f"{row['Kurs']:.2f}")
            st.write(f"**Score:** {row['Score']:.2f}")
            st.write(
                f"SMA: {row['SMA']:.2f} | Sentiment: {row['Sentiment']:.2f} | "
                f"Event: {row['Event']:.2f}"
            )
            st.write(
                f"Insider: {row['Insider']:.2f} | Analyst: {row['Analyst']:.2f} | "
                f"Makro: {row['Makro']:.2f}"
            )
            st.write(f"Earnings in: {row['Earnings']}")
            st.write(f"Entscheidung: **{row['Entscheidung'].upper()}**")


def render_market(section_data: dict):
    """Zeigt Uebersichtstabelle + Detailkarten fuer einen Marktbereich."""
    last_update = section_data.get("last_update")
    symbols = section_data.get("symbols", {})

    if last_update:
        try:
            last_dt = datetime.fromisoformat(last_update)
            seconds_ago = (datetime.now() - last_dt).total_seconds()
            st.caption(
                f"Letztes Update: {last_dt.strftime('%Y-%m-%d %H:%M:%S')} "
                f"({int(seconds_ago)}s her)"
            )
            if seconds_ago > 15 * 60:
                st.error("⚠️ Letztes Update liegt mehr als 15 Minuten zurueck – laeuft der Worker noch?")
        except Exception:
            st.caption(f"Letztes Update: {last_update}")

    account = section_data.get("account")
    if account:
        currency = account.get("currency", "")
        if "equity" in account:
            c1, c2, c3 = st.columns(3)
            c1.metric("Kontostand (Equity)", f"{account['equity']:.2f} {currency}")
            c2.metric(
                "Tages-P&L",
                f"{account['day_pnl']:.2f} {currency}",
                delta=f"{account['day_pnl_pct']:.2f} %",
            )
            c3.metric("Cash", f"{account['cash']:.2f} {currency}")
        elif "net_liquidation" in account:
            c1, c2, c3 = st.columns(3)
            c1.metric("Kontostand (NetLiq)", f"{account['net_liquidation']:.2f} {currency}")
            c2.metric("Unrealisiertes P&L", f"{account['unrealized_pnl']:.2f} {currency}")
            c3.metric("Realisiertes P&L", f"{account['realized_pnl']:.2f} {currency}")
    else:
        st.caption("ℹ️ Noch keine Konto-P&L-Daten vom Worker erhalten.")

    if not symbols:
        st.info("Noch keine Symbole in diesem Bereich enthalten (evtl. Markt gerade geschlossen).")
        return

    rows = []
    for symbol, info in symbols.items():
        row = {
            "Symbol": symbol,
            "Kurs": info.get("price", 0.0),
        }
        for label, key, default in SIGNAL_COLUMNS:
            row[label] = info.get(key, default)
        row["Earnings"] = format_earnings(info.get("days_to_earnings", -1))
        row["Score"] = info.get("total_score", 0.0)
        row["Entscheidung"] = info.get("decision", "-")
        row["Zeitstempel"] = info.get("timestamp", "-")
        row["_discovered"] = str(info.get("source", "")).endswith("_discovered")
        rows.append(row)

    discovered_rows = [r for r in rows if r["_discovered"]]
    watchlist_rows = [r for r in rows if not r["_discovered"]]

    if discovered_rows:
        st.markdown("#### 📋 Feste Watchlist")
        render_table_and_cards(watchlist_rows)

        st.markdown("#### 🔎 Selbststaendig entdeckt (Marktscan)")
        st.caption(
            "Aktien ausserhalb der festen Watchlist, die der Bot ueber den IBKR "
            "Market Scanner gefunden hat. **watch** = Signal vorhanden, aber noch "
            "unter der (hoeheren) Kauf-Schwelle fuer neue Aktien – reiner "
            "Vorschlag, kein Kauf."
        )
        render_table_and_cards(discovered_rows)
    else:
        render_table_and_cards(watchlist_rows)


@st.fragment(run_every=AUTO_REFRESH_SECONDS)
def render_status():
    """
    Liest bot_status.json neu und zeichnet den Statusbereich.

    Als Fragment: Streamlit aktualisiert nur diesen Teil im Takt von
    run_every, statt das ganze Skript in einer time.sleep()/st.rerun()-
    Schleife neu auszufuehren. Die Sidebar bleibt dadurch waehrend der
    Aktualisierung bedienbar.
    """
    if not os.path.exists(STATUS_FILE):
        st.warning(
            "Noch keine Statusdatei (bot_status.json) gefunden.\n\n"
            "Pruefe:\n"
            "1. Laeuft trader.py bereits in einem anderen Terminal?\n"
            "2. Ist mindestens ein Zyklus (5 Minuten) durchgelaufen?\n"
            "3. Startest du monitor.py aus dem GLEICHEN Ordner wie trader.py?"
        )
        return

    try:
        with open(STATUS_FILE, "r") as f:
            data = json.load(f)
    except Exception as e:
        # Kann bei einem exakt gleichzeitigen Schreibvorgang passieren -
        # beim naechsten Durchlauf in 15s ist die Datei wieder vollstaendig.
        st.warning(f"Statusdatei gerade nicht lesbar ({e}) – naechster Versuch in {AUTO_REFRESH_SECONDS}s.")
        return

    available_markets = [key for key in MARKET_LABELS if key in data]
    if not available_markets:
        st.info(
            "Statusdatei vorhanden, aber noch kein bekannter Marktbereich "
            "(us_crypto/xetra) enthalten. Laeuft mindestens einer der beiden Worker?"
        )
        return

    if len(available_markets) == 1:
        only_key = available_markets[0]
        st.subheader(MARKET_LABELS[only_key])
        render_market(data[only_key])
    else:
        tabs = st.tabs([MARKET_LABELS[key] for key in available_markets])
        for tab, key in zip(tabs, available_markets):
            with tab:
                render_market(data[key])

    st.caption(
        f"Statusbereich aktualisiert sich alle {AUTO_REFRESH_SECONDS} Sekunden. "
        f"Zuletzt gezeichnet: {datetime.now().strftime('%H:%M:%S')}"
    )


render_status()

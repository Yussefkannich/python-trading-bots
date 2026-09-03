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
"""

import json
import os
import time
from datetime import datetime

import streamlit as st
import pandas as pd

# Alle Status-/Config-Dateien liegen IMMER im selben Ordner wie dieses
# Skript selbst - unabhaengig davon, aus welchem Arbeitsverzeichnis
# "streamlit run monitor.py" gestartet wird. Vorher wurden rein relative
# Pfade genutzt, die je nach Start-Ordner auf unterschiedliche Dateien
# zeigen konnten - vermutlich die Ursache fuer "Gewichte konnten nicht
# gespeichert werden" (trader.py/ib_worker.py nutzen jetzt denselben Fix).
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATUS_FILE = os.path.join(BASE_DIR, "bot_status.json")
CONFIG_FILE = os.path.join(BASE_DIR, "bot_config.json")
AUTO_REFRESH_SECONDS = 15

DEFAULT_WEIGHT_SMA = 0.5
DEFAULT_WEIGHT_SENTIMENT = 0.3
DEFAULT_WEIGHT_EVENT = 0.2

st.set_page_config(page_title="Trading Bot – Live-Status", page_icon="📡", layout="wide")
st.title("📡 Trading Bot – Live-Status")


# ============================================================
# GEWICHTE (SMA/Sentiment/Event) - Sidebar, schreibt bot_config.json
# ============================================================

def load_weights():
    """Laedt die aktuell gespeicherten Gewichte aus bot_config.json (falls vorhanden)."""
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r") as f:
                cfg = json.load(f)
            return (
                float(cfg.get("weight_sma", DEFAULT_WEIGHT_SMA)),
                float(cfg.get("weight_sentiment", DEFAULT_WEIGHT_SENTIMENT)),
                float(cfg.get("weight_event", DEFAULT_WEIGHT_EVENT)),
            )
        except Exception:
            pass
    return DEFAULT_WEIGHT_SMA, DEFAULT_WEIGHT_SENTIMENT, DEFAULT_WEIGHT_EVENT


def save_weights(w_sma, w_sentiment, w_event):
    """Schreibt die Gewichte in bot_config.json, damit trader.py sie im naechsten Zyklus liest.
    Gibt bei Erfolg (True, None) zurueck, sonst (False, <Fehlertext>) - damit der Grund
    in der Sidebar sichtbar ist, statt nur "konnte nicht gespeichert werden" ohne Details."""
    try:
        tmp_file = CONFIG_FILE + ".tmp"
        with open(tmp_file, "w") as f:
            json.dump(
                {
                    "weight_sma": w_sma,
                    "weight_sentiment": w_sentiment,
                    "weight_event": w_event,
                    "updated_at": datetime.now().isoformat(),
                },
                f,
                indent=2,
            )
        os.replace(tmp_file, CONFIG_FILE)
        return True, None
    except Exception as e:
        return False, str(e)


st.sidebar.title("⚖️ Signal-Gewichtung")
st.sidebar.caption(
    "Steuert, wie stark SMA, Sentiment und Event-Score in trader.py "
    "gewichtet werden. Wird live in bot_config.json gespeichert und "
    "im naechsten 5-Minuten-Zyklus von trader.py uebernommen."
)

_loaded_sma, _loaded_sentiment, _loaded_event = load_weights()

weight_sma = st.sidebar.slider("Gewicht SMA", 0.0, 1.0, _loaded_sma, step=0.05)
weight_sentiment = st.sidebar.slider("Gewicht Sentiment", 0.0, 1.0, _loaded_sentiment, step=0.05)
weight_event = st.sidebar.slider("Gewicht Event", 0.0, 1.0, _loaded_event, step=0.05)

_weight_sum = weight_sma + weight_sentiment + weight_event

# Normalisierung: die Slider-Werte werden vor dem Speichern auf Summe 1.0
# skaliert, damit BUY_THRESHOLD/SELL_THRESHOLD in trader.py unabhaengig von
# den Slider-Einstellungen immer auf derselben Score-Skala (-1..+1) greifen.
if _weight_sum > 0:
    norm_sma = weight_sma / _weight_sum
    norm_sentiment = weight_sentiment / _weight_sum
    norm_event = weight_event / _weight_sum
else:
    # Alle Slider auf 0 -> Fallback auf die Standard-Gewichte, sonst wuerde
    # durch 0 geteilt bzw. der Bot faellt komplett auf neutrale Scores zurueck.
    norm_sma, norm_sentiment, norm_event = DEFAULT_WEIGHT_SMA, DEFAULT_WEIGHT_SENTIMENT, DEFAULT_WEIGHT_EVENT
    st.sidebar.warning("Alle Gewichte auf 0 -> Standard-Gewichte werden stattdessen gespeichert.")

if abs(_weight_sum - 1.0) > 0.01:
    st.sidebar.info(
        f"Slider-Summe: {_weight_sum:.2f} -> wird automatisch normalisiert und als "
        f"SMA={norm_sma:.2f}, Sentiment={norm_sentiment:.2f}, Event={norm_event:.2f} "
        "(Summe 1.0) gespeichert."
    )

_saved_ok, _save_error = save_weights(norm_sma, norm_sentiment, norm_event)
if _saved_ok:
    st.sidebar.caption("✅ Gespeichert – trader.py übernimmt die normalisierten Werte im nächsten Zyklus.")
else:
    st.sidebar.caption(f"⚠️ Gewichte konnten nicht gespeichert werden: {_save_error}")
st.sidebar.caption(f"Config-Datei: `{CONFIG_FILE}`")

status_path = os.path.abspath(STATUS_FILE)
st.caption(f"Lese Statusdatei: `{status_path}`")

if not os.path.exists(STATUS_FILE):
    st.warning(
        "Noch keine Statusdatei (bot_status.json) gefunden.\n\n"
        "Pruefe:\n"
        "1. Laeuft trader.py bereits in einem anderen Terminal?\n"
        "2. Ist mindestens ein Zyklus (5 Minuten) durchgelaufen?\n"
        "3. Startest du monitor.py aus dem GLEICHEN Ordner wie trader.py?"
    )
    st.stop()

try:
    with open(STATUS_FILE, "r") as f:
        data = json.load(f)
except Exception as e:
    st.error(f"Fehler beim Lesen von {STATUS_FILE}: {e}")
    st.stop()

# --- Struktur: {"us_crypto": {last_update, symbols}, "xetra": {last_update, symbols}} ---
MARKET_LABELS = {
    "us_crypto": "🇺🇸 US-Aktien & Krypto (Alpaca)",
    "xetra": "🇩🇪 Xetra (Interactive Brokers)",
}

# Nur Bereiche anzeigen, die trader.py bzw. ib_worker.py tatsaechlich schon geschrieben haben.
available_markets = [key for key in MARKET_LABELS if key in data]

if not available_markets:
    st.info(
        "Statusdatei vorhanden, aber noch kein bekannter Marktbereich "
        "(us_crypto/xetra) enthalten. Laeuft mindestens einer der beiden Worker?"
    )
    st.stop()


def render_market(section_data: dict):
    """Zeigt Uebersichtstabelle + Detailkarten fuer einen Marktbereich (us_crypto ODER xetra)."""
    last_update = section_data.get("last_update")
    symbols = section_data.get("symbols", {})

    if last_update:
        try:
            last_dt = datetime.fromisoformat(last_update)
            seconds_ago = (datetime.now() - last_dt).total_seconds()
            st.caption(f"Letztes Update: {last_dt.strftime('%Y-%m-%d %H:%M:%S')} "
                       f"({int(seconds_ago)}s her)")
            if seconds_ago > 15 * 60:
                st.error("⚠️ Letztes Update liegt mehr als 15 Minuten zurueck – laeuft der Worker noch?")
        except Exception:
            st.caption(f"Letztes Update: {last_update}")

    # --- Konto-P&L (falls vom Worker mitgeliefert) --------------------------
    account = section_data.get("account")
    if account:
        currency = account.get("currency", "")
        if "equity" in account:
            # Alpaca (us_crypto): equity, cash, day_pnl, day_pnl_pct
            c1, c2, c3 = st.columns(3)
            c1.metric("Kontostand (Equity)", f"{account['equity']:.2f} {currency}")
            c2.metric(
                "Tages-P&L",
                f"{account['day_pnl']:.2f} {currency}",
                delta=f"{account['day_pnl_pct']:.2f} %",
            )
            c3.metric("Cash", f"{account['cash']:.2f} {currency}")
        elif "net_liquidation" in account:
            # IBKR (xetra): net_liquidation, unrealized_pnl, realized_pnl
            c1, c2, c3 = st.columns(3)
            c1.metric("Kontostand (NetLiq)", f"{account['net_liquidation']:.2f} {currency}")
            c2.metric("Unrealisiertes P&L", f"{account['unrealized_pnl']:.2f} {currency}")
            c3.metric("Realisiertes P&L", f"{account['realized_pnl']:.2f} {currency}")
    else:
        st.caption("ℹ️ Noch keine Konto-P&L-Daten vom Worker erhalten (evtl. alte trader.py/ib_worker.py-Version).")

    if not symbols:
        st.info("Noch keine Symbole in diesem Bereich enthalten (evtl. Markt gerade geschlossen).")
        return

    # --- Rohdaten in Zeilen umwandeln, inkl. Kennzeichnung fest vs. entdeckt ---
    rows = []
    for symbol, info in symbols.items():
        source = info.get("source", "")
        rows.append({
            "Symbol": symbol,
            "Kurs": info.get("price", 0.0),
            "SMA": info.get("sma_signal", 0.0),
            "Sentiment": info.get("sentiment_score", 0.0),
            "Event": info.get("event_score", 0.0),
            "Score": info.get("total_score", 0.0),
            "Entscheidung": info.get("decision", "-"),
            "Zeitstempel": info.get("timestamp", "-"),
            "_discovered": source.endswith("_discovered"),
        })

    def highlight_decision(val):
        if val in ("buy", "cover_short"):
            return "background-color: #d4f4dd; color: #1a7a34; font-weight: bold;"
        elif val in ("sell", "short"):
            return "background-color: #fbdada; color: #a3231f; font-weight: bold;"
        elif val == "watch":
            return "background-color: #fff3cd; color: #8a6400; font-weight: bold;"
        return ""

    def render_table_and_cards(section_rows: list):
        """Zeigt Uebersichtstabelle + Detailkarten fuer eine Liste von Zeilen."""
        display_rows = [{k: v for k, v in r.items() if k != "_discovered"} for r in section_rows]
        df = pd.DataFrame(display_rows).sort_values("Symbol").reset_index(drop=True)

        st.dataframe(
            df.style.map(highlight_decision, subset=["Entscheidung"]),
            width='stretch',
            hide_index=True,
        )

        st.subheader("Details pro Symbol")
        cols = st.columns(len(display_rows)) if display_rows else []
        for col, row in zip(cols, display_rows):
            with col:
                st.metric(label=row["Symbol"], value=f"{row['Kurs']:.2f}")
                st.write(f"**Score:** {row['Score']:.2f}")
                st.write(f"SMA: {row['SMA']:.2f} | Sentiment: {row['Sentiment']:.2f} | Event: {row['Event']:.2f}")
                st.write(f"Entscheidung: **{row['Entscheidung'].upper()}**")

    discovered_rows = [r for r in rows if r["_discovered"]]
    watchlist_rows = [r for r in rows if not r["_discovered"]]

    if discovered_rows:
        # Es gibt selbststaendig vom Marktscan entdeckte Aktien -> feste
        # Watchlist und Entdeckungen getrennt anzeigen.
        st.markdown("#### 📋 Feste Watchlist")
        render_table_and_cards(watchlist_rows)

        st.markdown("#### 🔎 Selbststaendig entdeckt (Marktscan)")
        st.caption(
            "Aktien außerhalb der festen Watchlist, die der Bot über den IBKR "
            "Market Scanner gefunden hat. **watch** = Signal vorhanden, aber "
            "noch unter der (höheren) Kauf-Schwelle für neue Aktien – reiner "
            "Vorschlag, kein Kauf."
        )
        render_table_and_cards(discovered_rows)
    else:
        render_table_and_cards(watchlist_rows)


if len(available_markets) == 1:
    # Nur ein Worker laeuft bisher -> keine Tabs noetig, direkt anzeigen.
    only_key = available_markets[0]
    st.subheader(MARKET_LABELS[only_key])
    render_market(data[only_key])
else:
    tabs = st.tabs([MARKET_LABELS[key] for key in available_markets])
    for tab, key in zip(tabs, available_markets):
        with tab:
            render_market(data[key])

# --- Auto-Refresh -----------------------------------------------------
st.caption(f"Seite aktualisiert sich automatisch alle {AUTO_REFRESH_SECONDS} Sekunden.")
time.sleep(AUTO_REFRESH_SECONDS)
st.rerun()

"""
kraken_proxy_backtest.py

Proxy-Backtest fuer den Fast Trader - schneller Zwischenschritt.

WICHTIG - was dieses Skript NICHT tut:
Es testet NICHT die echte Orderbuch-Imbalance-Strategie aus
kraken_fast_trader.py. Historische Orderbuch-Tiefendaten sind ueber die
kostenlose Kraken-API nicht verfuegbar - nur historische Kerzendaten (OHLC).

Was dieses Skript stattdessen tut:
Es testet ein aehnliches, aber eigenstaendiges Kurzfrist-Signal auf
1-Minuten-Kerzen: Mean-Reversion nach kurzfristigen Ausreissern
(Bollinger-artig: Kurs weit vom kurzfristigen gleitenden Durchschnitt
entfernt -> Wette auf Rueckkehr zum Mittel). Das ist eine grobe Analogie
zur Idee hinter Orderbuch-Imbalance (Wette auf kurzfristige Uebertreibung),
aber eben nicht dasselbe Signal.

AENDERUNG (03.09.): Ausstiege werden jetzt innerhalb der Kerze geprueft
(high/low), nicht nur auf dem Schlusskurs. Vorher konnte ein Stop-Loss, der
mitten in der Stunde ausgeloest haette, unbemerkt bleiben, wenn sich der Kurs
bis zum Kerzenende erholte - der Backtest fiel dadurch systematisch zu
optimistisch aus gegenueber dem Live-Bot, der jeden Tick sieht. Werden
Stop-Loss und Take-Profit in derselben Kerze beruehrt, wird der Stop-Loss
angenommen. Ergebnisse vor dieser Aenderung sind mit spaeteren NICHT
vergleichbar.

Ergebnis-Interpretation:
- Wenn dieses Proxy-Signal deutlich UNTER 50% Win-Rate liegt (wie beim
  SMA-Signal im Prediction-Bot-Projekt), ist das ein Hinweis, dass
  Kurzfrist-Scalping auf BTC/EUR generell schwierig sein koennte -
  ersetzt aber keinen echten Test der Imbalance-Strategie.
- Ist es klar UEBER 50%, heisst das nur "diese Idee auf Kerzenbasis hatte
  historisch einen Vorteil", nicht dass der echte Fast Trader funktioniert.

Benoetigt Netzwerkzugriff auf Kraken (api.kraken.com) - lokal ausfuehren,
nicht in der Sandbox.
"""

import sys
import time

import requests
import statistics

# --------------------------------------------------------------------------
# Konfiguration
# --------------------------------------------------------------------------

PAIR = "XBTEUR"          # Kraken REST-Symbol fuer BTC/EUR
INTERVAL_MIN = 60         # 1-Stunden-Kerzen - Kraken liefert ~720 Kerzen pro Aufruf unabhaengig
                           # vom Intervall, bei 1h deckt das ~30 Tage ab. ACHTUNG: das ist kein
                           # Scalping-Zeithorizont mehr, sondern eher kurzfristiges Swing-Trading -
                           # bewusste Abwaegung fuer schnell mehr Datenmenge statt Wochen zu warten
LOOKBACK_HOURS = 24 * 30  # ~30 Tage zurueck (Kraken liefert je nach Intervall begrenzt viele Kerzen)

MA_WINDOW = 20            # gleitender Durchschnitt ueber 20 Kerzen (=20 Stunden bei 1h-Kerzen)
DEVIATION_THRESHOLD = 0.0060   # 0.60% Abweichung vom MA -> Signal

TAKE_PROFIT_PCT = 0.0150  # 1.50% - deutlich groesser, damit der Brutto-Vorteil pro Trade die Gebuehr klar uebersteigt
STOP_LOSS_PCT = 0.0060
MAX_HOLD_MINUTES = 1440    # 24 Stunden Wanduhrzeit - auf Stundenkerzen braucht ein 0.8%-Move mehr Zeit

# A/B-Schalter fuer die Aenderung vom 03.09.
# True  = Ausstiege werden innerhalb der Kerze geprueft (high/low). Entspricht
#         dem Live-Bot, der jeden Tick sieht.
# False = altes Verhalten: Ausstiege nur auf dem Schlusskurs.
# "python kraken_proxy_backtest.py --compare" laesst beide Varianten
# nacheinander auf DENSELBEN Kerzen laufen (ein einziger API-Aufruf) und
# stellt sie gegenueber - damit ist der Effekt der Aenderung isoliert.
INTRA_CANDLE_EXITS = True

TAKER_FEE_PCT = 0.0026    # Kraken Taker-Fee pro Order (~0.26%, unteres Volumen-Tier)
ROUND_TRIP_FEE_PCT = TAKER_FEE_PCT * 2   # Kauf + Verkauf = zwei Orders pro Trade


# --------------------------------------------------------------------------
# Daten laden
# --------------------------------------------------------------------------

def fetch_klines(pair: str, interval_min: int):
    url = "https://api.kraken.com/0/public/OHLC"
    params = {"pair": pair, "interval": interval_min}
    resp = requests.get(url, params=params, timeout=15)
    resp.raise_for_status()
    payload = resp.json()

    if payload.get("error"):
        raise RuntimeError(f"Kraken API Fehler: {payload['error']}")

    result = payload["result"]
    # Der Ergebnis-Key ist der interne Kraken-Paarname, nicht unbedingt PAIR selbst
    key = [k for k in result.keys() if k != "last"][0]
    raw = result[key]

    candles = []
    for row in raw:
        candles.append({
            "time": int(row[0]),
            "open": float(row[1]),
            "high": float(row[2]),
            "low": float(row[3]),
            "close": float(row[4]),
        })
    return candles


STRATEGY = "momentum"     # "mean_reversion" oder "momentum" - steuert welches Signal unten benutzt wird
MOMENTUM_LOOKBACK = 6      # Rueckblick in Kerzen (=6 Stunden bei 1h-Kerzen) fuer die Trendmessung
MOMENTUM_THRESHOLD = 0.0120   # 1.20% Bewegung ueber den Lookback-Zeitraum -> Signal (angehoben von 0.60%,
                                # damit nur bei staerkeren, eindeutigeren Trends gehandelt wird statt bei jedem kleinen Ausbruch)


# --------------------------------------------------------------------------
# Signal
# --------------------------------------------------------------------------

def compute_signal_mean_reversion(closes_window):
    if len(closes_window) < MA_WINDOW:
        return None
    ma = statistics.fmean(closes_window[-MA_WINDOW:])
    last = closes_window[-1]
    deviation = (last - ma) / ma

    # Mean-Reversion: stark ueber MA -> SHORT (Wette auf Rueckkehr nach unten)
    #                 stark unter MA -> LONG (Wette auf Rueckkehr nach oben)
    if deviation >= DEVIATION_THRESHOLD:
        return "short"
    if deviation <= -DEVIATION_THRESHOLD:
        return "long"
    return None


def compute_signal_momentum(closes_window):
    if len(closes_window) < MOMENTUM_LOOKBACK + 1:
        return None
    past = closes_window[-(MOMENTUM_LOOKBACK + 1)]
    last = closes_window[-1]
    change = (last - past) / past

    # Momentum/Trendfolge: starker Anstieg -> LONG (Wette auf Fortsetzung nach oben)
    #                       starker Rueckgang -> SHORT (Wette auf Fortsetzung nach unten)
    # bewusst das Gegenteil der Mean-Reversion-Richtung
    if change >= MOMENTUM_THRESHOLD:
        return "long"
    if change <= -MOMENTUM_THRESHOLD:
        return "short"
    return None


def compute_signal(closes_window):
    if STRATEGY == "momentum":
        return compute_signal_momentum(closes_window)
    return compute_signal_mean_reversion(closes_window)


# --------------------------------------------------------------------------
# Backtest-Loop
# --------------------------------------------------------------------------

def run_backtest(candles, intra_candle_exits=None):
    if intra_candle_exits is None:
        intra_candle_exits = INTRA_CANDLE_EXITS

    closes = [c["close"] for c in candles]

    trades = []
    position = None  # dict: side, entry_price, entry_index

    for i in range(len(candles)):
        price = candles[i]["close"]

        # offene Position pruefen
        if position:
            candle = candles[i]
            entry = position["entry_price"]

            # Innerhalb der Kerze pruefen, nicht nur auf dem Schlusskurs.
            # Der Live-Bot sieht jeden Tick und reagiert sofort; wer hier nur
            # close vergleicht, uebersieht jeden Docht, der den Stop-Loss
            # durchschlaegt und sich bis zum Kerzenende wieder erholt.
            if position["side"] == "long":
                close_pct = (candle["close"] - entry) / entry
                open_pct = (candle["open"] - entry) / entry
                adverse_pct = (candle["low"] - entry) / entry     # schlechtester Punkt
                favorable_pct = (candle["high"] - entry) / entry  # bester Punkt
            else:
                close_pct = (entry - candle["close"]) / entry
                open_pct = (entry - candle["open"]) / entry
                adverse_pct = (entry - candle["high"]) / entry
                favorable_pct = (entry - candle["low"]) / entry

            if not intra_candle_exits:
                # Altes Verhalten: die Kerze wird auf einen einzigen Punkt
                # reduziert, ihren Schlusskurs. Dochte sind unsichtbar.
                adverse_pct = favorable_pct = close_pct

            held_candles = i - position["entry_index"]
            held_minutes = held_candles * INTERVAL_MIN

            exit_reason = None
            move_pct = None

            # Reihenfolge bewusst Stop-Loss VOR Take-Profit: einer Kerze ist
            # nicht anzusehen, ob zuerst das Hoch oder das Tief erreicht wurde.
            # Werden beide Marken in derselben Kerze beruehrt, wird der
            # Stop-Loss angenommen - die pessimistische Auslegung. Die
            # umgekehrte Annahme wuerde das Ergebnis schoenrechnen.
            if adverse_pct <= -STOP_LOSS_PCT:
                exit_reason = "stop_loss"
                # Bei Intra-Kerzen-Pruefung wird exakt auf der Marke bedient;
                # ohne sie bleibt nur der Schlusskurs als Ausstiegspreis.
                # Eroeffnungsluecke: liegt die Kerze schon bei Eroeffnung
                # jenseits der Marke, wird dort bedient, nicht auf der Marke.
                move_pct = min(-STOP_LOSS_PCT, open_pct) if intra_candle_exits else close_pct
            elif favorable_pct >= TAKE_PROFIT_PCT:
                exit_reason = "take_profit"
                move_pct = max(TAKE_PROFIT_PCT, open_pct) if intra_candle_exits else close_pct
            elif held_minutes >= MAX_HOLD_MINUTES:
                exit_reason = "max_hold_timeout"
                move_pct = close_pct

            if exit_reason:
                # Fuer move_pct == close_pct ergibt das exakt candle["close"].
                if position["side"] == "long":
                    exit_price = entry * (1 + move_pct)
                else:
                    exit_price = entry * (1 - move_pct)

                trades.append({
                    "side": position["side"],
                    "entry_price": entry,
                    "exit_price": exit_price,
                    "pnl_pct": move_pct,
                    "pnl_pct_net": move_pct - ROUND_TRIP_FEE_PCT,
                    "reason": exit_reason,
                    "held_minutes": held_minutes,
                })
                position = None
            continue  # solange Position offen ist, kein neues Signal pruefen

        # kein offene Position -> Signal pruefen
        signal = compute_signal(closes[:i + 1])
        if signal:
            position = {"side": signal, "entry_price": price, "entry_index": i}

    return trades


# --------------------------------------------------------------------------
# Auswertung
# --------------------------------------------------------------------------

def summarize(trades, titel=None):
    if not trades:
        print("Keine Trades ausgeloest - Threshold/MA_WINDOW ggf. anpassen.")
        return None

    wins = [t for t in trades if t["pnl_pct"] > 0]
    losses = [t for t in trades if t["pnl_pct"] <= 0]
    win_rate = len(wins) / len(trades) * 100
    total_pnl_pct = sum(t["pnl_pct"] for t in trades)
    avg_pnl_pct = total_pnl_pct / len(trades)

    wins_net = [t for t in trades if t["pnl_pct_net"] > 0]
    losses_net = [t for t in trades if t["pnl_pct_net"] <= 0]
    win_rate_net = len(wins_net) / len(trades) * 100
    total_pnl_pct_net = sum(t["pnl_pct_net"] for t in trades)
    avg_pnl_pct_net = total_pnl_pct_net / len(trades)

    reasons = {}
    for t in trades:
        reasons[t["reason"]] = reasons.get(t["reason"], 0) + 1

    print("=" * 60)
    if titel:
        print(titel)
    else:
        print(f"Proxy-Backtest Ergebnis (Strategie: {STRATEGY}, {INTERVAL_MIN}-Min-Kerzen)")
    print("=" * 60)
    print(f"Anzahl Trades:        {len(trades)}")
    print()
    print("--- BRUTTO (ohne Gebuehren) ---")
    print(f"Win-Rate:              {win_rate:.1f}%  ({len(wins)} Gewinne / {len(losses)} Verluste)")
    print(f"Summe P&L:             {total_pnl_pct * 100:+.2f}%")
    print(f"Durchschnitt/Trade:    {avg_pnl_pct * 100:+.4f}%")
    print()
    print(f"--- NETTO (nach Gebuehren, {ROUND_TRIP_FEE_PCT * 100:.2f}% Round-Trip pro Trade) ---")
    print(f"Win-Rate:              {win_rate_net:.1f}%  ({len(wins_net)} Gewinne / {len(losses_net)} Verluste)")
    print(f"Summe P&L:             {total_pnl_pct_net * 100:+.2f}%")
    print(f"Durchschnitt/Trade:    {avg_pnl_pct_net * 100:+.4f}%")
    print()
    print(f"Exit-Gruende:          {reasons}")
    print()
    print("Hinweis: Netto-Werte beruecksichtigen nur die Kraken-Taker-Gebuehr, "
          "noch keine Slippage. Das reale Ergebnis waere tendenziell nochmal "
          "etwas schlechter als der Netto-Wert hier.")

    return {
        "trades": len(trades),
        "win_rate": win_rate,
        "total_pnl_pct": total_pnl_pct,
        "total_pnl_pct_net": total_pnl_pct_net,
        "reasons": reasons,
    }


def vergleich(candles):
    """
    Laesst beide Ausstiegs-Varianten auf DENSELBEN Kerzen laufen.
    Nur so ist der Effekt der Aenderung isoliert - ein spaeterer Lauf traefe
    auf ein anderes 30-Tage-Fenster und vermischte beide Effekte.
    """
    alt = summarize(
        run_backtest(candles, intra_candle_exits=False),
        titel=f"A: ALT - Ausstieg nur auf dem Schlusskurs ({INTERVAL_MIN}-Min-Kerzen, {STRATEGY})",
    )
    print()
    neu = summarize(
        run_backtest(candles, intra_candle_exits=True),
        titel=f"B: NEU - Ausstieg innerhalb der Kerze via high/low ({INTERVAL_MIN}-Min-Kerzen, {STRATEGY})",
    )

    if not alt or not neu:
        return

    print()
    print("=" * 60)
    print("UNTERSCHIED (B minus A) - selbe Kerzen, nur die Ausstiegspruefung geaendert")
    print("=" * 60)
    print(f"Trades:                {alt['trades']:>8}  ->  {neu['trades']:>8}")
    print(f"Win-Rate brutto:       {alt['win_rate']:>7.1f}%  ->  {neu['win_rate']:>7.1f}%")
    print(f"Summe P&L brutto:      {alt['total_pnl_pct'] * 100:>+7.2f}%  ->  {neu['total_pnl_pct'] * 100:>+7.2f}%")
    print(f"Summe P&L netto:       {alt['total_pnl_pct_net'] * 100:>+7.2f}%  ->  {neu['total_pnl_pct_net'] * 100:>+7.2f}%")
    print()
    print(f"Exit-Gruende alt:      {alt['reasons']}")
    print(f"Exit-Gruende neu:      {neu['reasons']}")
    print()
    diff = (neu["total_pnl_pct_net"] - alt["total_pnl_pct_net"]) * 100
    print(
        f"Die Intra-Kerzen-Pruefung kostet {abs(diff):.2f} Prozentpunkte netto."
        if diff < 0 else
        f"Die Intra-Kerzen-Pruefung bringt {diff:.2f} Prozentpunkte netto - "
        "unerwartet, bitte pruefen."
    )
    print(
        "Diese Differenz war im alten Lauf unsichtbar: es sind Dochte, die den "
        "Stop-Loss durchschlagen und sich bis zum Kerzenende wieder erholen. "
        "Der Live-Bot sieht jeden Tick und wird dort ausgestoppt."
    )


if __name__ == "__main__":
    print(f"Lade historische {INTERVAL_MIN}-Minuten-Kerzen fuer {PAIR}...")
    candles = fetch_klines(PAIR, INTERVAL_MIN)
    print(f"{len(candles)} Kerzen geladen (Kraken liefert nur ein begrenztes Fenster pro Aufruf, "
          f"typischerweise die letzten ~{len(candles) * INTERVAL_MIN / 60:.0f}h bei {INTERVAL_MIN}-Min-Aufloesung).")
    print()

    if "--compare" in sys.argv:
        vergleich(candles)
    else:
        summarize(run_backtest(candles))

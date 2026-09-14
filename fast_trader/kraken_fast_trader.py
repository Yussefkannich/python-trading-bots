"""
kraken_fast_trader.py

Fast Trader fuer Kraken - Momentum-Strategie (umgestellt von Orderbuch-Imbalance).

Was das Skript macht:
- Verbindet sich per WebSocket mit der Kraken Live-API (v2) und abonniert
  das Orderbuch (book channel) fuer ein Handelspaar (Standard: BTC/EUR),
  um daraus laufend den Mid-Price zu berechnen.
- Merkt sich den Preisverlauf der letzten Stunden (gesampelt alle 60s) und
  berechnet daraus ein Momentum-Signal: hat sich der Preis ueber die letzten
  MOMENTUM_LOOKBACK_HOURS Stunden deutlich (>= MOMENTUM_THRESHOLD) bewegt,
  wird auf Fortsetzung dieser Bewegung gewettet (Trendfolge).
- Simuliert (Paper/Dry-Run) Trades: Take-Profit und Stop-Loss, wird bei
  jedem Tick geprueft.
- Fuehrt AUSDRUECKLICH KEINE echten Orders aus.

WICHTIG - Overfitting-Warnung:
Die Parameter (Threshold 1.2%, TP 1.5%, SL 0.6%) wurden im Backtest direkt
auf Basis der Ergebnisse desselben 30-Tage-Datensatzes gewaehlt, den sie
dann wieder "erfolgreich" getestet haben. Dieser Live-Lauf mit fest
eingefrorenen Parametern ist der Out-of-Sample-Test. Parameter bewusst NICHT
weiter nachjustieren, solange dieser Test laeuft.

--------------------------------------------------------------------------
AENDERUNGEN GEGENUEBER DER VORVERSION (Fehleranalyse der Logs vom 31.08.-03.09.)
--------------------------------------------------------------------------
1) ABSTURZ BEI RECONNECT (Hauptursache fuer "Bot ist offline")
   Der Lauf vom 03.09. endete um 11:48:47 mit einer unbehandelten
   websockets.exceptions.InvalidStatus (HTTP 503 von Kraken). Der alte
   except-Block fing nur ConnectionClosed/OSError/TimeoutError ab - ein
   fehlgeschlagener VERBINDUNGSAUFBAU fiel nicht darunter und hat den
   Prozess beendet. Jetzt: except Exception plus exponentieller Backoff.

2) PREIS-HISTORIE GING VERLOREN
   HISTORY_FILE und LOG_FILE waren relative Pfade, also abhaengig davon,
   aus welchem Ordner das Skript gestartet wurde. Im Log wechselten sich
   "365 Samples geladen" und "Keine gespeicherte Preis-Historie gefunden"
   ab. Jetzt: alle Pfade absolut, relativ zum Skript-Ort.
   Folge des alten Verhaltens: Am 03.09. startete der Bot mit leerer
   Historie um 05:27 und stuerzte um 11:48 ab - bei 6h Lookback gab es
   also nur ~20 Minuten, in denen ueberhaupt ein Signal moeglich war.
   Das war die Ursache fuer "der Bot gibt nur hold aus".

3) EINGEFRORENER MID-PRICE (42 von 65 Reconnects im Log)
   Kraken schickt Deltas relativ zu SEINEM Buch. Wird ein einziges Delta
   nicht korrekt angewendet, laeuft das lokale Buch dauerhaft auseinander,
   ohne dass es auffaellt - genau das Bild im Log (Updates kommen an,
   der Mid-Price steht still). Zwei Aenderungen dagegen:
   a) _truncate() nach jedem Snapshot/Update. Bei einem Fixed-Depth-Abo
      ist das Pflicht, sonst waechst das Dict unbegrenzt mit Leveln, die
      Kraken laengst nicht mehr fuehrt.
   b) Pruefsummen-Kontrolle (CRC32 ueber die Top-10-Level), die Kraken in
      jeder Book-Nachricht mitschickt. Damit wird eine Desynchronisation
      innerhalb EINER Nachricht erkannt statt nach 5 Minuten Stillstand -
      und man weiss sicher, dass es Desync war und kein ruhiger Markt.
   Die 300s-Stillstandspruefung bleibt als Sicherheitsnetz erhalten.

4) ZWEI PROZESSE GLEICHZEITIG
   Am 02.09. um 15:03:25 gingen zwei ENTER SHORT innerhalb einer
   Millisekunde zu unterschiedlichen Preisen raus - zwei parallel
   laufende Instanzen, die in dieselbe Logdatei schrieben.
   Jetzt: Dateisperre, ein zweiter Start bricht mit klarer Meldung ab.

5) POSITIONEN UND P&L UEBERLEBTEN KEINEN NEUSTART
   Am 01./02.09. stehen 4 ENTER ohne zugehoerigen EXIT im Log - die
   Positionen existierten nur im Arbeitsspeicher und waren nach dem
   naechsten Start weg, samt "kumuliert"-Zaehler.
   Jetzt: Position, P&L und Trade-Zaehler in STATE_FILE persistiert.

6) GEBUEHREN FEHLTEN IN DER P&L-RECHNUNG
   pnl = size_eur * move_pct war der BRUTTO-Wert. Genau daran ist der
   Backtest gescheitert (brutto +7.60%, netto -27.24%). Ein Papertest,
   der Brutto-Zahlen ausweist, misst das Falsche.
   Jetzt: Brutto und Netto (nach Round-Trip-Gebuehr) getrennt gefuehrt.

7) WIEDEREINSTIEG OHNE PAUSE (Abgleich mit dem Backtest)
   Exit und Entry lagen in derselben Nachricht: check_exit() schloss die
   Position, und maybe_enter() eroeffnete sie Millisekunden spaeter zum
   gleichen Preis neu. Der Backtest laesst dagegen mindestens eine ganze
   Kerze (60 Min) zwischen Ausstieg und naechstem Einstieg verstreichen.
   Damit war der Live-Lauf nicht mit dem Backtest vergleichbar, auf dem
   die eingefrorenen Parameter beruhen.
   Jetzt: REENTRY_COOLDOWN_SECONDS = 3600.

8) VERALTETER ANKERPUNKT NACH EINER UNTERBRECHUNG
   Der Lauf vom 03.09. endete um 23:09 ohne Fehlermeldung (Rechner aus oder
   im Ruhezustand). Beim Neustart am naechsten Morgen lagen zwar Samples
   vor, aber alle aelter als das gesuchte 6h-Fenster. price_at_lookback()
   nahm dann das juengste Sample VOR dem Loch und gab es als "Preis vor
   6 Stunden" aus - ein 10 Stunden alter Preis, ohne jede Warnung.
   Jetzt: Ist der Anker mehr als MAX_ANCHOR_STALENESS_SECONDS zu alt,
   gibt es kein Signal, und die Statuszeile nennt die Luecke.

9) DIAGNOSE-LOGGING
   Die Zeile "Historie muss sich erst 6h aufbauen" wurde nach JEDEM
   Reconnect neu geloggt, obwohl die Historie den Reconnect ueberlebt -
   das sah im Log nach einem Reset aus, der nie stattfand.
   Jetzt: echter Fuellstand beim Verbinden plus regelmaessiger Heartbeat
   mit Preis, Momentum, Signal und Position. Damit ist "warum hold?"
   kuenftig in einer Logzeile beantwortet.
"""

import asyncio
import json
import logging
import os
import sys
import time
import zlib
from collections import deque
from dataclasses import dataclass, field
from logging.handlers import RotatingFileHandler
from pathlib import Path

import websockets

# --------------------------------------------------------------------------
# Konfiguration
# --------------------------------------------------------------------------

PAIR = "BTC/EUR"                # Kraken v2 Symbol-Format
WS_URL = "wss://ws.kraken.com/v2"
BOOK_DEPTH = 10                 # Anzahl Preisstufen pro Seite, die wir abonnieren

SAMPLE_INTERVAL_SECONDS = 60         # wie oft wir den aktuellen Preis fuer die Momentum-Historie sampeln
MOMENTUM_LOOKBACK_HOURS = 6          # Rueckblick fuer die Trendmessung (identisch zum Backtest)
MOMENTUM_THRESHOLD = 0.0120          # 1.20% Bewegung ueber den Lookback-Zeitraum -> Signal

TAKE_PROFIT_PCT = 0.0150   # 1.50% - identisch zu den eingefrorenen Backtest-Parametern
STOP_LOSS_PCT = 0.0060     # 0.60%
MAX_HOLD_SECONDS = 24 * 3600      # 24 Stunden - identisch zum Backtest

# Kraken Taker-Fee pro Seite (Kauf ODER Verkauf). Round-Trip = das Doppelte.
# Vor einem Live-Einsatz auf kraken.com/fees gegen das eigene Volumen-Tier pruefen.
FEE_PCT_PER_SIDE = 0.0026

# Wartezeit nach einem Ausstieg, bevor wieder eingestiegen werden darf.
#
# Gegen kraken_proxy_backtest.py geprueft: dort schliesst eine Position auf
# Kerze i und der naechste Signal-Test findet erst auf Kerze i+1 statt
# ("continue" nach dem Exit). Bei 60-Minuten-Kerzen entspricht das einer
# Zwangspause von genau einer Stunde zwischen Ausstieg und naechstem Einstieg.
#
# Der Live-Bot pruefte Exit und Entry in derselben WebSocket-Nachricht und ist
# nach einem Stop-Loss im selben Moment zum selben Preis wieder eingestiegen.
# Weil der Lookback 6h betraegt, bleibt das Momentum-Signal nach dem Ausloesen
# noch lange bestehen - ein schlechtes Signal wurde so zu einer Kette von
# Stop-Losses, die es im Backtest nicht geben kann.
#
# 3600s = eine Backtest-Kerze. Dieser Wert gehoert zu den eingefrorenen
# Parametern: nur zusammen mit INTERVAL_MIN im Backtest aendern, sonst
# messen Live-Lauf und Backtest wieder verschiedene Strategien.
REENTRY_COOLDOWN_SECONDS = 3600

DRY_RUN = True   # Sicherheitsschalter - solange True werden NIE echte Orders gesendet
PAPER_TRADE_EUR = 50.0   # simulierte Positionsgroesse pro Trade

HEARTBEAT_INTERVAL_SECONDS = 900   # alle 15 Minuten eine Statuszeile ins Log

# Wie weit der Ankerpunkt fuer das Momentum hoechstens vom gesuchten Zeitpunkt
# (jetzt minus MOMENTUM_LOOKBACK_HOURS) abweichen darf.
#
# Im Normalbetrieb wird jede Minute ein Sample geschrieben, der Anker ist also
# hoechstens ~60s zu alt. Nach einer Unterbrechung - Rechner im Ruhezustand,
# Neustart, Prozess von aussen beendet - klafft in der Historie aber ein Loch.
# Ohne diese Pruefung nimmt price_at_lookback() dann einfach das juengste
# Sample VOR dem Loch und gibt es als "Preis vor 6 Stunden" aus, obwohl es
# beliebig viel aelter sein kann. Das Momentum waere damit stumm falsch, und
# der Bot koennte direkt nach dem Start auf eine Bewegung reagieren, die es so
# nie gab. Ist der Anker zu alt, liefert die Funktion lieber gar nichts - der
# Bot haelt dann still, bis die Historie wieder dicht ist.
MAX_ANCHOR_STALENESS_SECONDS = 15 * 60

# Alle Pfade absolut und relativ zum Skript-Ort - NICHT zum Arbeitsverzeichnis.
# Genau das war der Grund, warum die Preis-Historie mal gefunden wurde und mal nicht.
BASE_DIR = Path(__file__).resolve().parent
LOG_FILE = BASE_DIR / "kraken_fast_trader.log"
HISTORY_FILE = BASE_DIR / "kraken_price_history.json"
STATE_FILE = BASE_DIR / "kraken_fast_trader_state.json"
LOCK_FILE = BASE_DIR / "kraken_fast_trader.lock"

RECONNECT_BACKOFF_START = 5
RECONNECT_BACKOFF_MAX = 300

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        RotatingFileHandler(LOG_FILE, maxBytes=5_000_000, backupCount=5),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("fast_trader")


# --------------------------------------------------------------------------
# Einfach-Instanz-Sperre
# --------------------------------------------------------------------------

def acquire_single_instance_lock():
    """
    Verhindert, dass zwei Instanzen gleichzeitig laufen und sich gegenseitig
    die Historien-, Status- und Logdatei ueberschreiben.

    Rueckgabe:
      - Datei-Handle: Sperre gehalten (Handle muss offen bleiben!)
      - None:         Sperre auf dieser Plattform nicht verfuegbar (Windows)
      - False:        laeuft bereits
    """
    try:
        import fcntl
    except ImportError:
        log.warning(
            "Einfach-Instanz-Sperre auf dieser Plattform nicht verfuegbar - "
            "bitte selbst darauf achten, dass nur ein Prozess laeuft."
        )
        return None

    handle = open(LOCK_FILE, "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    handle.write(str(os.getpid()))
    handle.flush()
    return handle


# --------------------------------------------------------------------------
# Orderbuch-Zustand
# --------------------------------------------------------------------------

@dataclass
class OrderBook:
    bids: dict = field(default_factory=dict)   # price -> volume
    asks: dict = field(default_factory=dict)   # price -> volume

    def apply_snapshot(self, bids: list, asks: list) -> None:
        self.bids = {float(b["price"]): float(b["qty"]) for b in bids}
        self.asks = {float(a["price"]): float(a["qty"]) for a in asks}
        self._truncate()

    def apply_update(self, bids: list, asks: list) -> None:
        for b in bids:
            price = float(b["price"])
            qty = float(b["qty"])
            if qty == 0:
                self.bids.pop(price, None)
            else:
                self.bids[price] = qty
        for a in asks:
            price = float(a["price"])
            qty = float(a["qty"])
            if qty == 0:
                self.asks.pop(price, None)
            else:
                self.asks[price] = qty
        self._truncate()

    def _truncate(self) -> None:
        """
        Buch auf BOOK_DEPTH Stufen pro Seite begrenzen.

        Das ist bei einem Fixed-Depth-Abo Pflicht: Kraken sendet eine
        Loeschung (qty=0) nur fuer Level, die INNERHALB des Fensters
        verschwinden. Faellt ein Level unten aus den Top-N heraus, kommt
        keine Nachricht dazu - ohne Kuerzung waechst das Dict unbegrenzt
        mit Leveln, die Kraken laengst nicht mehr fuehrt. Ausserdem
        braucht die Pruefsumme unten exakt die Top-N-Level.
        """
        if len(self.bids) > BOOK_DEPTH:
            keep = sorted(self.bids, reverse=True)[:BOOK_DEPTH]
            self.bids = {p: self.bids[p] for p in keep}
        if len(self.asks) > BOOK_DEPTH:
            keep = sorted(self.asks)[:BOOK_DEPTH]
            self.asks = {p: self.asks[p] for p in keep}

    def best_bid(self):
        return max(self.bids) if self.bids else None

    def best_ask(self):
        return min(self.asks) if self.asks else None

    def mid_price(self):
        bb, ba = self.best_bid(), self.best_ask()
        if bb is None or ba is None:
            return None
        if bb >= ba:
            # Gekreuztes Buch = sicheres Zeichen fuer Desynchronisation.
            return None
        return (bb + ba) / 2.0

    def checksum(self, price_precision: int, qty_precision: int) -> int | None:
        """
        CRC32 nach Kraken-v2-Verfahren: erst die 10 besten Asks (aufsteigend),
        dann die 10 besten Bids (absteigend). Preis und Menge werden auf die
        Praezision des Handelspaars formatiert, danach werden Dezimalpunkt und
        fuehrende Nullen entfernt und alles aneinandergehaengt.
        """
        if len(self.bids) < BOOK_DEPTH or len(self.asks) < BOOK_DEPTH:
            return None

        def fmt(value: float, precision: int) -> str:
            s = f"{value:.{precision}f}".replace(".", "").lstrip("0")
            return s or "0"

        parts = []
        for p in sorted(self.asks)[:BOOK_DEPTH]:
            parts.append(fmt(p, price_precision) + fmt(self.asks[p], qty_precision))
        for p in sorted(self.bids, reverse=True)[:BOOK_DEPTH]:
            parts.append(fmt(p, price_precision) + fmt(self.bids[p], qty_precision))
        return zlib.crc32("".join(parts).encode())

    def imbalance(self, levels: int) -> float | None:
        """
        Verhaeltnis von Kauf- zu Verkaufsvolumen ueber die obersten N Stufen.
        Wird aktuell nicht fuer das Signal genutzt, bleibt aber nuetzlich
        falls spaeter wieder verglichen wird.
        """
        if not self.bids or not self.asks:
            return None
        top_bids = sorted(self.bids.items(), key=lambda x: -x[0])[:levels]
        top_asks = sorted(self.asks.items(), key=lambda x: x[0])[:levels]
        bid_vol = sum(q for _, q in top_bids)
        ask_vol = sum(q for _, q in top_asks)
        total = bid_vol + ask_vol
        if total == 0:
            return None
        return (bid_vol - ask_vol) / total


# --------------------------------------------------------------------------
# Preis-Historie fuer das Momentum-Signal
# --------------------------------------------------------------------------

class PriceHistory:
    """
    Speichert (Zeitstempel, Preis)-Samples in festen Abstaenden.
    Wird gebraucht, um "Preis vor MOMENTUM_LOOKBACK_HOURS Stunden"
    nachzuschlagen - das Orderbuch kennt nur den aktuellen Zustand.

    Wird auf Platte gespeichert, damit ein Neustart nicht wieder bei
    0 Stunden Historie anfaengt.
    """

    def __init__(self):
        # Etwas Reserve, damit das aelteste Sample sicher aelter als der
        # Lookback ist, auch wenn einzelne Samples ausfallen.
        max_samples = int((MOMENTUM_LOOKBACK_HOURS * 3600) / SAMPLE_INTERVAL_SECONDS) + 60
        self.samples: deque[tuple[float, float]] = deque(maxlen=max_samples)
        self._last_sample_time = 0.0
        self.anchor_stale_by = 0.0
        self._load()

    def _load(self):
        try:
            with open(HISTORY_FILE, "r") as f:
                raw = json.load(f)
            for ts, price in raw:
                self.samples.append((float(ts), float(price)))
            if self.samples:
                self._last_sample_time = self.samples[-1][0]
                log.info(
                    "Preis-Historie geladen: %d Samples (%s)",
                    len(self.samples), self.coverage_text()
                )
        except FileNotFoundError:
            log.info("Keine gespeicherte Preis-Historie gefunden (%s), starte leer.", HISTORY_FILE)
        except (json.JSONDecodeError, ValueError) as e:
            log.warning(f"Preis-Historie-Datei beschaedigt ({e}), starte leer.")

    def _save(self):
        try:
            tmp = HISTORY_FILE.with_suffix(".tmp")
            with open(tmp, "w") as f:
                json.dump(list(self.samples), f)
            os.replace(tmp, HISTORY_FILE)
        except OSError as e:
            log.warning(f"Konnte Preis-Historie nicht speichern: {e}")

    def coverage_hours(self) -> float:
        if not self.samples:
            return 0.0
        return (time.time() - self.samples[0][0]) / 3600

    def coverage_text(self) -> str:
        h = self.coverage_hours()
        if self.anchor_stale_by > 0:
            # Zeitlich reicht die Historie zwar zurueck, aber im Fenster klafft
            # ein Loch - z.B. nach einem Neustart oder Ruhezustand.
            luecke_h = self.anchor_stale_by / 3600
            neueste_h = (time.time() - self.samples[-1][0]) / 3600 if self.samples else 0.0
            return (f"Luecke in der Historie: naechster Ankerpunkt ist {luecke_h:.1f}h "
                    f"zu alt, juengstes Sample vor {neueste_h:.1f}h - kein Signal, "
                    f"bis das Fenster wieder dicht ist")
        if h >= MOMENTUM_LOOKBACK_HOURS:
            return f"aeltestes vor {h:.1f}h - Lookback von {MOMENTUM_LOOKBACK_HOURS}h ist abgedeckt"
        fehlt = MOMENTUM_LOOKBACK_HOURS - h
        return (
            f"aeltestes vor {h:.1f}h - es fehlen noch {fehlt:.1f}h, "
            f"bis Signale moeglich sind"
        )

    def maybe_add(self, price: float):
        now = time.time()
        if now - self._last_sample_time >= SAMPLE_INTERVAL_SECONDS:
            self.samples.append((now, price))
            self._last_sample_time = now
            self._save()

    def price_at_lookback(self) -> float | None:
        """
        Preis moeglichst nah an 'jetzt minus MOMENTUM_LOOKBACK_HOURS' Stunden.

        Gibt None zurueck, wenn es noch nicht genug Historie gibt ODER wenn der
        beste verfuegbare Ankerpunkt mehr als MAX_ANCHOR_STALENESS_SECONDS zu
        alt ist (Loch in der Historie nach einer Unterbrechung, siehe dort).
        """
        self.anchor_stale_by = 0.0   # fuer die Statuszeile im Log
        if not self.samples:
            return None
        target_time = time.time() - (MOMENTUM_LOOKBACK_HOURS * 3600)
        oldest = self.samples[0]
        if oldest[0] > target_time:
            # noch nicht genug Historie gesammelt
            return None
        best = oldest
        for ts, price in self.samples:
            if ts <= target_time:
                best = (ts, price)
            else:
                break

        stale_by = target_time - best[0]
        if stale_by > MAX_ANCHOR_STALENESS_SECONDS:
            # Der naechstgelegene Anker liegt jenseits des Lochs. Lieber kein
            # Signal als ein Signal auf Basis eines veralteten Preises.
            self.anchor_stale_by = stale_by
            return None
        return best[1]


# --------------------------------------------------------------------------
# Paper-Trading-Zustand
# --------------------------------------------------------------------------

@dataclass
class PaperPosition:
    side: str            # "long" oder "short"
    entry_price: float
    opened_at: float
    size_eur: float


class PaperTrader:
    """
    Simulierter Handel mit persistentem Zustand.

    Position, Gewinnzaehler und Trade-Zaehler werden in STATE_FILE
    gespeichert, damit ein Neustart nicht mitten in einer offenen Position
    das Gedaechtnis verliert (im alten Log gab es 4 ENTER ohne EXIT).
    """

    def __init__(self):
        self.position: PaperPosition | None = None
        self.realized_pnl_gross = 0.0
        self.realized_pnl_net = 0.0
        self.trade_count = 0
        self.last_exit_at = 0.0
        self._load()

    # -- Persistenz ---------------------------------------------------------

    def _load(self):
        try:
            with open(STATE_FILE, "r") as f:
                s = json.load(f)
        except FileNotFoundError:
            log.info("Kein gespeicherter Handelszustand gefunden, starte neu bei 0.")
            return
        except (json.JSONDecodeError, ValueError) as e:
            log.warning(f"Zustandsdatei beschaedigt ({e}), starte neu bei 0.")
            return

        self.realized_pnl_gross = float(s.get("realized_pnl_gross", 0.0))
        self.realized_pnl_net = float(s.get("realized_pnl_net", 0.0))
        self.trade_count = int(s.get("trade_count", 0))
        self.last_exit_at = float(s.get("last_exit_at", 0.0))
        pos = s.get("position")
        if pos:
            self.position = PaperPosition(
                side=pos["side"],
                entry_price=float(pos["entry_price"]),
                opened_at=float(pos["opened_at"]),
                size_eur=float(pos["size_eur"]),
            )
            held_h = (time.time() - self.position.opened_at) / 3600
            log.info(
                "Offene Position aus Zustandsdatei uebernommen: %s @ %.2f, "
                "seit %.1fh offen (Max-Hold %.1fh)",
                self.position.side.upper(), self.position.entry_price,
                held_h, MAX_HOLD_SECONDS / 3600,
            )
        log.info(
            "Handelszustand geladen: %d Trades, kumuliert brutto %+.4f EUR / netto %+.4f EUR",
            self.trade_count, self.realized_pnl_gross, self.realized_pnl_net,
        )

    def _save(self):
        state = {
            "realized_pnl_gross": self.realized_pnl_gross,
            "realized_pnl_net": self.realized_pnl_net,
            "trade_count": self.trade_count,
            "last_exit_at": self.last_exit_at,
            "position": None if self.position is None else {
                "side": self.position.side,
                "entry_price": self.position.entry_price,
                "opened_at": self.position.opened_at,
                "size_eur": self.position.size_eur,
            },
        }
        try:
            tmp = STATE_FILE.with_suffix(".tmp")
            with open(tmp, "w") as f:
                json.dump(state, f, indent=2)
            os.replace(tmp, STATE_FILE)
        except OSError as e:
            log.warning(f"Konnte Handelszustand nicht speichern: {e}")

    # -- Handel -------------------------------------------------------------

    def maybe_enter(self, signal: str, price: float):
        if self.position is not None or signal not in ("long", "short"):
            return

        if REENTRY_COOLDOWN_SECONDS > 0:
            seit_exit = time.time() - self.last_exit_at
            if self.last_exit_at > 0 and seit_exit < REENTRY_COOLDOWN_SECONDS:
                return

        self.position = PaperPosition(
            side=signal, entry_price=price, opened_at=time.time(), size_eur=PAPER_TRADE_EUR
        )
        self._save()
        log.info(f"ENTER {signal.upper()} @ {price:.2f} (paper, size={PAPER_TRADE_EUR} EUR)")

    def check_exit(self, price: float):
        if self.position is None:
            return
        pos = self.position
        if pos.side == "long":
            move_pct = (price - pos.entry_price) / pos.entry_price
        else:
            move_pct = (pos.entry_price - price) / pos.entry_price

        held_seconds = time.time() - pos.opened_at
        exit_reason = None
        if move_pct >= TAKE_PROFIT_PCT:
            exit_reason = "take_profit"
        elif move_pct <= -STOP_LOSS_PCT:
            exit_reason = "stop_loss"
        elif held_seconds >= MAX_HOLD_SECONDS:
            exit_reason = "max_hold_timeout"

        if not exit_reason:
            return

        pnl_gross = pos.size_eur * move_pct
        # Gebuehr faellt auf beiden Seiten an (Einstieg + Ausstieg).
        fee_eur = pos.size_eur * FEE_PCT_PER_SIDE * 2
        pnl_net = pnl_gross - fee_eur

        self.realized_pnl_gross += pnl_gross
        self.realized_pnl_net += pnl_net
        self.trade_count += 1
        self.last_exit_at = time.time()
        self.position = None
        self._save()

        log.info(
            f"EXIT {pos.side.upper()} @ {price:.2f} reason={exit_reason} "
            f"brutto={pnl_gross:+.4f} EUR gebuehr=-{fee_eur:.4f} EUR netto={pnl_net:+.4f} EUR "
            f"(kumuliert brutto {self.realized_pnl_gross:+.4f} / "
            f"netto {self.realized_pnl_net:+.4f} EUR, trades={self.trade_count})"
        )

    def status_text(self) -> str:
        if self.position is None:
            return "keine Position"
        held_h = (time.time() - self.position.opened_at) / 3600
        return (
            f"{self.position.side.upper()} @ {self.position.entry_price:.2f} "
            f"seit {held_h:.1f}h"
        )


# --------------------------------------------------------------------------
# Strategie
# --------------------------------------------------------------------------

def compute_momentum(history: PriceHistory, current_price: float) -> float | None:
    """Relative Preisaenderung ueber den Lookback-Zeitraum, oder None."""
    past_price = history.price_at_lookback()
    if past_price is None or past_price == 0:
        return None
    return (current_price - past_price) / past_price


def signal_from_momentum(change: float | None) -> str | None:
    if change is None:
        return None
    # Momentum/Trendfolge: starker Anstieg -> LONG, starker Rueckgang -> SHORT
    if change >= MOMENTUM_THRESHOLD:
        return "long"
    if change <= -MOMENTUM_THRESHOLD:
        return "short"
    return None


# --------------------------------------------------------------------------
# WebSocket-Loop
# --------------------------------------------------------------------------

WATCHDOG_TIMEOUT_SECONDS = 90       # gar keine Nachricht mehr -> Verbindung gilt als eingefroren
PRICE_STALL_TIMEOUT_SECONDS = 300   # Mid-Price bit-identisch trotz Updates -> Reconnect erzwingen


class ChecksumMonitor:
    """
    Prueft die von Kraken mitgeschickte Buch-Pruefsumme - kalibriert sich aber
    selbst, damit ein Fehler in DIESER Implementierung nicht zu endlosen
    Fehlalarmen fuehrt.

    Ablauf: Solange noch nie eine Pruefsumme uebereingestimmt hat, wird eine
    Abweichung nur gezaehlt, nicht als Desync gewertet. Stimmt nach
    CALIBRATION_ATTEMPTS Versuchen keine einzige, ist hoechstwahrscheinlich das
    Format hier falsch und nicht das Buch - dann wird die Pruefung fuer diese
    Sitzung abgeschaltet und einmal deutlich geloggt.
    Hat dagegen schon einmal eine gestimmt, ist eine spaetere Abweichung ein
    echter Desync und loest einen Reconnect aus.
    """

    CALIBRATION_ATTEMPTS = 20

    def __init__(self):
        self.price_precision: int | None = None
        self.qty_precision: int | None = None
        self.ever_matched = False
        self.attempts = 0
        self.disabled = False

    def set_precisions(self, price_precision: int, qty_precision: int) -> None:
        self.price_precision = price_precision
        self.qty_precision = qty_precision
        log.info(
            "Pruefsummen-Kontrolle aktiv (price_precision=%d, qty_precision=%d)",
            price_precision, qty_precision,
        )

    def check(self, book: "OrderBook", expected) -> None:
        """Wirft asyncio.TimeoutError bei bestaetigtem Desync."""
        if self.disabled or expected is None:
            return
        if self.price_precision is None or self.qty_precision is None:
            return

        actual = book.checksum(self.price_precision, self.qty_precision)
        if actual is None:
            return

        if actual == int(expected):
            if not self.ever_matched:
                log.info("Pruefsumme stimmt erstmals - Kontrolle ist scharf.")
            self.ever_matched = True
            return

        if not self.ever_matched:
            self.attempts += 1
            if self.attempts >= self.CALIBRATION_ATTEMPTS:
                self.disabled = True
                log.warning(
                    "Pruefsumme stimmte in %d Versuchen kein einziges Mal - vermutlich "
                    "ist das Format in dieser Implementierung falsch, nicht das Buch. "
                    "Kontrolle wird fuer diese Sitzung abgeschaltet, die "
                    "300s-Stillstandspruefung bleibt als Sicherheitsnetz.",
                    self.attempts,
                )
            return

        raise asyncio.TimeoutError(
            "Buch-Pruefsumme weicht ab - lokales Orderbuch ist desynchronisiert, "
            "erzwinge Reconnect fuer frischen Snapshot"
        )


async def _iter_with_watchdog(ws):
    """
    Ersatz fuer 'async for raw in ws', der aktiv erkennt, wenn die Verbindung
    zwar technisch offen bleibt, aber keine Nachrichten mehr liefert.
    """
    while True:
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=WATCHDOG_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            raise asyncio.TimeoutError(
                f"Keine Nachricht seit {WATCHDOG_TIMEOUT_SECONDS}s - Verbindung wirkt eingefroren"
            )
        yield raw


def _handle_instrument_message(msg: dict, checksum_monitor: ChecksumMonitor) -> None:
    """Praezision des Handelspaars aus dem instrument-Kanal ziehen."""
    if checksum_monitor.price_precision is not None:
        return
    for pair in msg.get("data", {}).get("pairs", []) or []:
        if pair.get("symbol") == PAIR:
            try:
                checksum_monitor.set_precisions(
                    int(pair["price_precision"]), int(pair["qty_precision"])
                )
            except (KeyError, TypeError, ValueError):
                log.warning("Praezision fuer %s nicht lesbar - Pruefsumme bleibt inaktiv.", PAIR)
            return


async def consume(ws, book: OrderBook, history: PriceHistory, trader: PaperTrader,
                  checksum_monitor: ChecksumMonitor):
    """Empfangsschleife einer bestehenden Verbindung."""
    last_book_update = time.time()
    last_price_change = time.time()
    last_heartbeat = 0.0
    last_seen_price = None

    async for raw in _iter_with_watchdog(ws):
        msg = json.loads(raw)

        if not isinstance(msg, dict):
            continue

        if msg.get("channel") == "instrument":
            _handle_instrument_message(msg, checksum_monitor)
            continue

        if msg.get("channel") != "book":
            # Nicht-Book-Nachrichten (z.B. Heartbeats) zaehlen NICHT als "frisch"
            if time.time() - last_book_update > WATCHDOG_TIMEOUT_SECONDS:
                raise asyncio.TimeoutError(
                    f"Keine Book-Nachricht seit {WATCHDOG_TIMEOUT_SECONDS}s "
                    f"(andere Nachrichten kamen an) - Book-Feed wirkt eingefroren"
                )
            continue

        msg_type = msg.get("type")
        data = msg.get("data", [])
        if not data:
            continue
        entry = data[0]

        if msg_type == "snapshot":
            book.apply_snapshot(entry.get("bids", []), entry.get("asks", []))
        elif msg_type == "update":
            book.apply_update(entry.get("bids", []), entry.get("asks", []))
        else:
            continue

        last_book_update = time.time()

        # Direkt nach dem Anwenden pruefen - erkennt Desync innerhalb einer Nachricht.
        checksum_monitor.check(book, entry.get("checksum"))

        price = book.mid_price()
        if price is None:
            continue

        # Sicherheitsnetz: Sollte der Mid-Price trotz der Buch-Kuerzung noch
        # einfrieren, erzwingt das einen frischen Snapshot. Feuert diese
        # Warnung nach dem Fix weiterhin haeufig, liegt die Ursache woanders -
        # dann ist die Kraken-Pruefsumme (CRC32 ueber die Top-10-Level) der
        # naechste Schritt.
        if price != last_seen_price:
            last_seen_price = price
            last_price_change = time.time()
        elif time.time() - last_price_change > PRICE_STALL_TIMEOUT_SECONDS:
            raise asyncio.TimeoutError(
                f"Mid-Price seit {PRICE_STALL_TIMEOUT_SECONDS}s unveraendert "
                f"({price}) trotz eingehender Book-Updates - Feed wirkt "
                f"desynchronisiert, erzwinge Reconnect fuer frischen Snapshot"
            )

        history.maybe_add(price)
        trader.check_exit(price)
        change = compute_momentum(history, price)
        signal = signal_from_momentum(change)
        if signal:
            trader.maybe_enter(signal, price)

        # Regelmaessige Statuszeile - beantwortet "warum passiert nichts?"
        now = time.time()
        if now - last_heartbeat >= HEARTBEAT_INTERVAL_SECONDS:
            last_heartbeat = now
            if change is None:
                log.info(
                    "Status: Preis=%.2f | Momentum=n/a (%s) | Position: %s",
                    price, history.coverage_text(), trader.status_text(),
                )
            else:
                log.info(
                    "Status: Preis=%.2f | Momentum=%+.3f%% (Schwelle +/-%.2f%%) "
                    "| Signal=%s | Position: %s",
                    price, change * 100, MOMENTUM_THRESHOLD * 100,
                    signal or "hold", trader.status_text(),
                )


async def run():
    book = OrderBook()
    history = PriceHistory()
    trader = PaperTrader()

    if not DRY_RUN:
        raise RuntimeError(
            "DRY_RUN ist False - dieses Skript fuehrt bewusst keine echten Orders aus. "
            "Bitte fuer den ersten Test bei DRY_RUN=True bleiben."
        )

    subscribe_book = {
        "method": "subscribe",
        "params": {
            "channel": "book",
            "symbol": [PAIR],
            "depth": BOOK_DEPTH,
        },
    }
    # Liefert price_precision/qty_precision - ohne die laesst sich die
    # Buch-Pruefsumme nicht nachrechnen.
    subscribe_instrument = {
        "method": "subscribe",
        "params": {"channel": "instrument", "snapshot": True},
    }

    backoff = RECONNECT_BACKOFF_START

    while True:
        checksum_monitor = ChecksumMonitor()
        try:
            async with websockets.connect(
                WS_URL, ping_interval=15, ping_timeout=30, close_timeout=10
            ) as ws:
                await ws.send(json.dumps(subscribe_instrument))
                await ws.send(json.dumps(subscribe_book))
                # Backoff erst zuruecksetzen, wenn die Verbindung wirklich steht -
                # sonst hilft er bei einer dauerhaft abweisenden Gegenstelle nicht.
                backoff = RECONNECT_BACKOFF_START

                log.info(f"Verbunden mit Kraken WS, abonniert: {PAIR} (depth={BOOK_DEPTH})")
                log.info(
                    "Momentum-Strategie: Lookback=%sh, Threshold=%.2f%%, TP=%.2f%%, SL=%.2f%% "
                    "| Historie: %d Samples, %s",
                    MOMENTUM_LOOKBACK_HOURS, MOMENTUM_THRESHOLD * 100,
                    TAKE_PROFIT_PCT * 100, STOP_LOSS_PCT * 100,
                    len(history.samples), history.coverage_text(),
                )

                await consume(ws, book, history, trader, checksum_monitor)

        except asyncio.CancelledError:
            raise
        except Exception as e:
            # Bewusst breit: hier muss AUCH ein fehlgeschlagener Verbindungs-
            # AUFBAU landen (z.B. websockets InvalidStatus bei HTTP 503).
            # Genau daran ist der Lauf vom 03.09. um 11:48 gestorben.
            log.warning(
                "WS-Problem (%s: %s), Reconnect in %ss...",
                type(e).__name__, e, backoff,
            )
            # Buch verwerfen - nach einem Abbruch ist der lokale Zustand
            # nicht mehr vertrauenswuerdig, der Reconnect liefert einen Snapshot.
            book = OrderBook()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, RECONNECT_BACKOFF_MAX)


if __name__ == "__main__":
    lock = acquire_single_instance_lock()
    if lock is False:
        print(
            "Es laeuft bereits eine Instanz von kraken_fast_trader.py "
            f"(Sperrdatei: {LOCK_FILE}).\n"
            "Erst den alten Prozess beenden:  pkill -f kraken_fast_trader.py",
            file=sys.stderr,
        )
        sys.exit(1)

    log.info("Fast Trader (Momentum, Kraken) startet - DRY_RUN=%s, PID=%s", DRY_RUN, os.getpid())
    log.info("Arbeitsdateien: %s", BASE_DIR)
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        log.info("Beendet per Strg+C.")

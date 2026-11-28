# Python Trading Bots

Drei eigenstaendige, automatisierte Handelssysteme in Python — alle ausschliesslich
im **Paper-Trading-Betrieb**, also mit simuliertem Geld. Das Projekt ist als
Lernprojekt entstanden und dokumentiert bewusst auch das, was **nicht**
funktioniert hat.

> **Hinweis:** Keine Anlageberatung. Alle Bots handeln mit Spielgeld.
> `kraken_fast_trader.py` besitzt einen harten `DRY_RUN`-Schalter und bricht mit
> einer Fehlermeldung ab, wenn er auf `False` gesetzt wird. `etf_long_short_paper.py`
> kennt nur den Alpaca-Paper-Endpoint, einen Live-Modus gibt es nicht.

---

## Die drei Systeme

### `main_system/` — Mehr-Signal-Bot (Alpaca, US-Aktien + Krypto)

Handelt eine Watchlist aus US-Aktien (AAPL, MSFT, NVDA) und Krypto (BTC/USD,
ETH/USD) auf Basis eines gewichteten Scores aus sieben Signalquellen.

| Signal | Quelle | Gewicht |
|---|---|---|
| SMA-Kreuzung | Alpaca Kursdaten | 30 % |
| News-Sentiment | Alpha Vantage, Benzinga | 20 % |
| Ereignisse (M&A, Earnings) | Keyword-Erkennung in News | 15 % |
| Insider- und Kongress-Trades | Alpha Vantage | 15 % |
| Analysten-Revisionen | Alpha Vantage EPS-Schaetzungen | 20 % |
| Makro (Fed Funds, CPI, Arbeitslosenquote) | Alpha Vantage | 15 % Ueberlagerung |
| Earnings-Kalender | Alpha Vantage | reduziert Positionsgroesse |

Risikomanagement: dynamische Positionsgroesse (max. 5 % des Kontowerts pro
Position), Gesamt-Exposure-Deckel ueber alle offenen Positionen, automatischer
Stop-Loss bei 5 %, Limit-Orders ausserhalb der regulaeren Handelszeiten.

- `trader.py` — die Handelsschleife, laeuft alle 5 Minuten
- `signals.py` — broker-unabhaengiges Signal-Modul, kennt weder Alpaca noch Kraken
- `monitor.py` — Streamlit-Dashboard, liest nur `bot_status.json` und macht keine
  eigenen API-Aufrufe

### `fast_trader/` — Momentum-Bot (Kraken, BTC/EUR)

Verbindet sich per WebSocket mit dem Kraken-Orderbuch, baut daraus eine
Preis-Historie und handelt ein Momentum-Signal ueber sechs Stunden Rueckblick.

- `kraken_fast_trader.py` — der Live-Bot (Paper)
- `kraken_proxy_backtest.py` — Backtest auf Stundenkerzen, mit A/B-Schalter

### `etf_bot/` — Trend-Bot long/short (Alpaca, ETFs)

Taegliche Trendregel auf SPY, QQQ, IWM, DIA, TLT und GLD: long, wenn der Kurs
ueber der SMA200 liegt und SMA20 > SMA50; short im Spiegelfall; sonst flat.

Risikomanagement: max. 10 % des Kontowerts je ETF und 60 % gesamt, Stop-Loss
bei 5 % (alle 15 Minuten geprueft), Umschichtung hoechstens einmal pro Tag.
Vor jeder Order wird auf offene Orders geprueft, damit eine haengende Order
nicht mehrfach gesendet wird. Eine Dateisperre verhindert eine zweite Instanz,
und `--dry-run` sendet keine Orders und schreibt keinen Zustand.

- `etf_long_short_paper.py` — der Bot, mit `--selftest` (ohne Netz und Keys)

---

## Architektur

Die Prozesse sind absichtlich entkoppelt und kommunizieren nur ueber Dateien:

```
trader.py  ──schreibt──▶  bot_status.json  ◀──liest──  monitor.py
    │                                                       │
    └──liest── bot_config.json ◀──schreibt (Gewichte-Slider)─┘

kraken_fast_trader.py  ──▶  kraken_fast_trader_state.json   (Position, P&L)
                       ──▶  kraken_price_history.json       (Momentum-Fenster)
```

Ein abstuerzender Bot reisst so kein Dashboard mit, und ein Neustart des
Dashboards beruehrt keine offene Position. Zustand liegt auf der Platte, nicht
im Arbeitsspeicher — ein Neustart verliert weder Position noch Historie.

---

## Setup

```bash
git clone https://github.com/<dein-account>/python-trading-bots.git
cd python-trading-bots

python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env             # danach die eigenen API-Keys eintragen
```

Alle Zugangsdaten kommen aus Umgebungsvariablen. Im Code steht kein einziger
Schluessel, und `.env` ist per `.gitignore` ausgeschlossen.

### Starten

```bash
# Mehr-Signal-Bot
python main_system/trader.py
streamlit run main_system/monitor.py      # Dashboard, separates Terminal

# Momentum-Bot
python fast_trader/kraken_fast_trader.py

# Backtest
python fast_trader/kraken_proxy_backtest.py
python fast_trader/kraken_proxy_backtest.py --compare

# ETF-Trend-Bot
python etf_bot/etf_long_short_paper.py --selftest
python etf_bot/etf_long_short_paper.py --once --dry-run   # ein Durchlauf, keine Orders
python etf_bot/etf_long_short_paper.py
```

---

## Ergebnis: Die Strategie hat keinen nachweisbaren Vorteil

Das ist der eigentliche Befund des Projekts, und er faellt negativ aus.

**Momentum-Signal, BTC/EUR, 30 Tage Stundenkerzen, 38 Trades**
(Threshold 1,20 %, Take-Profit 1,50 %, Stop-Loss 0,60 %; Stand 03.09.2026):

| | Win-Rate | Summe P&L |
|---|---|---|
| Brutto | 31,6 % | +2,24 % |
| Netto (nach 0,52 % Round-Trip-Gebuehr) | 31,6 % | **−17,52 %** |

Bei einem Chancen-Risiko-Verhaeltnis von 2,5:1 liegt die Gewinnschwelle brutto
bei 28,6 %, netto aber bei **53,3 %**. Die gemessenen 31,6 % verfehlen das um
knapp 22 Prozentpunkte — bei 38 Trades rund 2,7 Standardabweichungen, also kein
Zufall.

Entscheidender ist die Bruttozahl: +2,24 % liegen weniger als eine halbe
Standardabweichung ueber der Gewinnschwelle. **Auch ohne Gebuehren ist kein
Vorteil messbar.** Damit ist es kein Gebuehrenproblem, das sich durch
Maker-Orders loesen liesse — die wuerden die Schwelle lediglich auf 43,8 %
senken und blieben immer noch weit ausser Reichweite.

Die Zahlen sind eine Momentaufnahme: die Kraken-API liefert immer nur die
letzten ~720 Kerzen, das Fenster wandert also mit. Ein Lauf wenige Stunden
frueher ergab 37 Trades und −16,40 % netto. Dass sich das Ergebnis bei so
kleiner Stichprobe um einen Prozentpunkt pro Nachmittag bewegt, ist selbst ein
Hinweis darauf, wie duenn die Datenbasis fuer eine Aussage ueber einen Vorteil
noch ist.

Ein frueherer Backtest derselben Idee auf Mean-Reversion statt Momentum fiel mit
37,7 % Netto-Win-Rate ueber 53 Trades noch deutlicher durch.

Der Live-Bot laeuft trotzdem weiter — als Out-of-Sample-Test auf frischen Daten
und um die Infrastruktur unter realen Bedingungen zu pruefen. Nicht, weil ein
Gewinn erwartet wird.

---

## Was beim Debuggen herauskam

Der lehrreichste Teil des Projekts. Jeder dieser Fehler hat den Bot dazu
gebracht, **falsche Zahlen zu berichten statt abzustuerzen** — die gefaehrlichere
Sorte.

**Backtest**
- Ausstiege wurden nur gegen den Schlusskurs geprueft, obwohl `high`/`low`
  vorlagen. Jeder Docht, der den Stop-Loss durchschlug und sich bis zum
  Kerzenende erholte, war unsichtbar. Der Live-Bot sieht jeden Tick und wird
  dort ausgestoppt — der Backtest fiel dadurch systematisch zu optimistisch aus.
- Werden Stop-Loss und Take-Profit in derselben Kerze beruehrt, ist der
  Reihenfolge nicht anzusehen, welcher zuerst kam. Jetzt gilt der Stop-Loss,
  also die pessimistische Auslegung.
- Liegt eine Kerze schon bei Eroeffnung jenseits des Stops, gibt es keinen Fill
  auf der Marke. Der Ausstieg erfolgt zum schlechteren der beiden Preise.
- Der Backtest stieg nach einem Ausstieg fruehestens eine Kerze spaeter wieder
  ein, der Live-Bot dagegen in derselben WebSocket-Nachricht zum selben Preis.
  Aus einem schlechten Signal wurde live eine Kette von Stop-Losses, die im
  Backtest nicht entstehen konnte. Behoben ueber `REENTRY_COOLDOWN_SECONDS`.

**Live-Betrieb**
- Ein fehlgeschlagener Verbindungs*aufbau* (HTTP 503) fiel nicht unter den
  `except`-Block, der nur bestehende Verbindungen abfing — der Prozess starb
  stillschweigend. Jetzt breiter `except` mit exponentiellem Backoff.
- Relative Dateipfade: die Preis-Historie wurde geladen oder nicht, je nachdem
  aus welchem Ordner gestartet wurde. Bei sechs Stunden Rueckblick hiess das
  stundenlang "kein Signal" ohne erkennbaren Grund. Jetzt alle Pfade absolut
  ueber `Path(__file__).parent`.
- Kraken sendet Orderbuch-Deltas relativ zu *seinem* Buch. Ein einziges nicht
  korrekt angewendetes Delta laesst das lokale Buch dauerhaft auseinanderlaufen,
  ohne Fehlermeldung — der Mid-Price stand still, waehrend Updates weiter
  eintrafen. Jetzt Kuerzung auf die abonnierte Tiefe plus Pruefung der von
  Kraken mitgelieferten CRC32-Pruefsumme.
- Zwei Instanzen schrieben zeitweise in dieselbe Logdatei. Jetzt Dateisperre.
- Position und P&L lagen nur im Arbeitsspeicher und waren nach jedem Neustart
  weg. Vier Einstiege ohne zugehoerigen Ausstieg standen im Log.
- Die P&L-Anzeige war brutto. Ein Papertest, der Gebuehren ausblendet, misst das
  Falsche — genau daran ist die urspruengliche Scalping-Idee gescheitert.
- Schlug ein API-Aufruf fehl, wurde der neutrale Wert 0.0 in den Cache
  geschrieben und der Zeitstempel erneuert. Der Score fror damit fuer 24 Stunden
  auf einem Wert ein, den nie jemand gemessen hatte. Jetzt bleibt bei
  Fehlschlaegen der alte Cache-Wert stehen.

---

## Bekannte Grenzen

- Der Backtest nutzt Stundenkerzen als Naeherung. Historische Orderbuchtiefe ist
  ueber die kostenlose Kraken-API nicht verfuegbar, der Live-Bot arbeitet aber
  auf Orderbuchdaten. Die beiden messen nicht exakt dasselbe.
- Die Parameter wurden auf demselben 30-Tage-Datensatz angepasst, auf dem sie
  danach getestet wurden. Sie sind deshalb bewusst eingefroren; der laufende
  Live-Test ist der Out-of-Sample-Test.
- Slippage ist nirgends modelliert. Die realen Ergebnisse waeren nochmals etwas
  schlechter als die Nettozahlen oben.
- Der Alpha-Vantage-Free-Tier erlaubt 25 Anfragen pro Tag. Das reicht fuer die
  sieben Signalquellen nicht aus, weshalb `signals.py` ein geteiltes Tagesbudget
  und persistente Caches mitbringt.

---

## Lizenz

MIT — siehe [LICENSE](LICENSE).

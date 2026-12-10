"""Riepilogo mensile di Sputnik su Telegram: cifre, non segnali.

Il primo del mese il workflow legge sputnik_state.json in sola lettura e manda:
1. i post di Trump verificati nel mese (previsione sul Nasdaq 100 corretta o no);
2. gli acquisti insider (Form 4, acquisti sul mercato aperto) del mese;
3. il rendimento degli acquisti insider a 5 e 20 giorni di borsa, rispetto
   all'S&P 500 (SPY) e a un titolo di controllo scelto a caso.

Il messaggio non contiene indicazioni operative.
"""
from __future__ import annotations

import json
import logging
import math
import os
import random
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request
from bisect import bisect_left
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, NamedTuple

STATE_PATH = Path(os.getenv("SPUTNIK_STATE_PATH", "sputnik_state.json"))
MARKET_SYMBOL = "SPY"
HORIZONS = (5, 20)          # giorni di borsa dopo l'ingresso
ENTRY_LAG_DAYS = 3          # il Form 4 è pubblico entro due giorni lavorativi
CONTROL_GAP = 30            # il titolo di controllo cade ad almeno 30 giorni di borsa dall'acquisto
BOOTSTRAP_RUNS = 2000
SEED = 20261201             # fisso: il campione di controllo è riproducibile
MIN_SAMPLE = 10             # sotto questa soglia il riepilogo non trae conclusioni
TELEGRAM_LIMIT = 3900
MESI = (
    "gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno",
    "luglio", "agosto", "settembre", "ottobre", "novembre", "dicembre",
)

PriceFetch = Callable[[str], "list[tuple[date, float]]"]


class Series(NamedTuple):
    dates: list
    closes: list

    def index_from(self, day: date) -> int:
        """Primo giorno di borsa uguale o successivo a `day` (può essere len)."""
        return bisect_left(self.dates, day)


# --- calendario -----------------------------------------------------------

def previous_month(now: datetime) -> tuple[int, int]:
    last_of_previous = now.date().replace(day=1) - timedelta(days=1)
    return last_of_previous.year, last_of_previous.month


def month_bounds(year: int, month: int) -> tuple[date, date]:
    start = date(year, month, 1)
    next_start = date(year + (month == 12), month % 12 + 1, 1)
    return start, next_start - timedelta(days=1)


def _day(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _when(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


# --- statistica -----------------------------------------------------------

def wilson(successes: int, n: int, z: float = 1.96) -> tuple[float, float] | None:
    """Intervallo di Wilson al 95% per una proporzione."""
    if n <= 0:
        return None
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def mean_ci(values: list[float], seed: int = SEED) -> tuple[float, float | None, float | None] | None:
    """Media con intervallo bootstrap percentile al 95% (riproducibile)."""
    n = len(values)
    if n == 0:
        return None
    mean = sum(values) / n
    if n < 2:
        return mean, None, None
    rng = random.Random(seed)
    means = sorted(sum(values[rng.randrange(n)] for _ in range(n)) / n for _ in range(BOOTSTRAP_RUNS))
    return mean, means[int(0.025 * BOOTSTRAP_RUNS)], means[int(0.975 * BOOTSTRAP_RUNS) - 1]


# --- prezzi ---------------------------------------------------------------

def yahoo_symbol(ticker: str) -> str:
    return str(ticker).strip().upper().replace(".", "-")


def closes_from_chart(payload: dict) -> list[tuple[date, float]]:
    result = payload["chart"]["result"][0]
    stamps = result.get("timestamp") or []
    closes = result["indicators"]["quote"][0].get("close") or []
    rows = []
    for stamp, close in zip(stamps, closes):
        if close is None or not math.isfinite(float(close)) or float(close) <= 0:
            continue
        rows.append((datetime.fromtimestamp(stamp, tz=timezone.utc).date(), float(close)))
    return rows


def yahoo_history(symbol: str, timeout: int = 10) -> list[tuple[date, float]]:
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           + urllib.parse.quote(yahoo_symbol(symbol), safe="=") + "?range=2y&interval=1d")
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 SputnikMonthly/1.0"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return closes_from_chart(json.loads(response.read().decode("utf-8")))


def load_series(symbol: str, fetch: PriceFetch) -> Series | None:
    try:
        rows = fetch(symbol)
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        logging.warning("[MENSILE] prezzi %s non disponibili: %s", symbol, type(exc).__name__)
        return None
    if not rows:
        return None
    return Series([d for d, _ in rows], [c for _, c in rows])


def excess_return(stock: Series, market: Series, start: int, horizon: int) -> float | None:
    """Rendimento del titolo meno quello di SPY, da `start` a `start + horizon` giorni di borsa."""
    end = start + horizon
    if start < 0 or end >= len(stock.dates):
        return None
    d0, d1 = stock.dates[start], stock.dates[end]
    m0, m1 = market.index_from(d0), market.index_from(d1)
    if m0 >= len(market.dates) or m1 >= len(market.dates):
        return None
    if market.dates[m0] != d0 or market.dates[m1] != d1:
        return None
    if stock.closes[start] <= 0 or market.closes[m0] <= 0:
        return None
    stock_ret = stock.closes[end] / stock.closes[start] - 1
    market_ret = market.closes[m1] / market.closes[m0] - 1
    return stock_ret - market_ret


def control_start(rng: random.Random, stock: Series, start: int, max_horizon: int) -> int | None:
    """Data di controllo casuale per lo stesso titolo, lontana dall'acquisto."""
    last = len(stock.dates) - max_horizon - 1
    choices = [c for c in range(0, last + 1) if abs(c - start) > CONTROL_GAP]
    return rng.choice(choices) if choices else None


# --- dati di stato --------------------------------------------------------

def buy_records(state: dict) -> list[dict]:
    buys = (state.get("insiders") or {}).get("buys") or {}
    rows = []
    for records in buys.values():
        rows.extend(r for r in records if isinstance(r, dict))
    return rows


def predictions_in(preds: dict, start: date | None = None, end: date | None = None) -> list[dict]:
    rows = []
    for p in preds.values():
        checked = _when(p.get("checked_at")) if isinstance(p, dict) else None
        if checked is None:
            continue
        if start is not None and not (start <= checked.date() <= end):
            continue
        rows.append(p)
    return rows


def forward_samples(rows: list[dict], series_by_ticker: dict[str, Series], market: Series,
                    horizons: tuple[int, ...] = HORIZONS) -> tuple[dict, set]:
    """Rendimenti in eccesso dopo ogni acquisto e dopo un titolo di controllo casuale."""
    rng = random.Random(SEED)
    samples = {h: {"buy": [], "control": []} for h in horizons}
    missing: set[str] = set()
    max_h = max(horizons)
    ordered = sorted(rows, key=lambda r: (str(r.get("date")), str(r.get("ticker"))))
    for rec in ordered:
        ticker = str(rec.get("ticker") or "")
        buy_day = _day(rec.get("date"))
        if not ticker or buy_day is None:
            continue
        stock = series_by_ticker.get(ticker)
        if stock is None:
            missing.add(ticker)
            continue
        start = stock.index_from(buy_day + timedelta(days=ENTRY_LAG_DAYS))
        control = control_start(rng, stock, start, max_h)
        for h in horizons:
            buy = excess_return(stock, market, start, h)
            ctl = excess_return(stock, market, control, h) if control is not None else None
            if buy is None or ctl is None:
                continue
            samples[h]["buy"].append(buy)
            samples[h]["control"].append(ctl)
    return samples, missing


# --- testo ----------------------------------------------------------------

def _it(text: str) -> str:
    return text.replace(".", ",")


def _pct(value: float) -> str:
    return _it(f"{value * 100:+.1f}%")


def _money(value: float) -> str:
    if value >= 1_000_000:
        return _it(f"${value / 1_000_000:.1f} milioni")
    return f"${value:,.0f}".replace(",", ".")


def _hit_line(label: str, preds: list[dict]) -> str:
    n = len(preds)
    if n == 0:
        return f"{label}: nessuna previsione verificata."
    hits = sum(1 for p in preds if p.get("correct") is True)
    lo, hi = wilson(hits, n)
    return (f"{label}: {hits} su {n} previsioni corrette ({hits / n * 100:.0f}%, "
            f"intervallo 95%: {lo * 100:.0f}–{hi * 100:.0f}%).")


def _ci_text(stat) -> str:
    mean, lo, hi = stat
    if lo is None:
        return f"{_pct(mean)} (IC n.d.)"
    return f"{_pct(mean)} (IC {_pct(lo)} / {_pct(hi)})"


def _horizon_line(horizon: int, sample: dict | None) -> str:
    if not sample or not sample["buy"]:
        return f"{horizon} giorni di borsa: nessun acquisto ancora maturo."
    n = len(sample["buy"])
    buy = mean_ci(sample["buy"])
    ctl = mean_ci(sample["control"])
    diff = mean_ci([b - c for b, c in zip(sample["buy"], sample["control"])])
    line = (f"{horizon} giorni di borsa (n={n}): acquisto {_ci_text(buy)}, "
            f"controllo casuale {_pct(ctl[0])}, differenza {_ci_text(diff)}.")
    if n < MIN_SAMPLE:
        line += " Campione piccolo: nessuna conclusione."
    return line


def build_report(state: dict, year: int, month: int, now: datetime,
                 series_by_ticker: dict[str, Series], market: Series | None) -> str:
    start, end = month_bounds(year, month)
    label = f"{MESI[month - 1]} {year}"
    preds = state.get("analyst_predictions") or {}
    month_preds = predictions_in(preds, start, end)
    all_preds = predictions_in(preds)
    rows = buy_records(state)
    month_buys = [r for r in rows if (d := _day(r.get("date"))) and start <= d <= end]

    lines = [f"📊 Sputnik, riepilogo di {label}", "Solo cifre, nessun segnale operativo.", ""]

    lines.append("Post di Trump (previsione sul Nasdaq 100)")
    lines.append(_hit_line("Nel mese", month_preds))
    lines.append(_hit_line("Dall'inizio dei dati conservati", all_preds))
    if month_preds:
        hours = [(_when(p["checked_at"]) - _when(p["first_seen"])).total_seconds() / 3600
                 for p in month_preds if _when(p.get("first_seen")) and _when(p.get("checked_at"))]
        if hours:
            lines.append(f"Verifica dopo circa {statistics.median(hours):.0f} ore dal post (mediana).")
    lines.append("")

    lines.append("Acquisti insider (Form 4, mercato aperto)")
    if month_buys:
        usd = sum(float(r.get("value") or 0) for r in month_buys)
        tickers = len({r.get("ticker") for r in month_buys})
        word = "titolo" if tickers == 1 else "titoli"
        lines.append(f"Nel mese: {len(month_buys)} acquisti su {tickers} {word}, per {_money(usd)}.")
    else:
        lines.append("Nel mese nessun acquisto registrato.")
    lines.append("")

    lines.append("Dopo l'acquisto, rispetto all'S&P 500 (dati conservati)")
    if market is None:
        lines.append("S&P 500 non disponibile oggi: sezione saltata.")
    else:
        samples, missing = forward_samples(rows, series_by_ticker, market)
        for horizon in HORIZONS:
            lines.append(_horizon_line(horizon, samples.get(horizon)))
        if missing:
            lines.append(f"Titoli senza prezzi oggi: {len(missing)}.")
    lines.append("")
    lines.append("Riepilogo informativo, non un consiglio di acquisto o vendita. "
                 "Gli acquisti spesso si concentrano sullo stesso titolo, quindi i campioni non sono indipendenti.")
    return "\n".join(lines)[:TELEGRAM_LIMIT]


# --- invio e main --------------------------------------------------------

def send_telegram(text: str, timeout: int = 15) -> str:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return "unconfigured"
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text,
                                   "disable_web_page_preview": "true"}).encode("utf-8")
    request = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
        return "delivered" if payload.get("ok") else "rejected"
    except urllib.error.HTTPError as exc:
        logging.warning("[MENSILE] Telegram ha rifiutato il messaggio (HTTP %s)", exc.code)
        return "rejected"
    except (OSError, ValueError):
        return "retry"


def main(now: datetime | None = None, state_path: Path | None = None,
         fetch: PriceFetch | None = None, send: Callable[[str], str] | None = None,
         pause: float = 0.5) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    now = now or datetime.now(timezone.utc)
    fetch = fetch or yahoo_history
    send = send or send_telegram
    override = os.getenv("SPUTNIK_MONTHLY_MONTH", "").strip()   # AAAA-MM, solo per esecuzioni manuali
    if override:
        year, month = (int(part) for part in override.split("-"))
    else:
        year, month = previous_month(now)

    state = json.loads((state_path or STATE_PATH).read_text(encoding="utf-8"))
    tickers = sorted({str(r.get("ticker")) for r in buy_records(state) if r.get("ticker")})
    market = load_series(MARKET_SYMBOL, fetch)
    series_by_ticker: dict[str, Series] = {}
    for ticker in tickers:
        series = load_series(ticker, fetch)
        if series is not None:
            series_by_ticker[ticker] = series
        if pause:
            time.sleep(pause)

    text = build_report(state, year, month, now, series_by_ticker, market)
    status = send(text)
    logging.info("[MENSILE] invio: %s", status)
    return 0 if status == "delivered" else 1


if __name__ == "__main__":
    raise SystemExit(main())

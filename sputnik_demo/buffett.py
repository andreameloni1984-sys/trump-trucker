"""Azioni "alla Buffett" — SOLO conto DEMO Trading 212 Invest.

    python -m sputnik_demo.buffett            # compra la rata del mese se non è già fatta
    python -m sputnik_demo.buffett --dry-run  # mostra cosa farebbe, senza ordini

Scelta dell'utente (dicembre 2026): 15% del conto demo da 200 € su ciascuna di Intuit, ResMed e
Cognizant (30 € ciascuna, variabile SPUTNIK_BUFFETT_EUR), il resto alle altre gestioni del bot.
* Acquisto a rate: un terzo al mese per i primi 3 mesi (dicembre, gennaio, febbraio),
  in orario di Wall Street.
* Nessuna vendita automatica: gli avvisi su trimestrali e cali arrivano da sputnik_stocks,
  la decisione di vendere resta all'utente.
* Se la liquidità libera non basta, compra quello che può e lo dice nel messaggio.
"""
from __future__ import annotations

import argparse
import logging
import os
from dataclasses import dataclass
from datetime import datetime, time as dtime, timezone
from typing import Callable
from zoneinfo import ZoneInfo

from .data import DataError, fetch
from .trader import eur, floor_qty, load_state, save_state

log = logging.getLogger("sputnik.buffett")

TRANCHES = 3
DEFAULT_EUR = 30.0          # per azione: 15% di un conto demo da 200 €
MIN_ORDER_EUR = 1.0
NY_OPEN, NY_CLOSE = dtime(9, 40), dtime(15, 50)
FOOTER = "Azioni alla Buffett sul conto DEMO Trading 212 — nessun denaro reale. Nessuna vendita automatica."


@dataclass(frozen=True)
class Stock:
    key: str
    name: str
    yahoo: str
    isin: str


STOCKS: tuple[Stock, ...] = (
    Stock("intu", "Intuit", "INTU", "US4612021034"),
    Stock("rmd", "ResMed", "RMD", "US7611521078"),
    Stock("ctsh", "Cognizant", "CTSH", "US1924461023"),
)


def per_stock() -> float:
    try:
        return max(float(os.getenv("SPUTNIK_BUFFETT_EUR", "").replace(",", ".") or DEFAULT_EUR), 0.0)
    except ValueError:
        return DEFAULT_EUR


def wall_street_open(now: datetime) -> bool:
    local = now.astimezone(ZoneInfo("America/New_York"))
    return local.weekday() < 5 and NY_OPEN <= local.time() <= NY_CLOSE


def resolve(client, bf: dict, now: datetime) -> dict[str, str]:
    """Ticker Trading 212 di ogni azione (via ISIN), letto una volta al giorno."""
    today = now.date().isoformat()
    cached = bf.get("tickers") or {}
    if cached.get("_date") == today:
        return {k: v for k, v in cached.items() if not k.startswith("_")}
    by_isin: dict[str, list[dict]] = {}
    for r in client.instruments():
        by_isin.setdefault(str(r.get("isin", "")).upper(), []).append(r)
    out = {}
    for s in STOCKS:
        rows = sorted(by_isin.get(s.isin, []), key=lambda r: (r.get("currencyCode") != "USD", len(str(r.get("ticker", "")))))
        if rows:
            out[s.key] = rows[0]["ticker"]
    bf["tickers"] = {"_date": today, **out}
    return out


def _order(client, ticker: str, qty_float: float) -> float:
    for decimals in (4, 3, 2, 1):
        qty = floor_qty(qty_float, decimals)
        if qty <= 0:
            continue
        try:
            client.market(ticker, qty)
            return qty
        except Exception as exc:  # noqa: BLE001
            log.warning("Ordine %s con %d decimali rifiutato: %s", ticker, decimals, exc)
    return 0.0


def run(client, now: datetime | None = None, fetcher: Callable = fetch, send: Callable[[str], bool] = lambda t: False,
        st: dict | None = None, dry_run: bool = False) -> dict:
    now = now or datetime.now(timezone.utc)
    st = st if st is not None else load_state()
    bf = st.setdefault("buffett", {"months": [], "holdings": {}})
    month = now.strftime("%Y-%m")
    if month in bf["months"] or len(bf["months"]) >= TRANCHES:
        return st
    if not wall_street_open(now):
        log.info("Wall Street chiusa: rata rimandata")
        return st
    tickers = resolve(client, bf, now)
    if not tickers:
        log.warning("Nessuna delle azioni è nel catalogo demo")
        return st
    try:
        eurusd = fetcher("EURUSD=X", range_="5d", interval="1d").last_price
    except DataError:
        eurusd = None
    if not eurusd:
        log.warning("Cambio EUR/USD non disponibile: rata rimandata")
        return st
    free = float(client.cash().get("free") or 0)
    tranche = per_stock() / TRANCHES
    n = len(bf["months"]) + 1
    lines = [f"🎩 SPUTNIK — azioni alla Buffett, rata {n} di {TRANCHES} ({now:%m/%Y})", ""]
    bought_any = False
    for s in STOCKS:
        ticker = tickers.get(s.key)
        if not ticker:
            lines.append(f"ℹ️ {s.name}: non presente nel catalogo demo")
            continue
        euros = min(tranche, free)
        if euros < MIN_ORDER_EUR:
            lines.append(f"⚠️ {s.name}: liquidità libera insufficiente ({eur(free)})")
            continue
        try:
            price = fetcher(s.yahoo, range_="5d", interval="1d").last_price
        except DataError:
            price = None
        if not price:
            lines.append(f"⚠️ {s.name}: prezzo non disponibile, riprovo al prossimo giro")
            continue
        qty_float = euros * eurusd / price
        if dry_run:
            lines.append(f"[prova] compro {s.name} per {eur(euros)} (circa {qty_float:.4f} azioni a {price:,.2f} $)")
            bought_any = True
            continue
        qty = _order(client, ticker, qty_float)
        if not qty:
            lines.append(f"⚠️ {s.name}: ordine non riuscito")
            continue
        spent = qty * price / eurusd
        free -= spent
        h = bf["holdings"].setdefault(s.key, {"qty": 0.0, "eur": 0.0, "ticker": ticker})
        h["qty"] = round(h["qty"] + qty, 6)
        h["eur"] = round(h["eur"] + spent, 2)
        bought_any = True
        lines.append(f"🟢 {s.name}: {qty:g} azioni a {price:,.2f} $ · circa {eur(spent)} "
                     f"(totale {eur(h['eur'])} di {eur(per_stock())})")
    if not bought_any:
        log.info("Nessun acquisto in questo giro")
        return st
    if not dry_run:
        bf["months"].append(month)
    lines += ["", f"Prossima rata: {'il mese prossimo' if n < TRANCHES else 'nessuna, acquisti completati'}.", FOOTER]
    text = "\n".join(lines)
    if dry_run:
        print(text)
    elif not send(text):
        log.warning("Messaggio Buffett non inviato")
    return st


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if os.getenv("SPUTNIK_BUFFETT", "1").strip().lower() in {"0", "false", "no"}:
        print("SPUTNIK BUFFETT: disattivato (SPUTNIK_BUFFETT=0).")
        return 0
    key = os.getenv("SPUTNIK_INVEST_DEMO_API_KEY", "").strip()
    secret = os.getenv("SPUTNIK_INVEST_DEMO_API_SECRET", "").strip()
    if not key or not secret:
        print("SPUTNIK BUFFETT: chiavi demo assenti, nessuna operazione.")
        return 0
    from .t212 import DemoClient

    def send(text: str) -> bool:
        if not (os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_CHAT_ID")):
            print(text)
            return True
        from trump_tracker import send_telegram
        return send_telegram(text)

    state = load_state()
    try:
        run(DemoClient(key, secret), send=send, st=state, dry_run=args.dry_run)
    finally:
        if not args.dry_run:
            save_state(state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Diario delle operazioni dell'utente, scritto su Telegram (risposta entro ~15 minuti).

Esempi di messaggi:
    short oro 0,49 a 3642,57          → apre un'operazione
    compro nasdaq 0,01 @ 27264
    chiuso oro a 3601,96 +18,24       → chiude (il risultato in € è facoltativo: se manca è stimato)
    diario                            → operazioni aperte e risultato della settimana
    annulla                           → cancella l'ultima registrazione

Il pagellino del sabato mostra il riepilogo. I dati stanno nello stato di Sputnik
(sputnik_state.json, nel repository pubblico): solo strumento, prezzi, quantità e risultato.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

ALIASES = {
    "oro": "Oro", "gold": "Oro", "xau": "Oro", "xauusd": "Oro",
    "petrolio": "Petrolio WTI", "wti": "Petrolio WTI", "oil": "Petrolio WTI", "brent": "Brent",
    "sp500": "S&P 500", "s&p": "S&P 500", "s&p500": "S&P 500", "spx": "S&P 500", "us500": "S&P 500",
    "nasdaq": "Nasdaq 100", "us100": "Nasdaq 100", "ndx": "Nasdaq 100", "nq": "Nasdaq 100",
    "dow": "Dow", "us30": "Dow", "bitcoin": "Bitcoin", "btc": "Bitcoin", "ethereum": "Ethereum", "eth": "Ethereum",
    "argento": "Argento", "silver": "Argento", "rame": "Rame",
}
NUM = r"[+-]?\d[\d.,]*"
OPEN = re.compile(rf"^(?:ho\s+)?(long|short|compro|comprato|acquistato|vendo|venduto|buy|sell)\s+(.+?)\s+({NUM})\s*(?:a|@|al|at)\s*({NUM})\s*\$?$")
CLOSE = re.compile(rf"^(?:ho\s+)?(chiuso|chiudo|uscito|esco|close|closed)\s+(.+?)\s*(?:a|@|al|at)\s*({NUM})\s*\$?(?:\s+({NUM})\s*€?)?$")
BUY_WORDS = {"long", "compro", "comprato", "acquistato", "buy"}


def number(text: str) -> float:
    t = text.strip().replace("€", "").replace("$", "")
    if "," in t and "." in t:
        t = t.replace(".", "").replace(",", ".")
    elif "," in t:
        t = t.replace(",", ".")
    elif re.fullmatch(r"[+-]?\d{1,3}(\.\d{3})+", t):
        t = t.replace(".", "")
    return float(t)


def instrument(text: str) -> str:
    key = text.strip().lower().replace(" ", "")
    return ALIASES.get(key, text.strip().title())


def is_journal(text: str) -> bool:
    t = " ".join(text.strip().lower().split())
    return bool(OPEN.match(t) or CLOSE.match(t) or t in {"diario", "/diario", "annulla", "/annulla"})


def _eur(x: float) -> str:
    return f"{x:+.2f} €".replace(".", ",")


def _it(x: float) -> str:
    return f"{x:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def handle(text: str, state: dict[str, Any], now: datetime | None = None,
           eurusd: Callable[[], float | None] | None = None) -> str:
    """Elabora un messaggio del diario e restituisce la risposta da mandare su Telegram."""
    now = now or datetime.now(timezone.utc)
    j = state.setdefault("user_journal", {"open": [], "closed": []})
    t = " ".join(text.strip().lower().split())
    if t in {"diario", "/diario"}:
        return summary(state, now)
    if t in {"annulla", "/annulla"}:
        last_open = j["open"][-1] if j["open"] else None
        last_closed = j["closed"][-1] if j["closed"] else None
        if last_closed and (not last_open or last_closed["closed_at"] >= last_open["opened_at"]):
            j["closed"].pop()
            reopened = {k: v for k, v in last_closed.items() if k not in ("exit", "eur", "estimated", "closed_at")}
            j["open"].append(reopened)
            return f"↩️ Annullata la chiusura di {last_closed['name']}: l'operazione torna aperta."
        if last_open:
            j["open"].pop()
            return f"↩️ Annullata l'apertura di {last_open['name']}."
        return "Niente da annullare."
    m = OPEN.match(t)
    if m:
        word, name, qty, price = m.groups()
        side = 1 if word in BUY_WORDS else -1
        trade = {"name": instrument(name), "side": side, "qty": abs(number(qty)), "entry": number(price),
                 "opened_at": now.isoformat()}
        j["open"].append(trade)
        return (f"📒 Registrato: {'🟢 LONG' if side > 0 else '🔴 SHORT'} {trade['name']} "
                f"{trade['qty']:g} a {_it(trade['entry'])}. Quando chiudi scrivimi: "
                f"«chiuso {name} a PREZZO» (con il risultato in € se lo hai, es. +18,24).")
    m = CLOSE.match(t)
    if m:
        _, name, price, eur = m.groups()
        target = instrument(name)
        idx = next((i for i in range(len(j["open"]) - 1, -1, -1) if j["open"][i]["name"] == target), None)
        if idx is None:
            return f"Non trovo un'operazione aperta su {target}. Scrivi «diario» per vedere quelle aperte."
        trade = j["open"].pop(idx)
        exit_price = number(price)
        estimated = eur is None
        if estimated:
            fx = (eurusd() if eurusd else None) or 1.09
            value = (exit_price - trade["entry"]) * trade["side"] * trade["qty"] / fx
        else:
            value = number(eur)
        trade.update({"exit": exit_price, "eur": round(value, 2), "estimated": estimated, "closed_at": now.isoformat()})
        j["closed"] = (j["closed"] + [trade])[-500:]
        week = [c for c in j["closed"] if now - datetime.fromisoformat(c["closed_at"]) <= timedelta(days=7)]
        return (f"📒 Chiuso {trade['name']}: {_it(trade['entry'])} → {_it(exit_price)} · "
                f"{'✅' if value > 0 else '❌'} {_eur(value)}{' (stimato)' if estimated else ''}\n"
                f"Ultimi 7 giorni: {len(week)} operazioni · totale {_eur(sum(c['eur'] for c in week))}")
    return ""


def summary(state: dict[str, Any], now: datetime) -> str:
    j = state.get("user_journal") or {"open": [], "closed": []}
    lines = ["📒 IL TUO DIARIO"]
    if j["open"]:
        lines.append("Aperte:")
        lines += [f"• {'LONG' if o['side'] > 0 else 'SHORT'} {o['name']} {o['qty']:g} a {_it(o['entry'])}" for o in j["open"]]
    else:
        lines.append("Nessuna operazione aperta.")
    lines += week_lines(state, now)
    return "\n".join(lines)


def week_lines(state: dict[str, Any], now: datetime) -> list[str]:
    """Righe per il pagellino del sabato (vuote se il diario è vuoto)."""
    j = state.get("user_journal") or {}
    closed = j.get("closed") or []
    if not closed and not j.get("open"):
        return []
    week = [c for c in closed if now - datetime.fromisoformat(c["closed_at"]) <= timedelta(days=7)]
    wins = sum(1 for c in week if c["eur"] > 0)
    out = [f"📒 Le tue operazioni, ultimi 7 giorni: {len(week)} chiuse · vincenti {wins} · "
           f"totale {_eur(sum(c['eur'] for c in week))}"]
    by: dict[str, float] = {}
    for c in week:
        by[c["name"]] = by.get(c["name"], 0) + c["eur"]
    out += [f"   {k}: {_eur(v)}" for k, v in sorted(by.items(), key=lambda kv: -abs(kv[1]))]
    if closed:
        out.append(f"   Da quando usi il diario: {len(closed)} operazioni · {_eur(sum(c['eur'] for c in closed))}")
    return out

"""Sorveglianza delle azioni scelte dall'utente (investimento di lungo periodo, Trading 212 Invest).

Non compra e non vende niente: avvisa su Telegram solo quando serve.
* Trimestrale nuova (bilanci ufficiali SEC): ricavi e utile contro lo stesso trimestre
  dell'anno prima; avviso speciale se i ricavi calano due trimestri di fila.
* Prezzo sceso oltre il 25% dal prezzo di riferimento (acquisto, se indicato, altrimenti
  il prezzo del giorno in cui è iniziata la sorveglianza): un promemoria per ricontrollare.
* Pagellino del sabato: le azioni seguite (pesi uguali) contro VOO dalla data di partenza.

Perché queste tre (dicembre 2026): selezione "alla Buffett" (rendimento sul capitale alto per
5 anni, pochi debiti, prezzo basso rispetto a utili e cassa). Nel test 2013-2026 lo stesso
metodo ha reso circa il 12,9% l'anno contro il 14,2% dell'S&P 500: è una prova dal vivo,
non una garanzia.

Comandi Telegram: «segui RMD» · «segui INTU a 410» · «smetti CTSH» · «azioni».
"""
from __future__ import annotations

import json
import os
import re
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

DEFAULT = {"INTU": "Intuit", "RMD": "ResMed", "CTSH": "Cognizant"}
BENCHMARK = "VOO"
DROP_ALERT = 0.25
DROP_RESET = 0.15
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
REVENUE_TAGS = ("RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet")

FOLLOW = re.compile(r"^(?:/)?segui\s+([a-z][a-z.\-]{0,9})(?:\s+(?:a|@)\s*([\d.,]+))?\s*\$?$")
UNFOLLOW = re.compile(r"^(?:/)?smetti\s+([a-z][a-z.\-]{0,9})$")


def _ua() -> str:
    return os.getenv("SEC_USER_AGENT", "").strip() or "SPUTNIK stock watch"


def _get_json(url: str) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": _ua(), "Accept-Encoding": "identity"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def _number(text: str) -> float:
    t = text.strip()
    if "," in t and "." in t:
        t = t.replace(".", "").replace(",", ".")
    else:
        t = t.replace(",", ".")
    return float(t)


def _it(x: float, d: int = 2) -> str:
    return f"{x:,.{d}f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _bn(x: float) -> str:
    return f"{_it(x / 1e9)} mld $"


def _pct(x: float) -> str:
    return f"{x * 100:+.0f}%".replace(".", ",")


# ---------- dati ----------

def last_price(symbol: str) -> float | None:
    try:
        from sputnik_demo.data import fetch
        return fetch(symbol, range_="5d", interval="1d").last_price
    except Exception:  # noqa: BLE001
        return None


def quarters(facts: dict) -> list[dict]:
    """Trimestri (periodi di ~3 mesi) con ricavi e utile, dal più vecchio al più recente."""
    g = (facts.get("facts") or {}).get("us-gaap") or {}

    def series(tags: tuple[str, ...]) -> dict[str, float]:
        out: dict[str, float] = {}
        for tag in tags:
            for u in ((g.get(tag) or {}).get("units") or {}).get("USD", []):
                if "start" not in u or "end" not in u:
                    continue
                days = (date.fromisoformat(u["end"]) - date.fromisoformat(u["start"])).days
                if 80 < days < 100:
                    out.setdefault(u["end"], u["val"])
        return out

    rev, ni = series(REVENUE_TAGS), series(("NetIncomeLoss",))
    return [{"end": k, "rev": rev[k], "ni": ni.get(k)} for k in sorted(rev)]


def _year_before(rows: list[dict], end: str) -> dict | None:
    target = date.fromisoformat(end) - timedelta(days=365)
    best = min(rows, key=lambda r: abs((date.fromisoformat(r["end"]) - target).days), default=None)
    if best and abs((date.fromisoformat(best["end"]) - target).days) <= 20:
        return best
    return None


def quarter_report(name: str, symbol: str, rows: list[dict]) -> tuple[str, bool]:
    """Messaggio sulla trimestrale più recente e se i ricavi calano da due trimestri."""
    last = rows[-1]
    prev = _year_before(rows, last["end"])
    lines = [f"📑 TRIMESTRALE — {name} ({symbol})", f"Trimestre chiuso il {date.fromisoformat(last['end']):%d/%m/%Y}"]
    if prev:
        lines.append(f"• Ricavi {_bn(last['rev'])} · {_pct(last['rev'] / prev['rev'] - 1)} sull'anno prima")
        if last.get("ni") is not None and prev.get("ni"):
            ch = (last["ni"] - prev["ni"]) / abs(prev["ni"])
            lines.append(f"• Utile {_bn(last['ni'])} · {_pct(ch)} sull'anno prima")
    else:
        lines.append(f"• Ricavi {_bn(last['rev'])}")
    falling = False
    if len(rows) >= 2:
        p2 = _year_before(rows, rows[-2]["end"])
        falling = bool(prev and p2 and last["rev"] < prev["rev"] and rows[-2]["rev"] < p2["rev"])
    if falling:
        lines.append("⚠️ Ricavi in calo per il secondo trimestre di fila: il motivo per tenerla si indebolisce. "
                     "Ricontrolla prima di decidere (nessuna vendita automatica).")
    elif prev and last["rev"] >= prev["rev"]:
        lines.append("✅ Ricavi in crescita: la storia regge.")
    return "\n".join(lines), falling


# ---------- stato ----------

def _watch(state: dict) -> dict:
    w = state.get("stock_watch")
    if w is None:
        w = state["stock_watch"] = {"start": None, "items": {}}
        for sym, name in DEFAULT.items():
            w["items"][sym] = {"name": name}
    return w


def _ensure_start(w: dict, prices: Callable[[str], float | None], today: date) -> None:
    """Fissa la data e i prezzi di partenza (per il confronto con VOO e per l'avviso di calo)."""
    if not w.get("start"):
        w["start"] = today.isoformat()
    if "benchmark_start" not in w:
        p = prices(BENCHMARK)
        if p:
            w["benchmark_start"] = p
    for sym, item in w["items"].items():
        if "start_price" not in item:
            p = prices(sym)
            if p:
                item["start_price"] = p
                item.setdefault("start", today.isoformat())


# ---------- comandi Telegram ----------

def is_command(text: str) -> bool:
    t = " ".join(text.strip().lower().split())
    return bool(FOLLOW.match(t) or UNFOLLOW.match(t) or t in {"azioni", "/azioni"})


def handle(text: str, state: dict, prices: Callable[[str], float | None] = last_price,
           today: date | None = None) -> str:
    today = today or datetime.now(timezone.utc).date()
    w = _watch(state)
    t = " ".join(text.strip().lower().split())
    if t in {"azioni", "/azioni"}:
        return status(state, prices)
    m = FOLLOW.match(t)
    if m:
        sym = m.group(1).upper()
        item = w["items"].setdefault(sym, {"name": sym})
        if m.group(2):
            item["buy_price"] = _number(m.group(2))
        p = prices(sym)
        if p and "start_price" not in item:
            item["start_price"], item["start"] = p, today.isoformat()
        if not p and "start_price" not in item:
            return f"⚠️ Non trovo il prezzo di {sym}: controlla il simbolo (quello di Yahoo/borsa USA, es. RMD)."
        ref = item.get("buy_price") or item.get("start_price")
        return (f"👁️ Seguo {sym}. Prezzo di riferimento {_it(ref)} $: ti avviso alle trimestrali e se scende "
                f"oltre il {DROP_ALERT:.0%}. «smetti {sym}» per toglierla.")
    m = UNFOLLOW.match(t)
    if m:
        sym = m.group(1).upper()
        if w["items"].pop(sym, None) is None:
            return f"Non stavo seguendo {sym}. Scrivi «azioni» per l'elenco."
        return f"👋 Non seguo più {sym}."
    return ""


def status(state: dict, prices: Callable[[str], float | None] = last_price) -> str:
    w = _watch(state)
    if not w["items"]:
        return "👁️ Nessuna azione seguita. Scrivi «segui RMD» (o «segui RMD a 250» con il tuo prezzo)."
    lines = ["👁️ AZIONI SEGUITE"]
    for sym, item in w["items"].items():
        ref = item.get("buy_price") or item.get("start_price")
        p = prices(sym)
        tail = f" · {_pct(p / ref - 1)} dal riferimento {_it(ref)}" if p and ref else ""
        lines.append(f"• {item.get('name', sym)} ({sym}): {_it(p) + ' $' if p else 'prezzo non disponibile'}{tail}")
    lines.append("Comandi: «segui SIMBOLO [a PREZZO]» · «smetti SIMBOLO»")
    return "\n".join(lines)


# ---------- controllo giornaliero ----------

def daily_check(state: dict, send: Callable[[str], bool], now: datetime | None = None,
                prices: Callable[[str], float | None] = last_price,
                facts: Callable[[str], list[dict] | None] | None = None) -> int:
    """Una volta al giorno: trimestrali nuove e cali forti. Restituisce i messaggi inviati."""
    now = now or datetime.now(timezone.utc)
    today = now.date()
    w = _watch(state)
    if w.get("checked") == today.isoformat():
        return 0
    _ensure_start(w, prices, today)
    if facts is None:
        facts = _sec_quarters
    sent = 0
    for sym, item in w["items"].items():
        name = item.get("name", sym)
        try:
            rows = facts(sym)
        except Exception:  # noqa: BLE001
            rows = None
        if rows:
            last_end = rows[-1]["end"]
            if item.get("last_quarter") is None:
                item["last_quarter"] = last_end          # primo giro: memorizza senza avvisare
            elif last_end > item["last_quarter"]:
                text, _ = quarter_report(name, sym, rows)
                if send(text):
                    item["last_quarter"] = last_end
                    sent += 1
        ref = item.get("buy_price") or item.get("start_price")
        p = prices(sym)
        if p and ref:
            change = p / ref - 1
            if change <= -DROP_ALERT and not item.get("drop_alerted"):
                if send(f"📉 {name} ({sym}) è a {_it(p)} $, {_pct(change)} dal riferimento {_it(ref)} $.\n"
                        "Non è un ordine di vendita: è il momento di ricontrollare perché è scesa "
                        "(conti, notizie). Se i ricavi crescono ancora, i cali sono normali per un'azione."):
                    item["drop_alerted"] = True
                    sent += 1
            elif change > -DROP_RESET and item.get("drop_alerted"):
                item["drop_alerted"] = False
    w["checked"] = today.isoformat()
    return sent


_CIKS: dict[str, int] = {}


def _sec_quarters(symbol: str) -> list[dict] | None:
    if not _CIKS:
        for v in _get_json(TICKERS_URL).values():
            _CIKS.setdefault(str(v["ticker"]).upper(), int(v["cik_str"]))
    cik = _CIKS.get(symbol.upper())
    if not cik:
        return None
    return quarters(_get_json(FACTS_URL.format(cik=cik)))


# ---------- pagellino ----------

def week_lines(state: dict, prices: Callable[[str], float | None] = last_price) -> list[str]:
    w = state.get("stock_watch") or {}
    items = {s: i for s, i in (w.get("items") or {}).items() if i.get("start_price")}
    bench0 = w.get("benchmark_start")
    if not items or not bench0:
        return []
    changes = []
    rows = []
    for sym, item in items.items():
        p = prices(sym)
        if p:
            ch = p / item["start_price"] - 1
            changes.append(ch)
            rows.append(f"   {item.get('name', sym)}: {_pct(ch)}")
    b = prices(BENCHMARK)
    if not changes or not b:
        return []
    mine, bench = sum(changes) / len(changes), b / bench0 - 1
    verdict = "avanti" if mine > bench else "indietro"
    return ([f"👁️ Prova dal vivo dal {date.fromisoformat(w['start']):%d/%m/%Y}: le tue azioni (pesi uguali) "
             f"{_pct(mine)} contro VOO {_pct(bench)} → {verdict} di {_it(abs(mine - bench) * 100, 1)} punti"]
            + rows + ["   (prezzi senza dividendi; serve almeno un anno per giudicare)"])

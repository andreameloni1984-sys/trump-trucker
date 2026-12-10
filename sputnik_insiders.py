"""Acquisti dei manager di TUTTE le società USA (Form 4, codice P = acquisto in borsa con soldi propri).

A ogni giro legge l'elenco pubblico SEC degli ultimi Form 4 depositati, apre solo quelli nuovi e
registra gli acquisti di dirigenti e consiglieri. Due casi diventano un acquisto VIRTUALE del radar:
  * CLUSTER: almeno 2 dirigenti diversi della stessa società comprano entro 10 giorni (≥ 100.000 $ in tutto);
  * CEO: l'amministratore delegato o il direttore finanziario compra da solo per almeno 250.000 $.
Sono i segnali che gli studi sugli insider indicano come più informativi. Nessun ordine reale.
"""
from __future__ import annotations

import html
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

import sputnik_radar

FEED = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=4&company=&dateb=&owner=include"
        "&start={start}&count=100&output=atom")
MAX_PAGES = 4
MAX_FILINGS_PER_RUN = 40
CLUSTER_DAYS = 10
CLUSTER_MIN_INSIDERS = 2
CLUSTER_MIN_TOTAL = 100_000
CEO_MIN = 250_000
MIN_PER_INSIDER = 10_000
MIN_PRICE = 3.0
MAX_MESSAGES_PER_DAY = 5
CEO_WORDS = ("chief executive", "ceo", "chief financial", "cfo", "president")

Fetch = Callable[[str], bytes]


def _state(state: dict) -> dict:
    s = state.setdefault("insiders", {})
    for k, v in (("seen", []), ("queue", []), ("buys", {}), ("signals", {}), ("msg_day", {})):
        s.setdefault(k, v)
    return s


def parse_feed(text: str) -> list[tuple[str, str]]:
    """(cik emittente, numero documento) dei Form 4 nel feed, solo righe «(Issuer)», dal più recente."""
    out, seen = [], set()
    for entry in re.findall(r"<entry>(.*?)</entry>", text, re.S):
        if "(Issuer)" not in entry:
            continue
        cik = re.search(r"/edgar/data/(\d+)/", entry)
        acc = re.search(r"accession-number=([\d-]+)", entry)
        if cik and acc and acc.group(1) not in seen:
            seen.add(acc.group(1))
            out.append((cik.group(1), acc.group(1)))
    return out


def _tag(block: str, name: str) -> str:
    m = re.search(rf"<{name}>(.*?)</{name}>", block, re.S)
    if not m:
        return ""
    inner = m.group(1)
    v = re.search(r"<value>(.*?)</value>", inner, re.S)
    return html.unescape((v.group(1) if v else inner).strip())


def parse_form4(text: str) -> list[dict]:
    """Acquisti in borsa (codice P) di dirigenti/consiglieri da un Form 4 (testo completo del deposito)."""
    m = re.search(r"<ownershipDocument>(.*?)</ownershipDocument>", text, re.S)
    if not m:
        return []
    doc = m.group(1)
    ticker = _tag(doc, "issuerTradingSymbol").upper()
    issuer = _tag(doc, "issuerName")
    owner = _tag(doc, "rptOwnerName")
    rel = _tag(doc, "reportingOwnerRelationship") or doc
    is_dir = _tag(rel, "isDirector").lower() in {"1", "true"}
    is_off = _tag(rel, "isOfficer").lower() in {"1", "true"}
    title = _tag(rel, "officerTitle")
    if not ticker or not (is_dir or is_off) or ticker in {"NONE", "N/A"}:
        return []
    out = []
    for t in re.findall(r"<nonDerivativeTransaction>(.*?)</nonDerivativeTransaction>", doc, re.S):
        if _tag(t, "transactionCode").upper() != "P":
            continue
        try:
            shares = float(_tag(t, "transactionShares") or 0)
            price = float(_tag(t, "transactionPricePerShare") or 0)
        except ValueError:
            continue
        if shares <= 0 or price < MIN_PRICE:
            continue
        out.append({"ticker": ticker, "issuer": issuer, "owner": owner, "title": title or ("consigliere" if is_dir else "dirigente"),
                    "date": _tag(t, "transactionDate")[:10], "shares": shares, "price": price, "value": shares * price})
    return out


def poll(state: dict, fetch: Fetch, now: datetime | None = None) -> int:
    """Legge il feed SEC e apre i Form 4 nuovi. Restituisce quanti acquisti ha trovato."""
    now = now or datetime.now(timezone.utc)
    s = _state(state)
    seen = set(s["seen"])
    first_run = not s["seen"]
    new: list[tuple[str, str]] = []
    for page in range(MAX_PAGES):
        rows = parse_feed(fetch(FEED.format(start=page * 100)).decode("latin-1", "replace"))
        fresh = [r for r in rows if r[1] not in seen]
        new += fresh
        seen.update(acc for _, acc in fresh)
        if len(fresh) < len(rows) or not rows or first_run:
            break
    s["seen"] = (s["seen"] + [acc for _, acc in new])[-2000:]
    if first_run:
        return 0   # primo avvio: niente arretrati
    s["queue"] = (s["queue"] + [list(r) for r in reversed(new)])[-400:]
    found = 0
    todo, s["queue"] = s["queue"][:MAX_FILINGS_PER_RUN], s["queue"][MAX_FILINGS_PER_RUN:]
    for i, (cik, acc) in enumerate(todo):
        url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/{acc}.txt"
        try:
            text = fetch(url).decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001 — limite SEC: rimetti in coda e riprova
            s["queue"] = todo[i:] + s["queue"]
            print(f"SPUTNIK MANAGER: SEC non disponibile ({type(exc).__name__}), riprovo al prossimo giro", flush=True)
            break
        for b in parse_form4(text):
            b["acc"] = acc
            s["buys"].setdefault(b["ticker"], []).append(b)
            found += 1
    # Gli acquisti restano nello stato per 120 giorni: il riepilogo mensile
    # (sputnik_monthly.py) deve poter misurare a 20 giorni di borsa anche gli acquisti
    # di inizio novembre. Il segnale di cluster usa solo CLUSTER_DAYS, quindi non cambia.
    cutoff = (now.date() - timedelta(days=120)).isoformat()
    for t in list(s["buys"]):
        s["buys"][t] = [b for b in s["buys"][t] if b["date"] >= cutoff]
        if not s["buys"][t]:
            del s["buys"][t]
    return found


def _role(title: str) -> str:
    """Ruolo come lo scrive il Form 4: CEO, CFO, presidente o dirigente generico."""
    t = (title or "").lower()
    if "chief executive" in t or re.search(r"\bceo\b", t):
        return "CEO"
    if "chief financial" in t or re.search(r"\bcfo\b", t):
        return "CFO"
    if "president" in t:
        return "presidente"
    return "dirigente"


def _money(v: float) -> str:
    return f"{v / 1e6:.1f} mln $".replace(".", ",") if v >= 1e6 else f"{v / 1e3:.0f} mila $"


def signals(state: dict, now: datetime | None = None, **kw) -> list[str]:
    """Cluster e grandi acquisti dei capi azienda → acquisti virtuali del radar (100 € l'uno)."""
    now = now or datetime.now(timezone.utc)
    s = _state(state)
    today = now.date()
    out = []
    for ticker, buys in s["buys"].items():
        last = s["signals"].get(ticker)
        if last and (today - date.fromisoformat(last)).days < 30:
            continue
        recent = [b for b in buys if b["date"] and (today - date.fromisoformat(b["date"])).days <= CLUSTER_DAYS]
        per: dict[str, dict] = {}
        for b in recent:
            p = per.setdefault(b["owner"], {"value": 0.0, "title": b["title"]})
            p["value"] += b["value"]
        per = {o: p for o, p in per.items() if p["value"] >= MIN_PER_INSIDER}
        total = sum(p["value"] for p in per.values())
        kind = None
        if len(per) >= CLUSTER_MIN_INSIDERS and total >= CLUSTER_MIN_TOTAL:
            kind = "CLUSTER"
        elif any(p["value"] >= CEO_MIN and any(w in p["title"].lower() for w in CEO_WORDS) for p in per.values()):
            kind = "CEO"
        if not kind:
            continue
        s["signals"][ticker] = today.isoformat()
        who_txt = ", ".join(f"{p['title']} {_money(p['value'])}" for p in sorted(per.values(), key=lambda p: -p["value"])[:4])
        issuer = recent[-1]["issuer"].title()
        if kind == "CEO":
            top = max(per.values(), key=lambda p: p["value"])
            who = f"{_role(top['title'])} di {issuer}"
        else:
            who = f"{len(per)} dirigenti di {issuer}"
        msg = sputnik_radar.buy(state, key=f"{kind}|{ticker}|{today.isoformat()}", who=who,
                                ticker=ticker, name=issuer, source=kind,
                                reason=f"{len(per)} {'dirigenti' if len(per) > 1 else 'dirigente'} con soldi propri: {who_txt}",
                                now=now, **kw)
        if not msg:
            continue
        day = today.isoformat()
        n = s["msg_day"].get(day, 0)
        s["msg_day"] = {day: n + 1}
        if n < MAX_MESSAGES_PER_DAY:
            out.append(msg)
    return out

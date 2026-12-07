"""Radar dei grandi investitori: portafoglio VIRTUALE che copia gli acquisti pubblici.

Ogni volta che un investitore seguito da Sputnik (Buffett, Ackman, Icahn, Burry, ...) compra:
  * Form 4 (acquisto, 2 giorni di ritardo),
  * nuovo 13D/13G (quota oltre il 5%, circa 10 giorni),
  * nuova posizione nel portafoglio trimestrale 13F (fino a 45 giorni; solo le prime 3 per valore),
il radar "compra" virtualmente 100 € (10% di un capitale virtuale di 1.000 €), annuncia l'acquisto su
Telegram come se fosse vero e controlla il risultato dopo 1 settimana, 1 mese e 3 mesi (vendita virtuale).

Dal modulo sputnik_insiders arrivano anche gli acquisti dei manager di tutte le società USA
(più dirigenti insieme, o il capo azienda per almeno 250.000 $).

Inoltre, una volta al giorno dopo la chiusura di Wall Street, avvisa se un titolo posseduto da questi
investitori ha un volume anomalo. Nessun ordine reale: è una simulazione per misurare se copiare conviene.
"""
from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

CAPITAL_EUR = float(os.getenv("RADAR_CAPITAL_EUR", "1000") or 1000)
BUY_PCT = float(os.getenv("RADAR_BUY_PCT", "10") or 10)
# Costi simulati per lato (entrata e uscita). Spread: ipotesi prudente per titoli USA grandi, non misurato.
# Commissione di cambio EUR→USD: 0,15% sul conto Invest di Trading 212 (documento ufficiale costi).
SPREAD_PCT = float(os.getenv("RADAR_SPREAD_PCT", "0.10") or 0.10)
FX_FEE_PCT = float(os.getenv("RADAR_FX_FEE_PCT", "0.15") or 0.15)
BENCHMARK = "SPY"
HOLD_DAYS = 90
CHECKPOINTS = (("1 settimana", 7), ("1 mese", 30), ("3 mesi", HOLD_DAYS))
TOP_13F_NEW = 3
VOLUME_RATIO = 3.0
VOLUME_HOUR_ROME = 22
FOOTER = "🧪 Simulazione del radar: nessun ordine vero. Dopo 3 mesi vediamo se copiare conviene."

SOURCE_LABEL = {"FORM4": "Form 4 · comunicato entro 2 giorni", "13D": "13D · quota oltre il 5%, intenzioni attive",
                "13G": "13G · quota oltre il 5%, investimento passivo",
                "13F": "13F · portafoglio trimestrale, fino a 45 giorni di ritardo",
                "CLUSTER": "Form 4 · più dirigenti della stessa società comprano con soldi propri",
                "CEO": "Form 4 · il capo dell'azienda compra con soldi propri"}

PriceFn = Callable[[str], "float | None"]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _it(x: float, d: int = 2) -> str:
    return f"{x:,.{d}f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _radar(state: dict) -> dict:
    r = state.setdefault("radar", {})
    for k, v in (("open", {}), ("closed", []), ("holdings13f", {}), ("vol_alerts", {})):
        r.setdefault(k, v)
    return r


# ----------------------------------------------------------------------------- prezzi e simboli

def _get_json(url: str, ua: str = "Mozilla/5.0", data: bytes | None = None) -> Any:
    req = urllib.request.Request(url, data=data, headers={"User-Agent": ua})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def yahoo_price(symbol: str) -> float | None:
    try:
        j = _get_json(f"https://query2.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?range=5d&interval=1d")
        p = j["chart"]["result"][0]["meta"].get("regularMarketPrice")
        return float(p) if p else None
    except Exception:  # noqa: BLE001
        return None


def yahoo_daily(symbol: str) -> tuple[list[float], list[float]] | None:
    """(chiusure, volumi) giornalieri degli ultimi 3 mesi."""
    try:
        j = _get_json(f"https://query2.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?range=3mo&interval=1d")
        q = j["chart"]["result"][0]["indicators"]["quote"][0]
        rows = [(c, v) for c, v in zip(q["close"], q["volume"]) if c and v]
        return [c for c, _ in rows], [float(v) for _, v in rows]
    except Exception:  # noqa: BLE001
        return None


def cusip_to_ticker(cusip: str) -> str | None:
    """Simbolo di borsa USA da un CUSIP (ricerca pubblica di Yahoo)."""
    if not cusip:
        return None
    try:
        j = _get_json(f"https://query2.finance.yahoo.com/v1/finance/search?q={urllib.parse.quote(cusip)}&quotesCount=3")
        for q in j.get("quotes") or []:
            sym = str(q.get("symbol") or "")
            if q.get("quoteType") == "EQUITY" and sym and "." not in sym:
                return sym
    except Exception:  # noqa: BLE001
        pass
    return None


_TICKERS: dict[str, str] | None = None


def cik_to_ticker(cik: str, ua: str) -> str | None:
    global _TICKERS
    if _TICKERS is None:
        try:
            raw = _get_json("https://www.sec.gov/files/company_tickers.json", ua)
            _TICKERS = {str(v["cik_str"]).zfill(10): v["ticker"] for v in raw.values()}
        except Exception:  # noqa: BLE001
            _TICKERS = {}
    return _TICKERS.get(str(cik).zfill(10))


def eurusd() -> float | None:
    return yahoo_price("EURUSD=X")


# ----------------------------------------------------------------------------- 13D / 13G

def parse_schedule_xml(text: str) -> dict:
    """Società, quota e scopo dichiarato da un 13D/13G in formato XML (schema SEC dal 2024)."""
    def tag(name: str) -> str:
        m = re.search(rf"<{name}>(.*?)</{name}>", text, re.S | re.I)
        return re.sub(r"\s+", " ", m.group(1)).strip() if m else ""
    return {"issuer_cik": tag("issuerCIK") or tag("issuerCik"), "issuer": tag("issuerName"),
            "percent": tag("percentOfClass") or tag("classPercent"), "purpose": tag("transactionPurpose")}


def schedule_details(event: Any, ua: str, fetch: Callable[[str, str], bytes]) -> dict:
    acc = str(event.accession)
    base = f"https://www.sec.gov/Archives/edgar/data/{int(event.cik)}/{acc.replace('-', '')}/"
    doc = str(event.primary_document or "").split("/")[-1]
    info: dict = {}
    if doc.lower().endswith(".xml"):
        try:
            info = parse_schedule_xml(fetch(base + doc, ua).decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            info = {}
    if not info.get("issuer_cik"):
        try:
            head = fetch(base + f"{acc}-index-headers.html", ua).decode("utf-8", "replace")
            part = head.split("SUBJECT COMPANY", 1)[1]
            m = re.search(r"CENTRAL INDEX KEY:\s*(\d+)", part)
            n = re.search(r"COMPANY CONFORMED NAME:\s*([^\n<]+)", part)
            info["issuer_cik"] = m.group(1) if m else ""
            info.setdefault("issuer", n.group(1).strip() if n else "")
        except Exception:  # noqa: BLE001
            pass
    return info


PURPOSE_IT = (
    (("undervalued", "undervaluation"), "ritiene il titolo sottovalutato"),
    (("strategic alternative", "sale of the issuer", "potential sale", "merger"), "spinge per una vendita o fusione della società"),
    (("board", "director", "nominate"), "vuole influire sul consiglio di amministrazione"),
    (("management",), "critica o vuole cambiare il management"),
    (("buyback", "repurchase", "dividend", "capital allocation", "return capital"), "chiede buyback, dividendi o un uso diverso della cassa"),
    (("spin-off", "spin off", "separation"), "chiede di separare una parte dell'azienda"),
)


def purpose_it(text: str) -> str:
    """Riassunto in italiano dello scopo dichiarato in un 13D (parole chiave, senza inventare)."""
    low = str(text or "").lower()
    found = [it for words, it in PURPOSE_IT if any(w in low for w in words)]
    if found:
        return "; ".join(found)
    return "investimento (nessuna richiesta particolare dichiarata)" if low else ""


# ----------------------------------------------------------------------------- acquisti virtuali

def buy(state: dict, *, key: str, who: str, ticker: str, name: str, source: str, reason: str = "", url: str = "",
        now: datetime | None = None, price: PriceFn = yahoo_price, fx: Callable[[], float | None] = eurusd) -> str | None:
    """Apre una posizione virtuale e restituisce il messaggio Telegram (None se già aperta o senza prezzo)."""
    now = now or _now()
    r = _radar(state)
    if key in r["open"] or any(c.get("key") == key for c in r["closed"]):
        return None
    p = price(ticker)
    rate = fx() or 1.08
    if not p:
        return None
    eur = CAPITAL_EUR * BUY_PCT / 100
    # Entrata: la commissione di cambio riduce i euro investiti, lo spread alza il prezzo pagato.
    shares = eur * (1 - FX_FEE_PCT / 100) * rate / (p * (1 + SPREAD_PCT / 100))
    bench = price(BENCHMARK)
    r["open"][key] = {"key": key, "who": who, "ticker": ticker, "name": name, "source": source,
                      "reason": reason[:300], "opened_at": now.isoformat(), "price": p, "eurusd": rate,
                      "eur": eur, "shares": shares, "checks": {}, "bench_price": bench}
    lines = ["🛰️ RADAR SPUTNIK — ACQUISTO VIRTUALE", "",
             f"👤 {who} ha comprato {name} ({ticker})",
             f"📄 {SOURCE_LABEL.get(source, source)}",
             f"💶 Compro {_it(eur, 0)} € di {ticker} a {_it(p)} $ ({_it(shares, 3)} azioni)",
             f"🧾 Costi simulati: spread {_it(SPREAD_PCT)}% e cambio {_it(FX_FEE_PCT)}%, in entrata e in uscita"]
    if reason:
        lines.append(f"📌 Motivo: {reason[:300]}")
    if url:
        lines.append(f"🔗 {url}")
    lines += ["⏳ Controllo dopo 1 settimana e 1 mese; vendita virtuale dopo 3 mesi.", "", FOOTER]
    return "\n".join(lines)


def _value(pos: dict, p: float, rate: float) -> tuple[float, float]:
    """(valore netto in €, guadagno in €) a un dato prezzo e cambio, dopo spread e cambio in uscita."""
    proceeds_usd = pos["shares"] * p * (1 - SPREAD_PCT / 100)
    val = proceeds_usd / rate * (1 - FX_FEE_PCT / 100)
    return val, val - pos["eur"]


def on_moves(state: dict, moves: list[dict], **kw) -> list[str]:
    """Acquisti Form 4 nuovi (non insider di altre società) → acquisti virtuali."""
    out = []
    for m in moves:
        if m.get("kind") != "TRADE" or m.get("action") != "ACQUISTATO" or m.get("insider"):
            continue
        tick = re.search(r"\(([A-Z.\-]{1,6})\)\s*$", str(m.get("issuer") or ""))
        if not tick:
            continue
        ticker = tick.group(1)
        name = re.sub(r"\s*\([A-Z.\-]{1,6}\)\s*$", "", str(m.get("issuer") or ticker))
        val = f"acquisto di circa {_it(m['value'] / 1e6, 1)} milioni di $" if m.get("value") else ""
        msg = buy(state, key=f"F4|{m.get('cik')}|{ticker}|{m.get('date')}", who=m.get("who", "?"),
                  ticker=ticker, name=name, source="FORM4", reason=val, url=m.get("url", ""), **kw)
        if msg:
            out.append(msg)
    return out


def on_schedules(state: dict, events: list[Any], label: Callable[[str, str], str], ua: str,
                 fetch: Callable[[str, str], bytes], **kw) -> list[str]:
    """Nuovi 13D/13G (non gli aggiornamenti) → acquisti virtuali."""
    out = []
    for e in events:
        form = str(e.form).upper().replace("SCHEDULE", "SC").strip()
        if form not in {"SC 13D", "SC 13G"}:
            continue
        info = schedule_details(e, ua, fetch)
        ticker = cik_to_ticker(info.get("issuer_cik", ""), ua) if info.get("issuer_cik") else None
        if not ticker:
            continue
        pct = f"quota {info['percent'].replace('.', ',')}% della società" if info.get("percent") else ""
        why = "; ".join(x for x in (pct, purpose_it(info.get("purpose", ""))) if x)
        msg = buy(state, key=f"SC|{e.accession}", who=label(e.cik, e.company), ticker=ticker,
                  name=info.get("issuer") or ticker, source="13D" if "13D" in form else "13G",
                  reason=why, url=getattr(e, "source_url", ""), **kw)
        if msg:
            out.append(msg)
    return out


def on_13f(state: dict, records: list[Any], fresh_ids: set[str], label: Callable[[str, str], str],
           to_ticker: Callable[[str], str | None] = cusip_to_ticker, **kw) -> list[str]:
    """Nuove posizioni nel 13F rispetto al trimestre precedente: compra le prime 3 per valore."""
    r = _radar(state)
    by_event: dict[str, list[Any]] = {}
    for x in records:
        if getattr(x, "source_kind", "") == "13F_POSITION" and str(x.form).upper() == "13F-HR":
            by_event.setdefault(x.event_id, []).append(x)
    out = []
    for eid, rows in sorted(by_event.items(), key=lambda kv: kv[1][0].filing_date):
        cik = str(rows[0].cik).zfill(10)
        h = holdings_from_records(rows)
        held, cusips = h["held"], h["names"]
        prev = r["holdings13f"].get(cik)
        if prev is not None and prev.get("filed", "") > rows[0].filing_date:
            continue   # documento più vecchio di quello già in memoria
        r["holdings13f"][cik] = h
        if prev is None or eid not in fresh_ids or prev.get("filed", "") >= rows[0].filing_date:
            continue   # primo trimestre visto: solo base di confronto
        new = sorted((k for k in held if k not in prev.get("held", {})), key=lambda k: -held[k])
        bought = 0
        for k in new:
            if bought >= TOP_13F_NEW:
                break
            ticker = to_ticker(k) if re.fullmatch(r"[0-9A-Z]{9}", k) else None
            if not ticker:
                continue
            msg = buy(state, key=f"13F|{cik}|{k}|{rows[0].filing_date}", who=label(cik, rows[0].company),
                      ticker=ticker, name=cusips[k].title(), source="13F",
                      reason="nuova posizione nel portafoglio trimestrale", **kw)
            if msg:
                out.append(msg)
                bought += 1
    return out


def holdings_from_records(rows: list[Any]) -> dict:
    held: dict[str, float] = {}
    names: dict[str, str] = {}
    for x in rows:
        k = getattr(x, "cusip", "") or x.security
        try:
            held[k] = held.get(k, 0.0) + float(str(x.price).replace(",", ""))
        except ValueError:
            held.setdefault(k, 0.0)
        names[k] = x.security
    return {"filed": rows[0].filing_date if rows else "", "held": held, "names": names}


def seed(state: dict, ciks: list[str], latest: Callable[[str], list[Any]]) -> int:
    """Una sola volta: ultimo 13F di ogni investitore come base di confronto (e per i volumi anomali)."""
    r = _radar(state)
    done = r.setdefault("seeded", [])
    n = 0
    for cik in ciks:
        cik = str(cik).zfill(10)
        if cik in done:
            continue
        try:
            rows = latest(cik)
        except Exception:  # noqa: BLE001 — riprova al prossimo giro
            continue
        done.append(cik)
        if rows and cik not in r["holdings13f"]:
            r["holdings13f"][cik] = holdings_from_records(rows)
            n += 1
    return n


# ----------------------------------------------------------------------------- controlli e chiusure

def check(state: dict, now: datetime | None = None, price: PriceFn = yahoo_price,
          fx: Callable[[], float | None] = eurusd) -> list[str]:
    """Aggiorna i controlli a 1 settimana / 1 mese e chiude dopo 3 mesi."""
    now = now or _now()
    r = _radar(state)
    out, rate = [], None
    for key, pos in list(r["open"].items()):
        age = (now - datetime.fromisoformat(pos["opened_at"])).days
        due = [(lab, d) for lab, d in CHECKPOINTS if age >= d and lab not in pos["checks"]]
        if not due:
            continue
        p = price(pos["ticker"])
        rate = rate or fx() or pos["eurusd"]
        if not p:
            continue
        val, gain = _value(pos, p, rate)
        for lab, d in due:
            pos["checks"][lab] = round(gain, 2)
        if age >= HOLD_DAYS:
            bench_now = price(BENCHMARK)
            bench_ret = (bench_now / pos["bench_price"] - 1) if (bench_now and pos.get("bench_price")) else None
            pos.update({"closed_at": now.isoformat(), "exit": p, "gain": round(gain, 2),
                        "bench_return": round(bench_ret, 4) if bench_ret is not None else None})
            r["closed"].append(r["open"].pop(key))
            icon = "✅" if gain > 0 else "❌"
            lines = [
                "🛰️ RADAR SPUTNIK — VENDITA VIRTUALE DOPO 3 MESI", "",
                f"{icon} {pos['name']} ({pos['ticker']}), copiato da {pos['who']}",
                f"Comprato a {_it(pos['price'])} $ · venduto a {_it(p)} $",
                f"Risultato: {gain:+.2f} € su {_it(pos['eur'], 0)} € ({gain / pos['eur']:+.1%}), costi inclusi".replace(".", ","),
            ]
            if bench_ret is not None:
                lines.append(f"Stesso periodo, S&P 500 (SPY): {bench_ret:+.1%}".replace(".", ","))
            out.append("\n".join(lines + ["", FOOTER]))
    return out


def volume_alerts(state: dict, now: datetime | None = None, daily: Callable[[str], Any] = yahoo_daily,
                  to_ticker: Callable[[str], str | None] = cusip_to_ticker,
                  label: Callable[[str, str], str] = lambda c, n: n) -> list[str]:
    """Dopo la chiusura USA: titoli dei grandi (prime 5 posizioni 13F + radar aperto) con volume ≥ 3× la media."""
    from zoneinfo import ZoneInfo
    now = now or _now()
    local = now.astimezone(ZoneInfo("Europe/Rome"))
    r = _radar(state)
    today = local.date().isoformat()
    if local.weekday() >= 5 or local.hour < VOLUME_HOUR_ROME or r.get("vol_date") == today:
        return []
    r["vol_date"] = today
    owners: dict[str, set[str]] = {}
    tmap = r.setdefault("cusip_tickers", {})
    for cik, h in r["holdings13f"].items():
        top = sorted(h.get("held", {}).items(), key=lambda kv: -kv[1])[:5]
        for k, _ in top:
            if k not in tmap:
                tmap[k] = (to_ticker(k) if re.fullmatch(r"[0-9A-Z]{9}", k) else None) or ""
            if tmap[k]:
                owners.setdefault(tmap[k], set()).add(label(cik, cik).split(" · ")[0])
    for pos in r["open"].values():
        owners.setdefault(pos["ticker"], set()).add(pos["who"].split(" · ")[0])
    out = []
    for ticker, who in sorted(owners.items())[:60]:
        if r["vol_alerts"].get(ticker) == today:
            continue
        d = daily(ticker)
        if not d or len(d[1]) < 21:
            continue
        closes, vols = d
        avg = sum(vols[-21:-1]) / 20
        if avg <= 0 or vols[-1] < VOLUME_RATIO * avg:
            continue
        r["vol_alerts"][ticker] = today
        move = closes[-1] / closes[-2] - 1 if closes[-2] else 0.0
        out.append("\n".join([
            "🛰️ RADAR SPUTNIK — VOLUME ANOMALO", "",
            f"📈 {ticker}: scambiate {vols[-1] / avg:.1f} volte le azioni di un giorno normale · prezzo {move:+.1%}".replace(".", ","),
            f"👤 Lo possiedono: {', '.join(sorted(who))}",
            "Qualcuno di grosso sta comprando o vendendo: si saprà chi solo con i documenti SEC dei prossimi giorni.",
            "", "ℹ️ Solo informazione, nessun acquisto virtuale."]))
    return out


# ----------------------------------------------------------------------------- pagella

def week_lines(state: dict, price: PriceFn = yahoo_price, fx: Callable[[], float | None] = eurusd) -> list[str]:
    r = _radar(state)
    if not r["open"] and not r["closed"]:
        return ["🛰️ Radar dei grandi: nessun acquisto copiato finora."]
    rate = fx() or 1.08
    lines = ["🛰️ RADAR DEI GRANDI — portafoglio virtuale (100 € a copia)"]
    tot_in = tot_gain = 0.0
    by_src: dict[str, list[float]] = {}
    for pos in r["open"].values():
        p = price(pos["ticker"])
        if not p:
            continue
        _, gain = _value(pos, p, rate)
        tot_in += pos["eur"]
        tot_gain += gain
        by_src.setdefault(pos["source"], []).append(gain)
        days = (_now() - datetime.fromisoformat(pos["opened_at"])).days
        lines.append(f"• {pos['ticker']} (da {pos['who'].split(' · ')[0]}, {days} gg): {gain:+.2f} €".replace(".", ","))
    for c in r["closed"]:
        tot_in += c["eur"]
        tot_gain += c["gain"]
        by_src.setdefault(c["source"], []).append(c["gain"])
    sign = "+" if tot_gain >= 0 else ""
    lines.append(f"Aperte {len(r['open'])} · chiuse {len(r['closed'])} · investito {_it(tot_in, 0)} € · "
                 f"risultato {sign}{_it(tot_gain)} €")
    for src, gains in sorted(by_src.items()):
        wins = sum(1 for g in gains if g > 0)
        lines.append(f"   {src}: {len(gains)} copie, positive {wins}, totale {_it(sum(gains))} €")
    return lines

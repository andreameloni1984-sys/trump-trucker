from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import sputnik_radar as R

NOW = datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc)
price = lambda sym: 50.0          # noqa: E731
fx = lambda: 1.25                 # noqa: E731


def test_form4_purchase_becomes_virtual_buy_of_100_eur():
    st = {}
    moves = [{"kind": "TRADE", "action": "ACQUISTATO", "insider": False, "cik": "0001067983",
              "who": "Warren Buffett · Berkshire Hathaway", "issuer": "Occidental Petroleum (OXY)",
              "date": "2026-12-02", "value": 120e6, "url": "https://sec.gov/x"},
             {"kind": "TRADE", "action": "VENDUTO", "insider": False, "issuer": "Centuri (CTRI)", "date": "2026-12-01"}]
    msgs = R.on_moves(st, moves, now=NOW, price=price, fx=fx)
    assert len(msgs) == 1 and "ACQUISTO VIRTUALE" in msgs[0] and "100 € di OXY" in msgs[0]
    pos = st["radar"]["open"]["F4|0001067983|OXY|2026-12-02"]
    # costi: cambio 0,15% sui euro, spread 0,10% sul prezzo pagato
    assert pos["eur"] == 100 and abs(pos["shares"] - 100 * (1 - 0.0015) * 1.25 / (50 * (1 + 0.0010))) < 1e-9
    assert "Costi simulati" in msgs[0]
    assert R.on_moves(st, moves, now=NOW, price=price, fx=fx) == []     # niente doppioni


def rec(cusip, value, filed, eid, form="13F-HR"):
    return SimpleNamespace(source_kind="13F_POSITION", form=form, event_id=eid, cik="1067983",
                           company="BERKSHIRE", cusip=cusip, security=f"TITOLO {cusip}", price=str(value),
                           filing_date=filed)


def test_13f_new_positions_top3_after_baseline():
    st = {}
    label = lambda c, n: "Warren Buffett · Berkshire"   # noqa: E731
    base = [rec("037833100", 100, "2026-08-14", "q2")]
    assert R.on_13f(st, base, {"q2"}, label, to_ticker=lambda c: "AAPL", now=NOW, price=price, fx=fx) == []
    new = [rec("037833100", 100, "2026-11-14", "q3")] + [rec(f"00000000{i}", v, "2026-11-14", "q3")
                                                         for i, v in enumerate((5, 40, 30, 20))]
    msgs = R.on_13f(st, new, {"q3"}, label, to_ticker=lambda c: "T" + c[-1], now=NOW, price=price, fx=fx)
    assert len(msgs) == 3 and {p["ticker"] for p in st["radar"]["open"].values()} == {"T1", "T2", "T3"}


def test_checkpoints_and_close_after_three_months():
    st = {}
    R.buy(st, key="k", who="Bill Ackman · Pershing", ticker="UBER", name="Uber", source="13D",
          now=NOW - timedelta(days=91), price=price, fx=fx)
    msgs = R.check(st, now=NOW, price=lambda s: 60.0, fx=fx)
    c = st["radar"]["closed"][0]
    shares = 100 * (1 - 0.0015) * 1.25 / (50 * (1 + 0.0010))
    expected = shares * 60 * (1 - 0.0010) / 1.25 * (1 - 0.0015) - 100      # uscita: spread e cambio
    assert not st["radar"]["open"] and abs(c["gain"] - expected) < 0.01 and set(c["checks"]) == {"1 settimana", "1 mese", "3 mesi"}
    assert "VENDITA VIRTUALE" in msgs[0] and "costi inclusi" in msgs[0]
    assert "S&P 500 (SPY): +20,0%" in msgs[0]                              # benchmark: 50 → 60 nello stesso periodo
    lines = R.week_lines(st, price=price, fx=fx)
    assert "chiuse 1" in lines[1] and f"+{expected:.2f}".replace(".", ",") in lines[1]


def test_volume_alert_once_per_day_after_us_close():
    st = {"radar": {"holdings13f": {"0001067983": {"filed": "2026-11-14", "held": {"037833100": 1.0}, "names": {}}}}}
    daily = lambda s: ([100.0] * 20 + [104.0], [1e6] * 20 + [5e6])     # noqa: E731
    late = datetime(2026, 12, 3, 22, 30, tzinfo=timezone.utc)       # 23:30 a Roma, giovedì
    msgs = R.volume_alerts(st, now=late, daily=daily, to_ticker=lambda c: "AAPL", label=lambda c, n: "Warren Buffett · B")
    assert len(msgs) == 1 and "AAPL" in msgs[0] and "Warren Buffett" in msgs[0]
    assert R.volume_alerts(st, now=late, daily=daily, to_ticker=lambda c: "AAPL") == []


def test_schedule_xml_and_italian_purpose():
    xml = ("<issuerCIK>0001779128</issuerCIK><issuerName>Strata</issuerName><percentOfClass>5.8</percentOfClass>"
           "<transactionPurpose>believe the stock is undervalued; explore strategic alternatives</transactionPurpose>")
    info = R.parse_schedule_xml(xml)
    assert info["issuer_cik"] == "0001779128" and info["percent"] == "5.8"
    assert R.purpose_it(info["purpose"]) == "ritiene il titolo sottovalutato; spinge per una vendita o fusione della società"


def test_insider_role_label_matches_form4_title():
    import sputnik_insiders as I
    assert I._role("Chief Executive Officer") == "CEO"
    assert I._role("President and CEO") == "CEO"
    assert I._role("Chief Financial Officer") == "CFO"
    assert I._role("President") == "presidente"
    assert I._role("Director") == "dirigente"

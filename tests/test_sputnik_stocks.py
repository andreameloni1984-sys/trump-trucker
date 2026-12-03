from datetime import datetime, timezone, date

import sputnik_stocks as ss


def prices_from(table):
    return lambda sym: table.get(sym)


def q(end, rev, ni):
    return {"end": end, "rev": rev, "ni": ni}


ROWS = [q("2025-06-30", 100e6, 10e6), q("2025-09-30", 110e6, 11e6),
        q("2026-06-30", 108e6, 9e6), q("2026-09-30", 120e6, 13e6)]


def test_quarters_parses_three_month_periods_only():
    facts = {"facts": {"us-gaap": {
        "Revenues": {"units": {"USD": [
            {"start": "2026-07-01", "end": "2026-09-30", "val": 5},
            {"start": "2026-01-01", "end": "2026-09-30", "val": 15}]}},
        "NetIncomeLoss": {"units": {"USD": [{"start": "2026-07-01", "end": "2026-09-30", "val": 1}]}}}}}
    assert ss.quarters(facts) == [{"end": "2026-09-30", "rev": 5, "ni": 1}]


def test_quarter_report_growth_and_two_quarter_decline():
    text, falling = ss.quarter_report("Intuit", "INTU", ROWS)
    assert "+9%" in text and "+18%" in text and not falling and "crescita" in text
    down = [q("2025-06-30", 100e6, 10e6), q("2025-09-30", 110e6, 11e6),
            q("2026-06-30", 95e6, 9e6), q("2026-09-30", 100e6, 8e6)]
    text, falling = ss.quarter_report("Intuit", "INTU", down)
    assert falling and "secondo trimestre di fila" in text


def test_default_watch_and_commands():
    st = {}
    p = prices_from({"RMD": 250.0, "AAPL": 200.0, "INTU": 400.0, "CTSH": 70.0})
    assert "ResMed" in ss.status(st, p)
    assert ss.is_command("segui AAPL a 190,5") and ss.is_command("azioni") and not ss.is_command("compro oro 1 a 2")
    reply = ss.handle("segui AAPL a 190,5", st, p, today=date(2026, 12, 3))
    assert "AAPL" in reply and "190,50" in reply
    assert st["stock_watch"]["items"]["AAPL"]["buy_price"] == 190.5
    assert "Non seguo più CTSH" in ss.handle("smetti ctsh", st, p)
    assert "CTSH" not in st["stock_watch"]["items"]
    assert "controlla il simbolo" in ss.handle("segui ZZZZ", st, p)


def test_daily_check_first_run_silent_then_alerts_once():
    st = {}
    sent = []
    send = lambda t: sent.append(t) or True  # noqa: E731
    table = {"INTU": 400.0, "RMD": 250.0, "CTSH": 70.0, "VOO": 600.0}
    facts = lambda sym: ROWS[:3]  # noqa: E731
    now = datetime(2026, 12, 3, 10, tzinfo=timezone.utc)
    assert ss.daily_check(st, send, now, prices_from(table), facts) == 0
    assert ss.daily_check(st, send, now, prices_from(table), facts) == 0   # già controllato oggi
    # giorno dopo: nuova trimestrale per tutti + INTU crollata del 30%
    table["INTU"] = 280.0
    facts2 = lambda sym: ROWS  # noqa: E731
    n = ss.daily_check(st, send, datetime(2026, 12, 4, 10, tzinfo=timezone.utc), prices_from(table), facts2)
    assert n == 4 and sum("TRIMESTRALE" in t for t in sent) == 3 and any("📉 Intuit" in t for t in sent)
    # il calo non viene ripetuto
    assert ss.daily_check(st, send, datetime(2026, 12, 5, 10, tzinfo=timezone.utc), prices_from(table), facts2) == 0


def test_week_lines_compares_with_voo():
    st = {}
    table = {"INTU": 400.0, "RMD": 250.0, "CTSH": 70.0, "VOO": 600.0}
    ss.daily_check(st, lambda t: True, datetime(2026, 12, 3, tzinfo=timezone.utc), prices_from(table), lambda s: None)
    table.update(INTU=440.0, RMD=250.0, CTSH=70.0, VOO=612.0)
    lines = ss.week_lines(st, prices_from(table))
    assert "+3%" in lines[0] and "+2%" in lines[0] and "avanti" in lines[0]

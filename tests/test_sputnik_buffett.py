from datetime import datetime, timezone
from types import SimpleNamespace

from sputnik_demo import buffett


class FakeClient:
    def __init__(self, free=80.0):
        self.free = free
        self.orders = []

    def instruments(self):
        return [{"isin": "US4612021034", "ticker": "INTU_US_EQ", "currencyCode": "USD"},
                {"isin": "US7611521078", "ticker": "RMD_US_EQ", "currencyCode": "USD"},
                {"isin": "US1924461023", "ticker": "CTSH_US_EQ", "currencyCode": "USD"}]

    def cash(self):
        return {"free": self.free}

    def market(self, ticker, qty):
        self.orders.append((ticker, qty))
        return {}


PRICES = {"EURUSD=X": 1.16, "INTU": 276.53, "RMD": 236.41, "CTSH": 63.88}


def fetcher(symbol, **_):
    return SimpleNamespace(last_price=PRICES[symbol])


OPEN = datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)      # 10:00 a New York


def test_buys_one_tranche_per_month_only_when_wall_street_open():
    st, sent, client = {}, [], FakeClient()
    buffett.run(client, datetime(2026, 12, 3, 9, 0, tzinfo=timezone.utc), fetcher, sent.append, st)
    assert client.orders == []                                   # Wall Street chiusa
    buffett.run(client, OPEN, fetcher, lambda t: sent.append(t) or True, st)
    assert [o[0] for o in client.orders] == ["INTU_US_EQ", "RMD_US_EQ", "CTSH_US_EQ"]
    intu_qty = client.orders[0][1]
    assert abs(intu_qty * 276.53 / 1.16 - 10) < 0.1                # 10 € per azione (30 € / 3 rate)
    assert st["buffett"]["months"] == ["2026-12"] and "rata 1 di 3" in sent[-1]
    buffett.run(client, OPEN, fetcher, sent.append, st)          # stesso mese: niente
    assert len(client.orders) == 3


def test_stops_after_three_tranches_and_respects_cash():
    st, client = {}, FakeClient(free=15.0)
    buffett.run(client, OPEN, fetcher, lambda t: True, st)
    spent = sum(h["eur"] for h in st["buffett"]["holdings"].values())
    assert spent <= 15.0 + 0.01 and len(client.orders) == 2      # la terza non ha più liquidità
    for m in ("2027-01-05", "2027-02-02"):
        buffett.run(FakeClient(), datetime.fromisoformat(m + "T15:00:00+00:00"), fetcher, lambda t: True, st)
    c = FakeClient()
    buffett.run(c, datetime(2027, 3, 2, 15, tzinfo=timezone.utc), fetcher, lambda t: True, st)
    assert c.orders == [] and len(st["buffett"]["months"]) == 3

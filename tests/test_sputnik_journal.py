from datetime import datetime, timedelta, timezone

import sputnik_journal as j

NOW = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)


def test_open_close_with_euro_and_summary():
    st = {}
    r = j.handle("short oro 0,49 a 3642,57", st, NOW)
    assert "🔴 SHORT Oro 0.49 a 3.642,57" in r and st["user_journal"]["open"][0]["side"] == -1
    r = j.handle("Chiuso oro a 3601,96 +18,24", st, NOW + timedelta(hours=2))
    assert "+18,24 €" in r and "stimato" not in r and not st["user_journal"]["open"]
    assert "1 chiuse · vincenti 1 · totale +18,24 €" in "\n".join(j.week_lines(st, NOW + timedelta(days=1)))


def test_estimated_result_and_number_formats():
    st = {}
    j.handle("compro nasdaq 0,01 @ 27.264", st, NOW)
    assert st["user_journal"]["open"][0]["entry"] == 27264.0
    r = j.handle("chiuso nasdaq a 27.364,0", st, NOW, eurusd=lambda: 1.0)
    assert "+1,00 € (stimato)" in r


def test_undo_and_unknown_close_and_detection():
    st = {}
    j.handle("long btc 0.001 a 60000", st, NOW)
    assert "Annullata l'apertura di Bitcoin" in j.handle("annulla", st, NOW)
    assert "Non trovo" in j.handle("chiuso oro a 3600", st, NOW)
    assert j.is_journal("venduto oro 1 a 3600") and j.is_journal("diario")
    assert not j.is_journal("/news") and not j.is_journal("trump ordina")

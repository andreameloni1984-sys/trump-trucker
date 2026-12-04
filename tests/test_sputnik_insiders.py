from datetime import datetime, timezone

import sputnik_insiders as I

NOW = datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc)


def form4(owner, title, shares, price, code="P", director="0", officer="1", ticker="ACME"):
    return f"""<SEC-DOCUMENT><XML><?xml version="1.0"?><ownershipDocument>
<issuer><issuerCik>0000001</issuerCik><issuerName>ACME CORP</issuerName><issuerTradingSymbol>{ticker}</issuerTradingSymbol></issuer>
<reportingOwner><reportingOwnerId><rptOwnerName>{owner}</rptOwnerName></reportingOwnerId>
<reportingOwnerRelationship><isDirector>{director}</isDirector><isOfficer>{officer}</isOfficer><officerTitle>{title}</officerTitle></reportingOwnerRelationship></reportingOwner>
<nonDerivativeTable><nonDerivativeTransaction><securityTitle><value>Common Stock</value></securityTitle>
<transactionDate><value>2026-12-02</value></transactionDate>
<transactionCoding><transactionFormType>4</transactionFormType><transactionCode>{code}</transactionCode></transactionCoding>
<transactionAmounts><transactionShares><value>{shares}</value></transactionShares>
<transactionPricePerShare><value>{price}</value><footnoteId id="F1"/></transactionPricePerShare>
<transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode></transactionAmounts>
</nonDerivativeTransaction></nonDerivativeTable></ownershipDocument></XML></SEC-DOCUMENT>"""


FEED = """<feed><entry><title>4 - ACME CORP (0000001) (Issuer)</title>
<link href="https://www.sec.gov/Archives/edgar/data/1/000000000126000001/0000000001-26-000001-index.htm"/>
<id>urn:tag:sec.gov,2008:accession-number=0000000001-26-000001</id></entry>
<entry><title>4 - DOE JOHN (0000009) (Reporting)</title>
<link href="https://www.sec.gov/Archives/edgar/data/9/000000000126000001/0000000001-26-000001-index.htm"/>
<id>urn:tag:sec.gov,2008:accession-number=0000000001-26-000001</id></entry>
<entry><title>4 - ACME CORP (0000001) (Issuer)</title>
<link href="https://www.sec.gov/Archives/edgar/data/1/000000000126000002/0000000001-26-000002-index.htm"/>
<id>urn:tag:sec.gov,2008:accession-number=0000000001-26-000002</id></entry></feed>"""


def test_parse_feed_and_form4():
    assert I.parse_feed(FEED) == [("1", "0000000001-26-000001"), ("1", "0000000001-26-000002")]
    b = I.parse_form4(form4("DOE JOHN", "Chief Executive Officer", 10000, 25.5))
    assert b[0]["ticker"] == "ACME" and b[0]["value"] == 255000 and b[0]["date"] == "2026-12-02"
    assert I.parse_form4(form4("DOE JOHN", "CEO", 10000, 25.5, code="S")) == []           # vendita
    assert I.parse_form4(form4("FUND LP", "", 10000, 25.5, officer="0")) == []            # né dirigente né consigliere
    assert I.parse_form4(form4("DOE JOHN", "CEO", 10000, 1.5)) == []                      # titolo da pochi centesimi


def test_cluster_becomes_virtual_buy_and_first_run_has_no_backlog():
    docs = {"0000000001-26-000001": form4("DOE JOHN", "Chief Executive Officer", 2000, 30),
            "0000000001-26-000002": form4("ROE JANE", "", 2000, 30, director="1", officer="0")}

    def fetch(url):
        if "getcurrent" in url:
            return FEED.encode()
        return next(v for k, v in docs.items() if k in url).encode()

    st = {}
    assert I.poll(st, fetch, now=NOW) == 0          # primo avvio: solo memoria
    st["insiders"]["seen"] = ["vecchio"]
    assert I.poll(st, fetch, now=NOW) == 2
    msgs = I.signals(st, now=NOW, price=lambda s: 30.0, fx=lambda: 1.2)
    assert len(msgs) == 1 and "ACME" in msgs[0] and "2 dirigenti" in msgs[0]
    assert st["radar"]["open"][f"CLUSTER|ACME|{NOW.date()}"]["source"] == "CLUSTER"
    assert I.signals(st, now=NOW, price=lambda s: 30.0, fx=lambda: 1.2) == []   # non ripete per 30 giorni


def test_single_ceo_big_buy():
    st = {"insiders": {"buys": {"ACME": [{"ticker": "ACME", "issuer": "ACME CORP", "owner": "DOE", "title": "CEO",
                                          "date": "2026-12-03", "value": 300000.0}]}}}
    msgs = I.signals(st, now=NOW, price=lambda s: 30.0, fx=lambda: 1.2)
    assert len(msgs) == 1 and st["radar"]["open"][f"CEO|ACME|{NOW.date()}"]

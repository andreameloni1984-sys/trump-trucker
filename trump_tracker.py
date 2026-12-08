"""SPUTNIK v4 — public filing intelligence engine.

SPUTNIK is deliberately separate from GAGARIN.
It monitors only publicly documented SEC filings configured through CIKs,
normalizes and deduplicates events, tracks filing timing, and sends
informational Telegram alerts. It does not place trades or infer private activity.
"""

from __future__ import annotations

import hashlib
import json
from email.utils import parsedate_to_datetime
import os
import re

import sputnik_journal
import sputnik_stocks
import threading
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sputnik_action_reaction import build_action_reaction_record
import sputnik_market_call
from sputnik_public_sources import parse_public_feed
from sputnik_catalyst import directional_news_candidates
from telegram_delivery import confirmed_message_id

SEC_SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik}.json"
STATE_FILE = Path(os.getenv("SPUTNIK_STATE_FILE", "sputnik_state.json"))
MAX_STATE_EVENTS = 5000
TELEGRAM_POLL_TIMEOUT = int(os.getenv("SPUTNIK_TELEGRAM_POLL_TIMEOUT", "20"))
TELEGRAM_HTTP_TIMEOUT = int(os.getenv("SPUTNIK_TELEGRAM_HTTP_TIMEOUT", "35"))
TELEGRAM_LISTEN_SECONDS = int(os.getenv("SPUTNIK_TELEGRAM_LISTEN_SECONDS", "240"))
SEC_403_COOLDOWN_SECONDS = 6 * 60 * 60
_SEC_403_COOLDOWN_UNTIL = 0.0
_SEC_403_COOLDOWN_LOCK = threading.Lock()


class SECSourceCooldown(RuntimeError):
    """Raised while SEC requests are suppressed after an HTTP 403."""


def _is_sec_url(url: str) -> bool:
    host = (urllib.parse.urlsplit(str(url)).hostname or "").lower()
    return host == "sec.gov" or host.endswith(".sec.gov")


def _check_sec_cooldown(url: str) -> None:
    if not _is_sec_url(url):
        return
    with _SEC_403_COOLDOWN_LOCK:
        remaining = _SEC_403_COOLDOWN_UNTIL - time.monotonic()
    if remaining > 0:
        raise SECSourceCooldown(f"SEC HTTP 403 cooldown active; retry_in={int(remaining)}s")


def _record_sec_http_error(url: str, exc: urllib.error.HTTPError) -> None:
    global _SEC_403_COOLDOWN_UNTIL
    if not _is_sec_url(url) or exc.code != 403:
        return
    with _SEC_403_COOLDOWN_LOCK:
        retry_at = time.monotonic() + SEC_403_COOLDOWN_SECONDS
        _SEC_403_COOLDOWN_UNTIL = max(_SEC_403_COOLDOWN_UNTIL, retry_at)
    print(
        f"SPUTNIK: SEC source cooldown | reason=HTTP_403 | "
        f"retry_in={SEC_403_COOLDOWN_SECONDS}s",
        flush=True,
    )


@dataclass
class FilingEvent:
    source: str
    cik: str
    accession: str
    form: str
    filed_at: str
    primary_document: str
    company: str
    source_url: str
    event_id: str
    evidence: str = "PRIMARY_DOCUMENT"
    status: str = "CONFIRMED"
    transaction_type: str = "DISCLOSURE_ONLY"


@dataclass
class TransactionRecord:
    event_id: str
    cik: str
    company: str
    form: str
    action: str
    security: str
    shares: str = ""
    price: str = ""
    transaction_date: str = ""
    reporting_owner: str = ""
    source_url: str = ""
    evidence: str = "PRIMARY_DOCUMENT"
    status: str = "CONFIRMED"
    transaction_code: str = ""
    filing_date: str = ""
    source_kind: str = "FORM4_TRANSACTION"
    issuer: str = ""
    ticker: str = ""
    cusip: str = ""


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def xml_text(node: Any, name: str) -> str:
    for child in node.iter():
        if local_name(str(child.tag)) != name:
            continue
        value = (child.text or "").strip()
        if value:
            return value
        # SEC ownership XML commonly stores the actual value in a nested
        # <value> element inside fields such as securityTitle/transactionDate.
        nested = " ".join(
            (part.text or "").strip()
            for part in child.iter()
            if part is not child and (part.text or "").strip()
        ).strip()
        if nested:
            return nested
    return ""


def fetch_public_document(url: str, user_agent: str) -> bytes:
    _check_sec_cooldown(url)
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": user_agent,
            "Accept": "application/xml,text/xml,text/html,application/xhtml+xml,text/plain",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        _record_sec_http_error(url, exc)
        raise


def _form4_xml_urls(event: FilingEvent, user_agent: str) -> list[str]:
    """Return verified XML candidates for a Form 3/4/5 filing.
    
    SEC submissions can expose an HTML primary document while the structured
    transaction data is stored in a sibling XML document. Never treat the HTML
    filing page as XML; discover the sibling from the SEC filing index.
    """
    candidates: list[str] = []
    if str(event.primary_document).lower().endswith(".xml"):
        candidates.append(event.source_url)
    index_url = (
        f"https://www.sec.gov/Archives/edgar/data/"
        f"{int(event.cik)}/{event.accession.replace('-', '')}/index.json"
    )
    try:
        documents = filing_index_documents(event, user_agent)
        names = [
            str(item.get("name") or "")
            for item in documents
            if str(item.get("name") or "").lower().endswith(".xml")
        ]
        names.sort(key=lambda name: (name.lower() != str(event.primary_document).lower(), len(name)))
        for name in names:
            candidates.append(
                f"https://www.sec.gov/Archives/edgar/data/"
                f"{int(event.cik)}/{event.accession.replace('-', '')}/{name}"
            )
    except Exception as exc:
        print(f"SPUTNIK: Form {event.form} XML index unavailable {event.accession}: {type(exc).__name__}")
    return list(dict.fromkeys(candidates))


def extract_form4_transactions(event: FilingEvent, user_agent: str) -> list[TransactionRecord]:
    if event.form not in {"3", "4", "5"}:
        return []
    import xml.etree.ElementTree as ET
    root = None
    last_error: Exception | None = None
    for url in _form4_xml_urls(event, user_agent):
        try:
            root = ET.fromstring(fetch_public_document(url, user_agent))
            break
        except Exception as exc:
            last_error = exc
    if root is None:
        print(
            f"SPUTNIK: impossibile leggere Form {event.form} "
            f"{event.accession}: {type(last_error).__name__ if last_error else 'XML non trovato'}"
        )
        return []

    owners = []
    for node in root.iter():
        if local_name(str(node.tag)) == "rptOwnerName":
            value = (node.text or "").strip()
            if value:
                owners.append(value)
    owner = owners[0] if owners else ""
    issuer_name = ""
    issuer_ticker = ""
    for node in root.iter():
        tag = local_name(str(node.tag))
        if tag == "issuerName" and not issuer_name:
            issuer_name = (node.text or "").strip()
        elif tag == "issuerTradingSymbol" and not issuer_ticker:
            issuer_ticker = (node.text or "").strip().upper()

    records: list[TransactionRecord] = []
    transaction_nodes = [
        node for node in root.iter()
        if local_name(str(node.tag)) in {"nonDerivativeTransaction", "derivativeTransaction"}
    ]
    for node in transaction_nodes:
        code = xml_text(node, "transactionCode").upper()
        if code not in {"P", "S"}:
            continue
        security = xml_text(node, "securityTitle") or xml_text(node, "underlyingSecurityTitle")
        shares = xml_text(node, "transactionShares") or xml_text(node, "transactionUnits")
        price = xml_text(node, "transactionPricePerShare") or xml_text(node, "transactionPricePerUnit")
        date = xml_text(node, "transactionDate")
        action = "ACQUISTATO" if code == "P" else "VENDUTO"
        records.append(
            TransactionRecord(
                event_id=event.event_id,
                cik=event.cik,
                company=event.company,
                form=event.form,
                action=action,
                security=security or "Titolo non specificato",
                shares=shares,
                price=price,
                transaction_date=date,
                reporting_owner=owner,
                source_url=event.source_url,
                transaction_code=code,
                filing_date=event.filed_at,
                source_kind="FORM4_TRANSACTION",
                issuer=issuer_name,
                ticker=issuer_ticker,
            )
        )
    return records


def filing_index_documents(event: FilingEvent, user_agent: str) -> list[dict[str, Any]]:
    index_url = (
        f"https://www.sec.gov/Archives/edgar/data/"
        f"{int(event.cik)}/{event.accession.replace('-', '')}/index.json"
    )
    try:
        payload = json.loads(fetch_public_document(index_url, user_agent).decode("utf-8"))
        return list((payload.get("directory") or {}).get("item") or [])
    except Exception as exc:
        print(f"SPUTNIK: SEC index non disponibile {event.accession}: {type(exc).__name__}")
        return []


def extract_13f_positions(event: FilingEvent, user_agent: str) -> list[TransactionRecord]:
    if event.form not in {"13F-HR", "13F-HR/A"}:
        return []

    documents = filing_index_documents(event, user_agent)
    candidates = [
        str(item.get("name") or "")
        for item in documents
        if str(item.get("name") or "").lower().endswith((".xml", ".txt"))
    ]
    candidates.sort(key=lambda name: ("infotable" not in name.lower(), len(name)))

    for name in candidates:
        url = (
            f"https://www.sec.gov/Archives/edgar/data/"
            f"{int(event.cik)}/{event.accession.replace('-', '')}/{name}"
        )
        try:
            import xml.etree.ElementTree as ET
            root = ET.fromstring(fetch_public_document(url, user_agent))
        except Exception:
            continue

        if not any(local_name(str(node.tag)) == "infoTable" for node in root.iter()):
            continue

        records: list[TransactionRecord] = []
        for node in root.iter():
            if local_name(str(node.tag)) != "infoTable":
                continue
            issuer = xml_text(node, "nameOfIssuer")
            class_name = xml_text(node, "titleOfClass")
            cusip = xml_text(node, "cusip")
            value = xml_text(node, "value")
            shares = xml_text(node, "sshPrnamt")
            security = " ".join(x for x in [issuer, class_name] if x).strip()
            if not security:
                continue
            records.append(
                TransactionRecord(
                    event_id=event.event_id,
                    cik=event.cik,
                    company=event.company,
                    form=event.form,
                    action="POSIZIONE_DICHIARATA",
                    security=security,
                    shares=shares,
                    price=value,
                    transaction_date=event.filed_at,
                    reporting_owner=event.company,
                    source_url=url,
                    evidence="PRIMARY_13F_INFORMATION_TABLE",
                    status="CONFIRMED_POSITION",
                    transaction_code="13F",
                    filing_date=event.filed_at,
                    source_kind="13F_POSITION",
                    cusip=cusip.upper(),
                )
            )
        return records

    return []


def extract_transactions(events: list[FilingEvent]) -> list[TransactionRecord]:
    user_agent = os.getenv(
        "SEC_USER_AGENT",
        "SPUTNIK document monitor / contact not configured",
    )
    records: list[TransactionRecord] = []
    for event in events:
        records.extend(extract_form4_transactions(event, user_agent))
        records.extend(extract_13f_positions(event, user_agent))
    return records


class TextExtractor(HTMLParser):
    """Extract visible page text without indexing scripts or document metadata."""

    _IGNORED_TAGS = {"script", "style", "noscript", "svg", "template", "title"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._ignored_stack: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attributes = {name.lower(): (value or "").strip().lower() for name, value in attrs}
        style_values: dict[str, str] = {}
        for declaration in attributes.get("style", "").split(";"):
            if ":" in declaration:
                name, value = declaration.split(":", 1)
                style_values[name.strip()] = value.strip().split("!important", 1)[0].strip()
        hidden = (
            "hidden" in attributes
            or attributes.get("aria-hidden") == "true"
            or style_values.get("display") == "none"
            or style_values.get("visibility") in {"hidden", "collapse"}
            or style_values.get("content-visibility") == "hidden"
        )
        if self._ignored_stack:
            # Track every nested tag while skipping a hidden container. Otherwise
            # a same-named child (for example div inside div) could close it early.
            self._ignored_stack.append(tag)
            return
        if tag in self._IGNORED_TAGS or hidden:
            self._ignored_stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if not self._ignored_stack:
            return
        tag = tag.lower()
        # Recover from malformed nesting by closing through the matching skipped tag.
        for index in range(len(self._ignored_stack) - 1, -1, -1):
            if self._ignored_stack[index] == tag:
                del self._ignored_stack[index:]
                return

    def handle_data(self, data: str) -> None:
        if self._ignored_stack:
            return
        text = re.sub(r"\s+", " ", data).strip()
        if text:
            self.parts.append(text)

    def text(self) -> str:
        return " ".join(self.parts)


INTELLIGENCE_SOURCES = {
    "WHITE_HOUSE": "https://www.whitehouse.gov/",
    "TRUTH_ARCHIVE": "https://www.trumpstruth.org/",
    "OGE": "https://www.oge.gov/",
}

ASSET_KEYWORDS = {
    "ENERGY": ["oil", "crude", "brent", "wti", "natural gas", "lng", "energy", "petroleum"],
    "METALS": ["gold", "silver", "copper", "aluminum", "steel", "uranium"],
    "AGRICULTURE": ["corn", "wheat", "soybean", "sugar", "coffee", "cocoa", "cotton"],
    "DEFENSE": ["defense", "drone", "missile", "military", "aerospace", "weapons"],
    "AI_TECH": ["artificial intelligence", "ai", "semiconductor", "chip", "data center", "cloud"],
    "SPACE": ["spacex", "rocket", "satellite", "space"],
    "CRYPTO": ["bitcoin", "ethereum", "crypto", "digital asset", "stablecoin"],
    "MEDIA": ["truth social", "media", "streaming"],
    "REAL_ESTATE": ["real estate", "property", "hotel", "resort"],
    # Political and macro catalysts need their own labels; otherwise a tariff
    # headline with no commodity keyword is silently discarded.
    "TRADE_POLICY": ["tariff", "tariffs", "trade deal", "trade agreement", "export control", "import duty", "sanction", "sanctions", "dazi", "accordo commerciale"],
    "RATES_MACRO": ["federal reserve", "interest rate", "interest rates", "treasury yield", "inflation", "policy rate", "dollar", "dollaro"],
}

def fetch_public_text(url: str) -> str:
    request = urllib.request.Request(
        url,
        headers={
            # Solo la SEC riceve la firma con l'e-mail di contatto.
            "User-Agent": os.getenv(
                "SPUTNIK_FEED_USER_AGENT",
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/130.0 Safari/537.36 SPUTNIK-feed-reader",
            ),
            "Accept": "text/html,application/xhtml+xml,text/plain",
        },
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        raw = response.read()
    parser = TextExtractor()
    parser.feed(raw.decode("utf-8", errors="replace"))
    return parser.text()

_POLITICAL_ENDORSEMENT = re.compile(
    r"\b(?:endorse(?:s|d|ment)?|"
    r"doing (?:an? )?(?:incredible|fantastic|great) job representing|"
    r"is an? (?:incredible|fantastic|great) representative|"
    r"running to represent|maga warrior)\b",
    re.I,
)
_CONCRETE_COMMODITY_EVENT = re.compile(
    r"\b(?:opec|crude|oil|petroleum|wti|brent|natural gas|lng|gold|silver|"
    r"copper|corn|wheat|soybean|sugar|coffee|cocoa)\b.{0,90}\b"
    r"(?:cut|cuts|increase|increased|fell|fall|rose|rise|disruption|disrupted|"
    r"attack|attacked|sanction|sanctions|embargo|outage|inventor(?:y|ies)|"
    r"stockpiles?|exports?|production|supply|shipment|strike|struck|"
    r"blockade|closed|reopened)\b|"
    r"\b(?:cut|cuts|increase|increased|fell|fall|rose|rise|disruption|"
    r"disrupted|attack|attacked|sanction|sanctions|embargo|outage|"
    r"inventor(?:y|ies)|stockpiles?|exports?|production|supply|shipment|"
    r"strike|struck|blockade|closed|reopened)\b.{0,90}\b"
    r"(?:opec|crude|oil|petroleum|wti|brent|natural gas|lng|gold|silver|"
    r"copper|corn|wheat|soybean|sugar|coffee|cocoa)\b",
    re.I,
)


# Whole words only (plural allowed): "ai" must not match "said"/"air", "oil" not "soil",
# "corn" not "unicorn", "gold" not "golden".
_ASSET_PATTERNS = {
    domain: re.compile(r"\b(?:" + "|".join(re.escape(k) for k in keywords) + r")(?:s|es)?\b")
    for domain, keywords in ASSET_KEYWORDS.items()
}


def _domains_for_public_text(text: str) -> list[str]:
    normalized = str(text or "").lower()
    domains = [
        domain for domain, pattern in _ASSET_PATTERNS.items()
        if pattern.search(normalized)
    ]
    # Candidate endorsements and routine praise are political campaign events,
    # not commodity/defense catalysts. Preserve a market tag only when the
    # same item also describes a concrete commodity-market action.
    if _POLITICAL_ENDORSEMENT.search(normalized):
        if not _CONCRETE_COMMODITY_EVENT.search(normalized):
            return ["POLITICAL_CAMPAIGN"]
        domains.append("POLITICAL_CAMPAIGN")
    return list(dict.fromkeys(domains))


def fetch_public_feed(url: str, *, timeout: int = 20) -> bytes:
    """Fetch a public RSS/Atom feed without requiring third-party packages."""
    # Feed pubblici: firma generica da browser. La firma SEC (con l'e-mail di contatto)
    # serve solo alla SEC e non va inviata ad altri siti; alcuni siti bloccano le firme da robot.
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": os.getenv(
                "SPUTNIK_FEED_USER_AGENT",
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/130.0 Safari/537.36 SPUTNIK-feed-reader",
            ),
            "Accept": "application/rss+xml,application/atom+xml,application/xml,text/xml,*/*",
            "Accept-Language": "en-US,en;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        print(f"SPUTNIK: feed {url} → HTTP {exc.code}", flush=True)
        raise


# Indirizzi alternativi da provare se un feed risponde 404 (la Casa Bianca ha cambiato
# l'indirizzo del feed: /feed/ non esiste più). Il primo che risponde viene usato.
FEED_FALLBACKS = {
    "https://www.whitehouse.gov/feed/": [
        "https://www.whitehouse.gov/news/feed/",
        "https://www.whitehouse.gov/presidential-actions/feed/",
        "https://www.whitehouse.gov/briefings-statements/feed/",
        "https://www.whitehouse.gov/fact-sheets/feed/",
        "https://www.whitehouse.gov/articles/feed/",
    ],
}


def fetch_feed_with_fallback(url: str) -> bytes:
    """Scarica il feed; su HTTP 404 prova gli indirizzi alternativi noti."""
    try:
        return fetch_public_feed(url)
    except urllib.error.HTTPError as exc:
        if exc.code != 404 or url not in FEED_FALLBACKS:
            raise
        last: Exception = exc
        for alt in FEED_FALLBACKS[url]:
            try:
                body = fetch_public_feed(alt)
                print(f"SPUTNIK: feed {url} spostato, uso {alt}", flush=True)
                return body
            except urllib.error.HTTPError as alt_exc:
                last = alt_exc
        raise last


def _configured_rss_feeds() -> list[str]:
    raw = os.getenv("SPUTNIK_RSS_FEEDS", "").strip()
    if raw:
        return list(dict.fromkeys(url.strip() for url in raw.split(";") if url.strip()))
    # Item-level public feeds: keep the White House and Trump's Truth archive
    # in the default scan. The archive homepage is useful for discovery only;
    # its RSS feed supplies individual posts with their own URL/date/text.
    return [
        "https://www.whitehouse.gov/feed/",
        "https://www.trumpstruth.org/feed",
    ]


def intelligence_snapshot(state: dict[str, Any], feeds_only: bool = False) -> list[dict[str, Any]]:
    if os.getenv("SPUTNIK_SOCIAL_ENABLED", "1").strip().lower() not in {"1", "true", "yes"}:
        return []

    known = state.setdefault("intelligence", {})
    known_items = state.setdefault("intelligence_items", {})
    findings: list[dict[str, Any]] = []

    # Keep the legacy homepage scan for broad discovery, but do not treat its
    # generic page-wide keywords as an individual news event.
    # La corsia veloce (ogni 5 minuti) legge solo i feed con i singoli post: la scansione
    # delle home page resta al giro completo, così lo stato non cambia a ogni giro.
    for source, url in ({} if feeds_only else INTELLIGENCE_SOURCES).items():
        try:
            body = fetch_public_text(url)
        except Exception as exc:
            print(f"SPUTNIK: source {source} unavailable: {type(exc).__name__}")
            continue

        digest = hashlib.sha256((source + "|" + body[:200000]).encode("utf-8")).hexdigest()[:24]
        if known.get(source) == digest:
            continue
        known[source] = digest
        domains = _domains_for_public_text(body)
        if not domains:
            continue
        finding = {
            "source": source,
            "url": url,
            "title": "",
            "published": "",
            "domains": domains,
            "text": body[:6000],
            "evidence": "PUBLIC_SOURCE_TEXT_PAGE_LEVEL",
            "status": "POTENTIAL_CORRELATION",
            "detected_at": utc_now().isoformat(),
            "event_id": digest,
        }
        finding["action_reaction"] = build_action_reaction_record(finding, body)
        findings.append(finding)

    # Item-level feed scan: each article is deduplicated independently, so a
    # page-level digest cannot hide a new post added to an otherwise unchanged
    # archive. First scan of a feed seeds its backlog without flooding Telegram.
    initialized_feeds = state.setdefault("intelligence_feed_initialized", {})
    try:
        max_public_item_age_hours = max(1, int(os.getenv("SPUTNIK_PUBLIC_ITEM_MAX_AGE_HOURS", "24")))
    except (TypeError, ValueError):
        max_public_item_age_hours = 24
    for feed_url in _configured_rss_feeds():
        feed_is_new = feed_url not in initialized_feeds
        source = "WHITE_HOUSE_RSS" if "whitehouse.gov" in feed_url.lower() else "PUBLIC_RSS"
        try:
            rows = parse_public_feed(fetch_feed_with_fallback(feed_url), feed_url)
        except Exception as exc:
            print(f"SPUTNIK: RSS feed unavailable {feed_url}: {type(exc).__name__}")
            continue

        for row in rows:
            published = str(row.get("published") or "").strip()
            published_at = _parse_public_item_timestamp(published)
            item_url = str(row.get("url") or "").strip()
            primary_url = str(row.get("primary_url") or "").strip()
            # Do not turn an undated item or a feed URL into a market catalyst.
            # Prefer a verified original permalink only when the feed link is absent.
            if published_at is None or not _valid_public_item_timestamp(published):
                continue
            if not _is_item_permalink(item_url, feed_url):
                if _is_item_permalink(primary_url, feed_url):
                    item_url = primary_url
                else:
                    continue
            title = str(row.get("title") or "").strip()
            body = " ".join(part for part in (title, str(row.get("text") or "").strip()) if part)
            domains = _domains_for_public_text(body)
            # Le "chiamate al mercato" (es. "GREAT TIME TO BUY") non contengono parole su dazi o
            # materie prime ma muovono la borsa: vanno tenute anche senza altri temi.
            if sputnik_market_call.detect(body):
                domains = list(dict.fromkeys([*domains, sputnik_market_call.DOMAIN]))
            if not domains:
                continue
            identity = str(row.get("id") or row.get("url") or (title + "|" + str(row.get("published") or "")))
            digest = hashlib.sha256(
                (source + "|" + feed_url + "|" + identity).encode("utf-8")
            ).hexdigest()[:24]
            if digest in known_items:
                continue
            observed_now = utc_now()
            observed_now_utc = observed_now.replace(tzinfo=timezone.utc) if observed_now.tzinfo is None else observed_now.astimezone(timezone.utc)
            age_minutes = (observed_now_utc - published_at).total_seconds() / 60.0
            # Mark back-catalog entries as seen, but never emit stale headlines.
            known_items[digest] = observed_now.isoformat()
            if age_minutes > max_public_item_age_hours * 60:
                continue
            # When a feed is first added, only genuinely new items (<=5 minutes)
            # are eligible for an alert; older entries are seeded silently.
            if feed_is_new and age_minutes > 5:
                continue
            finding = {
                "source": source,
                "feed_url": feed_url,
                "url": item_url,
                "primary_url": str(row.get("primary_url") or ""),
                "title": title[:300],
                "published": str(row.get("published") or "")[:100],
                "domains": domains,
                "text": body[:6000],
                "evidence": "PUBLIC_RSS_ITEM",
                "status": "POTENTIAL_CORRELATION",
                "detected_at": utc_now().isoformat(),
                "event_id": digest,
            }
            finding["action_reaction"] = build_action_reaction_record(finding, body)
            findings.append(finding)
        # Registra solo la prima inizializzazione: aggiornarla a ogni giro cambierebbe
        # lo stato (e creerebbe un commit) anche senza notizie nuove.
        initialized_feeds.setdefault(feed_url, utc_now().isoformat())

    # Bound per-item deduplication state and history to prevent unbounded growth.
    if len(known_items) > 2000:
        state["intelligence_items"] = dict(
            sorted(known_items.items(), key=lambda item: item[1], reverse=True)[:2000]
        )
    history = state.setdefault("intelligence_history", {})
    for item in findings:
        # Nello storico basta un estratto: il testo completo serve solo durante l'analisi.
        history[item["event_id"]] = {**item, "text": str(item.get("text") or "")[:1500]}
    if len(history) > 300:
        keep = sorted(history.items(), key=lambda item: item[1].get("detected_at", ""), reverse=True)[:300]
        state["intelligence_history"] = dict(keep)
    return findings


def forward_findings_to_gagarin(findings: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Optionally send item-level public catalysts to GAGARIN for price confirmation."""
    items = [
        item for item in findings
        if item.get("evidence") == "PUBLIC_RSS_ITEM" and item.get("event_id")
    ]
    if not items:
        return None
    base_url = os.getenv("GAGARIN_CLOUD_API_URL", "").strip().rstrip("/")
    api_key = os.getenv("GAGARIN_CLOUD_API_KEY", "").strip()
    if not base_url or not api_key:
        print("SPUTNIK: GAGARIN handoff disabled; GAGARIN_CLOUD_API_URL/API_KEY not configured.")
        return None

    payload = {
        "events": [
            {
                "event_id": str(item.get("event_id") or ""),
                "title": str(item.get("title") or "")[:300],
                "url": str(item.get("url") or "")[:1000],
                "published": str(item.get("published") or "")[:100],
                "domains": list(item.get("domains") or []),
                "text": str(item.get("text") or "")[:1500],
            }
            for item in items[:20]
        ]
    }
    request = urllib.request.Request(
        base_url + "/api/sputnik/confirm",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-API-Key": api_key,
            "User-Agent": "SPUTNIK/4.1 GAGARIN-catalyst-handoff",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            result = json.loads(response.read().decode("utf-8"))
        print(
            "SPUTNIK: GAGARIN confirmation received for "
            f"{len(result.get('events') or [])} catalyst event(s); no order requested."
        )
        return result if isinstance(result, dict) else None
    except Exception as exc:
        # News collection must continue even if the optional GAGARIN endpoint is down.
        print(f"SPUTNIK: GAGARIN handoff failed: {type(exc).__name__}")
        return None


def gagarin_confirmation_message(result: dict[str, Any]) -> str:
    lines = [
        "🛰️ SPUTNIK → GAGARIN",
        "━━━━━━━━━━━━━━━━━━",
        "📊 Controllo prezzo/setup completato; nessun ordine inviato.",
    ]
    for event in (result.get("events") or [])[:5]:
        lines.append("")
        lines.append(f"📰 {event.get('title') or event.get('event_id') or 'Evento pubblico'}")
        lines.append(f"🎯 Esito: {event.get('status', 'N/D')}")
        matched = event.get("matched_instruments") or []
        if not matched:
            lines.append("⚪ Nessuno strumento corrispondente nell'universo Gagarin.")
        for row in matched[:3]:
            if not isinstance(row, dict):
                continue
            candidates = (
                row.get("bias"),
                row.get("direction"),
                row.get("opportunity_direction"),
                row.get("pre_move_direction"),
            )
            bias = next(
                (str(value).strip().upper() for value in candidates
                 if str(value or "").strip().upper() in {"LONG", "SHORT"}),
                None,
            )
            action = str(row.get("action") or "").strip().upper()
            setup = str(row.get("setup") or "").strip().upper()
            trade_paper = str(row.get("trade_paper") or "").strip().upper()
            if bias is None:
                bias_label = "NEUTRAL / NO_DIRECTION"
                setup = "NEUTRAL"
            else:
                bias_label = bias
                if setup not in {"EARLY_BIAS", "EARLY_SETUP", "CONFIRMED"}:
                    # A legacy action label is not proof of D-L-A confirmation.
                    # Only an explicit validated GAGARIN PAPER authorization can
                    # imply CONFIRMED when the setup field itself is absent.
                    authorized_paper_entry = (
                        action == "PAPER_ENTRY"
                        and trade_paper == "ENTRY_AUTHORIZED_PAPER_ONLY"
                    )
                    setup = "CONFIRMED" if authorized_paper_entry else "EARLY_BIAS"

            if not trade_paper:
                if action in {"PAPER_ENTRY", "PAPER_SIGNAL"}:
                    trade_paper = "PAPER_CANDIDATE"
                elif action in {"BLOCKED", "BLOCKED_NOT_EXECUTED"}:
                    trade_paper = "BLOCKED_NOT_EXECUTED"
                else:
                    trade_paper = "NOT_EXECUTED"

            lines.append(
                f"• {row.get('commodity') or row.get('symbol')}: "
                f"BIAS {bias_label} | SETUP {setup} | TRADE PAPER {trade_paper} | "
                f"prezzo {row.get('price', 'N/D')} | "
                f"prob. {row.get('probability', 'N/D')}"
            )
    lines.append("ℹ️ L'evento è un contesto; Gagarin mantiene il proprio filtro tecnico.")
    return "\n".join(lines)


def intelligence_digest_message(items: list[dict[str, Any]], limit: int = 5) -> str | None:
    """Build one compact Telegram digest from dated, item-level public catalysts.

    Generic page-level scans are stored for diagnostics but never trigger alerts.
    A digest is intelligence only, not a market signal.
    """
    eligible = [
        item for item in items
        if item.get("evidence") == "PUBLIC_RSS_ITEM"
        and item.get("event_id")
        and item.get("url")
        and item.get("published")
    ]
    if not eligible:
        return None
    eligible.sort(key=lambda item: str(item.get("published") or ""), reverse=True)
    candidates = directional_news_candidates(eligible, limit=3)
    lines = [
        "🛰️ SPUTNIK — NOTIZIE → IPOTESI DI MERCATO",
        "━━━━━━━━━━━━━━━━━━",
        f"📰 Nuovi eventi pubblici verificabili: {len(eligible)}",
        "⚠️ Le direzioni sotto sono ipotesi da notizia, NON segnali confermati.",
        "",
    ]
    if candidates:
        lines.append("🎯 IPOTESI DIREZIONALI DA VERIFICARE")
        for candidate in candidates:
            lines.extend([
                f"• {candidate['instrument']}: {candidate['bias']}",
                f"  Motivo: {candidate['reason']}",
                f"  Evento: {candidate['title'][:130]}",
                f"  📡 {candidate['source']} | 🕒 {candidate['published']}",
                f"  🔗 {candidate['url']}",
            ])
        lines.append("  ⛔ Conferma prezzo, volume e struttura non disponibile in Sputnik: nessun ingresso autorizzato.")
        lines.append("")
    for item in eligible[:max(1, limit)]:
        title = str(item.get("title") or "Titolo non disponibile").strip()
        domains = ", ".join(item.get("domains") or []) or "Area N/D"
        lines.extend([
            f"• {title[:180]}",
            f"  📡 {item.get('source', 'N/D')} | 🕒 {item.get('published', 'N/D')}",
            f"  🧩 {domains}",
            f"  🔗 {item.get('url', '')}",
        ])
    if len(eligible) > max(1, limit):
        lines.append(f"… e altri {len(eligible) - max(1, limit)} eventi nel registro locale.")
    lines.extend([
        "",
        "📊 LONG/SHORT preliminare solo se evento e mapping sostengono una direzione; prezzo/volume/ATR graduano SETUP e livelli, non cancellano il BIAS. Se i dati mancano: niente entry/SL/TP.",
    ])
    return "\n".join(lines)


def intelligence_message(item: dict[str, Any]) -> str:
    title = str(item.get("title") or "").strip()
    published = str(item.get("published") or "").strip()
    excerpt = re.sub(r"\s+", " ", str(item.get("text") or "")).strip()[:420]
    lines = [
        "🛰️ SPUTNIK — INTELLIGENCE",
        "━━━━━━━━━━━━━━━━━━",
        f"📡 Fonte: {item.get('source', 'N/D')}",
    ]
    if title:
        lines.append(f"📰 Evento: {title}")
    if published:
        lines.append(f"🕒 Pubblicazione: {published}")
    lines.extend([
        f"🧩 Aree citate: {', '.join(item.get('domains') or [])}",
        f"🔎 Evidenza: {item.get('evidence', 'N/D')}",
    ])
    if excerpt and not title:
        lines.append(f"📝 Testo: {excerpt}")
    page_level = str(item.get("evidence") or "") == "PUBLIC_SOURCE_TEXT_PAGE_LEVEL"
    if page_level:
        lines.append("⛔ EVIDENZA INSUFFICIENTE: pagina archivio/sito generico, non un post o articolo individuale.")
        lines.append("🧭 Non trattare le parole chiave della pagina come notizia né come catalizzatore di mercato.")
    else:
        lines.append("⚠️ Stato: CATALIZZATORE DA VERIFICARE")
    lines.extend([
        f"🔗 {item.get('url', '')}",
        "━━━━━━━━━━━━━━━━━━",
        "ℹ️ Nessun segnale LONG/SHORT automatico. Serve un evento individuale datato e verificabile; Gagarin deve poi confermare prezzo, volume e struttura.",
    ])
    return "\n".join(lines)

def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_public_item_timestamp(value: Any) -> datetime | None:
    """Parse source publication time; reject timestamps without an explicit timezone."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            parsed = parsedate_to_datetime(text)
        if not isinstance(parsed, datetime):
            return None
        # A timezone-naive value is ambiguous (including date-only values).
        # Never invent UTC: an incorrect assumed offset can reorder catalysts
        # and contaminate freshness checks and historical event studies.
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def _valid_public_item_timestamp(value: Any) -> bool:
    """Require a parseable source publication time; reject implausible future dates."""
    parsed = _parse_public_item_timestamp(value)
    if parsed is None:
        return False
    now = utc_now()
    now_utc = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    return parsed <= now_utc + timedelta(minutes=5)


def _is_item_permalink(value: Any, feed_url: str) -> bool:
    """Reject missing, non-HTTP, or feed-level URLs masquerading as individual posts."""
    candidate = urllib.parse.urlparse(str(value or "").strip())
    feed = urllib.parse.urlparse(str(feed_url or "").strip())
    if candidate.scheme.lower() not in {"http", "https"} or not candidate.netloc:
        return False
    if feed.scheme.lower() not in {"http", "https"} or not feed.netloc:
        return False
    candidate_key = (candidate.scheme.lower(), candidate.netloc.lower(), candidate.path.rstrip("/"))
    feed_key = (feed.scheme.lower(), feed.netloc.lower(), feed.path.rstrip("/"))
    return candidate_key != feed_key


def http_get_json(url: str, user_agent: str) -> dict[str, Any]:
    _check_sec_cooldown(url)
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": user_agent,
            "Accept": "application/json",
            "Accept-Encoding": "gzip, deflate",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
            encoding = str(response.headers.get("Content-Encoding") or "").lower()
    except urllib.error.HTTPError as exc:
        _record_sec_http_error(url, exc)
        raise
    return json.loads(_decode_http_body(raw, encoding).decode("utf-8"))


def _decode_http_body(raw: bytes, encoding: str = "") -> bytes:
    """Decompress gzip/deflate bodies (the SEC honours Accept-Encoding: gzip)."""
    import gzip
    import zlib

    if "gzip" in encoding or raw[:2] == b"\x1f\x8b":
        return gzip.decompress(raw)
    if "deflate" in encoding:
        try:
            return zlib.decompress(raw)
        except zlib.error:
            return zlib.decompress(raw, -zlib.MAX_WBITS)
    return raw


def normalize_cik(value: str) -> str:
    digits = re.sub(r"\D", "", value)
    if not digits:
        raise ValueError(f"CIK non valido: {value!r}")
    return digits.zfill(10)


_STATE_MAPPING_KEYS = (
    "events",
    "transactions",
    "intelligence",
    "intelligence_items",
    "intelligence_feed_initialized",
    "intelligence_history",
    "gagarin_confirmations",
)


def _valid_state_payload(payload: Any) -> bool:
    """Accept only the object/map shape consumed by the collector."""
    if not isinstance(payload, dict):
        return False
    return all(
        key not in payload or isinstance(payload[key], dict)
        for key in _STATE_MAPPING_KEYS
    )


def load_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return {"events": {}, "updated_at": None}
    try:
        payload = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not _valid_state_payload(payload):
            raise ValueError("invalid SPUTNIK state schema")
        return payload
    except (OSError, ValueError):
        # Keep the collector available, but save_state() will refuse to replace
        # the existing file until its contents are repaired or restored.
        print(
            "SPUTNIK: state load fallback | reason=INVALID_OR_CORRUPT_STATE",
            flush=True,
        )
        return {"events": {}, "updated_at": None}


def _state_for_persistence(state: dict[str, Any]) -> dict[str, Any]:
    """Remove private routing identifiers before writing public runtime state."""
    persisted = dict(state)
    persisted.pop("telegram_chat_id", None)
    return persisted


def save_state(state: dict[str, Any]) -> None:
    # Persist only when substantive state changed. This avoids a Git commit
    # every 5 minutes just because updated_at changed.
    current: dict[str, Any] = {}
    if STATE_FILE.exists():
        try:
            loaded_current = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if not _valid_state_payload(loaded_current):
                raise ValueError("invalid SPUTNIK state schema")
            current = loaded_current
        except (OSError, ValueError):
            # Never turn a damaged/unknown state file into a valid-looking
            # empty snapshot: that would silently erase deduplication history.
            print(
                "SPUTNIK: state persistence skipped | reason=EXISTING_STATE_INVALID",
                flush=True,
            )
            return

    def comparable(value: dict[str, Any]) -> dict[str, Any]:
        copy = dict(value)
        copy.pop("updated_at", None)
        return copy

    cutoff = (utc_now() - timedelta(days=EVENT_KEEP_DAYS)).date().isoformat()
    state["events"] = {k: v for k, v in state.get("events", {}).items() if str(v.get("filed_at", "")) >= cutoff}
    history = state.get("intelligence_history") or {}
    if history:
        trimmed = sorted(history.items(), key=lambda item: item[1].get("detected_at", ""), reverse=True)[:300]
        state["intelligence_history"] = {k: {**v, "text": str(v.get("text") or "")[:1500]} for k, v in trimmed}
    events = state.get("events", {})
    transactions = state.get("transactions", {})
    if len(transactions) > MAX_STATE_EVENTS:
        keep_transactions = sorted(
            transactions.items(),
            key=lambda item: item[1].get("transaction_date", ""),
            reverse=True,
        )[:MAX_STATE_EVENTS]
        state["transactions"] = dict(keep_transactions)

    if len(events) > MAX_STATE_EVENTS:
        keep = sorted(
            events.items(),
            key=lambda item: item[1].get("filed_at", ""),
            reverse=True,
        )[:MAX_STATE_EVENTS]
        state["events"] = dict(keep)

    persisted_current = _state_for_persistence(current)
    persisted_state = _state_for_persistence(state)
    # Force one rewrite when migrating an older public state file that still
    # contains the Telegram destination, even if all other fields are equal.
    if (
        comparable(persisted_current) == comparable(persisted_state)
        and "telegram_chat_id" not in current
    ):
        return

    state["updated_at"] = utc_now().isoformat()
    persisted_state["updated_at"] = state["updated_at"]
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=str(STATE_FILE.parent),
            prefix=f".{STATE_FILE.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            json.dump(persisted_state, temporary_file, ensure_ascii=False, indent=2)
            temporary_file.write("\n")
            temporary_file.flush()
            os.fsync(temporary_file.fileno())

        os.replace(temporary_path, STATE_FILE)
        temporary_path = None

        # Persist the directory entry as well as the file contents where the
        # platform supports directory fsync.
        try:
            directory_fd = os.open(STATE_FILE.parent, os.O_RDONLY)
        except OSError:
            directory_fd = None
        if directory_fd is not None:
            try:
                os.fsync(directory_fd)
            except OSError:
                pass
            finally:
                os.close(directory_fd)
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass


def event_id(cik: str, accession: str, form: str, document: str) -> str:
    raw = "|".join((cik, accession, form, document))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def filing_url(cik: str, accession: str, document: str) -> str:
    accession_compact = accession.replace("-", "")
    return (
        f"https://www.sec.gov/Archives/edgar/data/"
        f"{int(cik)}/{accession_compact}/{document}"
    )


def fetch_sec_events(cik: str, user_agent: str, forms: set[str]) -> list[FilingEvent]:
    data = http_get_json(SEC_SUBMISSIONS.format(cik=cik), user_agent)
    recent = data.get("filings", {}).get("recent", {})

    fields = ["accessionNumber", "filingDate", "form", "primaryDocument"]
    if not all(field in recent for field in fields):
        raise ValueError("Formato SEC submissions inatteso: campi mancanti.")

    company = data.get("name") or f"CIK {cik}"
    events: list[FilingEvent] = []

    for accession, filed, form, document in zip(
        recent["accessionNumber"],
        recent["filingDate"],
        recent["form"],
        recent["primaryDocument"],
    ):
        if form not in forms:
            continue

        eid = event_id(cik, accession, form, document)
        events.append(
            FilingEvent(
                source="SEC_EDGAR",
                cik=cik,
                accession=accession,
                form=form,
                filed_at=filed,
                primary_document=document,
                company=company,
                source_url=filing_url(cik, accession, document),
                event_id=eid,
            )
        )

    return events


def collect() -> list[FilingEvent]:
    if not os.getenv("SEC_USER_AGENT", "").strip():
        print("SPUTNIK: SEC collection skipped; SEC_USER_AGENT secret missing (no invalid SEC requests).", flush=True)
        return []
    import sputnik_analyst

    user_agent = os.getenv(
        "SEC_USER_AGENT",
        "SPUTNIK document monitor / contact not configured",
    )
    forms = {
        item.strip()
        for item in os.getenv("SPUTNIK_SEC_FORMS", sputnik_analyst.SEC_FORMS).split(",")
        if item.strip()
    }

    # Watchlist dell'analista (Trump Media + miliardari) più eventuali CIK da SPUTNIK_CIKS.
    # Il nome restituito dalla SEC deve corrispondere a quello atteso, altrimenti il CIK
    # viene scartato: un codice sbagliato non deve produrre avvisi attribuiti alla persona sbagliata.
    events: list[FilingEvent] = []
    for watched in sputnik_analyst.watchlist():
        cik = normalize_cik(watched.cik)
        try:
            found = fetch_sec_events(cik, user_agent, forms)
            time.sleep(0.2)
        except SECSourceCooldown as exc:
            print(f"SPUTNIK: SEC collection paused; remaining CIKs skipped: {exc}")
            break
        except Exception as exc:
            print(f"SPUTNIK: SEC source error CIK {cik} ({watched.label}): {exc}")
            continue
        sec_name = found[0].company if found else ""
        if found and not sputnik_analyst.name_matches(cik, sec_name):
            print(f"SPUTNIK: CIK {cik} scartato: la SEC lo intesta a {sec_name!r}, atteso {watched.expected!r} ({watched.label})")
            continue
        print(f"SPUTNIK: {watched.label}: {len(found)} documenti SEC (intestatario: {sec_name or 'n/d'})")
        events.extend(found)

    return events


EVENT_KEEP_DAYS = 120   # i documenti più vecchi restano nella deduplicazione dell'analista, non nello stato


def new_events(events: list[FilingEvent], state: dict[str, Any]) -> list[FilingEvent]:
    known = state.setdefault("events", {})
    cutoff = (utc_now() - timedelta(days=EVENT_KEEP_DAYS)).date().isoformat()
    fresh = []
    for event in events:
        if event.event_id in known or str(event.filed_at) < cutoff:
            continue
        known[event.event_id] = asdict(event)
        fresh.append(event)
    return fresh



def telegram_morning_message(state: dict[str, Any]) -> str:
    """Concrete morning briefing: documented activity + historical reaction."""
    transactions = [x for x in (state.get("transactions") or {}).values() if x.get("source_kind") == "FORM4_TRANSACTION"]
    transactions.sort(key=lambda x: str(x.get("transaction_date") or ""), reverse=True)
    findings = list((state.get("intelligence_history") or {}).values())
    findings.sort(key=lambda x: str(x.get("detected_at") or ""), reverse=True)
    lines = ["🛰️ SPUTNIK — BRIEF ORE 05:00", "━━━━━━━━━━━━━━━━━━", "🎯 RISULTATO"]
    if transactions:
        lines.append("🟢 OPERAZIONI FORM 4 DOCUMENTATE")
        for tx in transactions[:5]:
            emoji = "🟢" if tx.get("action") == "ACQUISTATO" else "🔴"
            lines.append(f"{emoji} {tx.get('security') or 'Titolo N/D'} — {tx.get('action')} — {tx.get('transaction_date') or 'N/D'}")
            lines.append(f"   Soggetto filing: {tx.get('reporting_owner') or 'N/D'} | Fonte SEC")
    else:
        lines.append("⚪ Nessuna operazione Form 4 documentata nel dataset.")
    directions: dict[str, int] = {}
    latest = None
    for item in findings[:50]:
        ar = item.get("action_reaction") or {}
        for asset, direction in (ar.get("historical_directions") or {}).items():
            key = f"{asset}:{direction}"
            directions[key] = directions.get(key, 0) + 1
        if ar.get("historical_matches") and latest is None:
            latest = ar
    lines.extend(["", "🧠 AZIONE → REAZIONE STORICA"])
    if directions:
        for key, count in sorted(directions.items(), key=lambda x: x[1], reverse=True)[:6]:
            asset, direction = key.split(":", 1)
            lines.append(f"• {asset}: {direction} ({count} analoghi)")
        if latest:
            lines.append(f"• Analogo: {latest['historical_matches'][0]}")
    else:
        lines.append("⚪ Nessun analogo storico sufficientemente documentato.")
    lines.extend(["", "📌 Solo eventi pubblici e reazioni storiche documentate.", "⚠️ Non è una garanzia sul prossimo movimento."])
    return "\n".join(lines)

def telegram_transaction_message(tx: TransactionRecord) -> str:
    emoji = "🟢" if tx.action == "ACQUISTATO" else "🔴"
    return (
        f"{emoji} SPUTNIK — {tx.action} DOCUMENTATO\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🏢 {tx.company}\n"
        f"👤 Soggetto: {tx.reporting_owner or 'N/D'}\n"
        f"📌 Titolo: {tx.security}\n"
        f"📦 Quantità: {tx.shares or 'N/D'}\n"
        f"💵 Prezzo: {tx.price or 'N/D'}\n"
        f"📅 Data operazione: {tx.transaction_date or 'N/D'}\n"
        f"📄 Form: {tx.form}\n"
        "🔎 Evidenza: PRIMARY_DOCUMENT\n"
        f"🔗 {tx.source_url}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "✅ Operazione documentata pubblicamente.\n"
        "ℹ️ La presenza nel filing non implica che la posizione sia ancora detenuta."
    )


def telegram_transactions_message(state: dict[str, Any]) -> str:
    items = [
        x for x in (state.get("transactions") or {}).values()
        if x.get("source_kind") == "FORM4_TRANSACTION"
    ]
    items.sort(key=lambda x: x.get("transaction_date", ""), reverse=True)
    if not items:
        return (
            "🛰️ SPUTNIK — OPERAZIONI\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "Nessun acquisto/vendita documentato disponibile."
        )
    lines = ["🛰️ SPUTNIK — ACQUISTI / VENDITE DOCUMENTATI", "━━━━━━━━━━━━━━━━━━"]
    for item in items[:10]:
        emoji = "🟢" if item.get("action") == "ACQUISTATO" else "🔴"
        lines.append(
            f"{emoji} {item.get('action', 'N/D')} — {item.get('security', 'N/D')}\n"
            f"🏢 {item.get('company', 'N/D')} | 👤 {item.get('reporting_owner', 'N/D')}\n"
            f"📦 {item.get('shares', 'N/D')} | 💵 {item.get('price', 'N/D')}\n"
            f"📅 {item.get('transaction_date', 'N/D')} | 📄 Form {item.get('form', 'N/D')}\n"
            f"🔗 {item.get('source_url', '')}"
        )
    return "\n━━━━━━━━━━━━━━━━━━\n".join(lines)


def telegram_purchases_message(state: dict[str, Any]) -> str:
    items = [
        x for x in (state.get("transactions") or {}).values()
        if x.get("action") == "ACQUISTATO" and x.get("source_kind") == "FORM4_TRANSACTION"
    ]
    items.sort(key=lambda x: x.get("transaction_date", ""), reverse=True)
    if not items:
        return "🟢 SPUTNIK — ACQUISTI\n━━━━━━━━━━━━━━━━━━\nNessun acquisto documentato disponibile."
    lines = ["🟢 SPUTNIK — COSA È STATO ACQUISTATO", "━━━━━━━━━━━━━━━━━━"]
    for item in items[:10]:
        lines.append(
            f"📌 {item.get('security', 'N/D')}\n"
            f"🏢 {item.get('company', 'N/D')} | 👤 {item.get('reporting_owner', 'N/D')}\n"
            f"📦 Quantità: {item.get('shares', 'N/D')} | 💵 Prezzo: {item.get('price', 'N/D')}\n"
            f"📅 Data operazione: {item.get('transaction_date', 'N/D')}\n"
            f"📄 Form {item.get('form', 'N/D')} | 🔗 {item.get('source_url', '')}"
        )
    return "\n━━━━━━━━━━━━━━━━━━\n".join(lines)



def telegram_positions_message(state: dict[str, Any]) -> str:
    items = [
        x for x in (state.get("transactions") or {}).values()
        if x.get("source_kind") == "13F_POSITION"
    ]
    items.sort(key=lambda x: x.get("transaction_date", ""), reverse=True)
    if not items:
        return "📊 SPUTNIK — POSIZIONI 13F\\n━━━━━━━━━━━━━━━━━━\\nNessuna posizione 13F disponibile."
    lines = ["📊 SPUTNIK — POSIZIONI DICHIARATE", "━━━━━━━━━━━━━━━━━━"]
    for item in items[:10]:
        lines.append(
            f"📌 {item.get('security', 'N/D')}\\n"
            f"📦 Quantità: {item.get('shares', 'N/D')}\\n"
            f"💰 Valore 13F: {item.get('price', 'N/D')}\\n"
            f"📅 Filing: {item.get('filing_date', 'N/D')}\\n"
            f"🔗 {item.get('source_url', '')}"
        )
    return "\\n━━━━━━━━━━━━━━━━━━\\n".join(lines)

def telegram_sales_message(state: dict[str, Any]) -> str:
    items = [
        x for x in (state.get("transactions") or {}).values()
        if x.get("action") == "VENDUTO" and x.get("source_kind") == "FORM4_TRANSACTION"
    ]
    items.sort(key=lambda x: x.get("transaction_date", ""), reverse=True)
    if not items:
        return "🔴 SPUTNIK — VENDITE\n━━━━━━━━━━━━━━━━━━\nNessuna vendita documentata disponibile."
    lines = ["🔴 SPUTNIK — COSA È STATO VENDUTO", "━━━━━━━━━━━━━━━━━━"]
    for item in items[:10]:
        lines.append(
            f"📌 {item.get('security', 'N/D')}\n"
            f"🏢 {item.get('company', 'N/D')} | 👤 {item.get('reporting_owner', 'N/D')}\n"
            f"📦 Quantità: {item.get('shares', 'N/D')} | 💵 Prezzo: {item.get('price', 'N/D')}\n"
            f"📅 Data operazione: {item.get('transaction_date', 'N/D')}\n"
            f"📄 Form {item.get('form', 'N/D')} | 🔗 {item.get('source_url', '')}"
        )
    return "\n━━━━━━━━━━━━━━━━━━\n".join(lines)


def transaction_key(tx: TransactionRecord) -> str:
    raw = "|".join((
        tx.event_id, tx.action, tx.security, tx.shares,
        tx.price, tx.transaction_date, tx.reporting_owner,
    ))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

def telegram_message(event: FilingEvent) -> str:
    return (
        "🛰️ SPUTNIK — NUOVO DOCUMENTO\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🏢 {event.company}\n"
        f"📄 Form: {event.form}\n"
        f"📅 Filing: {event.filed_at}\n"
        f"🧾 Stato: {event.status}\n"
        f"🔎 Evidenza: {event.evidence}\n"
        f"📌 Tipo: {event.transaction_type}\n"
        f"🔗 {event.source_url}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "ℹ️ Evento documentale pubblico. Nessuna operazione privata viene inferita."
    )


def send_telegram(message: str, chat_id: str | None = None) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = str(chat_id or os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat_id:
        print("SPUTNIK: Telegram non configurato.")
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode(
        {
            "chat_id": chat_id,
            "text": message,
            "disable_web_page_preview": "true",
            # Remove any persistent custom reply keyboard when Sputnik replies.
            "reply_markup": json.dumps({"remove_keyboard": True}),
        }
    ).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="POST")
    request.add_header("Content-Type", "application/x-www-form-urlencoded")

    send_started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            payload = json.loads(response.read().decode("utf-8"))
        send_elapsed_ms = (time.monotonic() - send_started) * 1000.0
        message_id = confirmed_message_id(payload)
        if message_id is not None:
            print(f"SPUTNIK: Telegram API round-trip={send_elapsed_ms:.0f}ms | delivery confirmed | message_id={message_id}.")
            return True
        if isinstance(payload, dict) and payload.get("ok") is False:
            print(f"SPUTNIK: Telegram API round-trip={send_elapsed_ms:.0f}ms | delivery rejected.")
            print(f"SPUTNIK: Telegram API error: {payload.get('description', 'unknown error')}")
        else:
            print(f"SPUTNIK: Telegram API round-trip={send_elapsed_ms:.0f}ms | delivery NOT confirmed.")
    except urllib.error.HTTPError as exc:
        send_elapsed_ms = (time.monotonic() - send_started) * 1000.0
        print(f"SPUTNIK: Telegram API round-trip={send_elapsed_ms:.0f}ms | HTTP error {exc.code}.")
        try:
            payload = json.loads(exc.read().decode("utf-8", errors="replace"))
            if isinstance(payload, dict):
                print(f"SPUTNIK: Telegram API error: {payload.get('description', 'unknown error')}")
        except Exception:
            pass
    except urllib.error.URLError as exc:
        send_elapsed_ms = (time.monotonic() - send_started) * 1000.0
        print(f"SPUTNIK: Telegram API round-trip={send_elapsed_ms:.0f}ms | network error: {exc.reason}")
    except Exception as exc:
        send_elapsed_ms = (time.monotonic() - send_started) * 1000.0
        print(f"SPUTNIK: Telegram API round-trip={send_elapsed_ms:.0f}ms | exception: {type(exc).__name__}")
    return False


def telegram_api(method: str, token: str, params: dict[str, Any] | None = None, http_timeout: float | None = None) -> dict[str, Any]:
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = urllib.parse.urlencode(params or {}).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="POST")
    request.add_header("Content-Type", "application/x-www-form-urlencoded")
    timeout = TELEGRAM_HTTP_TIMEOUT if http_timeout is None else http_timeout
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def ensure_polling_mode(token: str) -> None:
    """Ensure SPUTNIK uses Telegram long polling rather than a webhook."""
    try:
        info = telegram_api("getWebhookInfo", token)
        result = info.get("result") or {}
        webhook_url = str(result.get("url") or "")
        if webhook_url:
            print("SPUTNIK: Telegram webhook rilevato; lo rimuovo per usare il polling.")
            deleted = telegram_api("deleteWebhook", token, {"drop_pending_updates": "false"})
            if deleted.get("ok"):
                print("SPUTNIK: webhook rimosso; aggiornamenti pendenti conservati.")
            else:
                print(
                    "SPUTNIK: impossibile rimuovere il webhook: "
                    f"{deleted.get('description', 'unknown error')}"
                )
        else:
            print("SPUTNIK: Telegram webhook assente; long polling disponibile.")
    except urllib.error.HTTPError as exc:
        print(f"SPUTNIK: Telegram webhook HTTP error {exc.code}.")
        try:
            payload = json.loads(exc.read().decode("utf-8", errors="replace"))
            print(f"SPUTNIK: Telegram API error: {payload.get('description', 'unknown error')}")
        except Exception:
            pass
    except urllib.error.URLError as exc:
        print(f"SPUTNIK: Telegram webhook network error: {exc.reason}")
    except Exception as exc:
        print(f"SPUTNIK: Telegram webhook check error: {type(exc).__name__}")


def telegram_help_message() -> str:
    return (
        "🛰️ SPUTNIK — COMANDI\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "🏠 HOME — dashboard completa\n"
        "🏆 CLASSIFICA — ranking operativo\n"
        "🟢 COSA COMPRARE — migliori candidati\n"
        "🛒 CARRELLO CFD — Entry/SL/TP/Size se verificabili\n"
        "🎯 CATALIZZATORI — eventi e settori da monitorare\n"
        "🏛️ TRUMP / WHITE HOUSE — briefing politico\n"
        "📰 NEWS — ultime correlazioni pubbliche\n"
        "🧾 SEC / OGE — filing e disclosure\n"
        "📊 SETTORI / IMPATTO — esposizioni documentate\n"
        "🔎 ANALISI — incrocio delle evidenze\n"
        "💰 ACQUISTI — acquisti documentati\n"
        "🔄 AGGIORNA — stato dell'ultimo aggiornamento\n"
        "⚙️ STATO — stato Telegram/motore\n"
        "ℹ️ AIUTO — questa lista\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "⌨️ Comandi rapidi:\n"
        "/start — attiva il monitoraggio\n"
        "/stop — ferma il monitoraggio\n"
        "/status — stato del sistema\n"
        "/test — prova Telegram\n"
        "/scan — stato scansione\n"
        "/filings — ultimi filing rilevati\n"
        "/transactions — acquisti e vendite documentati\n"
        "/purchases — cosa è stato acquistato\n"
        "/sales — cosa è stato venduto\n"
        "/news — ultime correlazioni pubbliche\n"
        "/brief — riepilogo intelligence\n"
        "Cosa comprare? / Cosa compro oggi? — classifica SPUTNIK\n"
        "/help — mostra questa lista\n\n"
        "📒 Diario delle tue operazioni (rispondo entro ~15 minuti):\n"
        "«short oro 0,49 a 3642,57» · «compro nasdaq 0,01 a 27264»\n"
        "«chiuso oro a 3601,96 +18,24» · «diario» · «annulla»\n\n"
        "👁️ Azioni seguite (trimestrali e cali forti):\n"
        "«azioni» · «segui RMD» · «segui INTU a 410» · «smetti CTSH»"
    )


def telegram_filings_message(state: dict[str, Any]) -> str:
    events = list((state.get("events") or {}).values())
    events.sort(key=lambda x: x.get("filed_at", ""), reverse=True)
    if not events:
        return "🛰️ SPUTNIK — FILING\n━━━━━━━━━━━━━━━━━━\nNessun filing disponibile nello stato locale."
    lines = ["🛰️ SPUTNIK — ULTIMI FILING", "━━━━━━━━━━━━━━━━━━"]
    for item in events[:5]:
        lines.append(
            f"📄 {item.get('form', '?')} — {item.get('company', 'N/D')}\n"
            f"📅 {item.get('filed_at', 'N/D')}\n"
            f"🔗 {item.get('source_url', '')}"
        )
    return "\n━━━━━━━━━━━━━━━━━━\n".join(lines)


def telegram_news_message(state: dict[str, Any]) -> str:
    items = list((state.get("intelligence_history") or {}).values())
    items.sort(key=lambda x: x.get("detected_at", ""), reverse=True)
    if not items:
        return "🛰️ SPUTNIK — NEWS\n━━━━━━━━━━━━━━━━━━\nNessuna correlazione pubblica disponibile."
    lines = ["🛰️ SPUTNIK — ULTIME NEWS", "━━━━━━━━━━━━━━━━━━"]
    for item in items[:5]:
        lines.append(
            f"📡 {item.get('source', 'N/D')}\n"
            f"📰 {item.get('title') or 'Pagina generale / titolo non disponibile'}\n"
            f"🕒 {item.get('published') or item.get('detected_at', 'N/D')}\n"
            f"🧩 {', '.join(item.get('domains', [])) or 'Nessuna area'}\n"
            f"🔎 {item.get('evidence', 'N/D')}\n"
            f"🔗 {item.get('url', '')}"
        )
    return "\n━━━━━━━━━━━━━━━━━━\n".join(lines)


def telegram_brief_message(state: dict[str, Any]) -> str:
    events = list((state.get("events") or {}).values())
    items = list((state.get("intelligence_history") or {}).values())
    events.sort(key=lambda x: x.get("filed_at", ""), reverse=True)
    items.sort(key=lambda x: x.get("detected_at", ""), reverse=True)
    forms = {}
    for event in events[:20]:
        forms[event.get("form", "N/D")] = forms.get(event.get("form", "N/D"), 0) + 1
    latest = events[0] if events else None
    latest_news = items[0] if items else None
    return (
        "🛰️ SPUTNIK — BRIEF\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"📡 Stato: {'ATTIVO' if state.get('telegram_active') else 'FERMO'}\n"
        f"📄 Filing archiviati: {len(events)}\n"
        f"💰 Operazioni documentate: {len(state.get('transactions') or {})}\n"
        f"🧩 Correlazioni archiviate: {len(items)}\n"
        f"📊 Form principali: {', '.join(f'{k}={v}' for k, v in list(forms.items())[:5]) or 'N/D'}\n"
        f"📄 Ultimo filing: {(latest or {}).get('company', 'N/D')} {(latest or {}).get('form', '')}\n"
        f"📡 Ultima fonte: {(latest_news or {}).get('source', 'N/D')}\n"
        "⚠️ Le correlazioni non provano investimenti, intenzioni o transazioni private."
    )


def telegram_help_message_with_commands() -> str:
    return telegram_help_message()


def telegram_trump_order_message(state: dict[str, Any]) -> str:
    """Return a ranked, evidence-labeled BUY candidate view for the natural-language command."""
    transactions = [
        x for x in (state.get("transactions") or {}).values()
        if x.get("source_kind") == "FORM4_TRANSACTION"
    ]
    purchases = [x for x in transactions if x.get("action") == "ACQUISTATO"]
    purchases.sort(key=lambda x: x.get("transaction_date", ""), reverse=True)

    asset_map = {
        "ENERGY": ("PETROLIO / ENERGIA", "oil, crude, brent, wti, natural gas, lng, energy"),
        "METALS": ("ORO / METALLI", "gold, silver, copper, metals"),
        "AGRICULTURE": ("AGRICOLTURA", "corn, wheat, soybean, sugar, coffee, cocoa"),
        "DEFENSE": ("DIFESA / AEROSPAZIO", "defense, aerospace, military"),
        "AI_TECH": ("AI / SEMICONDUTTORI", "artificial intelligence, semiconductor, chip"),
        "SPACE": ("SPAZIO", "space, satellite, rocket"),
        "CRYPTO": ("CRYPTO", "bitcoin, ethereum, crypto"),
        "MEDIA": ("MEDIA", "media, social"),
        "REAL_ESTATE": ("REAL ESTATE", "property, real estate, hotel"),
        "TRADE_POLICY": ("DAZI / POLITICA COMMERCIALE", "tariffs, trade deal, sanctions"),
        "RATES_MACRO": ("TASSI / DOLLARO", "interest rates, inflation, treasury yields, dollar"),
    }

    scores: dict[str, dict[str, Any]] = {}
    for item in purchases[:20]:
        security = str(item.get("security") or "")
        company = str(item.get("company") or "")
        label = f"{security} — {company}".strip(" —")
        scores.setdefault(label, {
            "label": label,
            "score": 70,
            "reason": "acquisto documentato in Form 4",
            "evidence": "FORM4_TRANSACTION",
            "date": item.get("transaction_date") or item.get("filing_date") or "N/D",
            "url": item.get("source_url") or "",
        })
        scores[label]["score"] = min(95, scores[label]["score"] + 5)

    # Public-source correlations are weaker than an actual Form 4 transaction.
    for item in sorted(
        (state.get("intelligence_history") or {}).values(),
        key=lambda x: x.get("detected_at", ""),
        reverse=True,
    )[:20]:
        for domain in item.get("domains", []):
            meta = asset_map.get(domain)
            if not meta:
                continue
            label = meta[0]
            entry = scores.setdefault(label, {
                "label": label,
                "score": 55,
                "reason": "correlazione da fonte pubblica",
                "evidence": item.get("evidence", "PUBLIC_SOURCE_TEXT"),
                "date": item.get("detected_at", "N/D"),
                "url": item.get("url", ""),
            })
            entry["score"] = min(69, entry["score"] + 2)

    ranked = sorted(scores.values(), key=lambda x: x["score"], reverse=True)[:5]
    lines = [
        "🛰️ SPUTNIK — TRUMP ORDINA",
        "━━━━━━━━━━━━━━━━━━",
        "🎯 Cosa comprare secondo il motore:",
    ]
    if not ranked:
        lines.extend([
            "⚪ NESSUN BUY — dati insufficienti",
            "",
            "SPUTNIK non ha abbastanza evidenza pubblica per proporre un candidato.",
        ])
    else:
        for idx, item in enumerate(ranked, 1):
            lines.extend([
                f"{idx}. 🟢 BUY CANDIDATO — {item['label']}",
                f"   Score evidenza: {item['score']}/100",
                f"   Motivo: {item['reason']}",
                f"   Evidenza: {item['evidence']}",
                f"   Data: {item['date']}",
                f"   🔗 {item['url']}" if item["url"] else "",
            ])

    lines.extend([
        "",
        "⚠️ BUY CANDIDATO = valutazione analitica SPUTNIK, NON ordine di mercato.",
        "⚠️ Un filing Form 4 documenta un'operazione del soggetto indicato; una correlazione pubblica non prova un acquisto.",
        "ℹ️ SPUTNIK non esegue ordini.",
    ])
    return "\n".join(line for line in lines if line != "")



def _eurusd_now() -> float | None:
    try:
        from sputnik_demo.data import fetch
        return fetch("EURUSD=X", range_="5d", interval="1d").last_price
    except Exception:
        return None


def poll_telegram_commands(state: dict[str, Any]) -> bool:
    """Process Telegram commands and auto-discover the first private chat."""
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    configured_chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token:
        print("SPUTNIK: Telegram token non configurato.")
        return bool(state.get("telegram_active", False))

    # A previously discovered chat ID takes priority. The repository secret is
    # only a fallback; this lets SPUTNIK discover the chat from /start.
    chat_id = str(state.get("telegram_chat_id") or configured_chat_id).strip()

    offset = int(state.get("telegram_update_offset", 0) or 0)
    try:
        payload = telegram_api(
            "getUpdates",
            token,
            {"offset": offset, "timeout": TELEGRAM_POLL_TIMEOUT, "allowed_updates": '[\"message\"]'},
            http_timeout=max(TELEGRAM_HTTP_TIMEOUT, TELEGRAM_POLL_TIMEOUT + 10),
        )
    except urllib.error.HTTPError as exc:
        print(f"SPUTNIK: Telegram polling HTTP error {exc.code}.")
        try:
            error_payload = json.loads(exc.read().decode("utf-8", errors="replace"))
            print(f"SPUTNIK: Telegram polling API error: {error_payload.get('description', 'unknown error')}")
        except Exception:
            pass
        return bool(state.get("telegram_active", False))
    except urllib.error.URLError as exc:
        print(f"SPUTNIK: Telegram polling network error: {exc.reason}")
        return bool(state.get("telegram_active", False))
    except Exception as exc:
        print(f"SPUTNIK: Telegram polling error: {type(exc).__name__}")
        return bool(state.get("telegram_active", False))

    if not payload.get("ok"):
        print(f"SPUTNIK: Telegram polling API error: {payload.get('description', 'unknown error')}")
        return bool(state.get("telegram_active", False))

    active = bool(state.get("telegram_active", False))
    updates = payload.get("result", [])
    print(f"SPUTNIK: Telegram updates ricevuti: {len(updates)}")
    accepted = 0

    for update in updates:
        update_id = int(update.get("update_id", 0))
        state["telegram_update_offset"] = max(
            int(state.get("telegram_update_offset", 0) or 0),
            update_id + 1,
        )

        message = update.get("message") or {}
        chat = message.get("chat") or {}
        incoming_chat = str(chat.get("id", ""))
        chat_type = str(chat.get("type", ""))
        command = str(message.get("text", "")).strip().lower()
        normalized_command = re.sub(r"\s+", " ", command).strip()

        # /start from a private chat establishes or refreshes the authorized chat.
        # This also repairs a stale TELEGRAM_CHAT_ID secret automatically.
        if chat_type == "private" and command == "/start":
            chat_id = incoming_chat
            state["telegram_chat_id"] = chat_id
            print("SPUTNIK: Chat ID Telegram scoperto/aggiornato automaticamente.")
        elif incoming_chat != chat_id:
            print("SPUTNIK: comando ricevuto da una chat non autorizzata.")
            continue

        accepted += 1

        raw_text = str(message.get("text", ""))
        if sputnik_journal.is_journal(raw_text):
            reply = sputnik_journal.handle(raw_text, state, eurusd=_eurusd_now)
            if reply:
                send_telegram(reply, chat_id=chat_id)
        elif sputnik_stocks.is_command(raw_text):
            reply = sputnik_stocks.handle(raw_text, state)
            if reply:
                send_telegram(reply, chat_id=chat_id)
        elif normalized_command in {"trump ordina", "trump cosa compro", "trump cosa comprare"}:
            send_telegram(telegram_trump_order_message(state), chat_id=chat_id)
        elif command == "/help":
            send_telegram(telegram_help_message(), chat_id=chat_id)
        elif command == "/filings":
            send_telegram(telegram_filings_message(state), chat_id=chat_id)
        elif command == "/transactions":
            send_telegram(telegram_transactions_message(state), chat_id=chat_id)
        elif command == "/purchases":
            send_telegram(telegram_purchases_message(state), chat_id=chat_id)
        elif command == "/sales":
            send_telegram(telegram_sales_message(state), chat_id=chat_id)
        elif command == "/positions":
            send_telegram(telegram_positions_message(state), chat_id=chat_id)
        elif command == "/news":
            send_telegram(telegram_news_message(state), chat_id=chat_id)
        elif command == "/brief":
            send_telegram(telegram_brief_message(state), chat_id=chat_id)
        elif command in {"/strumento", "/strumento_da_tradare"}:
            try:
                from sputnik_trading_instrument import recommend_trading_instrument, format_trading_instrument_message
                recent = list((state.get("intelligence_history") or {}).values())[-30:]
                rec = recommend_trading_instrument(recent)
                msg = format_trading_instrument_message(rec)
                send_telegram(msg, chat_id=chat_id)
                from sputnik_cfd import build_cfd_signal, format_cfd_signal
                quotes = state.get("market_quotes") or state.get("quotes") or {}
                send_telegram(format_cfd_signal(build_cfd_signal(rec, quotes)), chat_id=chat_id)
            except Exception as exc:
                send_telegram(
                    f"🛰️ SPUTNIK — STRUMENTO\n━━━━━━━━━━━━━━━━━━\n⚠️ Errore: {type(exc).__name__}",
                    chat_id=chat_id,
                )
        elif command in {"/segnale", "/cfd", "/segnale_cfd"}:
            try:
                from sputnik_trading_instrument import recommend_trading_instrument
                from sputnik_cfd import build_cfd_signal, format_cfd_signal
                recent = list((state.get("intelligence_history") or {}).values())[-30:]
                rec = recommend_trading_instrument(recent)
                quotes = state.get("market_quotes") or state.get("quotes") or {}
                signal = build_cfd_signal(rec, quotes)
                send_telegram(format_cfd_signal(signal), chat_id=chat_id)
            except Exception as exc:
                send_telegram(
                    f"🛰️ SPUTNIK — SEGNALE CFD\n━━━━━━━━━━━━━━━━━━\n⚠️ Errore: {type(exc).__name__}",
                    chat_id=chat_id,
                )
        elif command == "/scan":
            send_telegram("🛰️ SPUTNIK — SCAN AVVIATA\n━━━━━━━━━━━━━━━━━━\n🔎 Controllo SEC in corso...", chat_id=chat_id)
            scan_events = collect()
            fresh_scan = new_events(scan_events, state)
            scan_transactions = extract_transactions(scan_events)
            stored_transactions = state.setdefault("transactions", {})
            fresh_transactions: list[TransactionRecord] = []
            for tx in scan_transactions:
                key = transaction_key(tx)
                if key not in stored_transactions:
                    stored_transactions[key] = asdict(tx)
                    fresh_transactions.append(tx)
            save_state(state)
            send_telegram(
                f"🛰️ SPUTNIK — SCAN COMPLETATA\n━━━━━━━━━━━━━━━━━━\n📄 Filing trovati: {len(scan_events)}\n🆕 Nuovi filing: {len(fresh_scan)}\n💰 Nuove operazioni documentate: {len(fresh_transactions)}",
                chat_id=chat_id,
            )
            for tx in fresh_transactions:
                send_telegram(telegram_transaction_message(tx), chat_id=chat_id)
            for event in fresh_scan:
                send_telegram(telegram_message(event), chat_id=chat_id)
        elif command == "/start":
            active = True
            send_telegram(
                "🛰️ SPUTNIK ATTIVO\n━━━━━━━━━━━━━━━━━━\n"
                "✅ Monitoraggio attivato.\n"
                "🔐 Chat Telegram riconosciuta automaticamente.\n"
                "📡 Controllo SEC ad ogni esecuzione GitHub Actions.\n"
                "⏱️ Frequenza: ogni 5 minuti.\n"
                "⏱️ Comandi: /status /scan /strumento /segnale /cfd /filings /transactions /purchases /sales /positions /news /brief /help /stop /test",
                chat_id=chat_id,
            )
        elif command == "/stop":
            active = False
            send_telegram(
                "🛰️ SPUTNIK FERMATO\n━━━━━━━━━━━━━━━━━━\n⛔ Monitoraggio sospeso.",
                chat_id=chat_id,
            )
        elif command == "/status":
            status = "ATTIVO" if active else "FERMO"
            send_telegram(
                f"🛰️ SPUTNIK — STATO\n━━━━━━━━━━━━━━━━━━\n"
                f"📡 Monitoraggio: {status}\n"
                "⏱️ Frequenza: ogni 5 minuti\n"
                "🔎 Fonte: SEC EDGAR",
                chat_id=chat_id,
            )
        elif command == "/test":
            send_telegram(telegram_test_message(), chat_id=chat_id)

    print(f"SPUTNIK: Telegram comandi autorizzati: {accepted}")
    state["telegram_active"] = active
    if chat_id:
        state["telegram_chat_id"] = chat_id
    return active

def telegram_test_message() -> str:
    return (
        "🛰️ SPUTNIK — TELEGRAM ONLINE\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "✅ Connessione Telegram verificata.\n"
        "🔐 Token e Chat ID ricevuti da GitHub Secrets.\n"
        "📡 SPUTNIK resta separato da GAGARIN.\n"
        "ℹ️ Messaggio di test: nessuna operazione di mercato."
    )


def main() -> None:
    run_started = time.monotonic()
    print(f"SPUTNIK: run started | utc={utc_now().isoformat()}", flush=True)
    if os.getenv("SPUTNIK_TELEGRAM_TEST", "").strip().lower() in {"1", "true", "yes"}:
        print("SPUTNIK: esecuzione test Telegram.")
        if not send_telegram(telegram_test_message()):
            raise SystemExit("SPUTNIK: test Telegram fallito.")
        print("SPUTNIK: test Telegram riuscito.")
        return

    state = load_state()
    telegram_polling_enabled = os.getenv("SPUTNIK_TELEGRAM_POLLING", "1").strip().lower() in {"1", "true", "yes"}
    if telegram_polling_enabled:
        ensure_polling_mode(os.getenv("TELEGRAM_BOT_TOKEN", ""))
        active = poll_telegram_commands(state)
        save_state(state)

        # Legacy fallback only. Production Telegram polling is handled by the
        # dedicated persistent listener service when SPUTNIK_TELEGRAM_POLLING=0.
        if active:
            deadline = time.monotonic() + max(0, TELEGRAM_LISTEN_SECONDS)
            while time.monotonic() < deadline:
                previous_active = active
                active = poll_telegram_commands(state)
                save_state(state)
                if not active or not previous_active:
                    break
    else:
        active = bool(state.get("telegram_active", True))
        print("SPUTNIK: Telegram polling GitHub Actions disabilitato; listener dedicato attivo.")

    if not active:
        save_state(state)
        print("SPUTNIK: monitoraggio fermo. Usa /start su Telegram.")
        return

    stage_started = time.monotonic()
    events = collect()
    print(f"SPUTNIK: SEC collection={((time.monotonic() - stage_started) * 1000.0):.0f}ms | filings={len(events)}", flush=True)
    fresh = new_events(events, state)
    import sputnik_analyst
    # Leggi i dettagli solo dei documenti nuovi e recenti (non tutto lo storico a ogni giro).
    analyst_alert_events, analyst_archive_events = sputnik_analyst.select_filings(events, state)
    all_transaction_events = sputnik_analyst.to_extract(analyst_alert_events, analyst_archive_events)
    stage_started = time.monotonic()
    transactions = extract_transactions(all_transaction_events)
    print(f"SPUTNIK: transaction extraction={((time.monotonic() - stage_started) * 1000.0):.0f}ms | records={len(transactions)}", flush=True)
    stored_transactions = state.setdefault("transactions", {})
    new_transactions: list[TransactionRecord] = []
    for tx in transactions:
        key = transaction_key(tx)
        if key not in stored_transactions:
            stored_transactions[key] = asdict(tx)
            new_transactions.append(tx)
    alert_event_ids = {event.event_id for event in analyst_alert_events}
    alert_urls = {tx.source_url for tx in transactions if tx.event_id in alert_event_ids}
    remembered_moves = sputnik_analyst.remember_moves(state, transactions)
    alert_moves = [move for move in remembered_moves if move.get("url") in alert_urls]
    # Radar dei grandi: acquisti virtuali da 100 € che copiano Form 4, nuovi 13D/13G e nuove posizioni 13F.
    try:
        import sputnik_radar
        ua = os.getenv("SEC_USER_AGENT", "SPUTNIK document monitor / contact not configured")
        def latest_13f(cik: str) -> list[TransactionRecord]:
            found = [e for e in fetch_sec_events(cik, ua, {"13F-HR"})]
            return extract_13f_positions(found[0], ua) if found else []
        seeded = sputnik_radar.seed(state, [w.cik for w in sputnik_analyst.watchlist()], latest_13f)
        if seeded:
            print(f"SPUTNIK RADAR: base 13F caricata per {seeded} investitori.", flush=True)
        radar_msgs = sputnik_radar.on_moves(state, alert_moves)
        radar_msgs += sputnik_radar.on_schedules(state, analyst_alert_events, sputnik_analyst.label_for, ua,
                                                 fetch_public_document)
        radar_msgs += sputnik_radar.on_13f(state, transactions, alert_event_ids, sputnik_analyst.label_for)
        try:   # acquisti dei manager di tutte le società USA (cluster e capi azienda)
            import sputnik_insiders

            def sec_fetch(url: str) -> bytes:
                time.sleep(0.12)   # sotto il limite SEC di 10 richieste al secondo
                return fetch_public_document(url, ua)
            found = sputnik_insiders.poll(state, sec_fetch)
            radar_msgs += sputnik_insiders.signals(state)
            print(f"SPUTNIK MANAGER: {found} acquisti di dirigenti letti in questo giro.", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"SPUTNIK MANAGER: non eseguito: {type(exc).__name__}: {exc}", flush=True)
        radar_msgs += sputnik_radar.check(state)
        radar_msgs += sputnik_radar.volume_alerts(state, label=sputnik_analyst.label_for)
        if radar_msgs:
            state["analyst_outbox"] = list(state.get("analyst_outbox") or []) + radar_msgs
        print(f"SPUTNIK RADAR: {len(radar_msgs)} messaggi, {len(state['radar']['open'])} copie aperte.", flush=True)
    except Exception as exc:  # noqa: BLE001 — il radar in prova non deve fermare Sputnik
        print(f"SPUTNIK RADAR: non eseguito: {type(exc).__name__}: {exc}", flush=True)
    stage_started = time.monotonic()
    intelligence = intelligence_snapshot(state)
    print(f"SPUTNIK: public intelligence scan={((time.monotonic() - stage_started) * 1000.0):.0f}ms | findings={len(intelligence)}", flush=True)
    stage_started = time.monotonic()
    gagarin_confirmation = forward_findings_to_gagarin(intelligence)
    print(f"SPUTNIK: GAGARIN forwarding={((time.monotonic() - stage_started) * 1000.0):.0f}ms", flush=True)
    if gagarin_confirmation:
        state["gagarin_confirmations"] = {
            str(item.get("event_id") or index): item
            for index, item in enumerate(gagarin_confirmation.get("events") or [])
        }
    from zoneinfo import ZoneInfo
    local_now = utc_now().astimezone(ZoneInfo("Europe/Rome"))
    morning_key = local_now.date().isoformat()
    # Daily brief is sent on the first successful scan of the day, not at a fixed hour.
    # Event/filing alerts above are always dispatched as soon as each run detects them.
    morning_due = state.get("morning_brief_date") != morning_key
    if morning_due:
        state["morning_brief_date"] = morning_key
    save_state(state)

    print(f"SPUTNIK: {len(events)} filing trovati, {len(fresh)} nuovi.")
    print(f"SPUTNIK: {len(new_transactions)} nuove operazioni documentate.")
    print(f"SPUTNIK: {len(intelligence)} nuove correlazioni da fonti pubbliche.")

    notifications_started = time.monotonic()
    # Analista Trump & miliardari: messaggi informativi (non segnali operativi),
    # attivabili dal workflow con SPUTNIK_ANALYST_TELEGRAM=1.
    try:
        verified = sputnik_analyst.track_predictions(state)
        if verified:
            print(f"SPUTNIK ANALISTA: {verified} ipotesi Trump verificate dopo 24 ore.", flush=True)
    except Exception as exc:
        print(f"SPUTNIK ANALISTA: verifica ipotesi non riuscita: {type(exc).__name__}", flush=True)
    try:
        if sputnik_analyst.write_context(state):
            print("SPUTNIK ANALISTA: contesto per il bot CFD aggiornato (sputnik_context.json).", flush=True)
    except Exception as exc:
        print(f"SPUTNIK ANALISTA: contesto CFD non aggiornato: {type(exc).__name__}", flush=True)
    if os.getenv("SPUTNIK_ANALYST_TELEGRAM", "").strip().lower() in {"1", "true", "yes"}:
        delivered = sputnik_analyst.deliver(state, intelligence, analyst_alert_events, alert_moves, send_telegram)
        save_state(state)
        print(
            f"SPUTNIK ANALISTA: {delivered} messaggi consegnati, "
            f"{len(state.get('analyst_outbox') or [])} in attesa di nuovo invio.",
            flush=True,
        )
    try:
        sent = sputnik_stocks.daily_check(state, send_telegram)
        save_state(state)
        print(f"SPUTNIK AZIONI: controllo giornaliero fatto, {sent} avvisi.", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"SPUTNIK AZIONI: controllo non riuscito: {type(exc).__name__}", flush=True)
    # Research/filing summaries are not validated equity LONG/SHORT signals.
    # Retain collection and deduplication, but do not push them to Telegram.
    # Only a separately validated equity signal may use the delivery channel.
    print(
        "SPUTNIK: legacy filing/transaction/news Telegram pushes suppressed; "
        "awaiting validated equity LONG/SHORT with ENTRY/SL/TP",
        flush=True,
    )

    # Trading instrument recommendation after catalyst analysis
    try:
        from sputnik_trading_instrument import recommend_trading_instrument, format_trading_instrument_message
        recent = list((state.get("intelligence_history") or {}).values())[-30:]
        all_findings = recent + (intelligence or [])
        rec = recommend_trading_instrument(all_findings)
        if rec:
            # This legacy recommender still selects commodities and preliminary
            # hypotheses without a validated equity quote or ENTRY/SL/TP.
            # Keep its output in logs; never publish it as an actionable signal.
            print(format_trading_instrument_message(rec))
            print("SPUTNIK: preliminary/legacy recommendation suppressed; no validated equity signal with fresh quote and ENTRY/SL/TP")
    except Exception as exc:
        print(f"SPUTNIK: trading instrument recommender failed: {type(exc).__name__}: {exc}")

    # Gagarin handoff summaries and daily briefs are informational, not signals.
    # Keep them in the persisted research state without unsolicited Telegram pushes.

    print(f"SPUTNIK: notification stage={((time.monotonic() - notifications_started) * 1000.0):.0f}ms", flush=True)
    print(f"SPUTNIK: total run={((time.monotonic() - run_started) * 1000.0):.0f}ms", flush=True)


def fast_main() -> None:
    """Corsia veloce (ogni 5 minuti): solo i post di Trump e della Casa Bianca.

    Niente SEC né home page: legge i feed, manda gli avvisi Trump, aggiorna il
    contesto per il bot CFD e la verifica delle ipotesi. Il giro completo ogni
    15 minuti continua a occuparsi di SEC, riepilogo e pagellino.
    """
    import sputnik_analyst

    run_started = time.monotonic()
    state = load_state()
    if not bool(state.get("telegram_active", True)):
        print("SPUTNIK VELOCE: monitoraggio fermo.")
        return
    findings = intelligence_snapshot(state, feeds_only=True)
    print(f"SPUTNIK VELOCE: {len(findings)} nuovi post rilevanti.", flush=True)
    try:
        sputnik_analyst.track_predictions(state)
        sputnik_analyst.write_context(state)
    except Exception as exc:
        print(f"SPUTNIK VELOCE: contesto/ipotesi non aggiornati: {type(exc).__name__}", flush=True)
    if findings and os.getenv("SPUTNIK_ANALYST_TELEGRAM", "").strip().lower() in {"1", "true", "yes"}:
        delivered = sputnik_analyst.deliver(state, findings, [], [], send_telegram)
        print(f"SPUTNIK VELOCE: {delivered} messaggi consegnati.", flush=True)
    save_state(state)
    print(f"SPUTNIK VELOCE: giro completato in {(time.monotonic() - run_started) * 1000:.0f}ms", flush=True)


if __name__ == "__main__":
    import sys

    if "--fast" in sys.argv[1:]:
        fast_main()
    else:
        main()

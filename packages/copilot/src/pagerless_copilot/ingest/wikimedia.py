"""Fetch Wikimedia incident reports from Wikitech (CC BY-SA 4.0) via the MediaWiki API.

Pages live under `Incidents/<yyyy-mm-dd> <topic>`. We use the TextExtracts API
(`prop=extracts&explaintext=1&exsectionformat=wiki`), which returns clean text
with `== Heading ==` lines that we convert to Markdown headings.

Run this where wikitech.wikimedia.org is reachable (it is blocked from some
cloud sandboxes). Each document records the page revision id it came from.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from typing import Any

from .documents import CorpusDocument
from .markdown import clean_markdown, wikitext_headings_to_markdown
from .sources import postmortem_doc_id

API_URL = "https://wikitech.wikimedia.org/w/api.php"
PAGE_URL = "https://wikitech.wikimedia.org/wiki/"
LICENSE = "CC-BY-SA-4.0"
ATTRIBUTION = "Wikimedia Foundation and Wikitech contributors"
DEFAULT_USER_AGENT = "pagerless-corpus/0.1 (+https://www.mediawiki.org/wiki/API:Etiquette)"
_TITLE_DATE_RE = re.compile(r"^Incidents/(\d{4})-?(\d{2})-?(\d{2})[ _-]*(.*)$")
_STATUS_LINE_RE = re.compile(r"^\s*document status:.*$", re.IGNORECASE | re.MULTILINE)
# The incident template leaves a lone "…" placeholder under some headings.
_PLACEHOLDER_LINE_RE = re.compile(r"^[ \t]*(?:…|\.\.\.)[ \t]*$", re.MULTILINE)
# Wiki links that survive TextExtracts: [[target]] or [[target|label]].
_WIKILINK_RE = re.compile(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]")


def clean_wiki_text(text: str) -> str:
    """Drop template placeholders and unwrap leftover wiki links."""
    text = _STATUS_LINE_RE.sub("", text)
    text = _PLACEHOLDER_LINE_RE.sub("", text)
    return _WIKILINK_RE.sub(lambda m: m.group(1), text)


FetchJson = Callable[[dict[str, str]], dict[str, Any]]


def http_fetch_json(params: dict[str, str]) -> dict[str, Any]:
    """GET the MediaWiki API. Set PAGERLESS_USER_AGENT to add contact details."""
    query = urllib.parse.urlencode({**params, "format": "json", "formatversion": "2"})
    ua = os.environ.get("PAGERLESS_USER_AGENT", DEFAULT_USER_AGENT)
    req = urllib.request.Request(f"{API_URL}?{query}", headers={"User-Agent": ua})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data: dict[str, Any] = json.load(resp)
    return data


def list_incident_titles(fetch: FetchJson) -> list[str]:
    """All non-redirect pages under `Incidents/`, oldest first by title."""
    titles: list[str] = []
    cont: str | None = None
    while True:
        params = {
            "action": "query",
            "list": "allpages",
            "apprefix": "Incidents/",
            "apnamespace": "0",
            "apfilterredir": "nonredirects",
            "aplimit": "500",
        }
        if cont:
            params["apcontinue"] = cont
        data = fetch(params)
        titles.extend(p["title"] for p in data["query"]["allpages"])
        cont = data.get("continue", {}).get("apcontinue")
        if not cont:
            return sorted(titles)


def fetch_page(fetch: FetchJson, title: str) -> tuple[str, int]:
    """Return (plain-text extract, revision id) for one page."""
    data = fetch(
        {
            "action": "query",
            "prop": "extracts|revisions",
            "explaintext": "1",
            "exsectionformat": "wiki",
            "rvprop": "ids",
            "titles": title,
        }
    )
    page = data["query"]["pages"][0]
    return page.get("extract", ""), int(page["revisions"][0]["revid"])


def page_to_document(title: str, extract: str, revid: int, taken: set[str]) -> CorpusDocument:
    m = _TITLE_DATE_RE.match(title)
    if not m:
        raise ValueError(f"not a dated incident page: {title!r}")
    yyyy, mm, dd, topic = m.groups()
    doc_id = postmortem_doc_id("wikimedia", topic, topic, yyyy, mm, taken)
    taken.add(doc_id)
    body = clean_markdown(wikitext_headings_to_markdown(clean_wiki_text(extract)))
    return CorpusDocument(
        doc_id=doc_id,
        title=title.removeprefix("Incidents/"),
        body=body,
        source_url=PAGE_URL + urllib.parse.quote(title.replace(" ", "_")),
        license=LICENSE,
        attribution=ATTRIBUTION,
        source_repo=API_URL,
        source_path=title,
        source_version=str(revid),
        published=f"{yyyy}-{mm}-{dd}",
    )


def fetch_incidents(
    fetch: FetchJson = http_fetch_json,
    *,
    since_year: int = 2019,
    limit: int = 100,
    min_chars: int = 1500,
    taken: set[str] | None = None,
    delay_s: float = 0.5,
) -> Iterator[CorpusDocument]:
    """Yield up to `limit` incident reports from `since_year` on, newest first.

    Pages shorter than `min_chars` (stubs, drafts) are skipped. A short delay
    between requests keeps us within the API etiquette.
    """
    taken = set() if taken is None else taken
    count = 0
    for title in reversed(list_incident_titles(fetch)):
        m = _TITLE_DATE_RE.match(title)
        if not m or int(m.group(1)) < since_year:
            continue
        extract, revid = fetch_page(fetch, title)
        if delay_s:
            time.sleep(delay_s)
        if len(extract) < min_chars:
            continue
        yield page_to_document(title, extract, revid, taken)
        count += 1
        if count >= limit:
            return

from typing import Any

import pytest

from pagerless_copilot.ingest.chunker import chunk_document
from pagerless_copilot.ingest.wikimedia import clean_wiki_text, fetch_incidents, page_to_document

# Trimmed from https://wikitech.wikimedia.org/wiki/Incidents/2024-02-28_etcd-mirror
# (CC BY-SA 4.0, Wikimedia Foundation and Wikitech contributors).
EXTRACT = """document status: in-review


== Summary ==

Conftool data, stored in etcd, is normally replicated from one data center to the other
using an in-house tool called etcd-mirror. Due to an unusual sequence of data changes
etcd-mirror's long-running watch lost track of the up-to-date state of etcd, and
replication stopped.


== Timeline ==
All times in UTC.

01:39 etcd-mirror fails: The current replication index is not available anymore.
02:52 swfrench restarts etcd-mirror, which resumes normally.


== Detection ==
We were paged when etcd-mirror failed.
"""


class FakeWiki:
    def __init__(self, pages: dict[str, str]) -> None:
        self.pages = pages
        self.calls: list[dict[str, str]] = []

    def __call__(self, params: dict[str, str]) -> dict[str, Any]:
        self.calls.append(params)
        if params.get("list") == "allpages":
            titles = sorted(self.pages)
            if "apcontinue" not in params:  # first page of results, then a continuation
                return {
                    "query": {"allpages": [{"title": t} for t in titles[:2]]},
                    "continue": {"apcontinue": titles[2] if len(titles) > 2 else ""},
                }
            return {"query": {"allpages": [{"title": t} for t in titles[2:]]}}
        title = params["titles"]
        return {
            "query": {
                "pages": [
                    {"title": title, "extract": self.pages[title], "revisions": [{"revid": 42}]}
                ]
            }
        }


def test_page_to_document() -> None:
    doc = page_to_document("Incidents/2024-02-28 etcd-mirror", EXTRACT, 454193, set())
    assert doc.doc_id == "pm-wikimedia-etcd-mirror-2024-02"
    assert doc.title == "2024-02-28 etcd-mirror"
    assert doc.published == "2024-02-28"
    assert doc.license == "CC-BY-SA-4.0"
    assert doc.source_version == "454193"
    assert doc.source_url == "https://wikitech.wikimedia.org/wiki/Incidents/2024-02-28_etcd-mirror"
    assert "document status" not in doc.body
    assert doc.body.startswith("## Summary")
    sections = [c.section for c in chunk_document(doc)]
    assert sections[0] == "summary"


def test_undated_title_is_rejected() -> None:
    with pytest.raises(ValueError):
        page_to_document("Incident response/Runbook", EXTRACT, 1, set())


def test_fetch_filters_paginates_and_limits() -> None:
    wiki = FakeWiki(
        {
            "Incidents/2018-05-01 old": EXTRACT,
            "Incidents/2024-02-28 etcd-mirror": EXTRACT,
            "Incidents/2024-03-01 stub": "too short",
            "Incidents/2025-01-02 db lag": EXTRACT,
        }
    )
    docs = list(fetch_incidents(wiki, since_year=2019, limit=5, min_chars=200, delay_s=0))
    assert [d.doc_id for d in docs] == [
        "pm-wikimedia-db-lag-2025-01",
        "pm-wikimedia-etcd-mirror-2024-02",
    ]
    assert sum(1 for c in wiki.calls if c.get("list") == "allpages") == 2

    one = list(fetch_incidents(wiki, since_year=2019, limit=1, min_chars=200, delay_s=0))
    assert len(one) == 1


def test_fetch_avoids_ids_already_in_corpus() -> None:
    wiki = FakeWiki({"Incidents/2024-02-28 etcd-mirror": EXTRACT})
    taken = {"pm-wikimedia-etcd-mirror-2024-02"}
    docs = list(fetch_incidents(wiki, min_chars=10, taken=taken, delay_s=0))
    assert docs[0].doc_id == "pm-wikimedia-etcd-mirror-2-2024-02"


def test_clean_wiki_text_drops_placeholders_and_unwraps_links() -> None:
    text = "== Summary ==\n…\n...\nRouter in [[eqsin]] and [[Netbox|the inventory]] failed. Wait..."
    assert clean_wiki_text(text) == (
        "== Summary ==\n\n\nRouter in eqsin and the inventory failed. Wait..."
    )

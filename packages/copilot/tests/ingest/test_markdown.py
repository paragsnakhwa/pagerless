from pagerless_copilot.ingest.markdown import (
    clean_markdown,
    first_h1,
    slugify,
    split_front_matter,
    split_sections,
    wikitext_headings_to_markdown,
)


def test_yaml_front_matter() -> None:
    meta, body = split_front_matter("---\ntitle: Disk full\nweight: 20\n---\n\n# X\n")
    assert meta == {"title": "Disk full", "weight": 20}
    assert body == "# X\n"


def test_toml_front_matter() -> None:
    meta, body = split_front_matter('+++\ntitle = "Outage"\n[extra]\nteam = "infra"\n+++\nBody')
    assert meta["title"] == "Outage"
    assert meta["extra"] == {"team": "infra"}
    assert body == "Body"


def test_malformed_front_matter_is_dropped_not_fatal() -> None:
    meta, body = split_front_matter("---\ntitle: [unclosed\n---\nBody")
    assert meta == {}
    assert body == "Body"


def test_no_front_matter() -> None:
    assert split_front_matter("# Title\n") == ({}, "# Title\n")


def test_clean_drops_noise_and_title_heading() -> None:
    raw = (
        "# Disk Full\n\n<!-- generated -->\n{{< alert >}}\n"
        "See ![disk graph](img/disk.png) <img src='x.png'>\n\n\n\nDone."
    )
    assert clean_markdown(raw, title="Disk full") == "See disk graph\n\nDone."


def test_clean_keeps_h1_that_is_not_the_title() -> None:
    assert clean_markdown("# Other\ntext", title="Disk full").startswith("# Other")


def test_first_h1() -> None:
    assert first_h1("intro\n## Sub\n# Real Title\n") == "Real Title"
    assert first_h1("no headings") is None


def test_split_sections_tracks_heading_path_and_ignores_code() -> None:
    body = "Intro.\n\n# A\n\ntext a\n\n```bash\n# not a heading\n```\n\n## A1\n\nx\n\n# B\n\ny"
    sections = split_sections(body)
    assert [s.heading_path for s in sections] == [(), ("A",), ("A", "A1"), ("B",)]
    assert "# not a heading" in sections[1].text
    for s in sections:
        assert body[s.start : s.end] == s.text


def test_wikitext_headings() -> None:
    text = "== Summary ==\nx\n=== What went well? ===\ny"
    assert wikitext_headings_to_markdown(text) == "## Summary\nx\n### What went well?\ny"


def test_slugify() -> None:
    assert slugify("Check `pg_stat_activity`!") == "check-pg-stat-activity"
    assert slugify("A b c d", max_words=2) == "a-b"
    assert slugify("!!!") == ""

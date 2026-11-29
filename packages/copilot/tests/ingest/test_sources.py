import subprocess
from pathlib import Path

import pytest

from pagerless_copilot.ingest.sources import (
    PostmortemSpec,
    Repo,
    RunbookSpec,
    SourcesConfig,
    build_from_git,
    load_sources,
    postmortem_doc_id,
    postmortem_document,
    runbook_document,
)

REPO = Repo(
    name="r",
    url="https://example.org/r.git",
    commit="c0ffee",
    license="MIT",
    attribution="Example",
    web_url="https://example.org/blob/{commit}/{path}",
)


def test_runbook_title_from_front_matter_and_h1_dropped() -> None:
    raw = "---\ntitle: Kube Pod Crash Looping\n---\n\n# KubePodCrashLooping\n\n## Meaning\n\nx"
    spec = RunbookSpec(doc_id="runbook-kubernetes-pod-crashlooping", repo="r", path="a/b.md")
    doc = runbook_document(spec, REPO, raw)
    assert doc.title == "Kube Pod Crash Looping"
    assert doc.body == "## Meaning\n\nx"
    assert doc.source_url == "https://example.org/blob/c0ffee/a/b.md"
    assert doc.source_version == "c0ffee"


def test_runbook_title_falls_back_to_h1() -> None:
    spec = RunbookSpec(doc_id="runbook-gitaly-down", repo="r", path="g.md")
    assert (
        runbook_document(spec, REPO, "# Gitaly is down\n\n## Symptoms\n").title == "Gitaly is down"
    )


def test_runbook_without_title_is_rejected() -> None:
    spec = RunbookSpec(doc_id="runbook-x-y", repo="r", path="g.md")
    with pytest.raises(ValueError, match="no title"):
        runbook_document(spec, REPO, "just text")


@pytest.mark.parametrize(
    ("stem", "title", "expected"),
    [
        ("2018-03-26-no-space-left", "", "pm-mybinder-no-space-left-2018-03"),
        ("docsrs-outage-postmortem", "", "pm-mybinder-docsrs-outage-2018-03"),
        ("2017-01-25-mybinder-org-outage-25th-jan-2017", "", "pm-mybinder-outage-2018-03"),
        (
            "2025-10-29-post-mortem",
            "Post-mortem of the disk outage",
            "pm-mybinder-disk-outage-2018-03",
        ),
        ("rustup-1.24.0-incident-report", "", "pm-mybinder-rustup-1-24-0-2018-03"),
        ("2017-09-29-504", "", "pm-mybinder-504-2018-03"),
        ("post-mortem", "Post-mortem", "pm-mybinder-incident-2018-03"),
    ],
)
def test_postmortem_doc_id_topic(stem: str, title: str, expected: str) -> None:
    assert postmortem_doc_id("mybinder", stem, title, "2018", "03", set()) == expected


def test_postmortem_doc_id_collision_gets_suffix() -> None:
    taken = {"pm-rust-crates-io-2023-07"}
    assert postmortem_doc_id("rust", "crates-io", "", "2023", "07", taken) == (
        "pm-rust-crates-io-2-2023-07"
    )


def test_postmortem_document_date_and_override() -> None:
    raw = '+++\ntitle = "Outage"\npath = "inside-rust/2019/10/24/x"\n+++\nBody'
    spec = PostmortemSpec(repo="r", org="rust", ids={"p.md": "pm-rust-disk-full-2019-10"})
    doc = postmortem_document(spec, REPO, "p.md", raw, set())
    assert doc.doc_id == "pm-rust-disk-full-2019-10"
    assert doc.published == "2019-10-24"


def test_postmortem_override_must_match_month() -> None:
    raw = '+++\ntitle = "Outage"\ndate = "2019-10-24"\n+++\nBody'
    spec = PostmortemSpec(repo="r", org="rust", ids={"p.md": "pm-rust-disk-full-2020-01"})
    with pytest.raises(ValueError, match="incident month"):
        postmortem_document(spec, REPO, "p.md", raw, set())


def test_postmortem_without_date_is_rejected() -> None:
    spec = PostmortemSpec(repo="r", org="rust")
    with pytest.raises(ValueError, match="date"):
        postmortem_document(spec, REPO, "undated.md", "# Outage\n", set())


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_build_from_local_git_repo(tmp_path: Path) -> None:
    upstream = tmp_path / "upstream"
    (upstream / "docs" / "incidents").mkdir(parents=True)
    (upstream / "docs" / "disk.md").write_text("# Disk full\n\n## Fix\n\nDelete logs.\n")
    (upstream / "docs" / "incidents" / "2024-05-01-dns-outage.md").write_text(
        "# DNS outage\n\n## Summary\n\nResolvers fell over.\n"
    )
    (upstream / "docs" / "incidents" / "index.md").write_text("# Index\n")
    _git(upstream, "init", "-q")
    _git(upstream, "add", ".")
    _git(upstream, "commit", "-qm", "init")
    _git(upstream, "config", "uploadpack.allowAnySHA1InWant", "true")
    commit = _git(upstream, "rev-parse", "HEAD")

    repo = Repo("local", upstream.as_uri(), commit, "MIT", "Me", "https://x/{path}")
    config = SourcesConfig(
        repos={"local": repo},
        runbooks=(RunbookSpec("runbook-disk-full", "local", "docs/disk.md"),),
        postmortems=(
            PostmortemSpec("local", "acme", glob="docs/incidents/20*.md", exclude=("index.md",)),
        ),
    )
    docs = list(build_from_git(config, tmp_path / "cache"))
    assert [d.doc_id for d in docs] == ["runbook-disk-full", "pm-acme-dns-outage-2024-05"]
    assert docs[0].body == "## Fix\n\nDelete logs."
    assert docs[1].source_url == "https://x/docs/incidents/2024-05-01-dns-outage.md"
    # A second build reuses the cached checkout.
    assert len(list(build_from_git(config, tmp_path / "cache"))) == 2


def test_load_sources_rejects_unknown_repo(tmp_path: Path) -> None:
    p = tmp_path / "sources.toml"
    p.write_text('[[runbooks]]\nid = "runbook-a-b"\nrepo = "nope"\npath = "x.md"\n')
    with pytest.raises(ValueError, match="unknown repo"):
        load_sources(p)


def test_repo_sources_file_parses() -> None:
    config = load_sources(Path(__file__).parents[4] / "corpus" / "sources.toml")
    assert 15 <= len(config.runbooks) <= 20
    assert len({r.doc_id for r in config.runbooks}) == len(config.runbooks)

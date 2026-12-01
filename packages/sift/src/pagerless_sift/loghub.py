"""Real log excerpts from Loghub (https://github.com/logpai/loghub), pinned by commit and hash.

Loghub's terms allow research and academic use and ask for a citation, so the files are
downloaded at build time and never committed. Dataset files store a reference
(system, first line, last line) instead of the text, and ``load_window`` rebuilds it.

Leakage guard: systems in ``UNSEEN_SYSTEMS`` only appear in the test split. For the other
systems, train and validation windows come from the first 70% of each file and test windows
from the last 30%, and windows whose normalised text repeats across splits are dropped.

Citation: Jieming Zhu, Shilin He, Pinjia He, Jinyang Liu, Michael R. Lyu. "Loghub: A Large
Collection of System Log Datasets for AI-driven Log Analytics". ISSRE 2023.
"""

from __future__ import annotations

import hashlib
import random
import re
import urllib.request
from dataclasses import dataclass
from pathlib import Path

COMMIT = "dd61d0952749ee7963bde24220d1be5ede023033"
SHA256: dict[str, str] = {
    "Android": "47641549915e662ff590291df266a45f635eedca7c5f1b41a4fa853fe5d2f409",
    "Apache": "c7efa3eb686e3a96bd2f8f4457b2a7887e9cf2f3649327f1b4e87af841363ce8",
    "BGL": "2a819ea540909db682005c9cf948387a40729b5c2e9f19d430e29ce704825496",
    "HDFS": "7c967000980c086ed55fa6544ba4f05fe66d44622795e890c68caf8bbb635035",
    "HPC": "826e5957b461e65780a8bda5c186c2fcf90fd6c1863721ef9c1ccfa9ada86f88",
    "Hadoop": "9ecaeb807d50d5fb5a20982ea66f1c8d32545259a51ce7456c1ab78db0509732",
    "HealthApp": "95ec36322f5db1e6faaab764c568b67023d7d6733793106289dbf30516fc13ee",
    "Linux": "b3e20bc1afe732ab1bf3ed1de4bf9c809e4194e02f7dea911d918e5342e8e173",
    "Mac": "d9ea495488728d8c989dc942fca3324a3cc7b19b0a6f409a5fd568ad547fd931",
    "OpenSSH": "1e4912727fa88245113d41b16a0cd25ceadba7f931e1c406542885b91254264f",
    "OpenStack": "025a1bc64ff5b2ef4a4bda6c4ad5c5c5f18478b71cd1ad2b0676e01625629f2f",
    "Proxifier": "94b6a9d98d76e7ad7841ed10caa463cd4e638a229b92a220a2bf1707552adbb9",
    "Spark": "2e8b9a37fc5c238253e0b8e18a8bd5e489671def91767ae1192d28c8e1f95901",
    "Thunderbird": "903bbfa61c34d4803e4adcb0d726ff2eeb9a2e11971243269a2035fa6c3bbeb0",
    "Windows": "372fb809464a6d6016e599e9272d7cf1e8b644f25c90c7f76f19c936362456d0",
    "Zookeeper": "e40e0af5ef9eb6e4097200f260b9d1f626b3676f861a432e87977242e75543d8",
}
UNSEEN_SYSTEMS = ("Mac", "OpenStack", "Thunderbird", "Windows")
KNOWN_SYSTEMS = tuple(s for s in SHA256 if s not in UNSEEN_SYSTEMS)
TRAIN_FRACTION = 0.7

_INTERESTING = re.compile(
    r"error|fail|fatal|exception|warn|critical|denied|refused|timeout|timed out|"
    r"unable|cannot|invalid|kill|panic|abort|lost|unreachable",
    re.IGNORECASE,
)
_NUMBERS = re.compile(r"0x[0-9a-f]+|[0-9a-f]{8,}|\d+", re.IGNORECASE)


def url(system: str) -> str:
    return f"https://raw.githubusercontent.com/logpai/loghub/{COMMIT}/{system}/{system}_2k.log"


def download(cache: Path) -> None:
    """Fetch every pinned file into ``cache`` (skips files already there) and check hashes."""
    cache.mkdir(parents=True, exist_ok=True)
    for system, digest in SHA256.items():
        path = cache / f"{system}_2k.log"
        if not path.exists():
            with urllib.request.urlopen(url(system), timeout=60) as r:
                path.write_bytes(r.read())
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != digest:
            raise RuntimeError(f"{path} hash {actual} != pinned {digest}")


def read_lines(cache: Path, system: str) -> list[str]:
    return (cache / f"{system}_2k.log").read_text(errors="replace").splitlines()


@dataclass(frozen=True)
class Window:
    system: str
    start: int
    """First line, 0-based."""
    end: int
    """One past the last line."""

    def text(self, lines: list[str]) -> str:
        return "\n".join(line.rstrip() for line in lines[self.start : self.end])


def load_window(cache: Path, system: str, start: int, end: int) -> str:
    return Window(system, start, end).text(read_lines(cache, system))


def normalise(text: str) -> str:
    """Text with numbers and hex ids masked, for near-duplicate detection."""
    return _NUMBERS.sub("#", text.lower())


def sample_windows(
    rng: random.Random,
    lines: list[str],
    system: str,
    n: int,
    region: tuple[int, int],
    interesting_rate: float = 0.75,
    max_lines: int = 6,
) -> list[Window]:
    """``n`` windows of 1..``max_lines`` lines inside ``region`` (start, end line).

    Most windows end on a line that looks like a problem, so the set isn't dominated by
    routine INFO lines; the rest are random and teach the model to say "info".
    """
    lo, hi = region
    hits = [i for i in range(lo, hi) if _INTERESTING.search(lines[i])]
    out: list[Window] = []
    for _ in range(n):
        size = rng.randint(1, max_lines)
        if hits and rng.random() < interesting_rate:
            last = rng.choice(hits)
        else:
            last = rng.randrange(lo, hi)
        start = max(lo, last - size + 1)
        out.append(Window(system, start, last + 1))
    return out

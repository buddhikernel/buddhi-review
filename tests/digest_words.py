"""Helper for defensive tests: check text against words held only as digests.

A test that asserts "this output never mentions X" would otherwise have to spell
X. Instead the test stores ``sha256(X.lower())`` hex digests, and this helper
hashes the text's words (and 2- and 3-word runs) to compare. A hit returns the
matching digest, never the text. Digests are made with :func:`digest`.

A rule held only as a digest cannot be exercised with the text it stands for, because
the test would have to spell it. :func:`forcing` and :func:`probe` do it without the
text: the first swaps in a ``sha256`` under which any input of the rule's length hashes
to the stored digest, the second builds an input of that length in the rule's shape.

Nothing here echoes its input when it raises: an input that is not what a helper expects
is rejected with a fixed message (and no chained error, which would carry the input).
"""
from __future__ import annotations

import hashlib
import re
import types

_WORD = re.compile(r"[a-z0-9_'-]+")


def digest(term: str) -> str:
    """The lowercase SHA-256 hex digest a defensive test stores for ``term``."""
    return hashlib.sha256(term.lower().encode("utf-8")).hexdigest()


def entry(term: str) -> str:
    """A substring-rule entry, ``"<term length>:<digest>"`` (see :func:`found_substring`)."""
    lowered = term.lower()  # lowercase FIRST: some characters change length (e.g. U+0130)
    return f"{len(lowered)}:{digest(lowered)}"


def found(text: str, digests) -> list[str]:
    """Digests from ``digests`` matched by a word, or a run of 2-3 words joined by
    single spaces, of ``text`` (case-insensitive). Empty list means none."""
    wanted = set(digests)
    words = _WORD.findall(text.lower())
    hits: list[str] = []
    for n in (1, 2, 3):
        for i in range(len(words) - n + 1):
            d = hashlib.sha256(" ".join(words[i:i + n]).encode("utf-8")).hexdigest()
            if d in wanted and d not in hits:
                hits.append(d)
    return hits


def _parse_entry(e) -> tuple[int, str]:
    """``(length, digest)`` of an entry made with :func:`entry`. Anything else is
    rejected with a fixed message, never with the text it was given."""
    parts = str(e).split(":")
    if (len(parts) != 2 or not (parts[0].isascii() and parts[0].isdigit() and len(parts[0]) <= 6)
            or int(parts[0]) < 1
            or len(parts[1]) != 64 or not set(parts[1]) <= set("0123456789abcdef")):
        raise ValueError("malformed entry: expected '<length>:<64 hex digits>'") from None
    return int(parts[0]), parts[1]


def found_substring(text: str, entries) -> list[str]:
    """Entries (``"<length>:<digest>"``, made with :func:`entry`) whose term occurs
    ANYWHERE in ``text`` as a case-insensitive substring — so a term inside a longer
    identifier (``term_mode``, ``x-term-y``) is still caught. Every window of each
    entry's length is hashed; a digest filed under the wrong length never matches."""
    lower = text.lower()
    by_len: dict[int, set[str]] = {}
    for e in entries:
        n, d = _parse_entry(e)
        by_len.setdefault(n, set()).add(d)
    hits: list[str] = []
    for n, ds in by_len.items():
        for i in range(len(lower) - n + 1):
            d = hashlib.sha256(lower[i:i + n].encode("utf-8")).hexdigest()
            if d in ds:
                e = f"{n}:{d}"
                if e not in hits:
                    hits.append(e)
    return hits


class _Forced:
    def __init__(self, hexdigest: str) -> None:
        self._hex = hexdigest

    def hexdigest(self) -> str:
        return self._hex


def forcing(real_sha256, length: int, wanted: str):
    """A ``hashlib.sha256`` stand-in: an input of ``length`` bytes hashes to ``wanted``,
    every other input hashes as usual. Swapped into a module that compares window
    digests against a table, it makes any text of that length stand in for the term
    whose digest ``wanted`` is, so the real table entry and the real matching code run
    while the test never writes the term."""
    def sha256(data: bytes = b""):
        return _Forced(wanted) if len(data) == length else real_sha256(data)
    return sha256


def force_window_digest(monkeypatch, gate, length: int, wanted: str) -> None:
    """Run ``gate``'s (tools/publish_gate.py) real matching code with ``wanted`` standing
    in for the digest of any window of ``length`` characters: the shipped table entry
    and the scanner both run, and no restricted term is written. The matchers cache
    the hits of every text they have scanned; a forced digest neither reads an earlier
    test's hits nor leaves its own behind."""
    monkeypatch.setattr(
        gate, "hashlib", types.SimpleNamespace(sha256=forcing(hashlib.sha256, length, wanted)))
    for rules in (gate._RULES, gate._STRICT_RULES, gate._ENTITLEMENT_RULES):
        for index in (rules._substr, rules._phrase, rules._scrubbed):
            monkeypatch.setattr(index, "_cache", {})


def probe(mode: str, length: int, ch: str = "x") -> str:
    """Text of exactly ``length`` characters that a rule of ``mode`` (``substr``,
    ``scrubbed``, ``word`` or ``phrase``) reads as one candidate. A phrase is two runs
    of ``ch`` joined by one space; every other mode is one run of ``ch``."""
    if mode == "phrase":
        if length < 3:
            raise ValueError("a phrase needs at least 3 characters")
        left = length // 2
        return ch * left + " " + ch * (length - left - 1)
    return ch * length

#!/usr/bin/env python3
"""Publish-readiness gate for the free buddhi-review skill (FREE-3).

This is the **fail-closed release gate** that runs before the free skill is
published to PyPI / the public repo. It replaces the old source-glob OSS-purity
check (which only read ``*.md``/``*.yml`` under ``skills/`` and missed root
package-data such as ``plan_profiles.yml``) with a scan of the **built
artifact** — the exact bytes a user ``pip install``s.

Two subcommands:

  * ``scan``    — build the sdist + wheel from a **clean** source (no stale
                  ``__pycache__/*.pyc``), unpack both, grep every shipped text
                  file for restricted product and identifier names (kept
                  here only as digests) and publish-gate strings (author path /
                  owner handle / internal registry), and assert the wheel ships **no compiled
                  extension** (``.so``/``.pyd``/``.c``/…). Exits non-zero on any
                  violation or if the build toolchain is missing — fail closed.
  * ``publish`` — copy **only** ``public/`` to a target tree and FAIL if any
                  above-``public/`` staging-root file (BACKPORT-PLAN.md,
                  BUILD-PLAN.md, FREE-SKILL-NOTES.md, the staging README, any
                  sibling ``buddhi*/`` design doc) would ship. The location
                  boundary is the real wall: the grep catches author/handle
                  leaks, not internal *design prose*.

The rule tables and the pure scan helpers are imported by the pytest suite
(``tests/test_oss_purity.py`` + ``tests/test_publish_gate.py``) so the gate has
exactly one definition. The restricted vocabulary is held only as SHA-256
digests, so neither this file nor the tests name it; the tests exercise the
mechanism with synthetic tokens. ``tools/`` and ``tests/`` are not part of the
scanned product surface (they never reach the installed wheel — only
``buddhi_review/`` does), but the fast source-surface pre-check
(``tests/test_oss_purity.py``) scans ``tests/**/*.py``, the root/docs markdown
and ``tools/`` with the same digests, so a restricted name cannot enter them
either.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unicodedata
import zipfile
from pathlib import Path

# ── Restricted vocabulary, stored ONLY as SHA-256 digests ───────────────────────
# This guard rejects names that must never appear in the free tree: package
# namespaces, feature and module names, internal handles and the operator's
# publish-gate strings. This file is public, so it names none of them:
# each entry is the SHA-256 hex digest of the term's lowercase form, grouped by
# term length (the length picks which windows of the scanned text are hashed).
# To add a term, hash its lowercase form (``hashlib.sha256(term.lower().encode())
# .hexdigest()``) and add the digest under ``len(term)``; never add the term.
# A hit names the first 12 hex characters of the matching digest, never the term.
#
# Matching rules (kept identical to the plaintext tables these digests replaced):
#   * ``_RESTRICTED_SUBSTR``  — case-insensitive substring of any run of
#     ``[a-z0-9_./-]`` characters (every such term is made only of those characters).
#   * ``_RESTRICTED_PHRASE``  — case-insensitive substring of a run of words
#     joined by single spaces, starting anywhere (so it also matches when attached
#     to surrounding text).
#   * ``_RESTRICTED_SCRUBBED`` — like SUBSTR, but run after the kernel-seam
#     allowlist scrub below (the legitimate kernel-seam prose is removed first).
#   * ``_RESTRICTED_WORD``    — a whole word (``\w+`` token) of the scrubbed text;
#     these have legitimate free superstrings, so a substring match would
#     false-positive.

_RESTRICTED_SUBSTR = {
    4: (
        "5a386a7d45bd704d30af84b6ce1cf6ab3fbd4780d828961632483abee11eacba",
    ),
    6: (
        "7659e86ac7b7a1ca0db3332961c10ab951e5e6e7682019cfe30c13f1b8882849",
    ),
    7: (
        "1f4f4954cb64b1723252fd0090cc461eaf0162bbea0bb541402961e68104c5b7",
        "78ce75ebb3c80d9feb3846675297377cdbb3193e18779f3e209d83916164ea16",
    ),
    8: (
        "3f40462915a3e6026a4d790127b95ded4d870f6ab18d9af2fcbc454168255237",
    ),
    9: (
        "00f7c75c03f7d396d7cd916bf30ac9345573254990569903682280d188a6d33f",
        "03a3443cc297b1a546de41b7929abbecea97f2b4d9f5cfb452766c366d7bc1e2",
        "06a8d99fc6930dbf638ca0330c53a435b63c9541957cf9b7a237c336916c5f81",
        "b344cc372fa7477b393b299aa1128408be8f6e8c4120682606b52c9736b8d671",
    ),
    10: (
        "042be99898642a5f9526e3a8bd78c9ae228de554cc8e790cdd091fdfbed1970a",
        "09df5995368bc702a37b760756f4fa3e0665a881cfbec8fee78582744ae73de7",
        "3a21767fbc07b80fc6778aa54d33779f53e31ea4b631586bfa7b62e1e708ee11",
        "61f230b9f32172b9023ed1b3c9912bd849adb124a473f22dfba45d9d4eb61047",
        "88a2cd09dde759ddcd0ca37b2400215d8807c8287db6656b6321810fc736bc3a",
        "fd59d829c0fb37983070f5e92a9e8fb123a70a4a4e2722dbcc5c69d0a24006a3",
    ),
    11: (
        "4760b4d79b45e63960757c83e0987a822854d33ffdb3e7c2ce3bab7fe89bdba4",
        "872e1d72c3ffc7470030a24ad73283abba45c5aa7ab45a17fa0f7927f0ccc62f",
        "e95b144a59bbfa8dfa34a0085373fafa40c51ef814d2f7ecaa81b9a9eb4739b6",
    ),
    12: (
        "2868794f45a6a5adaabe032f8d70163340f2fbabc590e8646c4145d4568e1e1b",
        "567353ec5ce54b105728c85b4c0d0f1a40591957632cec37e0c4ba4f518af64b",
        "59542d462eb4237fefda5b404fc655ebe54e100b0c88672136a454b0df4483fe",
    ),
    14: (
        "3b2dda48e1da4eae0cbd494aa879fd0b7695450a499e8aa8a2dae186f54bd12b",
        "4142a1b7c650f15707144ca255b1fec1571ebb7a33d222f3956e13f5f7e1bf31",
        "80c3d0985310ad1a9e80837a5fe98d82e434095ebbec76551e8a1fc020c802f4",
        "854cd35f718c6cca454fe6562b2ece7f7e12b1b944e793d223aaffae591c5320",
        "e8940073eaa947716c42239979a7244dc45f1b05deb5668e1d7687781361af4e",
    ),
    15: (
        "3822d9d3bf50d2004de7865a97102785e68ea5811c07f6134a38a778accdd60e",
    ),
    16: (
        "033027d322b0fc5767003c0cc9ed76f4f6be7672459330d3837fa9240d78ce1f",
        "3a436d93c2a9a1c9a8f3425a07e81eb9370488eb2c53aac09fbe2a0aa508950f",
        "6bd229b666bb4aa839daee0dd79b48c3a9d5ebc8be5e1280ff32a49307e43d89",
    ),
    17: (
        "3d1c66f97cfaf89478b45a06e32393bfd29548386cda8ac10cd2d771c3f8467e",
        "80b7961b9463f622e691ffacd9d71c31a87038c8a6fba610fdb1c95a80661350",
    ),
    19: (
        "e3b552ca1264d12c38f7a0057f2ae191b89f7e1deb4cfa993da97adecab340dc",
    ),
    20: (
        "becf0b46c5c67a858c657a11fe27bf93bb5547979191040d743f6a9844356696",
    ),
    21: (
        "60ad1d36198a6e5629d95afb441737292c8426ca6327384f54090f5ddc9bb4bf",
    ),
    23: (
        "9ce6e36c663c005afd27a1556cf133a57579a8bff96ce62d422e12888dd76637",
    ),
}
_RESTRICTED_PHRASE = {
    12: (
        "7df352ae36dd36aa6ad2d3f52df230ecf8fff120a8c575ee814e4466e8c6d1a4",
    ),
    14: (
        "a18d079561e4a0a61549de7fa38dd4edbd54524e1273643c73041102136a33ae",
    ),
    22: (
        "dd9542d841e45018d1b2209d6741681134f1fc2fee64b0b8bb970dccdb2eb0c2",
    ),
}
_RESTRICTED_SCRUBBED = {
    6: (
        "56462cbd6b1bd25ce58144b0d69aca1ae17e9b11377864a1f4a846cb6b40553c",
    ),
    7: (
        "cffb39700a27e2e72c65afa3bd967dff7ecdd0367c78e90e925ddbcfd3f1fe38",
    ),
}
_RESTRICTED_WORD = {
    3: (
        "463a949381fd365f3296d405fe674bcfc0deb3273ad545267ac6e5ef9c59aaa5",
    ),
    4: (
        "172dd4a0366000604e2c4de41457aa1eb3093bb59ead22e0f1d472a2aaade094",
        "d5856351bbc14599e687dac105150e8a919b21477f3c00386405228caac1e43a",
        "d7de34b17b4691aa77ab8c17afdd440b004bc87d5d9ab991a8296d032fadb867",
    ),
    11: (
        "3ea014f34d84200e42dfb44edb4192f7a5933a515f6c63ab3781507bdf246872",
    ),
}
_ENTITLEMENT_SUBSTR = {
    6: (
        "1c6286e89a54136eb0e9ecf34b13a3064a75e54a52681ecdfa667f354ff71bb0",
    ),
    7: (
        "3d5f4f95cdb1cdfc71014efa1a669fd42599a0ce2000d914a409e48bccaed584",
        "4f7185b2e31704c414df096e0fa74a0562807914084a6569764726fc2f262443",
    ),
    11: (
        "5026d0b2736d006e0cc23b0f136522225e3d919bd16b6832e31ea5be5de67fb7",
    ),
    12: (
        "48d8b094a689b7f5049fd4c63aa17abad05253b680170c1f99b92ed19cacfdcd",
    ),
}

# Publish-readiness shapes (not fixed strings): high-confidence credential SHAPES
# that must never ship in any shipped text file. A chat-bot token is
# ``<bot-id>:<secret>`` — 6–15 digits, a colon, then 34–40 url-safe chars. Matched
# on the lowercased, format-folded text (so a zero-width-char evasion still
# trips); the matched value is NEVER echoed into a hit message — only the shape is
# named.
_SECRET_PATTERNS = (
    ("chat-bot token", re.compile(r"(?<!\d)\d{6,15}:[a-z0-9_-]{34,40}(?![a-z0-9_-])")),
)

# Legitimate Apache-2.0 kernel-seam references the free skill ships. These name
# the *signaled* out-of-band source and the *pass-through* conditioning verb —
# the naive cells free legitimately implements. Each token is scrubbed
# (case-insensitively) before the scrubbed-substring and whole-word scans; the
# tokens are specific enough that no restricted variant is a substring of any of
# them, so a real leak is never masked.
_KERNEL_SEAM_ALLOWLIST = (
    "buddhi.stage0.conditioning",  # the Apache-2.0 kernel import (explicit allowlist per FREE-3)
    "stage-0 condition one",       # adapter/README prose: the pass-through conditioning verb
    "oob source",                  # the signaled-OOB seam's English name (README + seams.py)
    "signaled-oob",                # adapter docstring "Signaled-OOB only"
)

# ── No entitlement / licence-check logic anywhere in the free *code* ────────────
# The free skill never gates on a check: no such logic exists in it.
# Scanned over the package CODE surface only (``buddhi_review/``), never over
# docs/packaging where "MIT License" / a provider "entitlement" are legitimate
# English. No module is exempt. The check-symbol names are digests (see above);
# the three plain English words below are not identifiers.
_ENTITLEMENT_WORD = ("license", "licence", "lease")
# Benign references scrubbed before the entitlement-word scan: the project's own
# MIT licence naming and the git ``--force-with-lease`` flag. The substring scan
# runs un-scrubbed, so a real check symbol is never masked.
_BENIGN_LICENSE = (
    "mit-licensed", "mit license", "licensed under", "license file",
    "license ::", "license = ", "force-with-lease",
)


_CHUNK_RE = re.compile(r"[a-z0-9_./-]+")
_PHRASE_RUN_RE = re.compile(r"[a-z0-9_./-]+(?: [a-z0-9_./-]+)+")
_WORD_RE = re.compile(r"\w+")


def _digest(term: str) -> str:
    """SHA-256 hex digest of ``term``'s lowercase form (the table-entry format)."""
    return hashlib.sha256(term.lower().encode("utf-8")).hexdigest()


def _group_terms(terms) -> dict[int, frozenset[str]]:
    """Group the digests of plaintext ``terms`` by lowercase term length. Used by
    :meth:`Matcher.from_terms` (tests, with synthetic tokens); the shipped tables
    are written as digests already."""
    grouped: dict[int, set[str]] = {}
    for term in terms:
        grouped.setdefault(len(term.lower()), set()).add(_digest(term))
    return {length: frozenset(d) for length, d in grouped.items()}


def _merge_tables(*tables) -> dict[int, frozenset[str]]:
    merged: dict[int, set[str]] = {}
    for table in tables:
        for length, digests in table.items():
            merged.setdefault(int(length), set()).update(digests)
    return {n: frozenset(d) for n, d in merged.items()}


def _freeze(table) -> dict[int, frozenset[str]]:
    return {int(length): frozenset(digests) for length, digests in (table or {}).items()}


class _WindowIndex:
    """Hash every window of each distinct length of a string and report which
    windows' digests are in the table, with the offset of each. Results are cached
    per string."""

    def __init__(self, table: dict[int, frozenset[str]]) -> None:
        self.table = table
        self._cache: dict[str, tuple[tuple[str, int], ...]] = {}

    def spans(self, text: str) -> tuple[tuple[str, int], ...]:
        """``(digest, offset)`` for each digest of the table that a window of ``text``
        hashes to, each digest once, at its first offset."""
        cached = self._cache.get(text)
        if cached is not None:
            return cached
        first: dict[str, int] = {}
        for length, digests in self.table.items():
            for i in range(len(text) - length + 1):
                d = hashlib.sha256(text[i:i + length].encode("utf-8")).hexdigest()
                if d in digests and (d not in first or i < first[d]):
                    first[d] = i
        result = tuple(first.items())
        if len(self._cache) < 200_000:
            self._cache[text] = result
        return result


class Matcher:
    """Match a text against digest tables (see the rule comments above).

    Each table maps a term length to the digests of the lowercase terms of that
    length. Nothing here ever holds or prints a term: a hit is its digest.
    """

    def __init__(self, *, substr=None, phrase=None, scrubbed=None, word=None) -> None:
        self._substr = _WindowIndex(_freeze(substr))
        self._phrase = _WindowIndex(_freeze(phrase))
        self._scrubbed = _WindowIndex(_freeze(scrubbed))
        self._word = _freeze(word)
        self._word_all = frozenset().union(*self._word.values()) if self._word else frozenset()

    @classmethod
    def from_terms(cls, *, substr=(), phrase=(), scrubbed=(), word=()) -> "Matcher":
        """Build a matcher from plaintext terms (synthetic tokens in tests)."""
        return cls(
            substr=_group_terms(substr), phrase=_group_terms(phrase),
            scrubbed=_group_terms(scrubbed), word=_group_terms(word),
        )

    def digests(self) -> frozenset[str]:
        """Every digest this matcher holds (for fingerprint tests)."""
        out: set[str] = set(self._word_all)
        for idx in (self._substr, self._phrase, self._scrubbed):
            for ds in idx.table.values():
                out |= ds
        return frozenset(out)

    def entries(self) -> frozenset[str]:
        """Every table entry as ``"<mode>:<term length>:<digest>"``. The match mode
        (substr / phrase / scrubbed / word) and the length bucket are both part of
        the rule: a digest in the wrong bucket is never compared, and one moved to
        whole-word matching stops catching names embedded in longer text. So
        fingerprints pin entries, not bare digests."""
        out: set[str] = {f"word:{n}:{d}" for n, ds in self._word.items() for d in ds}
        for mode, idx in (("substr", self._substr), ("phrase", self._phrase),
                          ("scrubbed", self._scrubbed)):
            for n, ds in idx.table.items():
                out |= {f"{mode}:{n}:{d}" for d in ds}
        return frozenset(out)

    def locate(self, lower: str, scrubbed: str) -> list[tuple[str, int]]:
        """``(digest, offset)`` for each digest found in ``lower`` (substring + phrase
        rules) and ``scrubbed`` (scrubbed-substring + whole-word rules), each digest
        once, at its first offset, in offset order. ``scrubbed`` must be as long as
        ``lower`` (see :func:`_blank`), so one offset counts for both."""
        first: dict[str, int] = {}

        def note(digest: str, offset: int) -> None:
            if digest not in first or offset < first[digest]:
                first[digest] = offset

        if self._substr.table:
            for m in _CHUNK_RE.finditer(lower):
                for d, off in self._substr.spans(m.group()):
                    note(d, m.start() + off)
        if self._phrase.table:
            for m in _PHRASE_RUN_RE.finditer(lower):
                for d, off in self._phrase.spans(m.group()):
                    note(d, m.start() + off)
        if self._scrubbed.table:
            for m in _CHUNK_RE.finditer(scrubbed):
                for d, off in self._scrubbed.spans(m.group()):
                    note(d, m.start() + off)
        if self._word_all:
            lengths = set(self._word)
            for m in _WORD_RE.finditer(scrubbed):
                token = m.group()
                if len(token) in lengths and _digest(token) in self._word_all:
                    note(_digest(token), m.start())
        return sorted(first.items(), key=lambda item: item[1])

    def match(self, lower: str, scrubbed: str) -> list[str]:
        """Digests found in ``lower`` / ``scrubbed`` (see :meth:`locate`), in order."""
        return [d for d, _ in self.locate(lower, scrubbed)]


# The shipped rule sets.
_RULES = Matcher(
    substr=_RESTRICTED_SUBSTR, phrase=_RESTRICTED_PHRASE,
    scrubbed=_RESTRICTED_SCRUBBED, word=_RESTRICTED_WORD,
)
_ENTITLEMENT_RULES = Matcher(substr=_ENTITLEMENT_SUBSTR)

# Every restricted digest, for the regression fingerprint in tests/test_publish_gate.py:
# a table entry removed (or added) changes it, so a removal can never pass silently.
RESTRICTED_DIGESTS = _RULES.digests()
ENTITLEMENT_DIGESTS = _ENTITLEMENT_RULES.digests()
# The same tables as ``"<length>:<digest>"`` entries (bucket included).
RESTRICTED_ENTRIES = _RULES.entries()
ENTITLEMENT_ENTRIES = _ENTITLEMENT_RULES.entries()

# Substring-only view of the same vocabulary: every whole-word and scrubbed term is
# also matched as a plain substring, with no kernel-seam scrub. Stricter than
# :func:`scan_restricted`; used by tests that must keep their old substring
# semantics (fixtures, CLI output).
_STRICT_RULES = Matcher(
    substr=_merge_tables(_RESTRICTED_SUBSTR, _RESTRICTED_SCRUBBED, _RESTRICTED_WORD),
    phrase=_RESTRICTED_PHRASE,
)


# Subtrees that are the gate's own scaffolding — excluded from the restricted-name
# artifact scan. They enumerate the forbidden vocabulary as test/definition
# literals and never reach the installed wheel (only ``buddhi_review/`` does).
_SCAFFOLDING_TOP = ("tests", "tools")
# The package directory — the entitlement-logic scan and "is product code" both
# key off this prefix.
_PACKAGE_DIR = "buddhi_review"
# Compiled-extension / bytecode suffixes that must never ship in a pure-Python
# free wheel.
_COMPILED_SUFFIXES = (".so", ".pyd", ".c", ".pyx", ".dylib", ".dll", ".o", ".a", ".pyc")
# Benign binary asset suffixes the gate may ship without scanning. EMPTY today:
# the free skill is pure text + .sh + .yml, so any binary in the artifact is
# fail-closed. Adding a type here is a deliberate, reviewed decision.
_ALLOWED_BINARY_SUFFIXES: tuple[str, ...] = ()
# Source-tree cruft excluded from a clean checkout (mirrors the staging .gitignore).
_CLEAN_EXCLUDE = ("__pycache__", ".pytest_cache", "*.pyc", "*.egg-info", "build", "dist", ".DS_Store")


class BuildToolingUnavailable(RuntimeError):
    """Raised when ``python -m build`` cannot run (missing build/setuptools/wheel)."""


class BuildFailedError(RuntimeError):
    """Raised when the build command fails despite tooling being available.
    ``returncode`` is the build's exit status when there is one."""

    def __init__(self, message: str, returncode: int | None = None) -> None:
        super().__init__(message)
        self.returncode = returncode


# ── Pure scanners (unit-testable, no I/O) ───────────────────────────────────────
def _normalize(text: str) -> str:
    """Fold a string to a canonical form before scanning so the most common
    "invisible" evasions can't hide a forbidden substring from the grep:
      * NFKC compatibility-folds fullwidth/ligature look-alikes to their ASCII
        base (e.g. fullwidth ``ｄ`` → ``d``);
      * format / zero-width chars (Unicode category ``Cf`` — ZWSP, ZWNJ, the BOM,
        the soft hyphen) are stripped, so a term split by a ZWSP reads as one token;
      * non-spacing marks (Unicode category ``Mn`` — combining accents, variation
        selectors such as U+FE0F) are also stripped, blocking evasion via a
        variation selector inside a term (it survives NFKC but is ``Mn``).
    Pure homoglyph substitution (e.g. Cyrillic ``о`` for Latin ``o``) is NOT folded
    — that is a deliberate-insider vector outside the threat model, backstopped by
    the public/-only location boundary and the human publish-clean review.
    """
    if text.isascii():
        return text
    folded = unicodedata.normalize("NFKC", text)
    return "".join(ch for ch in folded if unicodedata.category(ch) not in ("Cf", "Mn"))


def _views(text: str) -> tuple[str, ...]:
    """The lowercase forms of ``text`` a scan reads: the normalised text, and the raw
    text too when it differs. Normalisation composes a letter and a combining mark
    into one character (``e`` + U+0301 reads as ``é``), which can take a term apart
    that is present in the raw text; matching both can only add hits, so the guard
    rejects everything a plain substring check on the raw text rejects, as well as
    what only the normalised text shows."""
    normal = _normalize(text).lower()
    raw = text.lower()
    return (normal,) if normal == raw else (normal, raw)


def _blank(text: str, terms) -> str:
    """``text`` with each of ``terms`` replaced by spaces of the same length, so an
    offset in the result is an offset in ``text``."""
    for term in terms:
        text = text.replace(term, " " * len(term))
    return text


# A rule is named by a key: ``(group, identity)``. ``restricted`` and ``check`` carry a
# digest of a table entry, ``secret`` the label of a credential shape, ``word`` one of
# the plain check words. A finding is reported by the position of the key in
# :func:`rule_table`, never by the rule's text.
Key = tuple[str, str]


def _restricted_in(view: str, rules: Matcher | None, *, seams: bool = True) -> list[tuple[Key, int]]:
    """Restricted terms and credential shapes in one lowercase view, with offsets.
    ``seams`` applies the kernel-seam allowlist, which is for the text of a file; a
    name is matched without it (see :func:`_name_keys`)."""
    scrubbed = _blank(view, _KERNEL_SEAM_ALLOWLIST) if seams else view
    found = [(("restricted", d), off) for d, off in (rules or _RULES).locate(view, scrubbed)]
    found.extend(_secret_shapes_in(view))
    return found


def _secret_shapes_in(view: str) -> list[tuple[Key, int]]:
    """Credential-shape findings in one lowercase view, with offsets."""
    found = []
    for label, pat in _SECRET_PATTERNS:
        m = pat.search(view)
        if m:
            found.append((("secret", label), m.start()))
    return found


def _check_symbols_in(view: str, rules: Matcher | None) -> list[tuple[Key, int]]:
    return [(("check", d), off) for d, off in (rules or _ENTITLEMENT_RULES).locate(view, view)]


def _check_words_in(view: str) -> list[tuple[Key, int]]:
    blanked = _blank(view, _BENIGN_LICENSE)
    found = []
    for term in _ENTITLEMENT_WORD:
        m = re.search(rf"\b{term}\b", blanked)
        if m:
            found.append((("word", term), m.start()))
    return found


def _scan_views(text: str, finder) -> dict[Key, int]:
    """Run ``finder`` over each view of ``text``; each key once, at its first offset."""
    first: dict[Key, int] = {}
    for view in _views(text):
        for key, offset in finder(view):
            if key not in first or offset < first[key]:
                first[key] = offset
    return first


def _message(key: Key) -> str:
    group, ident = key
    if group == "restricted":
        return f"restricted term (sha256:{ident[:12]})"
    if group == "secret":
        # Name only the shape — never echo the matched credential.
        return f"likely secret ({ident} shape) — value redacted"
    if group == "check":
        return f"check-logic symbol (sha256:{ident[:12]})"
    return "check-logic symbol (plain word)"


def scan_restricted(text: str, rules: Matcher | None = None) -> list[str]:
    """Return the restricted-name / publish-gate violations in ``text``.

    Applies the kernel-seam allowlist scrub first so the legitimate Apache-2.0
    signaled-OOB and pass-through conditioning references are not false positives.
    ``rules`` defaults to the shipped digest tables; tests pass a matcher built
    from synthetic tokens. A hit names a digest prefix, never the term.
    """
    return [_message(k) for k in _scan_views(text, lambda v: _restricted_in(v, rules))]


def scan_strict(text: str) -> list[str]:
    """Like :func:`scan_restricted` but every term is matched as a plain
    substring of the text (no word boundaries, no kernel-seam scrub)."""
    found = _scan_views(
        text, lambda v: [(("restricted", d), off) for d, off in _STRICT_RULES.locate(v, v)]
        + _secret_shapes_in(v))
    return [_message(k) for k in found]


def _entitlement_symbols(text: str, rules: Matcher | None = None) -> list[str]:
    """The check-logic symbols (held only as digests) that ``text`` names."""
    return [_message(k) for k in _scan_views(text, lambda v: _check_symbols_in(v, rules))]


def scan_entitlement(text: str, rules: Matcher | None = None) -> list[str]:
    """Return entitlement/licence-check-logic violations in ``text`` (code only)."""
    return [_message(k) for k in _scan_views(
        text, lambda v: _check_symbols_in(v, rules) + _check_words_in(v))]


def rule_table(rules: Matcher | None = None,
               entitlement_rules: Matcher | None = None) -> tuple[Key, ...]:
    """Every rule the tree scan applies, in a fixed order: the restricted digests
    (sorted), the check-symbol digests (sorted), the credential shapes, then the plain
    check words. A finding's rule number is the 1-based position of its key here."""
    return (
        *(("restricted", d) for d in sorted((rules or _RULES).digests())),
        *(("check", d) for d in sorted((entitlement_rules or _ENTITLEMENT_RULES).digests())),
        *(("secret", label) for label, _ in _SECRET_PATTERNS),
        *(("word", term) for term in _ENTITLEMENT_WORD),
    )


def locate(text: str, rules: Matcher | None = None, entitlement_rules: Matcher | None = None,
           *, code: bool = False) -> list[tuple[Key, int, int]]:
    """Where ``text`` trips a rule: ``(key, line, column)``, 1-based, each rule once
    per line at its first column. ``code`` adds the check-logic rules the package code
    is held to. The column counts characters of the scanned line (the normalised line,
    or the raw one when that is where the rule matched first), so it is the file's own
    column for any line without invisible or composed characters."""
    def finder(view: str) -> list[tuple[Key, int]]:
        found = _restricted_in(view, rules)
        if code:
            found += _check_symbols_in(view, entitlement_rules) + _check_words_in(view)
        return found

    out: list[tuple[Key, int, int]] = []
    for lineno, line in enumerate(text.split("\n"), 1):
        for key, offset in _scan_views(line, finder).items():
            out.append((key, lineno, offset + 1))
    return out


# ── Diagnostics: the guard prints no text of any file ───────────────────────────
# Everything the guard prints is fixed text, a number, a class name, or a path. A
# finding in a file is the file's path, the line and column, and a rule number (see
# :func:`rule_table`); the reader opens the file at that line to see the text. Nothing
# is filtered out of file text, so nothing can slip through a filter: none of it is
# ever printed. The one thing printed that comes from a tree is a path, and a path
# segment that matches a rule is replaced by a digest marker.
def _name_keys(text: str, rules: Matcher | None, entitlement_rules: Matcher | None,
               *, words: bool) -> list[Key]:
    """The rules a name (a path or one of its segments) matches: the restricted
    terms and credential shapes, the check-logic symbols and, with ``words``, the
    plain check words. The kernel-seam allowlist excuses references in a file's text,
    never a name, so an allowlisted phrase in a path hides nothing."""
    def finder(view: str) -> list[tuple[Key, int]]:
        found = _restricted_in(view, rules, seams=False) + _check_symbols_in(view, entitlement_rules)
        return found + _check_words_in(view) if words else found

    return list(_scan_views(text, finder))


def _label(key: Key) -> str:
    group, ident = key
    if group in ("restricted", "check"):
        return f"sha256:{ident[:12]}"
    return "secret shape" if group == "secret" else "check word"


def _marker(keys) -> str:
    return f"<withheld: {'; '.join(_label(k) for k in keys)}>"


def _safe_path(rel, rules: Matcher | None = None,
               entitlement_rules: Matcher | None = None) -> str:
    """A path for a diagnostic: every segment is shown as it is, except a segment that
    matches a rule (the full scanner, both namespace spellings, the check-logic
    symbols and the plain check words), which is replaced by a digest marker. A term
    that spans a separator has no clean segment to keep, so the whole path goes."""
    text = str(rel)
    keys = _name_keys(text, rules, entitlement_rules, words=True)
    if not keys:
        return text
    segments = text.split("/")
    per_segment = [_name_keys(s, rules, entitlement_rules, words=True) for s in segments]
    if not set(keys) <= {k for found in per_segment for k in found}:
        return f"<path withheld: {'; '.join(_label(k) for k in keys)}>"
    return "/".join(_marker(found) if found else seg for seg, found in zip(segments, per_segment))


# ── File / artifact helpers ─────────────────────────────────────────────────────
def _read_text(path: Path) -> str | None:
    """Read ``path`` as text; return None for binary or non-UTF-8 files.

    Non-UTF-8 files are treated as undecodable so scan_tree() flags them
    fail-closed rather than silently substituting U+FFFD for non-UTF-8 bytes
    (which could mask a forbidden term encoded in a non-standard way).
    """
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _is_scaffolding(rel: Path) -> bool:
    """True if ``rel`` (package-rooted) is gate scaffolding (tests/ or tools/)."""
    return len(rel.parts) > 0 and rel.parts[0] in _SCAFFOLDING_TOP


def _is_package_code(rel: Path) -> bool:
    """True if ``rel`` is product CODE inside the installed package (.py/.sh)."""
    return (
        len(rel.parts) > 0
        and rel.parts[0] == _PACKAGE_DIR
        and rel.suffix in (".py", ".sh")
    )


def _is_allowed_binary(rel: Path) -> bool:
    """True if a non-text shipped file is an explicitly-allowlisted benign asset.
    Empty allowlist today → every binary in the artifact is fail-closed."""
    return rel.suffix.lower() in _ALLOWED_BINARY_SUFFIXES


def scan_tree(root: Path, rules: Matcher | None = None,
              entitlement_rules: Matcher | None = None) -> list[str]:
    """Scan every text file under ``root`` for violations.

    ``root`` is the *package-rooted* unpacked tree (so ``rel`` paths look like
    ``buddhi_review/…``, ``tests/…``, ``README.md``, ``buddhi_review/...METADATA``).
    Returns a list of findings; empty means clean. A finding names the file's path
    (a segment that matches a rule is a digest marker), the line and column, and the
    rule's number in :func:`rule_table`: ``<path>:<line>:<column>: rule <n>``. A path
    whose own name matches a rule is a finding too (``<path>: path name matches rule
    <n>``), whatever the file holds, and so is the name of an empty directory or of a
    file under the skipped scaffolding. The text of a file is never part of a finding.
    """
    problems: list[str] = []
    number = {key: n for n, key in enumerate(rule_table(rules, entitlement_rules), 1)}
    for path in sorted(root.rglob("*")):
        if path.is_dir() and not path.is_symlink() and any(path.iterdir()):
            continue  # a directory that holds entries is named by each of their paths
        rel = path.relative_to(root)
        code = _is_package_code(rel)
        shown = _safe_path(rel, rules, entitlement_rules)
        # Every archive member's name is checked FIRST, before any skip below: an empty
        # directory entry (no file to scan) and a file under the scaffolding (whose text
        # is skipped) are still named by a path, and the path is what ships.
        for key in _name_keys(rel.as_posix(), rules, entitlement_rules, words=False):
            if code or key[0] != "check":
                problems.append(f"{shown}: path name matches rule {number[key]}")
        if not path.is_file():
            continue  # an empty directory (or a link to nothing): only its name can be a leak
        if _is_scaffolding(rel):
            continue  # the gate's own scaffolding enumerates the vocabulary by design
        text = _read_text(path)
        if text is None:
            # Binary / NUL-containing / undecodable shipped file. It cannot be
            # grepped, so a restricted blob (entitlement logic, an obfuscated artifact,
            # a restricted source carrying a NUL byte) could ride it silently.
            # The free skill ships pure text + .sh/.yml today, so any binary in the
            # artifact is FAIL-CLOSED unless explicitly allowlisted as a benign asset.
            if not _is_allowed_binary(rel):
                problems.append(f"{shown}: binary/undecodable file shipped (cannot scan for leaks)")
            continue
        for key, line, column in locate(text, rules, entitlement_rules, code=code):
            problems.append(f"{shown}:{line}:{column}: rule {number[key]}")
    return problems


def compiled_extensions(names: list[str]) -> list[str]:
    """Return member names that are compiled extensions / bytecode."""
    return [n for n in names if any(s.lower() in _COMPILED_SUFFIXES for s in Path(n).suffixes)]


# ── Clean checkout + build ──────────────────────────────────────────────────────
def _git_tracked(public_dir: Path) -> bool:
    try:
        out = subprocess.run(
            ["git", "-C", str(public_dir), "ls-files", "--error-unmatch", "pyproject.toml"],
            capture_output=True, text=True,
        )
        return out.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def clean_checkout(public_dir: Path, dest: Path, *, prefer_git: bool = True) -> Path:
    """Materialise a clean copy of ``public_dir`` into ``dest`` (no stale .pyc).

    Prefers ``git archive`` of the committed tree (the strongest guarantee that
    nothing untracked — i.e. no ``__pycache__/*.pyc`` — enters the build). Falls
    back to a filtered copy of the working tree (used by the in-dev pytest run,
    which must see uncommitted changes), excluding the .gitignore cruft set.
    """
    if dest.exists():
        for child in dest.iterdir():
            shutil.rmtree(child) if (child.is_dir() and not child.is_symlink()) else child.unlink()
    else:
        dest.mkdir(parents=True)
    if prefer_git and _git_tracked(public_dir):
        try:
            # Check for uncommitted changes to warn the user
            dirty = subprocess.run(
                ["git", "-C", str(public_dir), "status", "--porcelain", "."],
                capture_output=True, text=True, errors="replace", check=True,
            ).stdout.strip()
            if dirty:
                print(
                    "WARNING: Working tree has uncommitted changes which will be IGNORED "
                    "by the git-archive scan. Use --from-worktree to scan uncommitted changes.",
                    file=sys.stderr,
                )
            # `git archive HEAD:<public-subtree>` → pristine committed bytes
            # (untracked + .gitignore'd __pycache__/*.pyc can never enter). Run
            # from the repo TOPLEVEL: from a subdir git applies the cwd prefix as
            # an implicit pathspec and the subtree peel returns nothing.
            top = subprocess.run(
                ["git", "-C", str(public_dir), "rev-parse", "--show-toplevel"],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            rel = subprocess.run(
                ["git", "-C", str(public_dir), "rev-parse", "--show-prefix"],
                capture_output=True, text=True, check=True,
            ).stdout.strip().rstrip("/")
            spec = f"HEAD:{rel}" if rel else "HEAD"
            proc = subprocess.run(
                ["git", "-C", top, "archive", "--format=tar", spec],
                capture_output=True, check=True,
            )
            if not proc.stdout:
                raise subprocess.SubprocessError("empty git archive")
            with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tar:
                if not tar.getmembers():
                    raise subprocess.SubprocessError("git archive has no members")
                _safe_extract(tar, dest)
            return dest
        except (OSError, subprocess.SubprocessError, tarfile.TarError, ValueError):
            # Fall through to the filtered copy — it also excludes the .pyc cruft.
            for child in dest.iterdir():
                shutil.rmtree(child) if (child.is_dir() and not child.is_symlink()) else child.unlink()
    # Filtered working-tree copy (used in-dev and as the git fallback). Excludes
    # the .gitignore cruft set, so stale __pycache__/*.pyc never enter the build.
    shutil.copytree(
        public_dir, dest, dirs_exist_ok=True,
        ignore=shutil.ignore_patterns(*_CLEAN_EXCLUDE),
        symlinks=True,  # preserve symlinks — don't dereference into target bytes
    )
    # Fail closed: a symlink inside public/ pointing outside the tree would embed
    # arbitrary host-file bytes if we let it through to the built artifact.
    _symlinks = [p for p in dest.rglob("*") if p.is_symlink()]
    if _symlinks:
        names = ", ".join(_safe_path(p.relative_to(dest)) for p in _symlinks[:5])
        raise ValueError(f"clean_checkout: symlinks not allowed in publish tree: {names}")
    return dest


def build_artifacts(src: Path, outdir: Path, *, isolation: bool = False) -> tuple[Path, Path]:
    """Build sdist + wheel of ``src`` into ``outdir``. Returns ``(wheel, sdist)``.

    ``isolation=False`` (default) uses ``--no-isolation`` so the build is
    network-free given pre-installed setuptools/wheel/build (the CI + dev path).
    Raises :class:`BuildToolingUnavailable` if the toolchain is absent.
    """
    if not isolation:
        _require_build_tooling()
    outdir.mkdir(parents=True, exist_ok=True)
    # Clear stale artifacts so we never pick up a wheel/sdist from a prior run.
    for stale in list(outdir.glob("*.whl")) + list(outdir.glob("*.tar.gz")):
        stale.unlink()
    cmd = [sys.executable, "-m", "build", "--outdir", str(outdir)]
    if not isolation:
        cmd.append("--no-isolation")
    cmd.append(str(src))
    proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
    if proc.returncode != 0:
        # The build's own output is never part of the message: it can quote any file.
        raise BuildFailedError(
            f"`python -m build` failed (rc={int(proc.returncode)})", returncode=int(proc.returncode))
    wheels = sorted(outdir.glob("*.whl"))
    sdists = sorted(outdir.glob("*.tar.gz"))
    if not wheels or not sdists:
        raise BuildFailedError(
            f"build produced no wheel/sdist (wheels={len(wheels)}, sdists={len(sdists)})")
    return wheels[0], sdists[0]


def _require_build_tooling() -> None:
    """Raise BuildToolingUnavailable unless build + setuptools + wheel are importable
    AND carry installed metadata (``python -m build --no-isolation`` needs both)."""
    import importlib.metadata as md
    import importlib.util as iu

    missing = [m for m in ("build", "setuptools", "wheel") if iu.find_spec(m) is None]
    if missing:
        raise BuildToolingUnavailable(f"missing build modules: {', '.join(missing)}")
    nometa = []
    for dist in ("setuptools", "wheel"):
        try:
            md.version(dist)
        except md.PackageNotFoundError:
            nometa.append(dist)
    if nometa:
        raise BuildToolingUnavailable(
            f"build modules import but lack installed metadata: {', '.join(nometa)} "
            f"(run `pip install -U {' '.join(nometa)} build`)"
        )


def _safe_extract(tar: tarfile.TarFile, dest: Path) -> None:
    """Extract ``tar`` into ``dest``, refusing path-traversal members."""
    dest = dest.resolve()
    for member in tar.getmembers():
        if member.issym() or member.islnk() or member.ischr() or member.isblk() or member.isfifo():
            raise ValueError(f"unsafe tar member type: {_safe_path(member.name)}")
        target = (dest / member.name).resolve()
        if not target.is_relative_to(dest):
            raise ValueError(f"unsafe tar member escapes dest: {_safe_path(member.name)}")
    tar.extractall(dest)  # noqa: S202 — members validated above


def unpack_wheel(wheel: Path, dest: Path) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest.resolve()
    with zipfile.ZipFile(wheel) as zf:
        for name in zf.namelist():
            target = (dest / name).resolve()
            if not target.is_relative_to(dest_resolved):
                raise ValueError(f"unsafe zip member: {_safe_path(name)}")
        zf.extractall(dest)
    return dest


def unpack_sdist(sdist: Path, dest: Path) -> Path:
    """Unpack the sdist; return the inner ``<name>-<version>/`` package-root dir."""
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(sdist) as tar:
        _safe_extract(tar, dest)
    top_level = list(dest.iterdir())
    inner = [p for p in top_level if p.is_dir()]
    if len(top_level) != 1 or len(inner) != 1:
        raise ValueError(
            f"unexpected sdist layout: expected exactly one top-level directory, "
            f"got {len(top_level)}: {[_safe_path(p.name) for p in top_level]}"
        )
    return inner[0]


# ── Top-level gate ──────────────────────────────────────────────────────────────
class GateResult:
    def __init__(self) -> None:
        self.problems: list[str] = []
        self.wheel: Path | None = None
        self.sdist: Path | None = None

    @property
    def ok(self) -> bool:
        return not self.problems


def run_artifact_gate(public_dir: Path, *, isolation: bool = False,
                      prefer_git: bool = True, workdir: Path | None = None) -> GateResult:
    """Clean-build the artifact, unpack BOTH, scan every text file, and assert the
    wheel ships no compiled extension. Returns a :class:`GateResult`."""
    result = GateResult()
    tmp = workdir or Path(tempfile.mkdtemp(prefix="buddhi-publish-gate-"))
    src = clean_checkout(public_dir, tmp / "src", prefer_git=prefer_git)
    # The clean source itself must carry no compiled bytecode (gap #5).
    stale = [str(p.relative_to(src)) for p in src.rglob("*")
             if p.is_file() and any(s.lower() in _COMPILED_SUFFIXES for s in p.suffixes)]
    if stale:
        result.problems.append(
            f"clean source still carries compiled files: {[_safe_path(p) for p in stale]}")
    wheel, sdist = build_artifacts(src, tmp / "dist", isolation=isolation)
    result.wheel, result.sdist = wheel, sdist

    # No compiled extensions / bytecode in the published wheel (gap, pure-Python).
    with zipfile.ZipFile(wheel) as zf:
        ext = compiled_extensions(zf.namelist())
    if ext:
        result.problems.append(f"wheel ships compiled extension(s): {[_safe_path(e) for e in ext]}")

    # Scan the wheel (every text file — it is the installed product surface).
    wheel_tree = unpack_wheel(wheel, tmp / "wheel")
    result.problems += [f"[wheel] {p}" for p in scan_tree(wheel_tree)]

    # Scan the sdist (its package-rooted inner dir).
    sdist_tree = unpack_sdist(sdist, tmp / "sdist")
    number = {key: n for n, key in enumerate(rule_table(), 1)}
    shown = _safe_path(sdist_tree.name)
    for key in _name_keys(sdist_tree.name, None, None, words=False):
        if key[0] != "check":
            result.problems.append(f"[sdist] {shown}: path name matches rule {number[key]}")
    result.problems += [f"[sdist] {p}" for p in scan_tree(sdist_tree)]
    return result


# ── Publish boundary (scope d) ──────────────────────────────────────────────────
# Names that live ABOVE public/ in the private staging root and must NEVER ship.
_ABOVE_PUBLIC_SENTINELS = (
    "BACKPORT-PLAN.md", "BUILD-PLAN.md", "FREE-SKILL-NOTES.md", "README.md", ".gitignore",
)


def _staging_above_public_staged(staging_root: Path) -> list[str]:
    """Return git-staged paths inside the staging tree that live ABOVE public/.

    The location boundary is the real wall: if the maintainer has staged any
    above-``public/`` staging-root file (a design doc, a plan, the private
    README) while publishing, that is exactly the leak this gate exists to stop.
    Scoped to the staging subtree so unrelated monorepo staging is ignored.
    Empty list when not a git repo.
    """
    # ``core.quotepath=false`` + ``-z`` (NUL-delimited) so a non-ASCII filename
    # (Cyrillic/CJK/accented/emoji — common in this i18n-heavy codebase) comes back
    # as a literal UTF-8 path. Git's DEFAULT C-quotes such paths
    # (``"…\321\200…"``), which would fail the ``startswith(prefix)`` test below and
    # silently let a staged private file slip the boundary.
    quiet = ["-c", "core.quotepath=false"]
    try:
        repo_prefix_bytes = subprocess.run(
            ["git", "-C", str(staging_root), *quiet, "rev-parse", "--show-prefix"],
            capture_output=True, check=True,
        ).stdout.strip()
        repo_prefix = repo_prefix_bytes.decode("utf-8", errors="surrogateescape")
        out_bytes = subprocess.run(
            ["git", "-C", str(staging_root), *quiet, "diff", "--cached", "-z", "--name-only"],
            capture_output=True, check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    staged = [p.decode("utf-8", errors="surrogateescape") for p in out_bytes.split(b"\0") if p]
    # repo_prefix is staging_root relative to the repo root, e.g.
    # "buddhi-claude-code-staging/". Anything staged under it but NOT under
    # "<prefix>public/" is an above-public staging file.
    above = []
    public_prefix = f"{repo_prefix}public/"
    for path in staged:
        if repo_prefix and not path.startswith(repo_prefix):
            continue
        if not path.startswith(public_prefix):
            above.append(path)
    return above


def publish(staging_root: Path, target: Path | None, *, check: bool = False) -> GateResult:
    """Copy ONLY ``staging_root/public`` to ``target``, failing if anything above
    ``public/`` would ship. ``check=True`` is a dry run (no copy) for CI."""
    result = GateResult()
    public_dir = staging_root / "public"
    if not public_dir.is_dir():
        result.problems.append(f"no public/ tree under {_safe_path(staging_root)}")
        return result

    # 1. Location boundary: no above-public staging file may be git-staged.
    for staged in _staging_above_public_staged(staging_root):
        result.problems.append(f"above-public staging file is staged for publish: {_safe_path(staged)}")

    # 2. Build the publish set = public/ minus build cruft. By construction the
    #    paths sit under public/, but a SYMLINK inside public/ can point above it
    #    (its path is public/x, its target ../secret), and shutil.copy2 follows
    #    symlinks — so an above-public design doc could ride the copy under a
    #    public-relative name. Refuse ALL symlinks (fail-closed): even intra-public
    #    symlinks can be dangling, ambiguous, or platform-unpredictable on copy.
    public_root = public_dir.resolve()
    publish_set = []
    for p in public_dir.rglob("*"):
        rel = p.relative_to(public_dir)
        if ".." in rel.parts:
            result.problems.append(f"publish path escapes public/: {_safe_path(rel)}")
            continue
        if p.is_symlink():
            result.problems.append(
                f"symlink not allowed in publish tree: {_safe_path(rel)} -> {_safe_path(os.readlink(p))}")
            continue
        if p.is_file() and not _excluded_from_publish(rel):
            publish_set.append(p)

    if check or target is None:
        # Dry run: also confirm none of the sentinels are reachable as public/ files.
        for sentinel in _ABOVE_PUBLIC_SENTINELS:
            if sentinel not in ("README.md", ".gitignore") and (public_dir / sentinel).exists():
                result.problems.append(
                    f"above-public sentinel leaked into public/ directory: {_safe_path(sentinel)}")
        return result

    if not result.ok:
        return result

    # 3. Real copy: only public/ contents (prefix stripped), then assert the
    #    target carries none of the above-public sentinels and no build cruft.
    target.mkdir(parents=True, exist_ok=True)
    # Sync deletions: remove target files that are no longer in public/ so that
    # files deleted from the source don't persist across publish runs. Preserve VCS
    # metadata directories (.git/, .hg/, .svn/) so the target repo stays intact.
    _VCS_DIRS = {".git", ".hg", ".svn"}
    publish_rel = {src.relative_to(public_dir) for src in publish_set}
    for existing in sorted(target.rglob("*")):
        if not existing.is_file() and not existing.is_symlink():
            continue
        rel = existing.relative_to(target)
        if rel.parts and rel.parts[0] in _VCS_DIRS:
            continue
        if rel not in publish_rel:
            existing.unlink()
    for existing in sorted(target.rglob("*"), reverse=True):
        if not existing.is_dir():
            continue
        rel = existing.relative_to(target)
        if rel.parts and rel.parts[0] in _VCS_DIRS:
            continue
        try:
            if not any(existing.iterdir()):
                existing.rmdir()
        except OSError:
            pass
    for src in publish_set:
        rel = src.relative_to(public_dir)
        out = target / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, out)
    for sentinel in _ABOVE_PUBLIC_SENTINELS:
        if (target / sentinel).exists() and sentinel not in ("README.md", ".gitignore"):
            # public/README.md and public/.gitignore are legitimate shipped files;
            # only the private staging copies above public/ must never appear here.
            result.problems.append(f"above-public sentinel leaked into target: {_safe_path(sentinel)}")
    leaked_cruft = [_safe_path(p.relative_to(target)) for p in target.rglob("*")
                    if p.is_file() and _excluded_from_publish(p.relative_to(target))]
    if leaked_cruft:
        result.problems.append(f"build cruft leaked into target: {leaked_cruft}")
    return result


def _excluded_from_publish(rel: Path) -> bool:
    if any(part in ("__pycache__", ".pytest_cache") for part in rel.parts):
        return True
    if any(part.endswith(".egg-info") for part in rel.parts):
        return True
    if rel.parts and rel.parts[0] in ("build", "dist"):
        return True
    return rel.suffix == ".pyc" or rel.name == ".DS_Store"


# ── CLI ─────────────────────────────────────────────────────────────────────────
def _public_dir_default() -> Path:
    # tools/publish_gate.py → public/ is the parent of tools/.
    return Path(__file__).resolve().parent.parent


# The program name argparse prints (in usage, errors and every --help) is fixed: it
# would otherwise come from how the guard was started (``sys.argv[0]``).
_PROG = "publish_gate.py"


class _GuardArgumentParser(argparse.ArgumentParser):
    """argparse echoes the arguments it rejects, so a rejected command line is
    reported by a fixed message and the usage line, which holds only fixed text."""

    def error(self, message):  # noqa: D401 - argparse hook
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: invalid command line\n")


def _report_scan_failure(exc: Exception) -> int:
    """Print why the scan could not finish, as fixed text, and return the exit status.
    Neither the exception's message nor its arguments are printed."""
    if isinstance(exc, BuildToolingUnavailable):
        print("PUBLISH GATE: build toolchain unavailable — FAIL CLOSED", file=sys.stderr)
        print("install it with: pip install -U build setuptools wheel", file=sys.stderr)
        return 2
    if isinstance(exc, BuildFailedError):
        print("PUBLISH GATE: build failed — FAIL CLOSED", file=sys.stderr)
        status = exc.returncode if isinstance(exc.returncode, int) else None
        if status is not None:
            print(f"build exit status: {status}", file=sys.stderr)
        print("run the build by hand to see its output: python -m build --no-isolation",
              file=sys.stderr)
        return 1
    print(f"PUBLISH GATE: unexpected error ({type(exc).__name__}) — FAIL CLOSED", file=sys.stderr)
    return 3


def main(argv: list[str] | None = None) -> int:
    """Run the CLI. An error raised outside the per-command handlers (a temporary
    directory that cannot be made or removed, a failure while publishing) prints its
    class name and exits 1, as an uncaught error always did; no message is printed."""
    try:
        return _main(argv)
    except Exception as exc:  # fail closed: only the class name, never the message
        print(f"PUBLISH GATE: unexpected error ({type(exc).__name__}) — FAIL CLOSED",
              file=sys.stderr)
        return 1


def _main(argv: list[str] | None = None) -> int:
    parser = _GuardArgumentParser(
        prog=_PROG, description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scan", help="clean-build the artifact and scan it (fail closed)")
    s.add_argument("--public-dir", type=Path, default=_public_dir_default())
    s.add_argument("--isolation", action="store_true",
                   help="use an isolated build env (needs network; default --no-isolation)")
    s.add_argument("--from-worktree", action="store_true",
                   help="build from a filtered working-tree copy instead of git archive")

    p = sub.add_parser("publish", help="copy only public/ to a target, failing on any above-public leak")
    p.add_argument("--staging-root", type=Path, default=_public_dir_default().parent)
    p.add_argument("--target", type=Path, default=None)
    p.add_argument("--check", action="store_true", help="dry run (no copy)")

    args = parser.parse_args(argv)

    if args.cmd == "scan":
        result: GateResult | None = None
        failure: Exception | None = None
        with tempfile.TemporaryDirectory(prefix="buddhi-publish-gate-") as tmpdir:
            try:
                result = run_artifact_gate(
                    args.public_dir, isolation=args.isolation, prefer_git=not args.from_worktree,
                    workdir=Path(tmpdir),
                )
            except Exception as exc:  # reported below, once the scratch directory is gone
                failure = exc
        # The scratch directory is removed. A removal that failed raised out of the
        # ``with`` above, to main(), which prints FAIL CLOSED and nothing else.
        if failure is not None or result is None:
            return _report_scan_failure(failure or RuntimeError())
        if result.ok:
            print("PUBLISH GATE: PASS — artifact is publish-clean")
            return 0
        print("PUBLISH GATE: FAIL — forbidden content in the built artifact:", file=sys.stderr)
        for prob in result.problems:
            print(f"  ✗ {prob}", file=sys.stderr)
        return 1

    if args.cmd == "publish":
        result = publish(args.staging_root, args.target, check=args.check)
        if result.ok:
            dry = args.check or args.target is None
            print(f"PUBLISH GATE: PASS — public/ boundary clean {'(dry run)' if dry else '(published)'}")
            return 0
        print("PUBLISH GATE: FAIL — public/-only boundary violated:", file=sys.stderr)
        for prob in result.problems:
            print(f"  ✗ {prob}", file=sys.stderr)
        return 1

    return 2  # pragma: no cover


if __name__ == "__main__":
    raise SystemExit(main())

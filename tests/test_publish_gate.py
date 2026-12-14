"""FREE-3 publish-readiness gate — built-artifact scan + publish boundary.

These exercise ``tools/publish_gate.py``: the real gate that builds the sdist +
wheel from a clean source, unpacks BOTH, scans every shipped text file for
restricted names, and asserts the published wheel ships no compiled
extension. The standalone CLI is also wired into CI as a release-blocking,
fail-closed gate (``.github/workflows/ci.yml``); this suite is the fast
in-process mirror plus the unit coverage of every scanner branch.
"""
import hashlib
import io
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

from digest_words import force_window_digest, probe

_PUBLIC = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PUBLIC / "tools"))

import publish_gate as g  # noqa: E402


# ── Shared fixture: build the artifact once for all artifact-level tests ────────
@pytest.fixture(scope="module")
def shared_gate_result(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("gate_build")
    try:
        return g.run_artifact_gate(
            _PUBLIC, isolation=False, prefer_git=False, workdir=tmp_path,
        )
    except g.BuildToolingUnavailable as exc:
        # Graceful skip, not a test failure — the CI `tests` job installs `build`
        # (which pulls in setuptools+wheel on ubuntu-latest), but if the toolchain
        # is absent the artifact-level tests are skipped while pure unit tests still
        # run.  The standalone `publish-gate` CI job is the release-blocking gate.
        pytest.skip(f"build toolchain unavailable in this env: {exc}")


# ── The authoritative gate: the current tree must build publish-clean ───────────
def test_built_artifact_is_publish_clean(shared_gate_result):
    """Build the sdist + wheel from the working tree, unpack both, and assert the
    artifact is publish-clean with no compiled extensions. This is the gate the
    threat-model calls the single most important pre-publish check."""
    result = shared_gate_result
    assert result.ok, "built artifact is NOT publish-clean:\n" + "\n".join(result.problems)
    assert result.wheel and result.wheel.exists()
    assert result.sdist and result.sdist.exists()


def test_wheel_ships_no_compiled_extension(shared_gate_result):
    """Defense in depth: the published wheel must be pure-Python — no .so/.pyd/.c/
    .pyc (the free wheel ships no compiled code)."""
    result = shared_gate_result
    with zipfile.ZipFile(result.wheel) as zf:
        assert g.compiled_extensions(zf.namelist()) == []


def test_compiled_extensions_catches_versioned_so():
    """compiled_extensions() must catch libfoo.so.1 (suffix chain, not last suffix)."""
    names = ["buddhi_review/__init__.py", "libfoo.so.1", "libbar.cpython-311-darwin.so"]
    found = g.compiled_extensions(names)
    assert "libfoo.so.1" in found, "versioned .so.1 not detected"
    assert "libbar.cpython-311-darwin.so" in found, "plain .so not detected"
    assert "buddhi_review/__init__.py" not in found


def test_clean_checkout_drops_stale_pyc(tmp_path):
    """A stale ``__pycache__/*.pyc`` in the source must never reach the clean
    build (gap #5: 48 stale .pyc could embed in the artifact)."""
    src = tmp_path / "public"
    (src / "buddhi_review" / "__pycache__").mkdir(parents=True)
    (src / "buddhi_review" / "__init__.py").write_text("x = 1\n")
    (src / "buddhi_review" / "__pycache__" / "stale.pyc").write_bytes(b"\x00stale")
    (src / "pyproject.toml").write_text("[project]\nname='x'\nversion='0'\n")
    out = g.clean_checkout(src, tmp_path / "clean", prefer_git=False)
    pyc = list(out.rglob("*.pyc"))
    pycache = list(out.rglob("__pycache__"))
    assert pyc == [], f"stale .pyc leaked into clean checkout: {pyc}"
    assert pycache == [], f"__pycache__ leaked into clean checkout: {pycache}"


# ── Scanner unit coverage ───────────────────────────────────────────────────────
# The restricted vocabulary is held only as SHA-256 digests (tools/publish_gate.py),
# so these tests never spell it. They prove the MECHANISM with synthetic tokens
# whose digests the tests compute themselves, and they pin the shipped tables by
# digest, so an entry that is removed (or added) fails a test instead of passing
# silently.
_SYN_NS = ("zqsyn_ns", "zqsyn-ns")                      # a namespace, both spellings
_SYN_SUBSTR = (*_SYN_NS, "zqsyn_mod_", "--zqsyn-flag")  # substring class
_SYN_PHRASE = ("zqsyn phrase here",)                    # multi-word class
_SYN_SCRUBBED = ("zqsyn0",)                             # scrubbed-substring class
_SYN_WORD = ("zqsynword",)                              # whole-word class
_SYN = g.Matcher.from_terms(
    substr=_SYN_SUBSTR, phrase=_SYN_PHRASE, scrubbed=_SYN_SCRUBBED, word=_SYN_WORD,
)
_SYN_ENT = g.Matcher.from_terms(substr=("zqchk_lease", "zqchk-key"))
# A credential-shaped token, built from parts so this file does not itself carry the shape.
_BOT_TOKEN = "1234567890" + ":" + "ABCdef_ghijklmnop-qrstuvwxyz012345"


def _scan(text):
    return g.scan_restricted(text, _SYN)


# Every shape a leak takes — bare, import, from-import, glued, upper-case, in a path.
_LEAK_SHAPES = [
    "{t}",
    "import {t} as x",
    "from {t} import thing",
    "from pkg import {t}",
    "see {t}.py for it",
    "X {T} Y",
    "_{t}_",
    "({t})",
    "foo.{t}.bar",
    "a\n{t}\nb",
    "path/{t}/x",
    "{t}2",
    "pre-{t}",
]


@pytest.mark.parametrize("term", _SYN_SUBSTR)
@pytest.mark.parametrize("shape", _LEAK_SHAPES)
def test_substring_terms_are_caught_in_every_shape(term, shape):
    text = shape.format(t=term, T=term.upper())
    assert _scan(text), f"{text!r} should be caught but was clean"


def test_phrase_terms_need_single_space_words():
    """A phrase is its words joined by single spaces; it is caught anywhere in the
    text, including attached to surrounding letters."""
    assert _scan("do not zqsyn phrase here again")
    assert _scan("ZQSYN PHRASE HERE")
    assert _scan("_zqsyn phrase here_")
    assert _scan("pre-zqsyn phrase here")
    assert _scan("xzqsyn phrase here"), "attached to a preceding word"
    assert _scan("zqsyn phrase heres"), "attached to a following word"
    assert _scan("netzqsyn phrase herenet"), "attached on both sides"
    assert _scan("zqsyn  phrase here") == [], "a double space is a different string"
    assert _scan("zqsyn\nphrase here") == [], "a line break is a different string"


def test_word_terms_match_whole_words_only():
    assert _scan("the zqsynword is here")
    assert _scan("zqsynword-x")
    assert _scan("(zqsynword)")
    assert _scan("zqsynwords") == []
    assert _scan("zqsynword_x") == []
    assert _scan("my_zqsynword") == []
    assert _scan("xzqsynword") == []


def test_scrubbed_terms_ignore_the_kernel_seam_allowlist(monkeypatch):
    """A scrubbed-class term is matched after the seam allowlist is removed, so a
    legitimate seam reference is not a false positive while the bare term is."""
    monkeypatch.setattr(g, "_KERNEL_SEAM_ALLOWLIST", ("lib.zqsyn0.seam",))
    assert _scan("import lib.zqsyn0.seam") == []
    assert _scan("import zqsyn0_inplace")
    assert _scan("lib.zqsyn0.seam then zqsyn0_inplace")
    # The substring class is NOT scrubbed: an allowlisted spelling cannot mask it.
    assert _scan("lib.zqsyn0.seam zqsyn_ns")


def test_a_path_rule_matches_on_its_own():
    """A rule whose term contains a path separator is matched as a substring of the
    text (the full author-path rule must not depend on a shorter rule covering it)."""
    m = g.Matcher.from_terms(substr=("/zqhome/zquser",))
    assert g.scan_restricted("see /ZQHome/zquser/work", m)
    assert g.scan_restricted("x/zqhome/zquser", m)
    assert g.scan_restricted("/zqhome/other", m) == []


def _digest_of(term):
    return hashlib.sha256(term.lower().encode("utf-8")).hexdigest()


def _number(term, group="restricted", rules=_SYN, ent=_SYN_ENT):
    """The rule number a tree scan reports for the rule of ``term`` (its 1-based position
    in the guard's rule table; a plain check word is named itself)."""
    ident = term if group in ("word", "secret") else _digest_of(term)
    return g.rule_table(rules, ent).index((group, ident)) + 1


def _tree(tmp_path, files):
    """A package-rooted tree of ``files`` (relative path -> text, or bytes)."""
    root = tmp_path / "pkg"
    for rel, body in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body if isinstance(body, bytes) else body.encode("utf-8"))
    return root


def test_a_finding_is_the_path_the_line_the_column_and_a_rule_number(tmp_path):
    """Nothing of the file is in a finding: where it is, and which rule (by number)."""
    root = _tree(tmp_path, {
        "buddhi_review/leak.py": "a = 1\nimport zqsyn_ns  # uniquemarker91\n",
        "buddhi_review/phrase.md": "xx\nsee zqsyn phrase here now\n",
    })
    assert g.scan_tree(root, _SYN, _SYN_ENT) == [
        f"buddhi_review/leak.py:2:8: rule {_number('zqsyn_ns')}",
        f"buddhi_review/phrase.md:2:5: rule {_number('zqsyn phrase here')}",
    ]


def test_a_rule_is_reported_once_per_line_at_its_first_column(tmp_path):
    root = _tree(tmp_path, {"buddhi_review/leak.py": "zqsyn_ns zqsyn_ns\nok\n  zqsyn_ns\n"})
    n = _number("zqsyn_ns")
    assert g.scan_tree(root, _SYN, _SYN_ENT) == [
        f"buddhi_review/leak.py:1:1: rule {n}", f"buddhi_review/leak.py:3:3: rule {n}"]


def test_check_logic_rules_apply_to_package_code_only(tmp_path):
    root = _tree(tmp_path, {
        "buddhi_review/gate.py": "x = 1\nzqchk_lease(machine)\nrenew the lease\n",
        "README.md": "zqchk_lease and the lease\n",
    })
    assert g.scan_tree(root, _SYN, _SYN_ENT) == [
        f"buddhi_review/gate.py:2:1: rule {_number('zqchk_lease', 'check')}",
        f"buddhi_review/gate.py:3:11: rule {_number('lease', 'word')}",
    ]


def test_locate_reports_every_rule_class_at_its_position():
    n_sub, n_phrase, n_word = (_number("zqsyn_ns"), _number("zqsyn phrase here"), _number("zqsynword"))
    key = lambda term: ("restricted", _digest_of(term))  # noqa: E731
    text = "ok\n  import zqsyn_ns\n\nxx zqsyn phrase here yy\nthe zqsynword\n"
    assert g.locate(text, _SYN) == [
        (key("zqsyn_ns"), 2, 10), (key("zqsyn phrase here"), 4, 4), (key("zqsynword"), 5, 5)]
    assert len({n_sub, n_phrase, n_word}) == 3


def test_locate_counts_columns_through_the_kernel_seam_scrub(monkeypatch):
    """A scrubbed-class term after an allowlisted reference is found at its own column:
    the scrub blanks the reference to the same length, it does not shorten the line."""
    monkeypatch.setattr(g, "_KERNEL_SEAM_ALLOWLIST", ("lib.zqsyn0.seam",))
    line = "lib.zqsyn0.seam then zqsyn0_inplace"
    assert g.locate(line, _SYN) == [(("restricted", _digest_of("zqsyn0")), 1, 22)]


def test_locate_finds_a_credential_shape_and_names_only_its_position():
    token = _BOT_TOKEN
    assert g.locate(f"export BOT_TOKEN={token}\n") == [(("secret", "chat-bot token"), 1, 18)]


def test_locate_is_empty_for_clean_text():
    assert g.locate("x = 1\n\n", _SYN, _SYN_ENT, code=True) == []
    assert g.locate("", _SYN) == []


def test_rule_table_numbers_every_rule_once_and_in_a_fixed_order():
    table = g.rule_table()
    assert len(table) == len(set(table)) == (
        len(g.RESTRICTED_DIGESTS) + len(g.ENTITLEMENT_DIGESTS) + 1 + 3)
    assert table == g.rule_table()
    groups = [k[0] for k in table]
    assert groups == sorted(groups, key=["restricted", "check", "secret", "word"].index)
    restricted = [k[1] for k in table if k[0] == "restricted"]
    assert restricted == sorted(g.RESTRICTED_DIGESTS)
    assert [k for k in table if k[0] == "word"] == [("word", w) for w in ("license", "licence", "lease")]


def test_a_rule_number_is_never_the_rules_text(tmp_path):
    """The number names a position in the table; the table holds digests."""
    root = _tree(tmp_path, {"buddhi_review/leak.py": "import zqsyn_ns\n"})
    (problem,) = g.scan_tree(root, _SYN, _SYN_ENT)
    assert problem == f"buddhi_review/leak.py:1:8: rule {_number('zqsyn_ns')}"
    assert "zqsyn" not in problem and "sha256" not in problem


def test_strict_scan_matches_plain_substrings(monkeypatch):
    """scan_strict has no word boundaries and no kernel-seam scrub. Synthetic terms
    stand in for the shipped ones (each shipped entry is exercised below, by digest)."""
    monkeypatch.setattr(g, "_KERNEL_SEAM_ALLOWLIST", ("lib.zqsyn0.seam",))
    monkeypatch.setattr(g, "_RULES", _SYN)
    monkeypatch.setattr(g, "_STRICT_RULES", g.Matcher.from_terms(
        substr=(*_SYN_SUBSTR, *_SYN_SCRUBBED, *_SYN_WORD), phrase=_SYN_PHRASE))
    # A whole-word term is a plain substring here, inside a longer identifier too.
    assert g.scan_strict("zqsynwords") and g.scan_restricted("zqsynwords") == []
    assert g.scan_strict("xx_zqsynword_yy") and g.scan_restricted("xx_zqsynword_yy") == []
    # A seam reference is not scrubbed.
    assert g.scan_strict("lib.zqsyn0.seam") and g.scan_restricted("lib.zqsyn0.seam") == []


def test_strict_scan_catches_credential_shapes():
    """Fixture hygiene uses the strict scanner, so it must reject secrets too."""
    token = "1234567890:" + "a" * 34
    assert g.scan_strict(token) == ["likely secret (chat-bot token shape) — value redacted"]


def test_the_raw_text_is_scanned_as_well_as_the_normalised_text():
    """Normalisation composes a letter and a combining mark into one character, so a
    term that ends in that letter is gone from the normalised text while a plain
    substring check on the raw text still finds it. The scanners read both."""
    m = g.Matcher.from_terms(substr=("zqsyn_ne",))
    text = "zqsyn_ne" + chr(0x301)
    assert "zqsyn_ne" not in g._normalize(text).lower(), "the premise: normalisation drops it"
    assert "zqsyn_ne" in text.lower()
    hit = [f"restricted term (sha256:{_digest_of('zqsyn_ne')[:12]})"]
    assert g.scan_restricted(text, m) == hit
    assert g.scan_restricted("a " + text + " b", m) == hit
    # The same through the code scanner's symbols and through the tree scan's location.
    ent = g.Matcher.from_terms(substr=("zqchk_ke",))
    sym = "zqchk_ke" + chr(0x301)
    assert g.scan_entitlement(sym, ent) == [f"check-logic symbol (sha256:{_digest_of('zqchk_ke')[:12]})"]
    assert g.locate("x\n" + text, m) == [(("restricted", _digest_of("zqsyn_ne")), 2, 1)]


def test_hits_name_a_digest_prefix_never_the_term():
    """A hit message must not echo the matched term (this file is public)."""
    hits = _scan("import zqsyn_ns")
    assert hits and all("zqsyn" not in h for h in hits)
    prefix = hashlib.sha256(b"zqsyn_ns").hexdigest()[:12]
    assert hits == [f"restricted term (sha256:{prefix})"]


def test_matcher_from_terms_lowercases_and_groups_by_length():
    m = g.Matcher.from_terms(substr=("ZQ-Upper",))
    assert g.scan_restricted("see zq-upper here", m)
    assert g.scan_restricted("see ZQ-UPPER here", m)
    assert g.scan_restricted("see zq-uppe here", m) == []


# ── The shipped tables, pinned by digest ────────────────────────────────────────
# The package-namespace entries, plus the author-path rule. Each is pinned as
# "<mode>:<term length>:<digest>": the match mode and the length bucket are both
# part of the rule (a digest in the wrong bucket is never compared, and one moved to
# whole-word matching misses names embedded in longer text), so pinning the bare
# digest would let either move disable the rule unseen. The whole table is
# pinned by fingerprint so no other entry can move, disappear or be added unnoticed.
_NAMESPACE_ENTRIES = {
    "substr:10:88a2cd09dde759ddcd0ca37b2400215d8807c8287db6656b6321810fc736bc3a",
    "substr:10:09df5995368bc702a37b760756f4fa3e0665a881cfbec8fee78582744ae73de7",
    "substr:16:6bd229b666bb4aa839daee0dd79b48c3a9d5ebc8be5e1280ff32a49307e43d89",
    "substr:16:033027d322b0fc5767003c0cc9ed76f4f6be7672459330d3837fa9240d78ce1f",
    "substr:17:3d1c66f97cfaf89478b45a06e32393bfd29548386cda8ac10cd2d771c3f8467e",
    "substr:17:80b7961b9463f622e691ffacd9d71c31a87038c8a6fba610fdb1c95a80661350",
}
_AUTHOR_PATH_ENTRY = "substr:14:3b2dda48e1da4eae0cbd494aa879fd0b7695450a499e8aa8a2dae186f54bd12b"
_RESTRICTED_FINGERPRINT = "382eb206f26667bb83d07323d92ed1983eb830c25169d2ee98fa437df8e6c631"
_ENTITLEMENT_FINGERPRINT = "292f3fa1840ba959d0a18f7100b8945232e2e1c8adaaf5c0ce51d051da16b78a"


def _fingerprint(entries):
    return hashlib.sha256("\n".join(sorted(entries)).encode()).hexdigest()


def test_closed_namespace_entries_are_in_the_shipped_table():
    missing = _NAMESPACE_ENTRIES - g.RESTRICTED_ENTRIES
    assert not missing, f"namespace rejection lost {len(missing)} entries: {sorted(missing)}"
    assert _AUTHOR_PATH_ENTRY in g.RESTRICTED_ENTRIES


def test_shipped_table_matches_its_pinned_fingerprint():
    assert len(g.RESTRICTED_ENTRIES) == 46
    assert _fingerprint(g.RESTRICTED_ENTRIES) == _RESTRICTED_FINGERPRINT, (
        "the restricted table changed: update the pin only for a deliberate "
        "add/remove, and never to paper over a lost or moved entry"
    )
    assert len(g.ENTITLEMENT_ENTRIES) == 5
    assert _fingerprint(g.ENTITLEMENT_ENTRIES) == _ENTITLEMENT_FINGERPRINT


def _force_digest(monkeypatch, length, wanted):
    """Run the guard's real matching code with ``wanted`` standing in for the digest of
    any ``length``-character window (tests/digest_words.py, ``force_window_digest``): the
    shipped table entry and the scanner both run, and no restricted term is written here."""
    force_window_digest(monkeypatch, g, length, wanted)


def _hit(digest):
    return f"restricted term (sha256:{digest[:12]})"


@pytest.mark.parametrize("ch", ["x", "_", "-"])
@pytest.mark.parametrize("entry", sorted(_NAMESPACE_ENTRIES))
def test_each_closed_namespace_spelling_is_found_by_the_scanner(entry, ch, monkeypatch):
    """The table pins above would still pass if the scanner stopped reporting a
    spelling (a skip keyed on the digest, a length bucket that is never read, a
    character class that drops ``_`` or ``-``). This runs the real scanner on a text
    that hashes to each former namespace digest and requires exactly that hit."""
    mode, length, digest = entry.split(":")
    assert mode == "substr"
    _force_digest(monkeypatch, int(length), digest)
    assert g.scan_restricted(probe(mode, int(length), ch)) == [_hit(digest)]


@pytest.mark.parametrize("entry", sorted(_NAMESPACE_ENTRIES))
def test_a_former_namespace_spelling_is_found_inside_longer_text(entry, monkeypatch):
    mode, length, digest = entry.split(":")
    _force_digest(monkeypatch, int(length), digest)
    word = probe(mode, int(length))
    for text in (f"import {word}", f"from pkg.{word} import x", f"{word}_extra", f"pre-{word}.py",
                 f"a\n{word}\nb", f"{word.upper()}"):
        assert g.scan_restricted(text) == [_hit(digest)], text


def _composed_probe(mode, length):
    """A text of ``length`` characters whose last letter carries a combining mark. The
    raw text has ``length`` characters of the rule's shape in a row; normalised, the
    letter and the mark are one character that is not of that shape, so the run is
    one character shorter."""
    text = probe(mode, length)
    assert text[-1] == "x"
    return text[:-1] + "e" + chr(0x301)


@pytest.mark.parametrize("entry", sorted(_NAMESPACE_ENTRIES))
def test_a_former_namespace_spelling_is_found_in_the_raw_text_too(entry, monkeypatch):
    """This fixture covers a spelling that a plain substring check on the raw text
    rejects but a scan of only the normalised text accepts."""
    mode, length, digest = entry.split(":")
    _force_digest(monkeypatch, int(length), digest)
    text = _composed_probe(mode, int(length))
    assert g._normalize(text) != text.replace(chr(0x301), ""), "the premise: normalising composes it"
    assert g.scan_restricted(text) == [_hit(digest)]
    assert g.scan_strict(text) == [_hit(digest)]


def _strict_entry_set():
    """What the strict scanner must cover: every shipped restricted entry. Words and
    scrubbed terms are matched there as plain substrings, so their mode is ``substr``."""
    return {
        ("substr:" + e.split(":", 1)[1]) if e.split(":", 1)[0] in ("word", "scrubbed") else e
        for e in g.RESTRICTED_ENTRIES
    }


_STRICT_FINGERPRINT = "08121d23030ceabae36d768cf65d821a3e0ae8607880d9f4a0b5969fd98b3905"


def test_strict_scanner_covers_exactly_the_shipped_restricted_entries():
    """The fixture and CLI-output tests (tests/test_verdict_parity.py) scan with the
    strict view, which they cannot tell from a strict view that has lost a word. Its
    entries, mode and length bucket included, are pinned."""
    entries = g._STRICT_RULES.entries()
    assert entries == _strict_entry_set(), "the strict view lost or gained an entry"
    assert len(entries) == 46
    assert _fingerprint(entries) == _STRICT_FINGERPRINT, (
        "the strict view changed: update the pin only for a deliberate add/remove"
    )


@pytest.mark.parametrize("entry", sorted(g.RESTRICTED_ENTRIES))
def test_strict_scanner_reports_every_shipped_restricted_entry(entry, monkeypatch):
    """Behaviour, one shipped entry at a time: the strict scanner reports a text that
    hashes to it (a word-class entry as a plain substring, a phrase as a phrase)."""
    mode, length, digest = entry.split(":")
    _force_digest(monkeypatch, int(length), digest)
    assert g.scan_strict(probe(mode, int(length))) == [_hit(digest)]
    # ... and a text only the raw form shows (see _composed_probe).
    assert g.scan_strict(_composed_probe(mode, int(length))) == [_hit(digest)]


def test_moving_a_namespace_to_whole_word_matching_is_detected():
    """A term moved from substring to whole-word matching keeps its digest and its
    length bucket, yet stops catching the name inside a longer identifier. The mode
    is part of the pinned entry, so the move changes the entries."""
    sub = g.Matcher.from_terms(substr=("zqsyn_ns",))
    word = g.Matcher.from_terms(word=("zqsyn_ns",))
    text = "from pkg import zqsyn_ns_extra"
    assert g.scan_restricted(text, sub), "substring mode catches an embedded name"
    assert g.scan_restricted(text, word) == [], "whole-word mode misses it"
    assert sub.digests() == word.digests()
    assert sub.entries() != word.entries(), "the pin must see the mode change"
    assert all(e.startswith("substr:") for e in sub.entries())
    assert all(e.startswith("word:") for e in word.entries())


def test_moving_a_digest_to_the_wrong_length_bucket_is_detected():
    """A digest filed under the wrong term length is never compared, so the rule is
    silently dead while the set of digests is unchanged. The entry pin sees it."""
    good = g.Matcher.from_terms(substr=("zqsyn_ns",))
    assert g.scan_restricted("import zqsyn_ns", good)
    digest = hashlib.sha256(b"zqsyn_ns").hexdigest()
    moved = g.Matcher(substr={len("zqsyn_ns") + 1: {digest}})
    assert moved.digests() == good.digests(), "same digests, different buckets"
    assert g.scan_restricted("import zqsyn_ns", moved) == [], "a moved digest never matches"
    assert moved.entries() != good.entries(), "the entry pin must see the move"


def test_shipped_tables_hold_only_well_formed_digests():
    for d in g.RESTRICTED_DIGESTS | g.ENTITLEMENT_DIGESTS:
        assert len(d) == 64 and d == d.lower() and set(d) <= set("0123456789abcdef")


def test_gate_source_names_no_restricted_term():
    """The guard, and every file in tools/, must pass its own scan: it holds
    digests only."""
    for path in (_PUBLIC / "tools").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert g.scan_restricted(text) == [], path.name


# ── Legitimate free / kernel-seam text stays clean ──────────────────────────────
_CLEAN = [
    ("free launch_review_loop", "from buddhi_review.backends import launch_review_loop"),
    ("free run_review_loop", "def run_review_loop(self, pr): ..."),
    ("signaled-OOB seam class", "class SignaledOOBSource: ..."),
    ("oob_source attribute", "self.oob_source = oob_source or SignaledOOBSource()"),
    ("can_observe_oob method", "if not self.oob_source.can_observe_oob():"),
    ("OOB source prose", "the OOB source declares the substrate can observe a signaled resolution"),
    ("Signaled-OOB docstring", "Signaled-OOB only: True iff the substrate can observe"),
    ("kernel conditioning import", "from buddhi.stage0.conditioning import condition"),
    ("pass-through conditioning prose", "Stage-0 condition one raw item, then run the seven decisions"),
    ("free run_review_loop signature", "    def run_review_loop(self, pr, repo, cwd):"),
]


def test_free_module_names_not_flagged():
    """The legit free modules must NOT trip the scan (no over-reach onto free's own
    open_pr / merge / config / loop / notifier / status_code)."""
    for legit in ("from buddhi_review import open_pr",
                  "import buddhi_review.merge",
                  "from buddhi_review import config, loop, notifier",
                  "resp.status_code == 200",
                  "argparse prints usage: ...",
                  "buddhikernel>=0.1  # the Apache-2.0 kernel"):
        assert g.scan_restricted(legit) == [], f"over-reach flagged: {legit!r}"


@pytest.mark.parametrize("name,text", _CLEAN, ids=[c[0] for c in _CLEAN])
def test_scanner_passes_legit_kernel_seams(name, text):
    hits = g.scan_restricted(text)
    assert hits == [], f"{name!r} is a legit free/kernel reference but was flagged: {hits}"


def test_scanner_defeats_zero_width_and_fullwidth_evasion():
    """Zero-width / fullwidth disguises of a restricted token must still be caught.
    Codepoints are built explicitly so the test deterministically exercises the
    NFKC + format-char-strip normalization, not an accidental plain-text hit."""
    zwsp, shy = chr(0x200B), chr(0x00AD)  # zero-width space, soft hyphen (category Cf)
    assert _scan(f"wraps zq{zwsp}syn_ns nicely")                      # zero-width in a namespace
    assert _scan(f"wraps zqsyn{shy}-ns nicely")                       # soft hyphen in a namespace
    assert g.scan_entitlement(f"calls zqchk{zwsp}_lease()", _SYN_ENT)  # zero-width in a check symbol
    fullwidth = "".join(chr(ord(c) - 0x20 + 0xFF00) for c in "zqsyn_ns")  # fullwidth latin → NFKC ascii
    assert _scan(f"{fullwidth} import")
    # Sanity: plain legit ASCII is unaffected (no false positive from NFKC).
    assert g.scan_restricted("from buddhi_review.backends import launch_review_loop") == []


def test_entitlement_scanner_catches_logic_not_docs():
    assert g.scan_entitlement("zqchk_lease(machine)", _SYN_ENT)
    assert g.scan_entitlement("import zqchk-key", _SYN_ENT)
    assert g.scan_entitlement("renew the lease before it expires")
    # Legit: the git --force-with-lease flag (FREE-2 hook) and the MIT licence naming.
    assert g.scan_entitlement("git push --force-with-lease origin x") == []
    assert g.scan_entitlement("License :: OSI Approved :: MIT License") == []
    assert g.scan_entitlement("This package is mit-licensed.") == []


@pytest.mark.parametrize("entry", sorted(g.ENTITLEMENT_ENTRIES))
def test_entitlement_scanner_reports_every_shipped_check_symbol(entry, monkeypatch):
    """Behaviour, one shipped entry at a time, on the default path: with no ``rules``
    argument the scanner uses the shipped table, so a text that hashes to an entry is
    reported (alone, and inside longer code). The table is fingerprinted above; this
    fails if the default wiring stops reading it."""
    mode, length, digest = entry.split(":")
    assert mode == "substr"
    _force_digest(monkeypatch, int(length), digest)
    message = f"check-logic symbol (sha256:{digest[:12]})"
    word = probe(mode, int(length))
    assert g.scan_entitlement(word) == [message]
    assert g.scan_entitlement(f"result = {word}(machine)\n") == [message]
    assert g.scan_entitlement(f"import {word.upper()}") == [message]
    assert g.scan_entitlement(f"from pkg import {word}_extra") == [message]


def test_secret_token_shape_is_caught_and_redacted():
    """A chat-bot-token credential shape is caught, and the matched secret is
    NEVER echoed into the hit message (only the shape is named)."""
    for bot_id in ("1234567890", "1234567"):
        secret = "ABCdef_ghijklmnop-qrstuvwxyz012345"
        token = bot_id + ":" + secret
        for format_str in (f"export BOT_TOKEN={token}", f"https://api.example.test/bot{token}/getMe"):
            hits = g.scan_restricted(format_str)
            assert hits, f"a bot-token shape must be caught in format: {format_str}"
            assert all(
                token.lower() not in h.lower()
                and bot_id not in h
                and secret.lower() not in h.lower()
                for h in hits
            ), f"the secret value leaked into the hit message: {hits}"


def test_secret_pattern_no_false_positive_on_benign_colon_numbers():
    """Ports, timestamps, ratios, short ids, and base64 hashes are not tokens."""
    for benign in (
        "listen on localhost:8080",
        "ran at 2026-06-24T12:34:56Z",
        "aspect ratio 1234:5678 wide",
        "id 123456: short value here",                        # 6 digits but secret < 30 chars
        "sha256=abcdef0123456789abcdef0123456789abcdef0123",  # no <digits>: prefix
        "20231027:database-migration-successfully-applied-to-production",  # date + long slug
        "12345678901234567890:ABCdef_ghijklmnop-qrstuvwxyz012345",  # bot-ID too long (20 digits)
    ):
        assert g.scan_restricted(benign) == [], f"false positive on {benign!r}"


# ── Scaffolding is excluded so the gate's own assertion files never self-trip ────
def test_scaffolding_subtrees_excluded():
    assert g._is_scaffolding(Path("tests/test_oss_purity.py"))
    assert g._is_scaffolding(Path("tools/publish_gate.py"))
    assert not g._is_scaffolding(Path("buddhi_review/loop.py"))
    assert not g._is_scaffolding(Path("README.md"))


def test_scan_tree_skips_scaffolding_but_scans_product(tmp_path):
    """A restricted literal inside tests/ or tools/ must NOT trip the artifact scan;
    the same literal inside the product MUST trip."""
    root = tmp_path / "pkg"
    (root / "tests").mkdir(parents=True)
    (root / "tools").mkdir(parents=True)
    (root / "buddhi_review").mkdir(parents=True)
    (root / "tests" / "test_x.py").write_text('FORBIDDEN = ("zqsyn_ns",)\n')
    (root / "tools" / "gate.py").write_text('TERMS = ("zqsyn_mod_x",)\n')
    clean = root / "buddhi_review" / "ok.py"
    clean.write_text("from buddhi.stage0.conditioning import condition\n")
    assert g.scan_tree(root, _SYN) == [], "scaffolding/legit product wrongly flagged"
    # Now plant a real leak in the product surface.
    (root / "buddhi_review" / "leak.py").write_text("import zqsyn_ns\n")
    problems = g.scan_tree(root, _SYN)
    assert any("buddhi_review/leak.py" in p for p in problems)
    assert not any("tests/" in p or "tools/" in p for p in problems)


def test_binary_or_nul_file_fails_closed(tmp_path):
    """A NUL-byte / undecodable file under the shipped package must FAIL the scan,
    not be silently skipped — else a restricted blob rides the wheel uncaught."""
    root = tmp_path / "pkg"
    (root / "buddhi_review" / "skills" / "review-pr").mkdir(parents=True)
    (root / "buddhi_review" / "ok.py").write_text("x = 1\n")
    blob = root / "buddhi_review" / "skills" / "review-pr" / "assets_blob.dat"
    blob.write_bytes(b"\x00opaque bytes\x00")
    assert g.scan_tree(root) == [
        "buddhi_review/skills/review-pr/assets_blob.dat: "
        "binary/undecodable file shipped (cannot scan for leaks)"]


def test_entitlement_scan_is_code_only(tmp_path):
    """The entitlement-logic scan runs over package CODE, never docs: a README
    that mentions the MIT 'License' is legitimate, while a check symbol in any
    package ``.py`` / ``.sh`` fails the tree scan."""
    root = _tree(tmp_path, {
        "buddhi_review/m.py": "# pure logic\n",
        "README.md": "## License\nMIT.\n\nzqchk_lease is mentioned in prose.\n",
    })
    assert g.scan_tree(root, _SYN, _SYN_ENT) == [], "README licence prose wrongly flagged"
    (root / "buddhi_review" / "gate.py").write_text("zqchk_lease(machine)\n")
    (root / "buddhi_review" / "gate.sh").write_text("zqchk-key validate\n")
    assert g.scan_tree(root, _SYN, _SYN_ENT) == [
        f"buddhi_review/gate.py:1:1: rule {_number('zqchk_lease', 'check')}",
        f"buddhi_review/gate.sh:1:1: rule {_number('zqchk-key', 'check')}",
    ]


# ── A path whose own name matches a rule is rejected, whatever the file holds ────
@pytest.mark.parametrize("name", _SYN_NS)
@pytest.mark.parametrize("layout", ["{n}.py", "{n}/mod.py", "pkg_{n}_x/mod.py", "sub/{n}.txt"])
def test_a_restricted_path_name_is_rejected_even_when_the_contents_are_clean(name, layout, tmp_path):
    rel = f"buddhi_review/{layout.format(n=name)}"
    root = _tree(tmp_path, {rel: "x = 1\n"})
    assert g.scan_restricted("x = 1\n", _SYN) == [], "the premise: the contents are clean"
    problems = g.scan_tree(root, _SYN, _SYN_ENT)
    assert len(problems) == 1, problems
    assert problems[0].endswith(f": path name matches rule {_number(name)}")
    assert "zqsyn" not in problems[0]


@pytest.mark.parametrize("entry", sorted(_NAMESPACE_ENTRIES))
def test_each_former_namespace_spelling_is_rejected_as_a_path_name(entry, tmp_path, monkeypatch):
    """The same for the shipped namespace entries, one at a time (a text of the entry's
    length stands in for the name; see ``_force_digest``). The file holds no window of
    that length, so only its name can be what is found."""
    mode, length, digest = entry.split(":")
    _force_digest(monkeypatch, int(length), digest)
    root = _tree(tmp_path, {f"buddhi_review/{probe(mode, int(length))}.py": "x = 1\n"})
    assert g.scan_restricted("x = 1\n") == []
    problems = g.scan_tree(root)
    n = g.rule_table().index(("restricted", digest)) + 1
    assert [p for p in problems if p.endswith(f": path name matches rule {n}")], problems
    assert not [p for p in problems if ":1:" in p], "nothing in the contents is found"


@pytest.mark.parametrize("term", [*_SYN_SCRUBBED, *_SYN_WORD])
def test_the_kernel_seam_allowlist_never_excuses_a_path_name(term, tmp_path, monkeypatch):
    """The allowlist is for references in a file's text. The same spelling as a member
    name is still a finding, and the name is withheld from it."""
    seam = f"lib.{term}.seam"
    monkeypatch.setattr(g, "_KERNEL_SEAM_ALLOWLIST", (seam,))
    root = _tree(tmp_path, {f"buddhi_review/{seam}/mod.py": "x = 1\n", "buddhi_review/ok.py": f"# {seam}\n"})
    assert g.scan_tree(root, _SYN, _SYN_ENT) == [
        f"buddhi_review/{_mark(term)}/mod.py: path name matches rule {_number(term)}"]


def test_a_plain_check_word_in_a_path_name_is_not_a_finding(tmp_path):
    """The licence file and a module named for the word ship legitimately: the plain
    check words are held back from a displayed path, but never reject one."""
    root = _tree(tmp_path, {
        "buddhi_review-0.dist-info/licenses/LICENSE": "MIT\n",
        "buddhi_review/lease.py": "x = 1\n",
    })
    assert g.scan_tree(root, _SYN, _SYN_ENT) == []


def test_a_check_symbol_in_a_path_name_is_a_finding_for_package_code_only(tmp_path):
    root = _tree(tmp_path, {"buddhi_review/zqchk_lease.py": "x = 1\n", "docs/zqchk_lease.md": "x\n"})
    problems = g.scan_tree(root, _SYN, _SYN_ENT)
    assert len(problems) == 1 and problems[0].endswith(
        f": path name matches rule {_number('zqchk_lease', 'check')}")


def test_a_restricted_binary_file_name_is_rejected_as_well_as_the_binary(tmp_path):
    root = _tree(tmp_path, {"buddhi_review/zqsyn_ns.dat": b"\x00opaque\x00"})
    problems = g.scan_tree(root, _SYN, _SYN_ENT)
    assert [p.rsplit(": ", 1)[1] for p in problems] == [
        f"path name matches rule {_number('zqsyn_ns')}",
        "binary/undecodable file shipped (cannot scan for leaks)"]


def _forced_member_name(entry, monkeypatch):
    """A name of the shipped entry's length, and the rule number the guard reports for it
    (``_force_digest``: the real table entry and the real scanner run, no term is written)."""
    mode, length, digest = entry.split(":")
    _force_digest(monkeypatch, int(length), digest)
    return probe(mode, int(length)), g.rule_table().index(("restricted", digest)) + 1


@pytest.mark.parametrize("entry", sorted(_NAMESPACE_ENTRIES))
def test_a_restricted_name_on_an_empty_directory_entry_of_a_wheel_is_rejected(entry, tmp_path, monkeypatch):
    """An archive member that is only a directory entry holds no file to scan, so only its
    name can be what is found: the unpacked wheel must still be rejected for it."""
    name, n = _forced_member_name(entry, monkeypatch)
    wheel = tmp_path / "pkg-0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as zf:
        zf.writestr(f"{name}/", b"")
    tree = g.unpack_wheel(wheel, tmp_path / "unpacked")
    assert [p.name for p in tree.iterdir()] == [name] and not any((tree / name).iterdir()), \
        "the premise: the archive's only member is an empty directory"
    problems = g.scan_tree(tree)
    assert len(problems) == 1 and problems[0].endswith(f": path name matches rule {n}"), problems
    assert name not in problems[0], "the finding never prints the name"


@pytest.mark.parametrize("scaffold", sorted(g._SCAFFOLDING_TOP))
@pytest.mark.parametrize("entry", sorted(_NAMESPACE_ENTRIES))
def test_a_restricted_file_name_under_skipped_scaffolding_is_rejected(entry, scaffold, tmp_path, monkeypatch):
    """The scan skips the text of tests/ and tools/ (they spell the vocabulary by design),
    but a file that ships there under a restricted NAME is still a leak: its name is
    checked before the skip, and the file's contents are still not read."""
    name, n = _forced_member_name(entry, monkeypatch)
    sdist = tmp_path / "pkg-0.tar.gz"
    with tarfile.open(sdist, "w:gz") as tar:
        for member, body in (("pkg-0", None), (f"pkg-0/{scaffold}", None), (f"pkg-0/{scaffold}/{name}.txt", b"x\n")):
            info = tarfile.TarInfo(member)
            if body is None:
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                tar.addfile(info)
            else:
                info.size = len(body)
                tar.addfile(info, io.BytesIO(body))
    tree = g.unpack_sdist(sdist, tmp_path / "unpacked")
    problems = g.scan_tree(tree)
    assert len(problems) == 1 and problems[0].endswith(f": path name matches rule {n}"), problems
    assert name not in problems[0], "the finding never prints the name"


# ── Publish boundary: only public/ ships; above-public is the wall ──────────────
def _fake_staging(root: Path) -> Path:
    """Build a staging tree: public/ + the private above-public sentinels."""
    pub = root / "public"
    (pub / "buddhi_review").mkdir(parents=True)
    (pub / "buddhi_review" / "__init__.py").write_text("x = 1\n")
    (pub / "pyproject.toml").write_text("[project]\nname='x'\nversion='0'\n")
    (pub / "README.md").write_text("# Public README (ships)\n")
    (pub / "buddhi_review" / "__pycache__").mkdir()
    (pub / "buddhi_review" / "__pycache__" / "x.pyc").write_bytes(b"\x00")
    for sentinel in ("BACKPORT-PLAN.md", "BUILD-PLAN.md", "FREE-SKILL-NOTES.md", "README.md"):
        (root / sentinel).write_text(f"PRIVATE above-public: {sentinel}\n")
    (root / "buddhi").mkdir()
    (root / "buddhi" / "design.md").write_text("private design prose\n")
    return root


def test_publish_copies_only_public(tmp_path):
    staging = _fake_staging(tmp_path / "staging")
    target = tmp_path / "out"
    result = g.publish(staging, target, check=False)
    assert result.ok, result.problems
    # The public README and product ship; the private sentinels never do.
    assert (target / "README.md").read_text().startswith("# Public README")
    assert (target / "buddhi_review" / "__init__.py").exists()
    assert not (target / "BACKPORT-PLAN.md").exists()
    assert not (target / "BUILD-PLAN.md").exists()
    assert not (target / "FREE-SKILL-NOTES.md").exists()
    assert not (target / "buddhi").exists()
    # No build cruft.
    assert list(target.rglob("*.pyc")) == []
    assert list(target.rglob("__pycache__")) == []


def test_publish_check_is_clean_for_valid_tree(tmp_path):
    staging = _fake_staging(tmp_path / "staging")
    assert g.publish(staging, None, check=True).ok


def test_publish_fails_when_above_public_is_staged(tmp_path):
    """The location boundary is the real wall: if a private above-public file is
    git-staged at publish time, the gate fails closed."""
    repo = tmp_path / "repo"
    staging = repo / "buddhi-review-staging"
    _fake_staging(staging)
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    # Stage a PRIVATE above-public design doc alongside the public tree.
    subprocess.run(["git", "-C", str(repo), "add",
                    "buddhi-review-staging/BACKPORT-PLAN.md"], check=True)
    result = g.publish(staging, None, check=True)
    assert not result.ok
    assert any("staged for publish" in p and "BACKPORT-PLAN.md" in p for p in result.problems)


def test_publish_rejects_symlink_escaping_public(tmp_path):
    """A symlink inside public/ pointing ABOVE public/ must be refused — else an
    above-public design doc rides the copy under a public-relative name."""
    staging = _fake_staging(tmp_path / "staging")
    # Plant a symlink public/leak.md -> ../BACKPORT-PLAN.md (a private doc).
    (staging / "public" / "leak.md").symlink_to(staging / "BACKPORT-PLAN.md")
    result = g.publish(staging, tmp_path / "out", check=False)
    assert not result.ok
    assert any("symlink not allowed in publish tree" in p for p in result.problems)
    # The private content must NOT have ridden the copy.
    assert not (tmp_path / "out" / "leak.md").exists()


# ── The guard prints no text of any file ─────────────────────────────────────────
# What the guard prints is fixed text, a number, a class name, or a path. A finding is
# the path, the line and column, and a rule number; the text of a scanned file is never
# printed, so nothing has to be filtered out of it. A path segment that matches a rule
# is a digest marker. Each test swaps the shipped rules for synthetic ones.

_MARKER = "uniquemarker91"  # harmless text that rides along with a restricted word


def _mark(term, group="restricted"):
    """The marker the guard prints in place of a path segment that matches ``term``'s rule."""
    if group == "word":
        return "<withheld: check word>"
    return f"<withheld: sha256:{_digest_of(term)[:12]}>"


def _synthetic_rules(monkeypatch):
    monkeypatch.setattr(g, "_RULES", _SYN)
    monkeypatch.setattr(g, "_ENTITLEMENT_RULES", _SYN_ENT)


def test_a_path_is_shown_as_it_is_unless_a_segment_matches_a_rule(monkeypatch):
    _synthetic_rules(monkeypatch)
    for clean in ("buddhi_review/skills/review-pr/SKILL.md", "README.md", "a/b/c.d"):
        assert g._safe_path(clean) == clean
    assert g._safe_path(Path("buddhi_review/ok.py")) == "buddhi_review/ok.py"
    # A matching segment goes whole (its extension too); the clean segments stay.
    assert g._safe_path("buddhi_review/zqsyn_ns/setup.py") == f"buddhi_review/{_mark('zqsyn_ns')}/setup.py"
    assert g._safe_path("x/zqsyn-ns.py/y") == f"x/{_mark('zqsyn-ns')}/y"
    assert g._safe_path("zqsyn_ns/b/zqsyn-ns") == f"{_mark('zqsyn_ns')}/b/{_mark('zqsyn-ns')}"
    assert g._safe_path("a/pre_zqsyn_ns_post.txt") == f"a/{_mark('zqsyn_ns')}"
    assert g._safe_path("a/see zqsyn phrase here.txt") == f"a/{_mark('zqsyn phrase here')}"
    assert g._safe_path("a/zqsynword/b") == f"a/{_mark('zqsynword')}/b"
    assert g._safe_path("a/zqsynwords/b") == "a/zqsynwords/b", "a whole-word rule needs the whole word"


def test_a_path_segment_is_matched_after_the_same_normalisation(monkeypatch):
    _synthetic_rules(monkeypatch)
    zwsp = chr(0x200B)
    assert g._safe_path(f"a/zq{zwsp}syn_ns/b") == f"a/{_mark('zqsyn_ns')}/b"
    fullwidth = "".join(chr(ord(c) - 0x20 + 0xFF00) for c in "zqsyn_ns")
    assert g._safe_path(f"a/{fullwidth}/b") == f"a/{_mark('zqsyn_ns')}/b"
    # ... and in the raw form that normalisation takes apart.
    assert g._safe_path("a/zqsyn_ne" + chr(0x301) + "/b", g.Matcher.from_terms(substr=("zqsyn_ne",))) == (
        f"a/{_mark('zqsyn_ne')}/b")


def test_a_path_segment_that_is_a_check_symbol_or_a_plain_check_word_is_withheld(monkeypatch):
    _synthetic_rules(monkeypatch)
    assert g._safe_path("buddhi_review/zqchk_lease.py") == f"buddhi_review/{_mark('zqchk_lease')}"
    assert g._safe_path("see/zqchk-key/x") == f"see/{_mark('zqchk-key')}/x"
    for word in ("license", "licence", "lease"):
        assert g._safe_path(f"docs/{word}.md") == "docs/" + _mark(word, "word")
    assert g._safe_path("docs/released.md") == "docs/released.md", "a word is matched whole"


def test_a_path_segment_that_is_a_credential_shape_is_withheld():
    token = _BOT_TOKEN
    assert g._safe_path(f"a/bot{token}.txt/b") == "a/<withheld: secret shape>/b"


def test_a_term_that_spans_a_separator_withholds_the_whole_path():
    spanning = g.Matcher.from_terms(substr=("/zqhome/zquser",))
    shown = g._safe_path("cd/ZQHome/zquser/work", spanning)
    assert shown == f"<path withheld: sha256:{_digest_of('/zqhome/zquser')[:12]}>"
    assert "zqhome" not in shown.lower()


def test_a_path_never_shows_a_restricted_word_by_whatever_route(monkeypatch):
    """Every kind of rule, through the one path function: nothing of a matching name
    survives, and the segments that do not match are untouched."""
    _synthetic_rules(monkeypatch)
    names = ["zqsyn_ns", "zqsyn-ns", "zqsyn0", "zqsynword", "zqsyn phrase here", "zqchk_lease", "zqchk-key"]
    for name in names:
        shown = g._safe_path(f"keep/{name}/also.keep")
        assert shown.startswith("keep/<withheld: ") and shown.endswith(">/also.keep"), shown
        assert "zq" not in shown.split("keep/", 1)[1].split("/also.keep")[0]


def test_a_finding_in_the_tree_scan_shows_a_withheld_path_segment(tmp_path):
    root = _tree(tmp_path, {
        "buddhi_review/zqsyn_ns_dir/mod.py": "import zqsyn_ns\n",
        "buddhi_review/ok.py": "import zqsyn_ns\n",
    })
    n = _number("zqsyn_ns")
    assert g.scan_tree(root, _SYN, _SYN_ENT) == [
        f"buddhi_review/ok.py:1:8: rule {n}",
        f"buddhi_review/{_mark('zqsyn_ns')}/mod.py: path name matches rule {n}",
        f"buddhi_review/{_mark('zqsyn_ns')}/mod.py:1:8: rule {n}",
    ]


def test_the_rules_a_caller_passes_to_scan_tree_reach_the_path_withholding(tmp_path):
    """Nothing is patched here, so only the explicit hand-over of the rules can make
    the check-logic symbol in the path a withheld segment."""
    root = _tree(tmp_path, {
        "buddhi_review/zqchk_lease.py": "zqchk_lease(machine)\n",
        "buddhi_review/zqchk_lease.dat": b"\x00opaque\x00",
    })
    problems = g.scan_tree(root, _SYN, _SYN_ENT)
    assert len(problems) == 3, problems  # the module's name and its text, and the binary
    assert all("zqchk" not in p for p in problems), problems
    assert all(p.startswith(f"buddhi_review/{_mark('zqchk_lease')}") for p in problems)


def _gate_result_for(root):
    result = g.GateResult()
    result.problems = [f"[wheel] {p}" for p in g.scan_tree(root)]
    return result


def test_no_text_of_a_scanned_file_reaches_stdout_or_stderr(tmp_path, monkeypatch, capsys):
    """Each file's restricted line also holds a harmless text of its own. Whatever
    kind of rule trips, none of that text, and none of the restricted word, is printed."""
    _synthetic_rules(monkeypatch)
    token = _BOT_TOKEN
    root = _tree(tmp_path, {
        "buddhi_review/a.py": f"import zqsyn_ns  # {_MARKER}-a\n",
        "buddhi_review/b.py": f"zqchk_lease(machine)  # {_MARKER}-b\n",
        "buddhi_review/c.py": f"renew the lease  # {_MARKER}-c\n",
        "buddhi_review/d.py": f"x = zqsynword  # {_MARKER}-d\n",
        "README.md": f"see zqsyn phrase here {_MARKER}-e\nexport T={token} {_MARKER}-f\n",
    })
    monkeypatch.setattr(g, "run_artifact_gate", lambda *a, **k: _gate_result_for(root))
    assert g.main(["scan", "--public-dir", str(tmp_path)]) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err.count("✗") == 6, err
    shown = out + err
    for text in (_MARKER, "zqsyn", "zqchk", "lease", "1234567890", "ABCdef", "machine", "import"):
        assert text not in shown, text


def test_a_failed_build_prints_none_of_the_build_output(tmp_path, monkeypatch, capsys):
    """A build log quotes the files it was building. Here it quotes a restricted line
    together with a harmless text of its own: the run prints neither."""
    _synthetic_rules(monkeypatch)
    log = f"  File buddhi_review/a.py, line 2\n    import zqsyn_ns  # {_MARKER}\nSyntaxError: {_MARKER}\n"
    fake = subprocess.CompletedProcess([], 1, stdout=log, stderr=log)
    monkeypatch.setattr(g.subprocess, "run", lambda *a, **k: fake)
    monkeypatch.setattr(
        g, "run_artifact_gate",
        lambda *a, **k: g.build_artifacts(tmp_path, tmp_path / "dist", isolation=True))
    assert g.main(["scan", "--public-dir", str(tmp_path)]) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err.startswith("PUBLISH GATE: build failed — FAIL CLOSED\nbuild exit status: 1\n")
    for text in (_MARKER, "zqsyn", "SyntaxError", "import"):
        assert text not in out + err, text


def test_the_built_artifact_scan_prints_no_file_text(tmp_path, monkeypatch, capsys):
    """The same through the real build: wheel and sdist are built, unpacked and scanned,
    and what is printed is the path, the position and the rule number only."""
    try:
        g._require_build_tooling()
    except g.BuildToolingUnavailable as exc:
        pytest.skip(f"build toolchain unavailable in this env: {exc}")
    monkeypatch.setattr(g, "_RULES", _SYN)
    public = tmp_path / "public"
    (public / "buddhi_review").mkdir(parents=True)
    (public / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["setuptools"]\nbuild-backend = "setuptools.build_meta"\n\n'
        '[project]\nname = "zqdemo"\nversion = "0"\n\n[tool.setuptools]\npackages = ["buddhi_review"]\n')
    (public / "buddhi_review" / "__init__.py").write_text(f"x = 1\nimport zqsyn_ns  # {_MARKER}\n")
    assert g.main(["scan", "--public-dir", str(public), "--from-worktree"]) == 1
    out, err = capsys.readouterr()
    n = g.rule_table(_SYN).index(("restricted", _digest_of("zqsyn_ns"))) + 1
    assert out == ""
    assert err.splitlines()[0] == "PUBLISH GATE: FAIL — forbidden content in the built artifact:"
    assert sorted(err.splitlines()[1:]) == [
        f"  ✗ [sdist] buddhi_review/__init__.py:2:8: rule {n}",
        f"  ✗ [wheel] buddhi_review/__init__.py:2:8: rule {n}",
    ]
    assert _MARKER not in out + err and "zqsyn" not in out + err


def test_build_failure_message_is_fixed_text(tmp_path, monkeypatch):
    """The build's output can quote any file; the error carries the exit status only."""
    _synthetic_rules(monkeypatch)
    fake = subprocess.CompletedProcess(
        [], 1, stdout=f"compiling zqsyn_ns {_MARKER}", stderr=f"boom zqsyn-ns {_MARKER}")
    monkeypatch.setattr(g.subprocess, "run", lambda *a, **k: fake)
    with pytest.raises(g.BuildFailedError) as exc:
        g.build_artifacts(tmp_path, tmp_path / "dist", isolation=True)
    assert str(exc.value) == "`python -m build` failed (rc=1)"
    assert exc.value.returncode == 1


def test_missing_wheel_message_is_counts_only(tmp_path, monkeypatch):
    _synthetic_rules(monkeypatch)
    out = tmp_path / "dist"
    fake = subprocess.CompletedProcess([], 0, stdout="", stderr="")

    def fake_run(*a, **k):
        # The build "succeeds" and leaves a wheel (named with a restricted word)
        # but no sdist.
        out.mkdir(parents=True, exist_ok=True)
        (out / "zqsyn_ns-0.whl").write_bytes(b"x")
        return fake

    monkeypatch.setattr(g.subprocess, "run", fake_run)
    with pytest.raises(g.BuildFailedError) as exc:
        g.build_artifacts(tmp_path, out, isolation=True)
    assert str(exc.value) == "build produced no wheel/sdist (wheels=1, sdists=0)"


def test_unsafe_archive_member_names_are_withheld(tmp_path, monkeypatch):
    import io
    import tarfile
    _synthetic_rules(monkeypatch)
    # tar: a symlink member named with a restricted word, and a path-escaping one.
    for member_name, kind, shown in (
            ("zqsyn_ns_link", "link", f"unsafe tar member type: {_mark('zqsyn_ns')}"),
            ("../zqsyn_ns_escape", "file", f"unsafe tar member escapes dest: ../{_mark('zqsyn_ns')}")):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            info = tarfile.TarInfo(member_name)
            if kind == "link":
                info.type = tarfile.SYMTYPE
                info.linkname = "x"
                tar.addfile(info)
            else:
                data = b"x"
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        buf.seek(0)
        with tarfile.open(fileobj=buf) as tar, pytest.raises(ValueError) as exc:
            g._safe_extract(tar, tmp_path / "dest")
        assert str(exc.value) == shown, kind
    # zip: a path-escaping member.
    wheel = tmp_path / "x.whl"
    with zipfile.ZipFile(wheel, "w") as zf:
        zf.writestr("../zqsyn_ns_escape", "x")
    with pytest.raises(ValueError) as exc:
        g.unpack_wheel(wheel, tmp_path / "wheel_dest")
    assert str(exc.value) == f"unsafe zip member: ../{_mark('zqsyn_ns')}"


def test_sdist_layout_error_is_withheld(tmp_path, monkeypatch):
    import tarfile
    _synthetic_rules(monkeypatch)
    src = tmp_path / "src"
    (src / "zqsyn_ns_a").mkdir(parents=True)
    (src / "b").mkdir()
    sdist = tmp_path / "x.tar.gz"
    with tarfile.open(sdist, "w:gz") as tar:
        tar.add(src / "zqsyn_ns_a", arcname="zqsyn_ns_a")
        tar.add(src / "b", arcname="b")
    with pytest.raises(ValueError) as exc:
        g.unpack_sdist(sdist, tmp_path / "out")
    message = str(exc.value)
    assert "zqsyn" not in message
    assert message.startswith("unexpected sdist layout: expected exactly one top-level directory, got 2: [")
    assert _mark("zqsyn_ns") in message and "'b'" in message


def test_clean_checkout_symlink_error_is_withheld(tmp_path, monkeypatch):
    _synthetic_rules(monkeypatch)
    src = tmp_path / "public"
    (src / "buddhi_review").mkdir(parents=True)
    (src / "pyproject.toml").write_text("[project]\nname='x'\nversion='0'\n")
    (src / "zqsyn_ns_link").symlink_to(src / "pyproject.toml")
    with pytest.raises(ValueError) as exc:
        g.clean_checkout(src, tmp_path / "clean", prefer_git=False)
    assert str(exc.value) == f"clean_checkout: symlinks not allowed in publish tree: {_mark('zqsyn_ns')}"


def test_missing_public_tree_message_is_withheld(tmp_path, monkeypatch):
    _synthetic_rules(monkeypatch)
    result = g.publish(tmp_path / "zqsyn_ns_staging", None, check=True)
    assert result.problems == [f"no public/ tree under {tmp_path}/{_mark('zqsyn_ns')}"]


def _raising(exc):
    def _raise(*a, **k):
        raise exc
    return _raise


@pytest.mark.parametrize("exc,rc,lines", [
    (g.BuildToolingUnavailable(f"missing zqsyn_ns, wheel {_MARKER}"), 2, [
        "PUBLISH GATE: build toolchain unavailable — FAIL CLOSED",
        "install it with: pip install -U build setuptools wheel"]),
    (g.BuildFailedError(f"`python -m build` failed (rc=7): see zqsyn_ns log {_MARKER}", returncode=7), 1, [
        "PUBLISH GATE: build failed — FAIL CLOSED",
        "build exit status: 7",
        "run the build by hand to see its output: python -m build --no-isolation"]),
    (RuntimeError(f"unexpected zqsyn-ns after 3 files {_MARKER}"), 3, [
        "PUBLISH GATE: unexpected error (RuntimeError) — FAIL CLOSED"]),
], ids=["toolchain", "build-failed", "unexpected"])
def test_a_failed_scan_prints_fixed_text_never_the_cause(exc, rc, lines, tmp_path, monkeypatch, capsys):
    _synthetic_rules(monkeypatch)
    monkeypatch.setattr(g, "run_artifact_gate", _raising(exc))
    assert g.main(["scan", "--public-dir", str(tmp_path)]) == rc
    out, err = capsys.readouterr()
    assert out == ""
    assert err == "\n".join(lines) + "\n"


def test_scan_problem_lines_are_printed_as_findings(tmp_path, monkeypatch, capsys):
    bad = g.GateResult()
    bad.problems.append("[wheel] buddhi_review/a.py:3:7: rule 12")
    bad.problems.append("[sdist] README.md: binary/undecodable file shipped (cannot scan for leaks)")
    monkeypatch.setattr(g, "run_artifact_gate", lambda *a, **k: bad)
    assert g.main(["scan", "--public-dir", str(tmp_path)]) == 1
    assert capsys.readouterr().err == (
        "PUBLISH GATE: FAIL — forbidden content in the built artifact:\n"
        "  ✗ [wheel] buddhi_review/a.py:3:7: rule 12\n"
        "  ✗ [sdist] README.md: binary/undecodable file shipped (cannot scan for leaks)\n")


def test_the_scan_success_line_names_no_artifact(tmp_path, monkeypatch, capsys):
    _synthetic_rules(monkeypatch)
    ok = g.GateResult()
    ok.wheel, ok.sdist = Path("zqsyn_ns-1.0-py3-none-any.whl"), Path("plain-1.0.tar.gz")
    monkeypatch.setattr(g, "run_artifact_gate", lambda *a, **k: ok)
    assert g.main(["scan", "--public-dir", str(tmp_path)]) == 0
    out, err = capsys.readouterr()
    assert out == "PUBLISH GATE: PASS — artifact is publish-clean\n"
    assert err == ""


def test_publish_problem_lines_name_only_withheld_paths(tmp_path, monkeypatch, capsys):
    _synthetic_rules(monkeypatch)
    staging = _fake_staging(tmp_path / "staging")
    (staging / "public" / "zqsyn_ns_leak.md").symlink_to(staging / "BACKPORT-PLAN.md")
    assert g.main(["publish", "--staging-root", str(staging), "--check"]) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err == (
        "PUBLISH GATE: FAIL — public/-only boundary violated:\n"
        f"  ✗ symlink not allowed in publish tree: {_mark('zqsyn_ns')} -> {staging}/BACKPORT-PLAN.md\n")


@pytest.mark.parametrize("extra,suffix", [([], "(published)"), (["--check"], "(dry run)")])
def test_the_publish_success_line_names_no_destination(extra, suffix, tmp_path, monkeypatch, capsys):
    _synthetic_rules(monkeypatch)
    monkeypatch.setattr(g, "publish", lambda *a, **k: g.GateResult())
    target = tmp_path / "zqsyn_ns_out"
    assert g.main(["publish", "--staging-root", str(tmp_path), "--target", str(target), *extra]) == 0
    out, err = capsys.readouterr()
    assert out == f"PUBLISH GATE: PASS — public/ boundary clean {suffix}\n"
    assert err == ""


# ── argparse: a fixed program name, and no echo of what it rejects ───────────────
_USAGE = {
    (): "usage: publish_gate.py [-h] {scan,publish} ...\n",
    ("scan",): "usage: publish_gate.py scan [-h]",
    ("publish",): "usage: publish_gate.py publish [-h]",
}


@pytest.mark.parametrize("sub", sorted(_USAGE), ids=lambda s: "-".join(s) or "main")
def test_every_help_path_uses_the_fixed_program_name(sub, monkeypatch, capsys):
    """``--help`` prints the usage line and the help from the parser: the program name
    comes from how the guard was started unless it is fixed."""
    monkeypatch.setattr(sys, "argv", ["zqsyn_ns_tool.py", *sub, "--help"])
    _synthetic_rules(monkeypatch)
    with pytest.raises(SystemExit) as exit_info:
        g.main([*sub, "--help"])
    assert exit_info.value.code == 0
    out, err = capsys.readouterr()
    assert out.startswith(_USAGE[sub]) and err == ""
    assert "zqsyn" not in out


@pytest.mark.parametrize("argv", [
    ["zqsyn_ns"],
    ["scan", "--zqsyn_ns"],
    ["publish", "--zqsyn-ns=1"],
    ["scan", "--public-dir"],
    ["publish", "--target"],
    [],
], ids=["subcommand", "scan-option", "publish-option", "missing-value", "missing-value-2", "no-command"])
def test_a_rejected_command_line_prints_fixed_text_only(argv, monkeypatch, capsys):
    """argparse prints the arguments it rejects; the guard's parser prints the usage
    line (fixed text) and one fixed sentence."""
    monkeypatch.setattr(sys, "argv", ["zqsyn_ns_tool.py", *argv])
    _synthetic_rules(monkeypatch)
    with pytest.raises(SystemExit) as exit_info:
        g.main(argv)
    assert exit_info.value.code == 2
    out, err = capsys.readouterr()
    assert out == ""
    lines = err.splitlines()
    assert lines[0].startswith("usage: publish_gate.py ")
    assert lines[-1] in ("publish_gate.py: error: invalid command line",
                         "publish_gate.py scan: error: invalid command line",
                         "publish_gate.py publish: error: invalid command line")
    assert "zqsyn" not in err


# ── Unexpected failures: class name only, exit 1, PASS only after the cleanup ────
class _TempDirThatFails:
    """Stands in for ``tempfile.TemporaryDirectory``: fails on entry or on exit."""

    def __init__(self, exc, when):
        self.exc, self.when = exc, when

    def __call__(self, *a, **k):
        if self.when == "create":
            raise self.exc
        return self

    def __enter__(self):
        return "/nonexistent-scan-dir"

    def __exit__(self, *exc_info):
        raise self.exc


_FAIL_CLOSED_OSERROR = "PUBLISH GATE: unexpected error (OSError) — FAIL CLOSED\n"


@pytest.mark.parametrize("when", ["create", "cleanup"])
def test_a_scratch_directory_failure_prints_the_class_name_only_and_exits_1(
        when, tmp_path, monkeypatch, capsys):
    _synthetic_rules(monkeypatch)
    monkeypatch.setattr(g, "run_artifact_gate", lambda *a, **k: g.GateResult())
    exc = OSError(28, f"no space left in /tmp/zqsyn_ns_scratch/work {_MARKER}")
    monkeypatch.setattr(g.tempfile, "TemporaryDirectory", _TempDirThatFails(exc, when))
    assert g.main(["scan", "--public-dir", str(tmp_path)]) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err == _FAIL_CLOSED_OSERROR


@pytest.mark.parametrize("outcome", ["clean", "findings", "build-failed"])
def test_a_cleanup_failure_prints_fail_closed_only_never_a_pass(outcome, tmp_path, monkeypatch, capsys):
    """The scratch directory is removed before anything about the scan is printed, so a
    removal that fails cannot follow a PASS line (or a findings list): FAIL CLOSED only."""
    _synthetic_rules(monkeypatch)
    if outcome == "build-failed":
        monkeypatch.setattr(g, "run_artifact_gate", _raising(g.BuildFailedError("x", returncode=1)))
    else:
        result = g.GateResult()
        if outcome == "findings":
            result.problems.append("[wheel] buddhi_review/a.py:1:1: rule 1")
        monkeypatch.setattr(g, "run_artifact_gate", lambda *a, **k: result)
    monkeypatch.setattr(g.tempfile, "TemporaryDirectory", _TempDirThatFails(OSError("busy"), "cleanup"))
    assert g.main(["scan", "--public-dir", str(tmp_path)]) == 1
    out, err = capsys.readouterr()
    assert out == "", "no PASS before the cleanup has succeeded"
    assert err == _FAIL_CLOSED_OSERROR


def test_the_scratch_directory_is_gone_before_the_pass_line_is_printed(tmp_path, monkeypatch, capsys):
    _synthetic_rules(monkeypatch)
    seen = {}
    real = g.tempfile.TemporaryDirectory

    class Recording(real):
        def cleanup(self):
            super().cleanup()
            seen["cleaned"] = True
            seen["stdout_at_cleanup"] = capsys.readouterr().out

    monkeypatch.setattr(g.tempfile, "TemporaryDirectory", Recording)
    monkeypatch.setattr(g, "run_artifact_gate", lambda *a, **k: g.GateResult())
    assert g.main(["scan", "--public-dir", str(tmp_path)]) == 0
    assert seen == {"cleaned": True, "stdout_at_cleanup": ""}
    assert capsys.readouterr().out == "PUBLISH GATE: PASS — artifact is publish-clean\n"


def test_an_exception_from_publish_prints_the_class_name_only_and_exits_1(tmp_path, monkeypatch, capsys):
    _synthetic_rules(monkeypatch)
    monkeypatch.setattr(g, "publish", _raising(OSError(f"copy failed for zqsyn_ns_notes.md {_MARKER}")))
    assert g.main(["publish", "--staging-root", str(tmp_path), "--check"]) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err == _FAIL_CLOSED_OSERROR


def test_publish_diagnostics_withhold_restricted_paths(tmp_path, monkeypatch):
    """The symlink refusal names its paths, but never a segment that matches a rule
    (here a synthetic one swapped in for the shipped rules)."""
    _synthetic_rules(monkeypatch)
    staging = _fake_staging(tmp_path / "staging")
    (staging / "public" / "zqsyn_ns_leak.md").symlink_to(staging / "BACKPORT-PLAN.md")
    result = g.publish(staging, tmp_path / "out", check=False)
    assert result.problems == [
        f"symlink not allowed in publish tree: {_mark('zqsyn_ns')} -> {staging}/BACKPORT-PLAN.md"]


def test_publish_detects_nonascii_above_public_staged(tmp_path):
    """A staged above-public file with a NON-ASCII name must still be flagged —
    git C-quotes such paths by default, which would otherwise slip the boundary."""
    repo = tmp_path / "repo"
    staging = repo / "buddhi-review-staging"
    _fake_staging(staging)
    (staging / "ROADMAP-роадмап.md").write_text("private roadmap\n")
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    subprocess.run(["git", "-C", str(repo), "add",
                    "buddhi-review-staging/ROADMAP-роадмап.md"], check=True)
    result = g.publish(staging, None, check=True)
    assert not result.ok
    assert any("ROADMAP-роадмап.md" in p and "staged for publish" in p for p in result.problems)


def test_publish_clean_when_only_public_staged(tmp_path):
    """Staging only public/ files is fine — the boundary holds."""
    repo = tmp_path / "repo"
    staging = repo / "buddhi-review-staging"
    _fake_staging(staging)
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    subprocess.run(["git", "-C", str(repo), "add",
                    "buddhi-review-staging/public/pyproject.toml"], check=True)
    assert g.publish(staging, None, check=True).ok

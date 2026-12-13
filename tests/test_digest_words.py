"""The digest helper used by defensive tests (tests/digest_words.py)."""
import hashlib
import traceback

import pytest

from digest_words import digest, entry, force_window_digest, forcing, found, found_substring, probe

_WORD = digest("zqword")
_PHRASE = digest("zq two words")
_SUB = entry("zqword")


def test_word_match_is_whole_word_and_case_insensitive():
    assert found("A ZQWORD here", [_WORD]) == [_WORD]
    assert found("zqwords zq-word", [_WORD]) == []


def test_phrase_match_ignores_extra_whitespace():
    assert found("say Zq Two Words now", [_PHRASE]) == [_PHRASE]
    assert found("zq two  words", [_PHRASE]) == [_PHRASE]
    assert found("nothing here", [_WORD, _PHRASE]) == []


def test_substring_match_catches_a_term_inside_a_longer_identifier():
    for text in ("zqword", "my_zqword_mode", "x-zqword-y", "ZQWordy", "azqwordb"):
        assert found_substring(text, [_SUB]) == [_SUB], text
    assert found_substring("zqwor d", [_SUB]) == []
    assert found_substring("", [_SUB]) == []


def test_entry_length_is_measured_after_lowercasing():
    """U+0130 lowercases to two characters; the entry's length must be the length of
    the lowercase form, or the term is never found."""
    term = "zq\u0130x"
    assert len(term.lower()) == len(term) + 1
    e = entry(term)
    assert e.startswith(f"{len(term.lower())}:")
    assert found_substring(f"a {term} b", [e]) == [e]
    assert found_substring(f"a {term.lower()} b", [e]) == [e]


def test_substring_entry_in_the_wrong_length_bucket_never_matches():
    wrong = f"{len('zqword') + 1}:{digest('zqword')}"
    assert found_substring("zqword", [wrong]) == []


def test_a_hit_is_the_entry_never_the_text():
    hits = found_substring("zqword", [_SUB])
    assert hits == [_SUB] and "zqword" not in hits[0]


def test_forcing_makes_only_inputs_of_its_length_hash_to_the_digest():
    sha = forcing(hashlib.sha256, 5, "ab" * 32)
    assert sha(b"12345").hexdigest() == "ab" * 32
    assert sha("zzzzz".encode()).hexdigest() == "ab" * 32
    assert sha(b"1234").hexdigest() == hashlib.sha256(b"1234").hexdigest()
    assert sha(b"123456").hexdigest() == hashlib.sha256(b"123456").hexdigest()
    assert sha().hexdigest() == hashlib.sha256(b"").hexdigest()


def test_probe_has_the_rules_length_and_shape():
    for mode in ("substr", "scrubbed", "word"):
        assert probe(mode, 7) == "xxxxxxx"
        assert probe(mode, 4, "_") == "____"
    for length in (3, 4, 12, 23):
        text = probe("phrase", length)
        assert len(text) == length and text.count(" ") == 1
        assert all(word and set(word) == {"x"} for word in text.split(" "))


@pytest.mark.parametrize("bad", [
    "zqsecret",                      # no length
    "zqsecret:" + "a" * 64,          # the length is text
    "5:zqsecret",                    # the digest is text
    "5:" + "A" * 64,                 # not lowercase hex
    "5:" + "a" * 63,                 # wrong digest length
    "0:" + "a" * 64,                 # no window
    "5:" + "a" * 64 + ":zqsecret",  # extra field
    "9" * 5000 + ":" + "a" * 64,     # a length too large to parse
])
def test_a_malformed_entry_is_rejected_without_echoing_it(bad):
    """The helpers take restricted text only as digests; an input that is not an entry
    must not come back in the error (not in its message, and not through a chained
    error, which pytest and a traceback would print)."""
    with pytest.raises(ValueError) as exc:
        found_substring("anything", [bad])
    assert str(exc.value) == "malformed entry: expected '<length>:<64 hex digits>'"
    assert exc.value.__cause__ is None and exc.value.__suppress_context__
    rendered = "".join(traceback.format_exception(exc.value))
    assert "zqsecret" not in rendered and "9999" not in rendered


def test_probe_rejects_a_too_short_phrase_with_a_fixed_message():
    with pytest.raises(ValueError) as exc:
        probe("phrase", 2)
    assert str(exc.value) == "a phrase needs at least 3 characters"


def test_force_window_digest_runs_the_gates_real_matcher_on_a_stand_in(monkeypatch):
    """A text with a window of the entry's length is read as the term the digest stands
    for, by the real table lookup; a text too short to hold one is not."""
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
    import publish_gate as g

    mode, length, wanted = next(
        e for e in sorted(g.RESTRICTED_ENTRIES) if e.startswith("substr:")).split(":")
    assert g.scan_strict(probe(mode, int(length))) == []
    force_window_digest(monkeypatch, g, int(length), wanted)
    assert g.scan_strict(probe(mode, int(length))) == [f"restricted term (sha256:{wanted[:12]})"]
    assert g.scan_strict(probe(mode, int(length) - 1)) == []
    monkeypatch.undo()
    assert g.scan_strict(probe(mode, int(length))) == []

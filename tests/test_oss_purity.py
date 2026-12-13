"""Fast source-surface OSS-purity guard (the no-build pre-check).

The free skill's source AND its shipped docs must describe ONLY free behavior.
This scans the package source tree (``buddhi_review/**`` — every ``*.py``,
``skills/**/*.{md,yml}`` and ``*.sh``) — PLUS the public-repo-only surface the
artifact gate never sees (``tests/**/*.py``, ``tests/**/*.md``, ``tools/**/*.py``,
the root-level ``*.md``, ``docs/**/*.md``, the hand-authored README chart
``docs/**/*.svg``, and the public CI workflows ``.github/workflows/*.{yml,yaml}``) — for:

  * restricted product / internal names and identifier names that have no
    legitimate free use, and publish-gate strings (author path, owner handle,
    internal registry). The vocabulary itself is held only as SHA-256 digests in
    ``tools/publish_gate.py``; no file in this repository spells it, and this
    guard fails if one does;
  * entitlement / licence-check LOGIC in the package code (no lease or licence
    check symbol — the free skill never checks a lease).

The rule tables and the scanners live in ``tools/publish_gate.py`` (one
definition, shared with the authoritative built-artifact gate in
``tests/test_publish_gate.py``). The legitimate Apache-2.0 kernel-seam
references the free skill ships — the *signaled* OOB source and the
*pass-through* conditioning verb — are allowlisted there.

NOTE: ``force-push`` is deliberately NOT forbidden — ``merge.py`` legitimately
documents the free squash-merge as one that "never force-pushes". The git
``--force-with-lease`` flag is likewise allowlisted out of the entitlement
``lease`` scan.
"""
import sys
from pathlib import Path

import pytest

_PKG = Path(__file__).resolve().parent.parent / "buddhi_review"
sys.path.insert(0, str(_PKG.parent / "tools"))

import publish_gate as g  # noqa: E402


def _shipped_files():
    files = list(_PKG.rglob("*.py"))
    files += list((_PKG / "skills").rglob("*.md"))
    files += list((_PKG / "skills").rglob("*.yml"))
    files += list(_PKG.rglob("*.sh"))
    return files


@pytest.mark.parametrize("path", _shipped_files(), ids=lambda p: str(p.name))
def test_no_restricted_or_private_surface(path):
    hits = g.scan_restricted(path.read_text(encoding="utf-8"))
    assert hits == [], f"{path.name}: {hits}"


def test_at_least_the_new_modules_are_scanned():
    names = {p.name for p in _shipped_files()}
    for expected in ("wizard.py", "open_pr.py", "shell_env.py", "setup_launcher.py",
                     "backends.py", "git_guardrail_hook.py", "plan_profile.py"):
        assert expected in names


# ── Public-repo-only surface: tests/, root & docs markdown, README-chart SVGs,
#    and the public CI workflow YAML ──────────────────────────────────────────────
# These files ship in the PUBLIC repo (never the wheel), so the artifact gate
# never scans them — historically a blind spot: a private-tree reference in a
# test comment, a root doc, a hand-drawn SVG's ``<text>``/``<!-- comment -->``,
# or a workflow ``name:``/``run:`` line sailed through. Scanned with the same
# restricted-name/publish scanner. The entitlement scan stays package-code-only by design:
# tests and docs legitimately say "MIT License".
_REPO = _PKG.parent
_TESTS = Path(__file__).resolve().parent

# Files that may spell the restricted vocabulary BY DESIGN. Empty: the vocabulary
# is held only as digests (tools/publish_gate.py) and the tests use synthetic
# tokens, so every file is scanned. The mechanism stays so a deliberate, reviewed
# exception can be added: entries are REPO-RELATIVE POSIX paths (not bare
# basenames), so an exemption pins to the exact file — a same-named file at
# another path is still scanned. Every entry must actually trip the scanner
# (honesty guard below): a scan-clean or renamed entry must be removed, so the
# allowlist can never quietly exempt an ordinary file.
_VOCAB_SCAFFOLDING: frozenset = frozenset()


def _collect_public_repo_files(repo_root: Path, tests_dir: Path):
    """Enumerate the public-repo-only scan surface under ``repo_root`` (parametrized
    so the self-tests can point it at a synthetic tree). Excludes the exact
    repo-relative paths in _VOCAB_SCAFFOLDING; a glob over a missing dir is empty,
    never an error."""
    candidates = list(tests_dir.rglob("*.py"))
    candidates += tests_dir.rglob("*.md")
    candidates += repo_root.glob("*.md")
    candidates += (repo_root / "docs").rglob("*.md")
    candidates += (repo_root / "docs").rglob("*.svg")
    candidates += (repo_root / ".github" / "workflows").glob("*.yml")
    candidates += (repo_root / ".github" / "workflows").glob("*.yaml")
    # The Claude Code plugin manifest + its bootstrap scripts ship in the public
    # marketplace plugin (FREE-6) but never in the wheel/sdist, so — like the
    # docs/workflows above — only this guard scans them for a restricted/private leak.
    candidates += (repo_root / ".claude-plugin").glob("*.json")
    candidates += (repo_root / "scripts").glob("*.py")
    # The publish gate itself: it must hold digests only, never the vocabulary.
    candidates += (repo_root / "tools").rglob("*.py")
    return sorted(
        p for p in candidates
        if p.relative_to(repo_root).as_posix() not in _VOCAB_SCAFFOLDING
    )


def _public_repo_files():
    return _collect_public_repo_files(_REPO, _TESTS)


@pytest.mark.parametrize("path", _public_repo_files(),
                         ids=lambda p: str(p.relative_to(_REPO)))
def test_no_restricted_or_private_surface_in_tests_and_docs(path):
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        pytest.fail(f"{path.relative_to(_REPO)}: not valid UTF-8")
    hits = g.scan_restricted(text)
    assert hits == [], f"{path.relative_to(_REPO)}: {hits}"


def test_public_repo_surface_is_actually_covered():
    """The globs must keep picking the surface up — an empty/mis-rooted glob
    would silently skip the whole widened scan."""
    files = _public_repo_files()
    names = {p.name for p in files}
    for expected in ("conftest.py", "test_wizard_ready_for_ci.py",
                     "README.md", "GETTING_STARTED.md", "ARCHITECTURE.md"):
        assert expected in names
    # The two hardening surfaces (defense-in-depth) must be picked up too.
    assert any(p.suffix == ".svg" for p in files), "docs SVG surface not scanned"
    assert any(p.parent.name == "workflows" and p.suffix in (".yml", ".yaml")
               for p in files), "public workflow YAML surface not scanned"
    # The plugin manifest + bootstrap scripts (public plugin, never the wheel).
    assert any(p.name == "plugin.json" for p in files), "plugin manifest not scanned"
    assert any(p.parent.name == "scripts" and p.suffix == ".py"
               for p in files), "plugin bootstrap scripts not scanned"
    assert "publish_gate.py" in names, "the publish gate itself is not scanned"


def _allowlist_problems(repo_root: Path, entries) -> list:
    """Honesty check for the exemption list: every entry must name an existing file
    that actually trips the scanner."""
    problems = []
    for rel in sorted(entries):
        path = repo_root / rel
        if not path.exists():
            problems.append(f"stale _VOCAB_SCAFFOLDING entry '{rel}' — the file is gone "
                            f"or renamed; remove (or update) the entry")
            continue
        if g.scan_restricted(path.read_text(encoding="utf-8")) == []:
            problems.append(f"'{rel}' is scan-clean — it no longer earns its exemption; "
                            f"remove it from _VOCAB_SCAFFOLDING so it is scanned like "
                            f"every other file")
    return problems


def test_vocab_scaffolding_allowlist_is_honest():
    assert _allowlist_problems(_REPO, _VOCAB_SCAFFOLDING) == []


def test_allowlist_honesty_check_catches_each_kind_of_bad_entry(tmp_path, monkeypatch):
    """Self-test with synthetic content: a missing file and a scan-clean file are
    reported, and a file that trips the scanner earns its exemption."""
    monkeypatch.setattr(g, "_RULES", _SYN)
    _write(tmp_path / "tests" / "clean.py", "x = 1\n")
    _write(tmp_path / "tests" / "vocab.py", "y = 'zqsyn_ns'\n")
    problems = _allowlist_problems(
        tmp_path, {"tests/missing.py", "tests/clean.py", "tests/vocab.py"})
    assert len(problems) == 2
    assert any("stale" in p and "tests/missing.py" in p for p in problems)
    assert any("scan-clean" in p and "tests/clean.py" in p for p in problems)
    assert _allowlist_problems(tmp_path, {"tests/vocab.py"}) == []


def test_no_file_is_exempt_from_the_vocabulary_scan():
    """No file needs an exemption today: the allowlist stays empty unless a
    reviewed exception is added together with its reason."""
    assert _VOCAB_SCAFFOLDING == frozenset()


# ── Self-tests for the widened enumeration + relative-path exemption ─────────────
def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# Synthetic vocabulary for the mechanism self-tests (the real one is digests only).
_SYN = g.Matcher.from_terms(substr=("zqsyn_ns", "zqsyn-feature"))


def test_svg_and_workflow_surfaces_are_scanned(tmp_path):
    """A planted forbidden word in a docs SVG and a public workflow YAML is picked
    up by the enumeration and caught by the scanner — these ship in the public
    repo but never in the wheel, so only this guard covers them."""
    svg = _write(tmp_path / "docs" / "assets" / "x.svg",
                 '<svg xmlns="http://www.w3.org/2000/svg">'
                 '<!-- zqsyn-feature --><text>chart</text></svg>')
    wf = _write(tmp_path / ".github" / "workflows" / "leak.yml",
                "name: ci\njobs:\n  t:\n    steps:\n      - run: echo zqsyn_ns\n")
    collected = _collect_public_repo_files(tmp_path, tmp_path / "tests")
    rels = {p.relative_to(tmp_path).as_posix() for p in collected}
    assert "docs/assets/x.svg" in rels, "docs SVG not enumerated"
    assert ".github/workflows/leak.yml" in rels, "workflow YAML not enumerated"
    assert g.scan_restricted(svg.read_text(encoding="utf-8"), _SYN), "SVG leak not caught"
    assert g.scan_restricted(wf.read_text(encoding="utf-8"), _SYN), "workflow leak not caught"


def test_allowlist_pins_to_relative_path_not_basename(tmp_path, monkeypatch):
    """The exemption pins to the exact repo-relative path: a file sharing an
    allowlisted BASENAME at a different path is NOT exempted (it is scanned)."""
    monkeypatch.setattr(sys.modules[__name__], "_VOCAB_SCAFFOLDING",
                        frozenset({"tests/test_example.py"}))
    tests = tmp_path / "tests"
    _write(tests / "test_example.py", "x = 1\n")             # allowlisted exact path
    _write(tests / "subdir" / "test_example.py", "x = 1\n")  # same basename, other path
    rels = {p.relative_to(tmp_path).as_posix()
            for p in _collect_public_repo_files(tmp_path, tests)}
    assert "tests/test_example.py" not in rels, "exact-path exemption must hold"
    assert "tests/subdir/test_example.py" in rels, (
        "a same-basename file at a different path must be scanned, not exempted")


# ── No entitlement / licence-check logic anywhere in the free code ─────────────────
# The free skill performs NO licence/entitlement/lease check. This guard locks that
# invariant over the package CODE surface (``*.py`` / ``*.sh``); docs legitimately
# mention "MIT License" and a provider "entitlement", so the scan never runs over them.
_CODE_FILES = [p for p in _shipped_files() if p.suffix in (".py", ".sh")]


@pytest.mark.parametrize("path", _CODE_FILES, ids=lambda p: str(p.name))
def test_no_entitlement_logic_symbols(path):
    hits = g.scan_entitlement(path.read_text(encoding="utf-8"))
    assert hits == [], f"{path.name}: {hits}"

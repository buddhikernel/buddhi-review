"""Tests for buddhi_review.instruction_sources — the instruction files a fixer
loads, read from the base branch only.

Every repository here is a real `git init` in `tmp_path` (no network). What is
pinned:
  * the repository is listed by ONE git call whose pathspecs are the fixed
    convention names, so no other path ever reaches Python;
  * repository files come from the base branch, never from the pull request's
    head or the working tree; a link is followed one hop inside the base tree;
  * `@` imports are followed up to four hops, inside the repository only, never
    from inside a code fence or inline code;
  * the user's own files (from a `home` in `tmp_path`) are read from disk with
    their own imports, while a repository file's `@~/…` import is not;
  * no base means the user's files only; a git failure is None, never a raise;
  * `locate_rule` finds the file and line a quoted rule sits on.
"""
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from buddhi_review import instruction_sources as isrc

_ALL = ("claude", "codex", "copilot", "gemini")


def _git(root, *args, input=None):
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
           "GIT_CONFIG_NOSYSTEM": "1", "HOME": str(root)}
    return subprocess.run(["git", *args], cwd=str(root), check=True,
                          capture_output=True, text=True, env=env, input=input)


def _write(root, rel, content):
    p = Path(root) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p


def _repo(parent, files, name="repo"):
    """A repository at `parent/name` whose one commit (the base) holds `files`."""
    root = Path(parent) / name
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        _write(root, rel, content)
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    return SimpleNamespace(path=root,
                           base=_git(root, "rev-parse", "HEAD").stdout.strip())


def _plumbed_repo(parent, entries, name="repo"):
    """A repository whose base commit holds exactly `entries`, written through
    git's plumbing (`{path: text}` or `{path: (mode, text-or-target-or-sha)}`),
    so names differing only in case, links and submodules exist on any file
    system."""
    root = Path(parent) / name
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    for path, spec in entries.items():
        mode, data = spec if isinstance(spec, tuple) else ("100644", spec)
        sha = data if mode == "160000" else _git(
            root, "hash-object", "-w", "--stdin", input=data).stdout.strip()
        _git(root, "update-index", "--add", "--cacheinfo", f"{mode},{sha},{path}")
    _git(root, "commit", "-qm", "base")
    return SimpleNamespace(path=root,
                           base=_git(root, "rev-parse", "HEAD").stdout.strip())


def _home(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    return home


def _labels(files, origin=None):
    return [f.label for f in files if origin is None or f.origin == origin]


def _joined(files):
    return "\n".join(f.text for f in files)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    """No setting of the machine running the suite reaches a test: the tools'
    folder overrides are removed and the managed policy file points into the
    test's own folder."""
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        monkeypatch.setenv(name, "unset")
        monkeypatch.delenv(name)
    monkeypatch.setattr(isrc, "MANAGED_CLAUDE_MD",
                        {sys.platform: str(tmp_path / "managed" / "CLAUDE.md")})


# ── Only exact convention names are listed ───────────────────────────────────
_NAMES = {
    "CLAUDE.md": "root\n",
    "a/CLAUDE.md": "a\n",
    "a/b/AGENTS.md": "ab agents\n",
    "a/b/NOTCLAUDE.md": "not claude\n",
    "a/claude.md": "lower case\n",
    ".claude/rules/x/style.md": "style\n",
    ".claude/rules/readme.txt": "readme\n",
    ".github/copilot-instructions.md": "copilot\n",
    ".github/instructions/api.instructions.md": "api instructions\n",
    ".github/instructions/api.md": "api md\n",
    "docs/MY-CLAUDE.md": "mine\n",
    "GEMINI.md": "gemini\n",
    ".claude/settings.json": "{}\n",
    "CLAUDE.md.bak": "backup\n",
    "a/b/CLAUDE.md": ("120000", "../../CLAUDE.md"),
}
_INSTRUCTION_FILES = sorted([
    ".claude/rules/x/style.md", ".github/copilot-instructions.md",
    ".github/instructions/api.instructions.md", "CLAUDE.md", "GEMINI.md",
    "a/CLAUDE.md", "a/b/AGENTS.md", "a/b/CLAUDE.md"])
_FIXED_PATHSPECS = [
    ":(glob)**/AGENTS.md", ":(glob)**/CLAUDE.md", ":(glob)**/GEMINI.md",
    ":(glob).claude/rules/**/*.md", ":(glob).github/copilot-instructions.md",
    ":(glob).github/instructions/**/*.instructions.md", ":(glob)AGENTS.md",
    ":(glob)AGENTS.override.md"]


def test_list_base_files_returns_only_convention_names(tmp_path, monkeypatch):
    """One git call lists the base tree and its pathspecs are the fixed names:
    `NOTCLAUDE.md`, `claude.md`, `MY-CLAUDE.md`, `CLAUDE.md.bak` and the other
    lookalikes are never printed by git, so they never reach Python. No known
    tool means no git call at all (an empty pathspec list lists everything)."""
    repo = _plumbed_repo(tmp_path, _NAMES)
    calls, outputs = [], []
    real = isrc.subprocess.run

    def recording(cmd, *a, **kw):
        calls.append(list(cmd))
        r = real(cmd, *a, **kw)
        outputs.append(r.stdout)
        return r

    with monkeypatch.context() as m:
        m.setattr(isrc.subprocess, "run", recording)
        listed = isrc.list_base_files(str(repo.path), repo.base, _ALL)
        assert isrc.list_base_files(str(repo.path), repo.base, ()) == []
        assert isrc.list_base_files(str(repo.path), repo.base, ("vim",)) == []

    assert [p for p, _m in listed] == _INSTRUCTION_FILES
    assert dict(listed)["a/b/CLAUDE.md"] == "120000"
    assert dict(listed)["CLAUDE.md"] == "100644"
    assert [c[1] for c in calls] == ["hash-object", "diff"], calls
    empty_tree = outputs[0].strip()
    assert calls[1] == ["git", "diff", "--raw", "-z", "--no-renames",
                        "--no-ext-diff", "--no-color", empty_tree, repo.base,
                        "--", *_FIXED_PATHSPECS]
    for name in ("NOTCLAUDE.md", "a/claude.md", "MY-CLAUDE.md", "api.md",
                 "readme.txt", "CLAUDE.md.bak", "settings.json"):
        assert all(name not in out for out in outputs), name

    claude_only = isrc.list_base_files(str(repo.path), repo.base, ("claude",))
    assert [p for p, _m in claude_only] == sorted([
        ".claude/rules/x/style.md", "CLAUDE.md", "a/CLAUDE.md",
        "a/b/AGENTS.md", "a/b/CLAUDE.md"])

    # The set reads exactly the listed files; the link resolves one hop.
    files, found, _complete = \
        isrc.check_set(str(repo.path), repo.base, _ALL, home=_home(tmp_path))
    assert found is True
    assert sorted(_labels(files, "base")) == _INSTRUCTION_FILES
    assert {f.label: f.text for f in files}["a/b/CLAUDE.md"] == "root\n"


def test_each_tool_loads_its_own_files(tmp_path):
    """Claude reads a folder's `AGENTS.md` only where that folder has no
    `CLAUDE.md`; Codex and Copilot read it either way."""
    home = _home(tmp_path)
    repo = _repo(home / "ws", {"CLAUDE.md": "CLAUDE RULE\n",
                               "AGENTS.md": "ROOT AGENTS RULE\n",
                               "pkg/AGENTS.md": "PKG AGENTS RULE\n"})
    files, _found, _complete = \
        isrc.check_set(str(repo.path), repo.base, ("claude",), home=home)
    assert _labels(files, "base") == ["CLAUDE.md", "pkg/AGENTS.md"]
    files, _found, _complete = \
        isrc.check_set(str(repo.path), repo.base, ("codex",), home=home)
    assert _labels(files, "base") == ["AGENTS.md"]


# ── The pull request's copy is never read ────────────────────────────────────
def test_check_set_reads_the_base_copy_never_the_pr_copy(tmp_path):
    """The base `CLAUDE.md` says A; the pull request's head says B and the
    working tree says C; other files exist only on the head or only in the
    working tree. The set holds A and nothing of the pull request's."""
    home = _home(tmp_path)
    repo = _repo(home / "ws", {"CLAUDE.md": "RULE A: base.\n",
                               "src/x.py": "x = 1\n"})
    _write(repo.path, "CLAUDE.md", "RULE B: head.\n")
    _write(repo.path, "pkg/CLAUDE.md", "PR-ONLY RULE\n")
    _write(repo.path, "GEMINI.md", "PR GEMINI RULE\n")
    _git(repo.path, "add", "-A")
    _git(repo.path, "commit", "-qm", "pr")
    _write(repo.path, "CLAUDE.md", "RULE C: working tree.\n")
    _write(repo.path, ".claude/rules/new.md", "UNTRACKED RULE\n")

    files, found, _complete = isrc.check_set(str(repo.path), repo.base, _ALL, home=home)
    assert found is True
    assert files == [isrc.SourceFile("CLAUDE.md", "CLAUDE.md",
                                     "RULE A: base.\n", "base")]
    for leak in ("RULE B", "RULE C", "PR-ONLY", "PR GEMINI", "UNTRACKED"):
        assert leak not in _joined(files), leak


def test_each_file_is_cut_at_the_check_cap(tmp_path, monkeypatch):
    home = _home(tmp_path)
    _write(home, ".claude/CLAUDE.md", "USER RULE\n")
    repo = _repo(home / "ws", {"CLAUDE.md": "RULE A: base.\n"})
    monkeypatch.setattr(isrc, "MAX_CHECK_FILE_CHARS", 6)
    files, _found, complete = \
        isrc.check_set(str(repo.path), repo.base, ("claude",), home=home)
    assert [f.text for f in files] == ["RULE A", "USER R"]
    assert complete is False             # a cut file is a partial search


# ── The lookup's total work and kept text are bounded ────────────────────────
def _count_blob_reads(monkeypatch):
    calls = []
    real = isrc.git_blob

    def counting(cwd, spec, cap, *a, **kw):
        calls.append((spec, cap))
        return real(cwd, spec, cap, *a, **kw)
    monkeypatch.setattr(isrc, "git_blob", counting)
    return calls


def test_the_base_read_stops_at_the_file_limit(tmp_path, monkeypatch):
    """Many convention files and imports: no more than MAX_CHECK_FILES paths
    are read, and the set says it is incomplete."""
    home = _home(tmp_path)
    entries = {f"p{n}/CLAUDE.md": f"RULE {n}\n" for n in range(6)}
    entries["CLAUDE.md"] = "ROOT\n" + "".join(f"@i{n}.md\n" for n in range(6))
    entries.update({f"i{n}.md": f"IMPORT {n}\n" for n in range(6)})
    repo = _repo(home / "ws", entries)
    files, found, complete = \
        isrc.check_set(str(repo.path), repo.base, ("claude",), home=home)
    assert found is True and complete is True
    assert len(_labels(files, "base")) == 13

    monkeypatch.setattr(isrc, "MAX_CHECK_FILES", 3)
    calls = _count_blob_reads(monkeypatch)
    files, found, complete = \
        isrc.check_set(str(repo.path), repo.base, ("claude",), home=home)
    assert found is True and complete is False
    assert _labels(files, "base") == ["CLAUDE.md", "p0/CLAUDE.md",
                                      "p1/CLAUDE.md"]
    assert len(calls) == 3               # one blob read per path read

    # Exactly at the limit nothing is left unread, so the set is complete.
    monkeypatch.setattr(isrc, "MAX_CHECK_FILES", 13)
    _files, _found, complete = \
        isrc.check_set(str(repo.path), repo.base, ("claude",), home=home)
    assert complete is True


def test_the_base_read_stops_at_the_total_text_limit(tmp_path, monkeypatch):
    """The text kept across the set never passes MAX_CHECK_TOTAL_CHARS: the
    file that reaches it is cut, every later one is left unread, and no read
    asks git for more than the room left."""
    home = _home(tmp_path)
    repo = _repo(home / "ws", {"a/CLAUDE.md": "AAAAAAAA\n",
                               "b/CLAUDE.md": "BBBBBBBB\n",
                               "c/CLAUDE.md": "CCCCCCCC\n"})
    monkeypatch.setattr(isrc, "MAX_CHECK_TOTAL_CHARS", 12)
    calls = _count_blob_reads(monkeypatch)
    files, found, complete = \
        isrc.check_set(str(repo.path), repo.base, ("claude",), home=home)
    assert found is True and complete is False
    assert [(f.label, f.text) for f in files if f.origin == "base"] == [
        ("a/CLAUDE.md", "AAAAAAAA\n"), ("b/CLAUDE.md", "BBB")]
    assert sum(len(f.text) for f in files if f.origin == "base") == 12
    assert [cap for _spec, cap in calls] == [13, 4]


def test_disk_false_reads_only_the_base(tmp_path):
    home = _home(tmp_path)
    _write(home, ".claude/CLAUDE.md", "USER RULE\n")
    repo = _repo(home / "ws", {"CLAUDE.md": "REPO RULE\n"})
    files, found, complete = isrc.check_set(
        str(repo.path), repo.base, ("claude",), home=home, disk=False)
    assert (found, complete) == (True, True)
    assert _labels(files) == ["CLAUDE.md"]
    files, found, complete = isrc.check_set(
        str(repo.path), None, ("claude",), home=home, disk=False)
    assert (files, found, complete) == ([], False, False)


def test_a_failed_blob_read_marks_the_search_incomplete(tmp_path, monkeypatch):
    """A blob read that fails (a timed-out ``git show`` in a partial clone)
    leaves the file unchecked, so the set is incomplete; a path the base
    branch does not hold is checked, and the set stays complete."""
    home = _home(tmp_path)
    repo = _repo(home / "ws", {"CLAUDE.md": "ROOT\n@absent.md\n"})
    files, found, complete = \
        isrc.check_set(str(repo.path), repo.base, ("claude",), home=home)
    assert found is True and complete is True    # absent import: still checked
    assert _labels(files, "base") == ["CLAUDE.md"]

    monkeypatch.setattr(isrc, "git_blob", lambda *a, **kw: (None, ""))
    files, found, complete = \
        isrc.check_set(str(repo.path), repo.base, ("claude",), home=home)
    assert found is True and complete is False   # the read failed: unchecked
    assert _labels(files, "base") == []

    reader = isrc.base_blob_reader(str(repo.path), repo.base, 100)
    assert reader("CLAUDE.md") is None and reader.failed is True
    monkeypatch.undo()
    assert reader("absent.md") is None and reader.failed is False


# ── Links: one hop inside the base tree, nothing else ────────────────────────
def test_base_blob_reader_link_rules(tmp_path):
    (tmp_path / "outside.md").write_text("OUTSIDE\n", encoding="utf-8")
    repo = _plumbed_repo(tmp_path, {
        "REAL.md": "REAL TEXT\n",
        "run.md": ("100755", "EXECUTABLE TEXT\n"),
        "one.md": ("120000", "REAL.md"),
        "sub/up.md": ("120000", "../REAL.md"),
        "chain.md": ("120000", "one.md"),
        "escape.md": ("120000", "../outside.md"),
        "dirlink.md": ("120000", "docs"),
        "docs/inner.md": "INNER\n",
        "mod": ("160000", "1" * 40),
        "modlink.md": ("120000", "mod"),
    })
    reader = isrc.base_blob_reader(str(repo.path), repo.base, 100)
    assert reader("REAL.md") == "REAL TEXT\n"
    assert reader("run.md") == "EXECUTABLE TEXT\n"
    assert reader("one.md") == "REAL TEXT\n"          # one hop
    assert reader("sub/up.md") == "REAL TEXT\n"       # one hop, still inside
    for rel in ("chain.md", "escape.md", "dirlink.md", "docs", "mod",
                "modlink.md", "absent.md", "../REAL.md", "/REAL.md", ""):
        assert reader(rel) is None, rel
    assert isrc.base_blob_reader(str(repo.path), None, 100)("REAL.md") is None
    # The cap is applied at the pipe.
    assert isrc.base_blob_reader(str(repo.path), repo.base, 4)("REAL.md") == "REAL"


# ── Imports: four hops, inside the repository, never from code ───────────────
def test_imports_follow_four_hops_inside_the_repo_only(tmp_path):
    home = _home(tmp_path)
    root = home / "ws" / "repo"
    (tmp_path / "outside.md").write_text("OUTSIDE RULE\n", encoding="utf-8")
    repo = _repo(home / "ws", {
        "CLAUDE.md": "\n".join([
            "ROOT RULE",
            "@docs/h1.md",
            "```",
            "@docs/fenced.md",
            "```",
            "~~~",
            "@docs/tilde.md",
            "~~~",
            "Use `@docs/inline.md` to import a file.",
            "@../outside.md",
            f"@{tmp_path}/outside.md",
            "@docs/config.json",
            "Mail ops@docs/h5.md for access.",
        ]) + "\n",
        "docs/h1.md": "HOP1 RULE\n@h2.md\n",
        "docs/h2.md": f"HOP2 RULE, see @{root}/docs/h3.md.\n",
        "docs/h3.md": "HOP3 RULE\n@sub/h4.md\n@../CLAUDE.md\n",
        "docs/sub/h4.md": "HOP4 RULE\n@../h5.md\n",
        "docs/h5.md": "HOP5 RULE\n",
        "docs/fenced.md": "FENCED RULE\n",
        "docs/tilde.md": "TILDE FENCED RULE\n",
        "docs/inline.md": "INLINE RULE\n",
        "docs/config.json": "{}\n",
    })
    _write(repo.path, "docs/h2.md", "HOP2 WORKING TREE\n")    # never read

    files, _found, _complete = \
        isrc.check_set(str(repo.path), repo.base, ("claude",), home=home)
    assert _labels(files, "base") == ["CLAUDE.md", "docs/h1.md", "docs/h2.md",
                                      "docs/h3.md", "docs/sub/h4.md"]
    text = _joined(files)
    assert "HOP4 RULE" in text and "HOP2 RULE" in text
    for absent in ("HOP5", "FENCED", "TILDE", "INLINE", "OUTSIDE", "WORKING TREE"):
        assert absent not in text, absent


def test_user_files_and_their_imports_are_read_from_home(tmp_path):
    """The user's `~/.claude/CLAUDE.md` and `~/.claude/rules/**/*.md` are read
    from disk, with the user file's own imports (relative, or `@~/…`) followed
    up to four hops; an absolute one is not. A base file's `@~/…` import is not
    followed: Claude asks before loading one, and a fixer has nobody to ask."""
    home = _home(tmp_path)
    _write(home, ".claude/CLAUDE.md",
           f"USER RULE\n@team.md\n@~/.claude/extra.md\n@u1.md\n@{home}/abs.md\n")
    _write(home, ".claude/rules/deep/style.md", "USER STYLE RULE\n")
    _write(home, ".claude/team.md", "TEAM RULE\n")
    _write(home, ".claude/extra.md", "EXTRA RULE\n")
    for n in range(1, 5):
        _write(home, f".claude/u{n}.md", f"U{n} RULE\n@u{n + 1}.md\n")
    _write(home, ".claude/u5.md", "U5 RULE\n")
    _write(home, ".claude/private.md", "PRIVATE RULE\n")
    _write(home, "abs.md", "ABSOLUTE RULE\n")
    repo = _repo(home / "ws", {"CLAUDE.md": "REPO RULE\n@~/.claude/private.md\n"})

    files, _found, _complete = \
        isrc.check_set(str(repo.path), repo.base, ("claude",), home=home)
    assert _labels(files, "disk") == [
        "~/.claude/CLAUDE.md", "~/.claude/team.md", "~/.claude/extra.md",
        "~/.claude/u1.md", "~/.claude/u2.md", "~/.claude/u3.md",
        "~/.claude/u4.md", "~/.claude/rules/deep/style.md"]
    text = _joined(files)
    for absent in ("U5 RULE", "PRIVATE RULE", "ABSOLUTE RULE"):
        assert absent not in text, absent
    assert _labels(files, "base") == ["CLAUDE.md"]


def test_a_folder_above_the_checkout_is_read_but_never_a_checkout(tmp_path):
    """A plain workspace folder above the main checkout contributes its
    `CLAUDE.md`; a user file that links into the checkout is never read."""
    home = _home(tmp_path)
    _write(home, "ws/CLAUDE.md", "WORKSPACE RULE\n")
    repo = _repo(home / "ws", {"CLAUDE.md": "REPO RULE\n"})
    _write(repo.path, "inside.md", "CHECKOUT FILE\n")
    (home / ".claude").mkdir()
    os.symlink(repo.path / "inside.md", home / ".claude" / "CLAUDE.md")

    files, _found, _complete = \
        isrc.check_set(str(repo.path), repo.base, ("claude",), home=home)
    assert "~/ws/CLAUDE.md" in _labels(files, "disk")
    assert "WORKSPACE RULE" in _joined(files)
    assert "CHECKOUT FILE" not in _joined(files)


# ── No base: only the user's files ───────────────────────────────────────────
def test_no_base_reads_only_disk_files(tmp_path):
    home = _home(tmp_path)
    _write(home, ".claude/CLAUDE.md", "USER RULE\n")
    repo = _repo(home / "ws", {"CLAUDE.md": "REPO RULE\n"})
    leak = tmp_path / "leak"
    for ref in (None, "", "no-such-ref", "-p", f"--output={leak}"):
        files, found, _complete = isrc.check_set(str(repo.path), ref, _ALL, home=home)
        assert found is False, ref
        assert _labels(files) == ["~/.claude/CLAUDE.md"], ref
        assert "REPO RULE" not in _joined(files)
        # A ref spelled like an option never reaches git as one.
        assert isrc.list_base_files(str(repo.path), ref, _ALL) is None, ref
    assert not leak.exists()


# ── Locating a rule ──────────────────────────────────────────────────────────
def test_locate_rule():
    files = [
        isrc.SourceFile("CLAUDE.md", "CLAUDE.md",
                        "# Rules\n\n  Always   ask\tme  first.\nShip it today.\n",
                        "base"),
        isrc.SourceFile("~/.claude/CLAUDE.md", "/h/.claude/CLAUDE.md",
                        "Be brief.\nShip it today.\nNever push to main.\n", "disk"),
    ]
    assert isrc.locate_rule("Always ask me first.", files) == ("CLAUDE.md", 3)
    assert isrc.locate_rule("  Always\n ask   me ", files) == ("CLAUDE.md", 3)
    assert isrc.locate_rule("Never push to main", files) == \
        ("~/.claude/CLAUDE.md", 3)
    assert isrc.locate_rule("Ship it today.", files) == ("CLAUDE.md", 4)  # first wins
    assert isrc.locate_rule("Never push to main", files[:1]) is None
    assert isrc.locate_rule("Delete everything now.", files) is None
    assert isrc.locate_rule("   ", files) is None
    assert isrc.locate_rule("Always ask me first.", []) is None


def test_locate_rule_needs_a_distinctive_quote():
    """A vague quote fits unrelated lines, so it is never a located rule."""
    files = [isrc.SourceFile("CLAUDE.md", "CLAUDE.md",
                             "Be brief.\nNever push to main.\nAlways ask me first.\n",
                             "base")]
    for vague in ("Never", "push", "e", "ask me"):          # fewer than three words
        assert isrc.locate_rule(vague, files) is None, vague
    for partial in ("ver push to ma", "ays ask me fir",     # never part of a word
                    "ver push to main", "Never push to mai"):
        assert isrc.locate_rule(partial, files) is None, partial
    assert isrc.locate_rule("Never push to", files) == ("CLAUDE.md", 2)
    assert isrc.locate_rule("Always ask me first.", files) == ("CLAUDE.md", 3)


def test_locate_rule_matches_a_soft_wrapped_rule():
    """A rule wrapped across lines is found at its first line; a blank line,
    a list item or a heading is never joined to the line above it."""
    text = ("# Rules\n"
            "Intro line.\n"
            "Always ask me\n"
            "  first before\tediting any file.\n"
            "\n"
            "Never push\n"
            "\n"
            "to main today.\n"
            "- Keep the tests\n"
            "  green at all times.\n"
            "- Ship\n"
            "- it today now.\n"
            "## Ship it\n"
            "today without fail.\n")
    files = [isrc.SourceFile("CLAUDE.md", "CLAUDE.md", text, "base")]
    assert isrc.locate_rule("Always ask me first before editing any file.",
                            files) == ("CLAUDE.md", 3)
    assert isrc.locate_rule("first before editing any", files) == ("CLAUDE.md", 4)
    assert isrc.locate_rule("Intro line. Always ask", files) == ("CLAUDE.md", 2)
    assert isrc.locate_rule("Keep the tests green at all times",
                            files) == ("CLAUDE.md", 9)
    for apart in ("Never push to main", "Rules Intro line", "Ship it today now",
                  "green at all times. - Ship", "Ship it today without"):
        assert isrc.locate_rule(apart, files) is None, apart


def test_sources_fingerprint_is_stable_and_content_sensitive():
    a = [isrc.SourceFile("CLAUDE.md", "CLAUDE.md", "one\n", "base")]
    b = [isrc.SourceFile("CLAUDE.md", "CLAUDE.md", "two\n", "base")]
    c = [isrc.SourceFile("AGENTS.md", "AGENTS.md", "one\n", "base")]
    assert isrc.sources_fingerprint(a) == isrc.sources_fingerprint(list(a))
    assert len(isrc.sources_fingerprint(a)) == 16
    assert len({isrc.sources_fingerprint(x) for x in (a, b, c, [])}) == 4


# ── A git failure or timeout is None, never a raise ──────────────────────────
def test_git_failure_is_none(tmp_path, monkeypatch):
    missing = str(tmp_path / "nowhere")
    assert isrc.git_out(missing, ["status"]) == (None, "")
    assert isrc.git_blob(missing, "HEAD:CLAUDE.md", 10) == (None, "")
    assert isrc.check_set(missing, "HEAD", _ALL, home=tmp_path) == ([], False, False)

    repo = _repo(tmp_path, {"CLAUDE.md": "RULE\n"})
    assert isrc.list_base_files(str(repo.path), "no-such-ref", _ALL) is None
    assert isrc.list_base_files(str(repo.path), None, _ALL) is None
    assert isrc.base_blob_reader(str(repo.path), "no-such-ref", 10)(
        "CLAUDE.md") is None

    def timeout(cmd, *a, **kw):
        raise subprocess.TimeoutExpired(cmd, 1)

    with monkeypatch.context() as m:
        m.setattr(isrc.subprocess, "run", timeout)
        m.setattr(isrc.subprocess, "Popen", timeout)
        assert isrc.git_out(str(repo.path), ["status"]) == (None, "")
        assert isrc.git_blob(str(repo.path), f"{repo.base}:CLAUDE.md", 10) \
            == (None, "")
        assert isrc.base_blob_reader(str(repo.path), repo.base, 10)(
            "CLAUDE.md") is None
        assert isrc.list_base_files(str(repo.path), repo.base, _ALL) is None
        assert isrc.check_set(str(repo.path), repo.base, _ALL,
                              home=tmp_path) == ([], False, False)


# ── git_blob's timeout covers the pipe read; the cap still stops the read ────
def _fake_git(monkeypatch, script):
    """Run `script` under Python in place of ``git show``; return the spawned
    processes so a test can check they were killed and reaped."""
    real = subprocess.Popen
    spawned = []

    def fake(cmd, *a, **kw):
        p = real([sys.executable, "-c", script], *a, **kw)
        spawned.append(p)
        return p

    monkeypatch.setattr(isrc.subprocess, "Popen", fake)
    return spawned


def test_git_blob_read_deadline_kills_a_stalled_git(tmp_path, monkeypatch):
    import time
    spawned = _fake_git(monkeypatch, (
        "import sys, time; sys.stdout.write('partial'); sys.stdout.flush();"
        " time.sleep(30)"))
    start = time.monotonic()
    assert isrc.git_blob(str(tmp_path), "HEAD:CLAUDE.md", 1000,
                         timeout=0.3) == (None, "")
    assert time.monotonic() - start < 5
    assert len(spawned) == 1 and spawned[0].poll() is not None


def test_git_blob_cap_stops_an_endless_stream_as_success(tmp_path, monkeypatch):
    spawned = _fake_git(monkeypatch, (
        "import sys\nwhile True:\n    sys.stdout.write('a' * 4096)"))
    rc, text = isrc.git_blob(str(tmp_path), "HEAD:CLAUDE.md", 10, timeout=5)
    assert (rc, text) == (0, "a" * 10)
    assert spawned[0].poll() is not None


def test_git_blob_cap_and_full_read_on_a_real_repo(tmp_path):
    repo = _repo(tmp_path, {"CLAUDE.md": "RULE ONE\nRULE TWO\n"})
    spec = f"{repo.base}:CLAUDE.md"
    assert isrc.git_blob(str(repo.path), spec, 4) == (0, "RULE")
    assert isrc.git_blob(str(repo.path), spec, 1000) == (0, "RULE ONE\nRULE TWO\n")

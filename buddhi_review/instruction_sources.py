"""Read the instruction files a fixer loads, from the base branch only.

A pull request can add or edit an instruction file (``CLAUDE.md``,
``AGENTS.md``, ``.claude/rules/…``), so a repository file is never read from a
working tree or from the pull request's head: it is read from the base
branch's object store (:func:`base_blob_reader`). Files outside the repository
(the user's own ``~/.claude/CLAUDE.md`` and rules, the folders above the main
checkout) are read from disk, and no disk read or folder listing may land
inside any checkout of the repository under review, because a checkout can
hold the pull request's copy.

The only listing of the repository is one git call whose pathspecs are fixed
convention names (:func:`list_base_files`). Every other repository file read
is a path an instruction file spells out in an ``@`` import. Nothing here
compares files with each other, and nothing here prints, stores or runs
anything.

Standard library only; it imports nothing from this package.
"""
from __future__ import annotations

import bisect
import hashlib
import os
import posixpath
import re
import stat
import subprocess
import sys
import threading
import time
from typing import Callable, NamedTuple, Optional

# The most folders above the main checkout that are read. Past a few levels a
# folder is shared ground (a home folder, a volume root), not a workspace.
MAX_ANCESTOR_DEPTH = 6

# Each file of the set is cut at this many characters; it bounds memory against
# a pathological file and is far above any real instruction file.
MAX_CHECK_FILE_CHARS = 1_000_000

# How many `@` import hops are followed: Claude's own documented limit.
MAX_IMPORT_HOPS = 4

# The most repository files one check reads from the base branch (each read is
# up to two git calls), and the most characters of their text it keeps in all.
# A base branch with hundreds of convention files or imports stops here instead
# of stalling the loop or holding hundreds of megabytes; the check then reports
# itself incomplete, so a quote it did not find is never called absent.
MAX_CHECK_FILES = 100
MAX_CHECK_TOTAL_CHARS = 4_000_000

# A quote with fewer words than this ("never", "ask first") fits too many
# unrelated lines to count as a located rule.
_LOCATE_MIN_WORDS = 3

# A line that starts a new Markdown block (a list item, a heading or a code
# fence) is never joined to the line above it when a rule is located, and a
# heading or fence line is never joined to the line below it either.
_LOCATE_BLOCK_START_RE = re.compile(r"(?:[-*+]|\d+[.)])\s|#{1,6}(?:\s|$)|```|~~~")
_LOCATE_BLOCK_ALONE_RE = re.compile(r"#{1,6}(?:\s|$)|```|~~~")


# ── git, best-effort ─────────────────────────────────────────────────────────
def git_out(cwd, args, timeout=15, *, env=None, raw=False):
    """``(returncode, stdout)`` of ``git <args>`` run in `cwd`.

    Never raises: any failure (git missing, a timeout, an undecodable byte) is
    ``(None, "")`` (``(None, b"")`` with `raw`). Text is decoded as UTF-8 with
    replacement, so a non-UTF-8 instruction file cannot break the read. `env`
    replaces the inherited environment; `raw` returns stdout as bytes."""
    kw = {} if env is None else {"env": env}
    if not raw:
        kw.update(text=True, errors="replace")
    try:
        r = subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                           timeout=timeout, stdin=subprocess.DEVNULL, **kw)
    except Exception:
        return None, (b"" if raw else "")
    return r.returncode, r.stdout


def git_blob(cwd, spec, cap, timeout=15, *, env=None):
    """``(returncode, text)`` of ``git show <spec>``, reading at most `cap`
    characters. The rest of a larger object is never buffered: reaching the
    cap stops the read and counts as success (rc 0). Never raises; any failure
    is ``(None, "")``. `env` as in :func:`git_out`.

    `timeout` bounds the whole call, the pipe read included: a ``git show``
    that stalls with stdout open (a partial clone lazily fetching the blob)
    would otherwise block ``read`` forever. The read runs on a daemon thread
    joined against the deadline, the same pattern as the release and update
    checks; on expiry the process is killed and reaped and the call is a
    failure."""
    p = None
    kw = {} if env is None else {"env": env}
    deadline = time.monotonic() + timeout
    try:
        p = subprocess.Popen(["git", "show", spec], cwd=cwd,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             stdin=subprocess.DEVNULL,
                             encoding="utf-8", errors="replace", **kw)
        got: list = []
        stdout = p.stdout

        def _read():
            try:
                with stdout as out:
                    got.append(out.read(cap))
            except Exception:
                pass

        reader = threading.Thread(target=_read, name="buddhi-git-blob-read",
                                  daemon=True)
        reader.start()
        reader.join(max(0.0, deadline - time.monotonic()))
        if reader.is_alive() or not got:
            raise subprocess.TimeoutExpired(["git", "show", spec], timeout)
        text = got[0]
        if len(text) >= cap:
            p.kill()
            try:
                p.wait(timeout=timeout)
            except Exception:
                pass
            return 0, text
        return p.wait(timeout=max(0.0, deadline - time.monotonic())), text
    except Exception:
        if p is not None:
            try:
                p.kill()
                p.wait(timeout=timeout)
            except Exception:
                pass
        return None, ""


# ── The base-branch reader ───────────────────────────────────────────────────
def base_blob_reader(cwd, base_ref, cap, *,
                     env=None) -> Callable[[str], Optional[str]]:
    """A function mapping a repository-relative POSIX path to its text on the
    base branch (at most `cap` characters), or None.

    Only a regular file (mode ``100644`` or ``100755``) is text. A symbolic
    link (mode ``120000``) is followed one hop inside the base tree, to a
    regular file; a chain of links, a target outside the repository, a folder
    or a submodule is None. An unsafe path (absolute, or climbing with ``..``)
    and a missing `base_ref` are None, so a caller never falls back to a disk
    read. `env` as in :func:`git_out`.

    After each call the reader's ``failed`` attribute says whether a git call
    failed (a timeout, a partial clone that could not fetch the blob, git
    missing), so a caller can tell a read that failed from a path the base
    branch does not hold: both return None, but only the first leaves the file
    unchecked."""

    def _blob(rel):
        rc, out = git_blob(cwd, f"{base_ref}:{rel}", cap, env=env)
        if rc != 0:
            reader.failed = True
        return out if rc == 0 else None

    def _mode(rel):
        rc, out = git_out(cwd, ["ls-tree", base_ref, "--", rel], env=env)
        if rc != 0:
            reader.failed = True             # absent is rc 0 with no output
        return out.split()[0] if rc == 0 and out.split() else None

    def _safe(rel):
        return bool(rel) and not rel.startswith("/") and ".." not in rel.split("/")

    # A whitelist, not a blacklist: `git show <ref>:<folder>` succeeds and
    # prints a tree listing, which must never read as instructions.
    regular = ("100644", "100755")

    def reader(rel):
        reader.failed = False
        if not (base_ref and cwd and _safe(rel)):
            return None
        mode = _mode(rel)
        if mode in regular:
            return _blob(rel)
        if mode != "120000":
            return None                      # absent, a folder or a submodule
        target = (_blob(rel) or "").strip()  # a link's blob is its target
        if not target:
            return None
        joined = posixpath.normpath(
            posixpath.join(posixpath.dirname(rel), target))
        if not _safe(joined) or _mode(joined) not in regular:
            return None                      # an escape, a chain or a folder
        return _blob(joined)

    reader.failed = False
    return reader


def ancestor_filter(cwd, *, env=None):
    """A predicate saying whether a folder above `cwd` may be read from disk:
    False for a folder inside any git work tree (it may be a checkout holding a
    pull request's copy), True for a plain, unversioned folder. `env` as in
    :func:`git_out`."""
    def trusted(d):
        rc, out = git_out(
            d, ["rev-parse", "--is-inside-work-tree"], timeout=5, env=env)
        return not (rc == 0 and out.strip() == "true")
    return trusted


# ── What each tool loads ─────────────────────────────────────────────────────
# "repo" entries are git `:(glob)` patterns matched against the base branch:
# `**/` is any number of leading folders (none included) and `*` stays inside
# one path segment. "repo_unless" says a file of that name is loaded only where
# its own folder holds none of the listed paths. "user_dir" is the environment
# variable that moves the tool's own folder (None when there is none) and its
# default under the home folder; "user" and "user_unless" work the same way
# inside that folder. Only Claude follows `@` imports ("imports"), reads the
# folders above the main checkout ("ancestors"), a `CLAUDE.local.md` at the
# main checkout's root ("local") and the managed policy file
# (`MANAGED_CLAUDE_MD`). This package's fixer is Claude.
LOAD_SETS = {
    "claude": {
        "repo": ("**/CLAUDE.md", ".claude/rules/**/*.md", "**/AGENTS.md"),
        "repo_unless": {"AGENTS.md": ("CLAUDE.md", ".claude/CLAUDE.md")},
        "user_dir": ("CLAUDE_CONFIG_DIR", ".claude"),
        "user": ("CLAUDE.md", "rules/**/*.md"),
        "user_unless": {},
        "imports": True,
        "ancestors": ("CLAUDE.md", "CLAUDE.local.md"),
        "local": "CLAUDE.local.md",
    },
    "codex": {
        "repo": ("AGENTS.override.md", "AGENTS.md"),
        "repo_unless": {"AGENTS.md": ("AGENTS.override.md",)},
        "user_dir": ("CODEX_HOME", ".codex"),
        "user": ("AGENTS.override.md", "AGENTS.md"),
        "user_unless": {"AGENTS.md": ("AGENTS.override.md",)},
    },
    "copilot": {
        "repo": (".github/copilot-instructions.md",
                 ".github/instructions/**/*.instructions.md",
                 "**/AGENTS.md", "**/CLAUDE.md", "**/GEMINI.md"),
        "repo_unless": {},
        "user_dir": (None, ".copilot"),
        "user": ("copilot-instructions.md",
                 "instructions/**/*.instructions.md"),
        "user_unless": {},
    },
    "gemini": {
        "repo": ("**/GEMINI.md",),
        "repo_unless": {},
        "user_dir": (None, ".gemini"),
        "user": ("GEMINI.md",),
        "user_unless": {},
    },
}

# Claude's managed policy file, by platform; read when present.
MANAGED_CLAUDE_MD = {
    "darwin": "/Library/Application Support/ClaudeCode/CLAUDE.md",
    "linux": "/etc/claude-code/CLAUDE.md",
}


class SourceFile(NamedTuple):
    """One instruction file of the set. `label` is the path shown to a person
    (``CLAUDE.md``, ``~/.claude/CLAUDE.md``), `path` the repository path
    (origin ``"base"``) or the absolute path read (origin ``"disk"``), `text`
    its content cut at :data:`MAX_CHECK_FILE_CHARS`."""
    label: str
    path: str
    text: str
    origin: str


def sources_fingerprint(sources):
    """A short, stable digest of a set of :class:`SourceFile`: each file's
    label and text, in order, so two reads of the same set compare equal
    without keeping the text."""
    h = hashlib.sha256()
    for s in sources:
        h.update(s.label.encode("utf-8"))
        h.update(b"\0")
        h.update(s.text.encode("utf-8"))
        h.update(b"\0")
    return h.hexdigest()[:16]


def _glob_regex(pattern):
    """A `LOAD_SETS` pattern as a regular expression with git's `:(glob)`
    meaning (`**/` any leading folders, `*` within one segment). It only says
    which tool loads a path git has already matched, or which file under a
    tool's own folder matches."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out))


def _known(tools):
    return tuple(t for t in dict.fromkeys(tools or ()) if t in LOAD_SETS)


def _git_env():
    """The inherited environment without any ``GIT_*`` variable. Those choose
    which repository, index, object store or configuration git reads, or how
    a pathspec matches; an inherited one must not change what is listed or
    read."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _pathspecs(tools):
    """The fixed exact-name pathspecs for `tools`, sorted, without repeats."""
    return sorted({f":(glob){p}" for t in _known(tools)
                   for p in LOAD_SETS[t]["repo"]})


def list_base_files(cwd, base_ref, tools):
    """Every base-branch path named by one of `tools`' conventions, as
    ``[(path, mode), …]`` in path order, or None when git cannot list it.

    One git call: ``git diff --raw --no-renames <empty tree> <base_ref> --
    <pathspecs>``, the pathspecs being the fixed names in :data:`LOAD_SETS`, so
    no path outside those names is ever seen here. (``git ls-tree`` refuses
    glob pathspecs; a diff against the empty tree accepts them.) No known tool
    means no pathspec and no git call at all, since an empty pathspec list
    would list everything. A `base_ref` spelled like an option is refused."""
    specs = _pathspecs(tools)
    if not specs:
        return []
    if not (cwd and base_ref) or str(base_ref).startswith("-"):
        return None
    env = _git_env()
    rc, empty = git_out(cwd, ["hash-object", "-t", "tree", os.devnull], env=env)
    empty = empty.strip()
    if rc != 0 or not empty:
        return None
    rc, out = git_out(cwd, ["diff", "--raw", "-z", "--no-renames",
                            "--no-ext-diff", "--no-color", empty, base_ref,
                            "--", *specs], env=env)
    if rc != 0:
        return None
    # With -z each entry is ":<old mode> <new mode> <old id> <new id> <status>",
    # a NUL, the path, a NUL.
    fields = out.split("\0")
    found = []
    for i in range(0, len(fields) - 1, 2):
        meta = fields[i].lstrip(":").split()
        if len(meta) >= 2 and fields[i + 1]:
            found.append((fields[i + 1], meta[1]))
    return sorted(found)


def _repo_choice(listed, tools):
    """The listed paths `tools` load, as ``[(path, claude_loads), …]`` in path
    order; `claude_loads` says whether Claude (the one tool that follows `@`
    imports) reads that file."""
    present = {p for p, _m in listed}
    loaders = {}
    for tool in _known(tools):
        spec = LOAD_SETS[tool]
        patterns = [_glob_regex(p) for p in spec["repo"]]
        for path, _mode in listed:
            if not any(rx.fullmatch(path) for rx in patterns):
                continue
            folder, name = posixpath.split(path)
            unless = spec["repo_unless"].get(name, ())
            if any(posixpath.join(folder, u) in present for u in unless):
                continue
            loaders.setdefault(path, set()).add(tool)
    return [(p, "claude" in loaders[p]) for p, _m in listed if p in loaders]


# ── `@` imports ──────────────────────────────────────────────────────────────
# A fence line: up to three spaces, then a run of three or more backticks or
# tildes, then an optional info string.
_MD_FENCE_RE = re.compile(r"^ {0,3}(?P<mark>`{3,}|~{3,})(?P<info>.*)$")

# A fence opened right after a list marker (``- ```), which CommonMark also
# reads as an opener. Only ever checked while no fence is open: a closing fence
# never carries a list marker.
_MD_LIST_FENCE_OPEN_RE = re.compile(
    r"^ {0,3}(?:(?:[-+*]|\d{1,9}[.)])[ \t]+)+(?P<mark>`{3,}|~{3,})(?P<info>.*)$")

# `@path` the way Claude reads an import: not glued to a word (an e-mail
# address is not one), ending at the first unescaped space, `\ ` for a space.
_IMPORT_REF_RE = re.compile(r"(?<![\w@`])@((?:\\ |[^\s`])+)")
_MD_PATH_RE = re.compile(r"\.(?i:md|markdown)$")
_BACKTICK_RUN_RE = re.compile(r"`+")
# Lines that start a block of their own, so an inline code span cannot run
# across them: an ATX heading or a list item. A thematic break or a setext
# underline ends the block before it and holds no text.
_MD_HEADING_RE = re.compile(r"^ {0,3}#{1,6}(?:[ \t]|$)")
_MD_ITEM_RE = re.compile(r"^ {0,3}(?:[-+*]|\d{1,9}[.)])(?:[ \t]|$)")
_MD_BREAK_RE = re.compile(
    r"^ {0,3}(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,}|=+[ \t]*)$")


def _md_lines(text):
    """Each line of `text` as ``(line, in_code)``: True for a fence line and
    every line inside a fenced code block. A closer uses the opener's
    character, a run at least as long, and no info string."""
    fence = None
    for line in text.split("\n"):
        f = _MD_FENCE_RE.match(line)
        if f is None and fence is None:
            f = _MD_LIST_FENCE_OPEN_RE.match(line)
        if f is not None:
            mark = f.group("mark")
            if fence is None:
                fence = mark[0], len(mark)
                yield line, True
                continue
            char, run = fence
            if mark[0] == char and len(mark) >= run and not f.group("info").strip():
                fence = None
            yield line, True
            continue
        yield line, fence is not None


def _md_blocks(text):
    """`text` outside fenced code, as the runs of lines an inline code span may
    cross: a paragraph, a list item with its continuation lines, a heading on
    its own. A blank line, a fence, a heading, a new list item, a thematic
    break or a setext underline ends a run."""
    block = []
    for line, code in _md_lines(text):
        heading = not code and _MD_HEADING_RE.match(line)
        empty = code or not line.strip() or _MD_BREAK_RE.match(line)
        if empty or heading or _MD_ITEM_RE.match(line):
            if block:
                yield "\n".join(block)
            block = []
            if heading:
                yield line
            if empty or heading:
                continue
        block.append(line)
    if block:
        yield "\n".join(block)


def _without_code_spans(block):
    """`block` with each inline code span replaced by a space, as CommonMark
    reads one: a run of N backticks opens a span the next run of exactly N
    backticks closes, across line ends; an unpaired run is plain text. Outside
    a span an odd number of backslashes before a run escapes its first
    backtick; inside a span a backslash is plain text."""
    runs = [m.span() for m in _BACKTICK_RUN_RE.finditer(block)]
    by_width = {}
    for i, (start, end) in enumerate(runs):
        by_width.setdefault(end - start, []).append(i)
    out, pos, i = [], 0, 0
    while i < len(runs):
        start, end = runs[i]
        slashes = start
        while slashes > pos and block[slashes - 1] == "\\":
            slashes -= 1
        escaped = (start - slashes) % 2
        later = by_width.get(end - start - escaped, [])
        k = bisect.bisect_right(later, i)
        if k == len(later):
            i += 1
            continue
        out.append(block[pos:start + escaped])
        out.append(" ")
        pos = runs[later[k]][1]
        i = later[k] + 1
    out.append(block[pos:])
    return "".join(out)


def _import_refs(text):
    """The Markdown files `text` imports with `@path`, in order: never inside
    fenced code or an inline code span (even one crossing a line end), never a
    quoted path, trailing sentence punctuation dropped."""
    refs = []
    for block in _md_blocks(text or ""):
        if "@" not in block:
            continue
        for m in _IMPORT_REF_RE.finditer(_without_code_spans(block)):
            ref = m.group(1)
            if ref[:1] in "\"'":
                continue
            ref = ref.replace("\\ ", " ").rstrip(".,;:!?)]}")
            if _MD_PATH_RE.search(ref) and ref not in refs:
                refs.append(ref)
    return refs


def _repo_import(importer, ref, top):
    """The repository path a base file's `@ref` names, or None: relative to the
    importing file, or absolute inside the repository at `top`. A ``~/…``
    import is not followed (Claude asks before loading an import that leaves
    the project, and a fixer has nobody to ask), nor is one that climbs out of
    the repository."""
    if ref.startswith("~"):
        return None
    if ref.startswith("/"):
        ref = os.path.normpath(ref)
        for root in dict.fromkeys((top, os.path.realpath(top))):
            if ref.startswith(root.rstrip(os.sep) + os.sep):
                return os.path.relpath(ref, root).replace(os.sep, "/")
        return None
    joined = posixpath.normpath(posixpath.join(posixpath.dirname(importer), ref))
    if joined in (".", "..") or joined.startswith(("../", "/")):
        return None
    return joined


def _base_files(top, tree, listed, tools):
    """The base-branch files of the set, as ``([SourceFile, …], complete)``:
    each listed file a tool in `tools` loads, then the `@` imports Claude
    follows from them up to :data:`MAX_IMPORT_HOPS`, all read from the one base
    `tree`. At most :data:`MAX_CHECK_FILES` paths are read and at most
    :data:`MAX_CHECK_TOTAL_CHARS` characters kept; `complete` is False when a
    path was left unread or a file was cut, by either limit or by
    :data:`MAX_CHECK_FILE_CHARS`."""
    env = _git_env()
    follow_imports = "claude" in _known(tools) and LOAD_SETS["claude"]["imports"]
    queue = [(p, 0, follow_imports and loads)
             for p, loads in _repo_choice(listed, tools)]
    out, texts, expanded = [], {}, set()
    reads, kept, complete = 0, 0, True
    while queue:
        rel, hop, follow = queue.pop(0)
        if rel not in texts:
            room = min(MAX_CHECK_FILE_CHARS, MAX_CHECK_TOTAL_CHARS - kept)
            if reads >= MAX_CHECK_FILES or room <= 0:
                complete = False             # left unread: the set is partial
                continue
            reads += 1
            read = base_blob_reader(top, tree, room + 1, env=env)
            text = read(rel)
            if read.failed:
                complete = False             # a failed read: the file is unchecked
            if text is not None and len(text) > room:
                text, complete = text[:room], False
            texts[rel] = text
            if text is not None:
                kept += len(text)
                out.append(SourceFile(rel, rel, text, "base"))
        if texts[rel] is None or not follow or rel in expanded \
                or hop >= MAX_IMPORT_HOPS:
            continue
        expanded.add(rel)
        for ref in _import_refs(texts[rel]):
            target = _repo_import(rel, ref, top)
            if target is not None:
                queue.append((target, hop + 1, True))
    return out, complete


# ── Disk reads, never inside a checkout of the repository ────────────────────
def _read_raw(path, limit):
    """At most `limit` characters of `path`, or None when it cannot be read."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read(limit)
    except OSError:
        return None


def _git_path(cwd, args):
    """``(returncode, path)`` for a git command that prints one path: the real
    path it names (relative output is relative to `cwd`), or None. Decoded the
    way the file system names it, so an odd folder name keeps its identity."""
    rc, out = git_out(cwd, args, env=_git_env(), raw=True)
    if rc != 0 or not out:
        return rc, None
    out = out[:-1] if out.endswith(b"\n") else out
    if not out:
        return rc, None
    return rc, os.path.realpath(os.path.join(cwd, os.fsdecode(out)))


class _Worktree(NamedTuple):
    path: str
    bare: bool
    prunable: bool


def _worktree_entries(raw):
    """``git worktree list --porcelain -z`` output as `_Worktree`s, in git's
    order (the main worktree first)."""
    entries = []
    for field in raw.split(b"\0"):
        if field.startswith(b"worktree "):
            entries.append(_Worktree(os.fsdecode(field[len(b"worktree "):]),
                                     False, False))
        elif entries and field == b"bare":
            entries[-1] = entries[-1]._replace(bare=True)
        elif entries and (field == b"prunable"
                          or field.startswith(b"prunable ")):
            entries[-1] = entries[-1]._replace(prunable=True)
    return entries


def _blocked_gitfile(folder, common):
    """True when `folder` holds a ``.git`` file pointing into this repository's
    ``worktrees/`` folder: a linked worktree, even one moved by hand or pruned.
    An unreadable file, or a relative pointer that leads nowhere, also counts."""
    marker = os.path.join(folder, ".git")
    try:
        if not stat.S_ISREG(os.stat(marker).st_mode):
            return False
        with open(marker, "rb") as f:
            line = f.read().rstrip(b"\r\n")
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True

    prefix = b"gitdir: "
    if not line.startswith(prefix):
        return False
    name = line[len(prefix):]
    if not name or b"\0" in name:
        return False
    path = os.fsdecode(name)
    target = os.path.join(folder, path)
    if not os.path.isabs(path):
        try:
            os.stat(target)
        except (FileNotFoundError, NotADirectoryError):
            return True
        except OSError:
            pass  # unreadable is not the same as gone

    worktrees = os.path.dirname(os.path.realpath(target))
    if os.path.basename(worktrees) != "worktrees":
        return False
    # Compare against the common git folder, which still exists even when the
    # `worktrees/` entry was pruned, and may be spelled differently.
    try:
        return os.path.samestat(os.stat(os.path.dirname(worktrees)),
                                os.stat(common))
    except OSError:
        return False


def _checkouts(top):
    """``(main, allowed)`` for the repository checked out at `top`, or None
    when its checkouts cannot be identified (then nothing is read from disk).

    `main` is the main checkout's root (None for a bare repository). `allowed`
    says whether a real path may be read: it refuses any path inside a checkout
    registered to the repository (the main one, every linked worktree, and
    `top` itself), by path text and by the device and inode of the path and
    each folder above it, and any folder holding a linked worktree's ``.git``
    file. The main checkout is the first entry of ``git worktree list`` unless
    that entry names the git folder (a submodule or a separate git folder):
    then it is ``core.worktree``, or `top` when `top` is the main worktree;
    found nowhere, the result is None. A registration git marks prunable is
    skipped only when its folder is really gone."""
    if not top:
        return None
    rc, out = git_out(top, ["worktree", "list", "--porcelain", "-z"],
                      env=_git_env(), raw=True)
    entries = _worktree_entries(out) if rc == 0 else []
    _rc, common = _git_path(top, ["rev-parse", "--git-common-dir"])
    if not entries or common is None:
        return None
    rc, core_worktree = _git_path(common, ["config", "--get", "core.worktree"])
    if rc not in (0, 1):                 # 1: not set; anything else: unknown
        return None
    main, roots = None, []
    if not entries[0].bare:
        listed = os.path.realpath(entries[0].path)
        if listed != common:
            main = listed
            roots.append(listed)
        if core_worktree:
            main = core_worktree
            roots.append(core_worktree)
        if main is None:
            _rc, git_dir = _git_path(top, ["rev-parse", "--git-dir"])
            if git_dir != common:
                return None
            main = os.path.realpath(top)
            roots.append(main)
    for entry in entries[1:]:
        if entry.prunable and not os.path.lexists(entry.path):
            continue
        roots.append(os.path.realpath(entry.path))
    roots.append(os.path.realpath(top))
    ids = set()
    for root in roots:
        if not os.path.lexists(root):
            continue
        try:
            st = os.stat(root)
        except OSError:
            return None
        ids.add((st.st_dev, st.st_ino))

    def allowed(real):
        for root in roots:
            if real == root or real.startswith(root.rstrip(os.sep) + os.sep):
                return False
        d = real
        while True:
            try:
                st = os.stat(d)
            except OSError:
                return False
            if (st.st_dev, st.st_ino) in ids:
                return False
            if _blocked_gitfile(d, common):
                return False
            parent = os.path.dirname(d)
            if parent == d:
                return True
            d = parent
    return main, allowed


def _disk_text(path, allowed):
    """`path`'s text cut at :data:`MAX_CHECK_FILE_CHARS`, or None: absent, not
    a regular file, unreadable, or inside a checkout of the repository."""
    real = os.path.realpath(path)
    if not os.path.isfile(real) or not allowed(real):
        return None
    text = _read_raw(real, MAX_CHECK_FILE_CHARS + 1)
    return None if text is None else text[:MAX_CHECK_FILE_CHARS]


def _label(path, home):
    """``~/…`` for a path inside the home folder, else the absolute path."""
    path = os.path.abspath(path)
    if path.startswith(home.rstrip(os.sep) + os.sep):
        return "~/" + os.path.relpath(path, home).replace(os.sep, "/")
    return path


def _walk_matches(folder, pattern, allowed):
    """The files under `folder` whose folder-relative path matches `pattern`,
    sorted. The walk starts at the pattern's fixed leading folders (``rules/``
    for ``rules/**/*.md``), never at `folder` itself, which can also hold a
    tool's session records. Linked folders are followed once each, and a
    folder `allowed` refuses is never listed."""
    if "*" not in pattern:
        return [os.path.join(folder, pattern)]
    rx = _glob_regex(pattern)
    fixed = []
    for part in pattern.split("/")[:-1]:
        if "*" in part:
            break
        fixed.append(part)
    start = os.path.join(folder, *fixed)
    if not os.path.isdir(start) or not allowed(os.path.realpath(start)):
        return []
    found, seen = [], set()
    for dirpath, dirnames, filenames in os.walk(start, followlinks=True):
        real = os.path.realpath(dirpath)
        if real in seen:
            dirnames[:] = []
            continue
        seen.add(real)
        dirnames[:] = [d for d in dirnames
                       if allowed(os.path.realpath(os.path.join(dirpath, d)))]
        for name in filenames:
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, folder).replace(os.sep, "/")
            if rx.fullmatch(rel):
                found.append(path)
    return sorted(found)


def _user_dir(spec, home):
    env, default = spec["user_dir"]
    return (env and os.environ.get(env)) or os.path.join(home, default)


def _ancestor_dirs(root, home):
    """The folders strictly above `root`, furthest first, stopping at `home`
    (included) or the file system root, at most :data:`MAX_ANCESTOR_DEPTH`."""
    home_abs = os.path.abspath(home)
    out = []
    cur = os.path.dirname(os.path.abspath(root))
    depth = 0
    while depth < MAX_ANCESTOR_DEPTH:
        out.append(cur)
        depth += 1
        if cur == home_abs:
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    out.reverse()
    return out


def _untracked_local_md(main, name):
    """The main checkout's own `name` (``CLAUDE.local.md``) when it is an
    untracked regular file, not a link: the one disk file inside a checkout
    that is read. None otherwise, including when tracking cannot be told."""
    path = os.path.join(main, name)
    if os.path.islink(path) or not os.path.isfile(path) \
            or os.path.dirname(os.path.realpath(path)) != main:
        return None
    rc, out = git_out(main, ["ls-files", "-z", "--", f":(icase){name}"],
                      env=_git_env())
    if rc != 0 or out:
        return None
    text = _read_raw(path, MAX_CHECK_FILE_CHARS + 1)
    return None if text is None else text[:MAX_CHECK_FILE_CHARS]


def _disk_files(cwd, top, tools, home):
    """The user's own files for `tools`, with Claude's `@` imports followed on
    disk up to :data:`MAX_IMPORT_HOPS` (relative to the importing file, or
    ``~/…``), the folders above the main checkout, and the main checkout's
    untracked ``CLAUDE.local.md``. Nothing when the checkouts cannot be
    identified."""
    found = _checkouts(top)
    if found is None:
        return []
    main, allowed = found
    out, seen = [], set()

    def take(path, imports):
        queue = [(path, 0)]
        while queue:
            p, hop = queue.pop(0)
            real = os.path.realpath(p)
            if real in seen:
                continue
            seen.add(real)
            text = _disk_text(p, allowed)
            if text is None:
                continue
            out.append(SourceFile(_label(p, home), os.path.abspath(p), text,
                                  "disk"))
            if not imports or hop >= MAX_IMPORT_HOPS:
                continue
            for ref in _import_refs(text):
                if ref.startswith("~/"):
                    queue.append((os.path.join(home, ref[2:]), hop + 1))
                elif not ref.startswith(("/", "~")):
                    queue.append((os.path.join(os.path.dirname(p), ref), hop + 1))

    for tool in _known(tools):
        spec = LOAD_SETS[tool]
        imports = bool(spec.get("imports"))
        if tool == "claude":
            managed = MANAGED_CLAUDE_MD.get(sys.platform)
            if managed:
                take(managed, imports)
        folder = _user_dir(spec, home)
        for pattern in spec["user"]:
            for path in _walk_matches(folder, pattern, allowed):
                unless = spec["user_unless"].get(os.path.basename(path), ())
                if any(os.path.isfile(os.path.join(os.path.dirname(path), u))
                       for u in unless):
                    continue
                take(path, imports)
        if main is None or not spec.get("ancestors"):
            continue
        # The folders above the main checkout. Their imports are not followed:
        # to Claude they are project files, and an import leaving the project
        # needs an answer nobody is there to give.
        trusted = ancestor_filter(cwd, env=_git_env())
        for d in _ancestor_dirs(main, home):
            if trusted(d):
                for name in spec["ancestors"]:
                    take(os.path.join(d, name), False)
        local = os.path.join(main, spec["local"])
        text = _untracked_local_md(main, spec["local"])
        if text is not None and os.path.realpath(local) not in seen:
            seen.add(os.path.realpath(local))
            out.append(SourceFile(_label(local, home), local, text, "disk"))
    return out


def _base_tree(top, base_ref):
    """The id of the tree `base_ref` names, or None. Resolved once, so a branch
    that moves during the check cannot mix two trees."""
    if not base_ref or str(base_ref).startswith("-"):
        return None
    rc, out = git_out(top, ["rev-parse", "--verify", "--quiet",
                            f"{base_ref}^{{tree}}"], env=_git_env())
    tree = out.strip()
    return tree if rc == 0 and tree else None


def check_set(cwd, base_ref, tools, *, home=None, disk=True):
    """The instruction files :data:`LOAD_SETS` names for `tools`, as
    ``([SourceFile, …], base_found, base_complete)``.

    Repository files come from the base branch at `base_ref`, never from a
    working tree or the pull request's head: listed by :func:`list_base_files`,
    read through :func:`base_blob_reader`, plus the `@` imports Claude follows
    from them (relative, or absolute inside the repository; up to
    :data:`MAX_IMPORT_HOPS`; never inside fenced or inline code; never
    ``~/…``). The user's own files are read from disk with their own `@`
    imports, and so are the folders above the main checkout (where
    :func:`ancestor_filter` allows) and the main checkout's untracked
    ``CLAUDE.local.md``; no other disk read reaches a checkout of the
    repository. `base_found` is False when `base_ref` is None or does not
    resolve: then no repository file is read and the user's files still are.
    `base_complete` is True only when the base was found and every repository
    file of the set was read in full (:func:`_base_files` bounds the read).
    `disk=False` reads no disk file at all, for a caller that only wants the
    base branch's copy. `home` replaces the user's home folder. Git runs
    without any inherited ``GIT_*`` variable."""
    home = os.path.abspath(os.fspath(home) if home is not None
                           else os.path.expanduser("~"))
    tools = tuple(tools or ())       # iterated more than once below
    top = _git_path(cwd, ["rev-parse", "--show-toplevel"])[1] if cwd else None
    files, base_found, base_complete = [], False, False
    tree = _base_tree(top, base_ref) if top else None
    if tree:
        listed = list_base_files(top, tree, tools)
        if listed is not None:
            base_found = True
            base, base_complete = _base_files(top, tree, listed, tools)
            files.extend(base)
    if cwd and disk:
        files.extend(_disk_files(cwd, top, tools, home))
    return files, base_found, base_complete


def _wrapped_blocks(text):
    """The soft-wrapped blocks of `text`: each a list of ``(line, words)``
    pairs, one per physical line, whitespace collapsed. A blank line ends a
    block, and so does a line that starts a list item, heading or fence
    (:data:`_LOCATE_BLOCK_START_RE`), so separate paragraphs and items are never
    joined."""
    block = []
    for n, line in enumerate(text.split("\n"), 1):
        words = " ".join(line.split())
        if not words or _LOCATE_BLOCK_START_RE.match(words):
            if block:
                yield block
            block = []
            if not words:
                continue
        block.append((n, words))
        if _LOCATE_BLOCK_ALONE_RE.match(words):
            yield block
            block = []
    if block:
        yield block


def locate_rule(quote, files):
    """``(label, line)`` of the first line in `files` where `quote` starts, runs
    of whitespace collapsed on both sides, or None. A rule soft-wrapped across
    lines is matched as one sentence (:func:`_wrapped_blocks`), and its first
    line is the one named. A quote of fewer than three words is too vague to
    locate and is None, and a quote never matches part of a word, so an
    invented or vague quote reads as not found instead of landing on an
    unrelated line."""
    want = " ".join((quote or "").split())
    if len(re.findall(r"\w+", want)) < _LOCATE_MIN_WORDS:
        return None
    pattern = re.compile(
        (r"(?<!\w)" if re.match(r"\w", want) else "")
        + re.escape(want)
        + (r"(?!\w)" if re.search(r"\w$", want) else ""))
    for f in files:
        for block in _wrapped_blocks(f.text):
            starts, at = [], 0
            for _, words in block:
                starts.append(at)
                at += len(words) + 1             # the joining space
            m = pattern.search(" ".join(words for _, words in block))
            if m:
                return f.label, block[bisect.bisect_right(starts, m.start()) - 1][0]
    return None

"""Real ``gh`` comment ingest — the substrate-specific ``ingest()`` source.

Reads the open PR's reviewer comments (raw ``gh api`` payloads) and yields them
as :class:`buddhi_review.loop.Comment` objects / kernel ``RawItem`` streams. The
SDK exposes no work-queue, so this is the adapter's own substrate I/O (the
``ingest()`` verb).

Two seams keep it network-free under test:

* ``BUDDHI_REVIEW_COMMENTS_JSON`` — when set, its JSON payload (a list of raw
  comment dicts) is used verbatim and ``gh`` is never invoked.
* ``run=`` — the subprocess runner is injectable.

The per-line review comments (``pulls/<pr>/comments``), the top-level review
bodies (``pulls/<pr>/reviews``), and the general PR conversation comments
(``issues/<pr>/comments``) are all ingested; empty bodies are dropped.
``issues/<pr>/comments`` is the channel ``gh pr comment`` posts to — it carries
the ``"No issues found."`` clean sentinel that the round driver detects.
"""
from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass, field
from typing import Callable, FrozenSet, Iterable, List, Optional, Sequence, Tuple

from buddhi.stage0.conditioning import RawItem

from buddhi_review import protections
from buddhi_review.loop import Comment

COMMENTS_JSON_ENV = "BUDDHI_REVIEW_COMMENTS_JSON"
# Reactions seam — a JSON list of raw reaction dicts (same shape gh returns)
# short-circuits the gh call, mirroring COMMENTS_JSON_ENV.
REACTIONS_JSON_ENV = "BUDDHI_REVIEW_REACTIONS_JSON"
# Review-threads seam — a JSON list of raw ``reviewThreads`` node dicts (same
# shape GitHub's GraphQL returns) short-circuits the gh call, like the two above.
THREADS_JSON_ENV = "BUDDHI_REVIEW_THREADS_JSON"
# Head-aware merge-gate seams — RAW review / inline-comment payloads (the exact
# ``gh api`` dict shape, carrying commit_id / original_commit_id) that the gate
# maps to per-commit review anchoring. Distinct from COMMENTS_JSON_ENV, whose
# Comment objects drop the commit ids the gate needs.
REVIEWS_JSON_ENV = "BUDDHI_REVIEW_REVIEWS_JSON"
INLINE_JSON_ENV = "BUDDHI_REVIEW_INLINE_JSON"
ISSUE_JSON_ENV = "BUDDHI_REVIEW_ISSUE_JSON"
_GH_TIMEOUT = 60


class RepoNotConfiguredError(RuntimeError):
    """Raised by ``fetch_review_threads`` when no explicit ``owner/repo`` is
    supplied. GraphQL variables require it; gh does not substitute the REST
    placeholder. Callers catch this specifically to distinguish a non-transient
    configuration error from a transient network / gh failure."""


class IncompleteThreadsError(RuntimeError):
    """A ``reviewThreads`` read that stopped short of the whole history; ``threads``
    holds what it read before that."""

    def __init__(self, message: str, threads: list):
        super().__init__(message)
        self.threads = threads


@dataclass(frozen=True)
class Reaction:
    """One reaction on the PR body (issues/<pr>/reactions). ``content`` is the
    GitHub reaction name (``+1``, ``eyes``, …); ``source`` is the reacting login.
    Only bot-authored reactions are ever constructed — a human's +1 must never
    read as a reviewer sign-off.

    ``created_at`` is GitHub's reaction timestamp. It is what date-anchors a bare
    ``+1`` — the reviewer sign-off that carries no commit_id and no message — for
    the head-aware merge gate: a ``+1`` that PRE-dates the commit being merged
    reviewed an older head and must not be credited to it. ``None`` when the
    payload omits it, which the gate treats as UNANCHORABLE (fail-closed)."""
    id: str
    content: str
    source: str
    created_at: Optional[str] = None


def _default_run(argv: Sequence[str], *, cwd: Optional[str] = None) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        list(argv), capture_output=True, text=True, timeout=_GH_TIMEOUT,
        stdin=subprocess.DEVNULL, cwd=cwd,
    )


def _comment_from_raw(raw: dict, *, from_issue_channel: Optional[bool] = None) -> Optional[Comment]:
    body = raw.get("body")
    if not isinstance(body, str) or not body.strip():
        return None
    cid = raw.get("id")
    if cid is None:
        return None
    user = raw.get("user") or {}
    login = user.get("login") if isinstance(user, dict) else None
    path = raw.get("path")
    diff_hunk = raw.get("diff_hunk")
    # pulls/<pr>/comments carries created_at; pulls/<pr>/reviews carries
    # submitted_at. Either drives the strictly-newer errored comeback.
    created = raw.get("created_at") or raw.get("submitted_at")
    # updated_at (when the payload carries it) lets an EDITED comment prove an
    # errored-reviewer comeback by its edit time; absent → None.
    updated = raw.get("updated_at")
    # A reply inside a review thread names the thread's ROOT comment here; the
    # protections hold and every thread decision are keyed on that root.
    reply_to = raw.get("in_reply_to_id")
    # The loop passes from_issue_channel explicitly per endpoint. The seeded
    # (BUDDHI_REVIEW_COMMENTS_JSON) path has no endpoint, so infer it from the
    # payload: an issues/<pr>/comments object carries `issue_url` and lacks the
    # inline `path`/`diff_hunk`; review/inline objects never carry `issue_url`.
    if from_issue_channel is None:
        from_issue_channel = bool(raw.get("issue_url")) and not path and not diff_hunk
    return Comment(
        id=str(cid),
        text=body,
        source=str(login or "reviewer"),
        path=str(path) if isinstance(path, str) and path else None,
        diff_hunk=str(diff_hunk) if isinstance(diff_hunk, str) and diff_hunk else None,
        created_at=str(created) if isinstance(created, str) and created else None,
        updated_at=str(updated) if isinstance(updated, str) and updated else None,
        from_issue_channel=from_issue_channel,
        in_reply_to=(str(reply_to) if reply_to is not None and not isinstance(reply_to, bool)
                     else None),
    )


def _parse_payload(text: str) -> Optional[List[dict]]:
    """Parse a seeded JSON payload into a list of dicts, or ``None`` when it is
    unparseable — distinct from ``[]`` (a valid payload with nothing usable in
    it). Callers that historically treated a decode failure as "no items"
    (:func:`fetch_comments`, :func:`fetch_reactions`) fold ``None`` back to
    ``[]`` themselves; :func:`_fetch_raw_dicts` propagates ``None`` as-is so the
    head-aware merge gate can fail closed on a malformed seam payload."""
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None
    if isinstance(data, dict):  # tolerate a single-object payload
        data = [data]
    return [d for d in data if isinstance(d, dict)]


def fetch_comments(
    pr: str,
    *,
    repo: Optional[str] = None,
    cwd: Optional[str] = None,
    run: Callable[..., "subprocess.CompletedProcess[str]"] = _default_run,
) -> List[Comment]:
    """Fetch the PR's reviewer comments + review bodies as ``Comment`` objects.

    ``repo`` is ``owner/repo``; when omitted, ``gh`` infers it from the cwd's
    ``origin`` (the ``{owner}/{repo}`` placeholder form). Network errors raise —
    the caller decides whether a failed ingest stops the run.
    """
    seeded = os.environ.get(COMMENTS_JSON_ENV)
    if seeded is not None:
        raws = _parse_payload(seeded) or []
        return [c for c in (map(_comment_from_raw, raws)) if c is not None]

    repo_path = repo or "{owner}/{repo}"
    comments: List[Comment] = []
    seen = set()
    for endpoint, from_issue_channel in (
        (f"repos/{repo_path}/pulls/{pr}/comments", False),
        (f"repos/{repo_path}/pulls/{pr}/reviews", False),
        # General PR conversation comments — the channel `gh pr comment` posts to.
        # The clean sentinel ("No issues found.") lands here, not on pulls/.../comments.
        # Tagged from_issue_channel so the round driver scans it for the sentinel
        # + signals only and never routes its chatter to the fixer (findings are
        # required to be INLINE per claude-code-review.yml).
        (f"repos/{repo_path}/issues/{pr}/comments", True),
    ):
        try:
            proc = run(["gh", "api", "--paginate", endpoint], cwd=cwd)
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError(f"failed to execute 'gh' CLI: {exc}") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:300]
            raise RuntimeError(
                f"gh api {endpoint} failed (rc={proc.returncode}): {detail}"
            )
        # --paginate can emit one JSON array per page back-to-back; json.loads
        # only takes the first. Decode page-by-page with raw_decode.
        try:
            for raw in _decode_concatenated(proc.stdout):
                c = _comment_from_raw(raw, from_issue_channel=from_issue_channel)
                # A hold's record numbers apart from review comments: an id they
                # happen to share never hides it.
                if c is not None and (c.id not in seen or protections.MARKER in c.text):
                    seen.add(c.id)
                    comments.append(c)
        except ValueError as exc:
            raise RuntimeError(f"failed to parse gh api response for {endpoint}: {exc}") from exc
    return comments


def fetch_pr_body(
    pr: str,
    *,
    repo: Optional[str] = None,
    cwd: Optional[str] = None,
    run: Callable[..., "subprocess.CompletedProcess[str]"] = _default_run,
) -> Optional[str]:
    """The PR description, read whole — the source of the protections list. A
    successful read of an empty or null body is ``""``; ANY failure (gh missing, a
    non-zero exit, unparseable or body-less JSON, a non-string body) is ``None``, so
    a caller never mistakes "could not read" for "no protections"."""
    argv = ["gh", "pr", "view", str(pr), "--json", "body"]
    if repo:
        argv += ["-R", repo]
    try:
        proc = run(argv, cwd=cwd)
    except (OSError, subprocess.SubprocessError):
        return None
    if getattr(proc, "returncode", 1) != 0:
        return None
    try:
        data = json.loads(getattr(proc, "stdout", "") or "")
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or "body" not in data:
        return None
    body = data.get("body")
    if body is None:
        return ""
    return body if isinstance(body, str) else None


def fetch_authenticated_login(
    *,
    cwd: Optional[str] = None,
    run: Callable[..., "subprocess.CompletedProcess[str]"] = _default_run,
) -> Optional[str]:
    """The login of the account ``gh`` is authenticated as — the account every
    loop-posted thread reply carries — or None on any failure."""
    try:
        proc = run(["gh", "api", "user", "--jq", ".login"], cwd=cwd)
    except (OSError, subprocess.SubprocessError):
        return None
    if getattr(proc, "returncode", 1) != 0:
        return None
    login = (getattr(proc, "stdout", "") or "").strip()
    return login if login and "\n" not in login else None


def post_protection_reply(
    pr: str,
    root_id: str,
    body: str,
    *,
    inline: bool,
    repo: Optional[str] = None,
    cwd: Optional[str] = None,
    run: Callable[..., "subprocess.CompletedProcess[str]"] = _default_run,
) -> bool:
    """Post ``body`` as a reply on the review thread whose ROOT is ``root_id``
    (``inline``), or — for a review-body finding, which has no thread — on the PR
    conversation. True only when GitHub accepted it and returned the new comment."""
    repo_path = repo or "{owner}/{repo}"
    endpoint = (f"repos/{repo_path}/pulls/{pr}/comments/{root_id}/replies" if inline
                else f"repos/{repo_path}/issues/{pr}/comments")
    try:
        proc = run(["gh", "api", "-X", "POST", endpoint, "-f", f"body={body}"], cwd=cwd)
    except (OSError, subprocess.SubprocessError):
        return False
    if getattr(proc, "returncode", 1) != 0:
        return False
    try:
        data = json.loads(getattr(proc, "stdout", "") or "")
    except (ValueError, TypeError):
        return False
    return isinstance(data, dict) and data.get("id") is not None


def fetch_pr_diff_lines(
    pr: str,
    *,
    repo: Optional[str] = None,
    cwd: Optional[str] = None,
    run: Callable[..., "subprocess.CompletedProcess[str]"] = _default_run,
) -> Optional[int]:
    """Best-effort PR diff size (additions + deletions) via ``gh pr view``, used to
    auto-size the review→fix round budget. Returns ``None`` on ANY failure —
    missing ``gh``, a non-zero exit, unparseable JSON, or missing/ill-typed
    counts — so the caller falls back to the default budget (fail-soft)."""
    argv = ["gh", "pr", "view", str(pr), "--json", "additions,deletions"]
    if repo:
        argv += ["-R", repo]
    try:
        proc = run(argv, cwd=cwd)
    except (OSError, subprocess.SubprocessError):
        return None
    if getattr(proc, "returncode", 1) != 0:
        return None
    try:
        data = json.loads((getattr(proc, "stdout", "") or "").strip() or "{}")
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    additions = data.get("additions")
    deletions = data.get("deletions")
    if not isinstance(additions, int) or not isinstance(deletions, int):
        return None
    return additions + deletions


def _reaction_from_raw(raw: dict) -> Optional[Reaction]:
    """Map one raw reaction dict → :class:`Reaction`, or None when it is
    malformed OR not bot-authored. GitHub reserves the ``[bot]`` login suffix for
    Apps (a human cannot register it), and some App accounts report
    ``type == "User"`` (verified for the Codex connector), so the suffix is the
    reliable bot signal; ``type == "Bot"`` is accepted as a secondary one. Every
    non-bot reaction is dropped here so a human's +1 can never reach the fold."""
    rid = raw.get("id")
    content = raw.get("content")
    if rid is None or not isinstance(content, str) or not content:
        return None
    user = raw.get("user") or {}
    if not isinstance(user, dict):
        return None
    login = str(user.get("login") or "")
    is_bot = login.endswith("[bot]") or user.get("type") == "Bot"
    if not login or not is_bot:
        return None
    created = raw.get("created_at")
    return Reaction(id=str(rid), content=content, source=login,
                    created_at=str(created) if isinstance(created, str) and created else None)


def fetch_reactions(
    pr: str,
    *,
    repo: Optional[str] = None,
    cwd: Optional[str] = None,
    run: Callable[..., "subprocess.CompletedProcess[str]"] = _default_run,
) -> List[Reaction]:
    """Fetch the reactions on the PR body (``issues/<pr>/reactions``) as
    :class:`Reaction` objects, keeping only bot-authored ones. A Codex-style
    reviewer signals "reviewed, no issues" with a bare ``+1`` reaction and no
    comment, so this is the only place that signal is observable. Same two seams
    as :func:`fetch_comments`: ``BUDDHI_REVIEW_REACTIONS_JSON`` and an injectable
    ``run``. Network errors raise — the caller decides how to degrade."""
    seeded = os.environ.get(REACTIONS_JSON_ENV)
    if seeded is not None:
        raws = _parse_payload(seeded) or []
        return [r for r in map(_reaction_from_raw, raws) if r is not None]

    repo_path = repo or "{owner}/{repo}"
    endpoint = f"repos/{repo_path}/issues/{pr}/reactions"
    try:
        proc = run(["gh", "api", "--paginate", endpoint], cwd=cwd)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"failed to execute 'gh' CLI: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:300]
        raise RuntimeError(
            f"gh api {endpoint} failed (rc={proc.returncode}): {detail}"
        )
    reactions: List[Reaction] = []
    seen = set()
    try:
        for raw in _decode_concatenated(proc.stdout):
            r = _reaction_from_raw(raw)
            if r is not None and r.id not in seen:
                seen.add(r.id)
                reactions.append(r)
    except ValueError as exc:
        raise RuntimeError(
            f"failed to parse gh api response for {endpoint}: {exc}") from exc
    return reactions


def _fetch_raw_dicts(
    env_seam: str,
    endpoint_tmpl: str,
    pr: str,
    repo: Optional[str],
    cwd: Optional[str],
    run: Callable[..., "subprocess.CompletedProcess[str]"],
) -> Optional[List[dict]]:
    """Fetch a raw ``gh api`` payload as a list of dicts, or ``None`` on ANY
    failure (missing gh, non-zero exit, unparseable output). The head-aware merge
    gate consumes these, and it must fail CLOSED: ``None`` (unavailable) BLOCKS the
    auto-merge, distinct from ``[]`` (a successful fetch that found nothing). Seamed
    on ``env_seam`` (a JSON list short-circuits gh) for network-free tests."""
    seeded = os.environ.get(env_seam)
    if seeded is not None:
        return _parse_payload(seeded)
    repo_path = repo or "{owner}/{repo}"
    endpoint = endpoint_tmpl.format(repo=repo_path, pr=pr)
    try:
        proc = run(["gh", "api", "--paginate", endpoint], cwd=cwd)
    except (OSError, subprocess.SubprocessError):
        return None
    if getattr(proc, "returncode", 1) != 0:
        return None
    try:
        return [d for d in _decode_concatenated(proc.stdout or "")]
    except ValueError:
        return None


def fetch_top_level_reviews(
    pr: str,
    *,
    repo: Optional[str] = None,
    cwd: Optional[str] = None,
    run: Callable[..., "subprocess.CompletedProcess[str]"] = _default_run,
) -> Optional[List[dict]]:
    """The PR's top-level reviews (``pulls/<pr>/reviews``) as RAW dicts carrying
    ``commit_id`` / ``user`` / ``body`` / ``state`` — the per-commit anchoring the
    head-aware merge gate needs but :class:`Comment` drops. ``None`` on any gh
    failure (the gate then BLOCKS, fail-closed); ``[]`` when the PR has no reviews.
    Seamed on ``BUDDHI_REVIEW_REVIEWS_JSON``."""
    return _fetch_raw_dicts(REVIEWS_JSON_ENV, "repos/{repo}/pulls/{pr}/reviews",
                            pr, repo, cwd, run)


def fetch_inline_comments(
    pr: str,
    *,
    repo: Optional[str] = None,
    cwd: Optional[str] = None,
    run: Callable[..., "subprocess.CompletedProcess[str]"] = _default_run,
) -> Optional[List[dict]]:
    """The PR's inline review comments (``pulls/<pr>/comments``) as RAW dicts
    carrying ``original_commit_id`` / ``commit_id`` / ``user`` — the per-commit
    anchoring the head-aware merge gate needs. ``None`` on any gh failure (the gate
    then BLOCKS, fail-closed); ``[]`` when the PR has no inline comments. Seamed on
    ``BUDDHI_REVIEW_INLINE_JSON``."""
    return _fetch_raw_dicts(INLINE_JSON_ENV, "repos/{repo}/pulls/{pr}/comments",
                            pr, repo, cwd, run)


def fetch_issue_comments(
    pr: str,
    *,
    repo: Optional[str] = None,
    cwd: Optional[str] = None,
    run: Callable[..., "subprocess.CompletedProcess[str]"] = _default_run,
) -> Optional[List[dict]]:
    """The PR's conversation comments (``issues/<pr>/comments``) as RAW dicts, read
    by the merge gate for a reviewer's status table. ``None`` on any gh failure
    (the gate then BLOCKS); ``[]`` when there are none. Seamed on
    ``BUDDHI_REVIEW_ISSUE_JSON``."""
    return _fetch_raw_dicts(ISSUE_JSON_ENV, "repos/{repo}/issues/{pr}/comments",
                            pr, repo, cwd, run)


def _decode_concatenated(text: str) -> Iterable[dict]:
    """Yield dicts from one or more concatenated JSON arrays/objects."""
    decoder = json.JSONDecoder()
    idx, n = 0, len(text)
    while idx < n:
        while idx < n and text[idx] in " \t\r\n":
            idx += 1
        if idx >= n:
            break
        try:
            obj, end = decoder.raw_decode(text, idx)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Failed to decode concatenated JSON at index {idx}: {exc}") from exc
        idx = end
        if isinstance(obj, list):
            for item in obj:
                if isinstance(item, dict):
                    yield item
        elif isinstance(obj, dict):
            yield obj


@dataclass(frozen=True)
class ThreadComment:
    """One comment of a review thread, as the protections restore reads it: its
    databaseId, body, author login, and the inline anchor it was posted on."""
    id: str
    body: str = ""
    author: Optional[str] = None
    path: Optional[str] = None
    diff_hunk: Optional[str] = None


@dataclass(frozen=True)
class ReviewThread:
    """One GitHub review thread on the PR. ``id`` is the GraphQL node id needed
    to resolve it; ``is_resolved`` is GitHub's own resolved flag; ``root_comment_id``
    is the databaseId (stringified) of the thread's FIRST comment; and ``comment_ids``
    is the stringified databaseId of EVERY comment in the thread (root + replies).

    ``root_comment_id`` ties a resolved/handled thread back to the ONE :class:`Comment`
    the loop treats as the finding (a :class:`Comment` built from ``pulls/<pr>/comments``
    carries the same stringified databaseId as ``id``). ``comment_ids`` additionally
    exposes the thread's REPLIES: a resolved thread's follow-up comment shares the
    thread's resolution but carries its OWN id, so a caller that wants to treat every
    comment in a resolved thread as finished must match the whole set, not just the
    root. ``root_comment_id`` is None (and ``comment_ids`` empty) when the thread
    carries no comments (never expected in practice — tolerated so a malformed node
    can never crash the read)."""
    id: str
    is_resolved: bool
    root_comment_id: Optional[str]
    comment_ids: FrozenSet[str] = frozenset()
    # The thread's full history for the protections restore: every comment in
    # order with its body and author, who resolved it, and whether GitHub returned
    # ALL of its comments (an incomplete history is unavailable, never "absent").
    # Kept out of equality so a thread built from ids alone still compares equal.
    comments: Tuple[ThreadComment, ...] = field(default=(), compare=False)
    resolved_by: Optional[str] = field(default=None, compare=False)
    complete: bool = field(default=True, compare=False)


def _login_of(node: object) -> Optional[str]:
    login = node.get("login") if isinstance(node, dict) else None
    return login if isinstance(login, str) and login else None


def _review_thread_from_raw(raw: dict) -> Optional[ReviewThread]:
    """Map one raw ``reviewThreads`` node → :class:`ReviewThread`, or None when
    it has no usable GraphQL node id. Collects EVERY comment's databaseId (root +
    replies); ``root_comment_id`` stays the first for back-compat."""
    tid = raw.get("id")
    if not isinstance(tid, str) or not tid:
        return None
    comments = raw.get("comments")
    nodes = comments.get("nodes") if isinstance(comments, dict) else None
    page = comments.get("pageInfo") if isinstance(comments, dict) else None
    ids: List[str] = []
    history: List[ThreadComment] = []
    if isinstance(nodes, list):
        for n in nodes:
            if isinstance(n, dict) and n.get("databaseId") is not None:
                ids.append(str(n["databaseId"]))
                body, path, hunk = n.get("body"), n.get("path"), n.get("diffHunk")
                history.append(ThreadComment(
                    id=str(n["databaseId"]),
                    body=body if isinstance(body, str) else "",
                    author=_login_of(n.get("author")),
                    path=path if isinstance(path, str) else None,
                    diff_hunk=hunk if isinstance(hunk, str) else None))
    root = ids[0] if ids else None
    # A comments connection that is missing, holds a malformed comment, or does not
    # say that none remain, is incomplete.
    complete = (isinstance(nodes, list) and len(history) == len(nodes)
                and all(isinstance(n.get("body"), str) for n in nodes)
                and isinstance(page, dict) and page.get("hasNextPage") is False)
    return ReviewThread(id=tid, is_resolved=bool(raw.get("isResolved")),
                        root_comment_id=root, comment_ids=frozenset(ids),
                        comments=tuple(history), resolved_by=_login_of(raw.get("resolvedBy")),
                        complete=complete)


_REVIEW_THREADS_QUERY = """query($owner: String!, $name: String!, $pr: Int!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $pr) {
      reviewThreads(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          isResolved
          resolvedBy { login }
          # 100 comments/thread covers realistic review-thread depth; a thread
          # with >100 root+reply comments would need a per-thread nested-cursor
          # follow-up query (GraphQL can't paginate a nested connection in one
          # page fetch) — not worth the extra round-trips for a case this rare.
          # pageInfo says when that happened, so the thread reads as incomplete.
          comments(first: 100) {
            pageInfo { hasNextPage }
            nodes { databaseId body author { login } path diffHunk }
          }
        }
      }
    }
  }
}"""

_RESOLVE_REVIEW_THREAD_MUTATION = """mutation($threadId: ID!) {
  resolveReviewThread(input: {threadId: $threadId}) {
    thread { isResolved }
  }
}"""


def fetch_review_threads(
    pr: str,
    *,
    repo: Optional[str] = None,
    cwd: Optional[str] = None,
    run: Callable[..., "subprocess.CompletedProcess[str]"] = _default_run,
) -> List[ReviewThread]:
    """Fetch every review thread on the PR via ``gh api graphql``, paginating past
    GitHub's 100-node page limit. Returns one :class:`ReviewThread` per thread so
    a caller can tell which are still unresolved and match each back to the
    comment that opened it. Same two seams as :func:`fetch_reactions`:
    ``BUDDHI_REVIEW_THREADS_JSON`` (a JSON list of raw thread nodes) short-circuits
    the network, and ``run`` is injectable. A ``gh`` / GraphQL / parse failure
    RAISES ``RuntimeError`` — the caller decides how to degrade (the pre-merge
    thread gate fails soft on it, never wedging a mergeable PR). ``reviewThreads``
    are the inline-comment threads only; the general PR conversation is not a
    thread and never appears here."""
    seeded = os.environ.get(THREADS_JSON_ENV)
    if seeded is not None:
        raws = _parse_payload(seeded) or []
        return [t for t in map(_review_thread_from_raw, raws) if t is not None]

    if not repo or "/" not in repo:
        # GraphQL needs explicit owner/name variables — gh does not substitute the
        # REST ``{owner}/{repo}`` placeholder into GraphQL args. Signal the caller.
        raise RepoNotConfiguredError("fetch_review_threads requires an explicit owner/repo")
    owner, name = repo.split("/", 1)

    threads: List[ReviewThread] = []
    cursor: Optional[str] = None
    while True:
        argv = ["gh", "api", "graphql",
                "-f", f"query={_REVIEW_THREADS_QUERY}",
                "-f", f"owner={owner}", "-f", f"name={name}",
                "-F", f"pr={pr}"]
        if cursor:
            argv += ["-f", f"cursor={cursor}"]
        try:
            proc = run(argv, cwd=cwd)
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError(f"failed to execute 'gh' CLI: {exc}") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:300]
            raise RuntimeError(
                f"gh api graphql reviewThreads failed (rc={proc.returncode}): {detail}")
        try:
            data = json.loads(proc.stdout)
        except (json.JSONDecodeError, TypeError) as exc:
            raise RuntimeError(
                f"failed to parse gh api graphql reviewThreads response: {exc}") from exc
        if not isinstance(data, dict):
            raise RuntimeError(
                f"unexpected JSON type from gh api graphql reviewThreads: {type(data).__name__}")
        if data and data.get("errors"):
            raise RuntimeError(
                f"gh api graphql reviewThreads returned errors: {data['errors']}")
        rt = ((((data or {}).get("data") or {}).get("repository") or {})
              .get("pullRequest") or {}).get("reviewThreads")
        nodes = rt.get("nodes") if isinstance(rt, dict) else None
        page_info = rt.get("pageInfo") if isinstance(rt, dict) else None
        # A connection GitHub did not return (no data, a null pull request) or a
        # next page with no cursor is an incomplete read, never "no threads".
        if not (isinstance(nodes, list) and isinstance(page_info, dict)):
            raise IncompleteThreadsError("gh api graphql reviewThreads returned no complete "
                                         "connection", threads)
        for node in nodes:
            t = _review_thread_from_raw(node) if isinstance(node, dict) else None
            # A malformed thread leaves the history incomplete; read as resolved,
            # it changes nothing for the merge gate, which used to skip it.
            threads.append(t or ReviewThread(id="", is_resolved=True, root_comment_id=None,
                                             complete=False))
        if not page_info.get("hasNextPage"):
            break
        cursor = page_info.get("endCursor")
        if not cursor:
            raise IncompleteThreadsError("gh api graphql reviewThreads: a next page has no "
                                         "cursor", threads)
    return threads


def resolve_review_thread(
    thread_id: str,
    *,
    cwd: Optional[str] = None,
    run: Callable[..., "subprocess.CompletedProcess[str]"] = _default_run,
) -> bool:
    """Mark ONE review thread resolved via the ``resolveReviewThread`` GraphQL
    mutation. Returns True on success, False on any ``gh`` error — best-effort by
    design: the pre-merge gate RE-QUERIES thread state afterwards and treats that
    re-query, not this return value, as the source of truth. Under the
    ``BUDDHI_REVIEW_THREADS_JSON`` seam there is no live GitHub to mutate, so the
    seeded reader payload stays authoritative and this is a no-op success."""
    if os.environ.get(THREADS_JSON_ENV) is not None:
        return True
    argv = ["gh", "api", "graphql",
            "-f", f"query={_RESOLVE_REVIEW_THREAD_MUTATION}",
            "-f", f"threadId={thread_id}"]
    try:
        proc = run(argv, cwd=cwd)
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0:
        return False
    try:
        data = json.loads(proc.stdout)
    except (json.JSONDecodeError, TypeError):
        return False
    if isinstance(data, dict) and data.get("errors"):
        return False
    return True


def ingest_source(
    pr: str,
    *,
    repo: Optional[str] = None,
    cwd: Optional[str] = None,
    run: Callable[..., "subprocess.CompletedProcess[str]"] = _default_run,
) -> Callable[[], Iterable[RawItem]]:
    """An ``ingest_source`` for ``ReviewAdapter`` — the pre-classification raw
    stream for the kernel's ``ingest`` verb (classification enriches later)."""

    def _source() -> Iterable[RawItem]:
        return tuple(
            RawItem(id=c.id, payload=c.text, source=c.source)
            for c in fetch_comments(pr, repo=repo, cwd=cwd, run=run)
        )

    return _source

"""The quiescence polling round-loop + the re-request exclusion wiring.

One round = summon/re-request the expected reviewers → wait a short beat for the
triggers to register → hold the round open until **every expected bot has
quiesced** → classify + kernel-decide + act on the round's new comments →
commit/push the applied fixes → decide whether to run another round. The run
ends **clean** the moment a round produces no substantive progress; a round that
did land a substantive fix earns another review round, up to ``max_rounds``.

**Termination.** Another review round is requested ONLY when the round produced
real substantive progress — at least one ``SUBSTANTIVE`` comment whose fix
actually landed AND changed files. A cosmetic / PR-description / outdated /
invalid-only round — or a substantive comment the fixer skipped, or a
substantive fix that changed nothing — is a clean finish: any applied fixes are
committed/pushed, then the run exits clean without re-summoning anyone. The one
exception is a round whose commit carries content no fixer of that round wrote —
it STARTED on a worktree already holding uncommitted changes, or the commit holds
anything other than what its fixers left on disk: no reviewer has seen that
content, so the round earns a review round exactly like a substantive fix. Until
some reviewer has reviewed a head that carries such changes, the reviewers the
run set aside (polish-only, reviewed — no change, or done) are kept as a
fallback: a round that would otherwise end the run with that head unreviewed —
nobody left to ask, or the reviewer that was asked stayed silent, sent only a
can't-review notice, or reviewed an older head — asks each of them once more
while rounds remain. When the
round budget is spent and the final round completed cleanly (no unanswered
escalation, no poisoned worktree, no failed push, no operator stop), the exit
routes through the same clean-exit gates as a naturally-clean finish rather than
an unconditional hand-back.

**Quiescence.** A bot is done for the round once it posts a definitive
single-shot signal (clean / quota-exhausted / PR-too-large / errored) OR has
been silent for ``BUDDHI_BOT_QUIESCENCE_SECS`` since its LAST contribution —
the timer resets on every contribution from the same bot, so the window slides
with a bursting bot. A bot that has NOT been seen this round never self-quiesces;
it holds the round open, bounded only by ``IDLE_TIMEOUT`` (no activity from
anyone, after ``MIN_BOT_WAIT``) and ``BUDDHI_MAX_WAIT_TOTAL`` (per-round
ceiling). ``BUDDHI_BOT_QUIESCENCE_SECS`` of 0 or a negative value falls back to
the default, not a 1s floor. An empty-body review never promotes a bot to
no-issues (empty bodies are dropped at ingest).

**Exclusion.** Three independent cause-buckets ride ``ReviewStore``: quota and
PR-too-large are permanent; errored is transient and retractable — a bot whose
comment is **strictly newer** than its recorded error signal comes back (an
unparseable/equal/missing timestamp keeps it excluded, conservatively). Three
soft, run-scoped driver sets ride alongside: a reviewer whose round posted only
non-substantive comments is dropped as **polish-only**, one whose real findings
were ALL dismissed on reassessment (no change applied) is dropped as
**reviewed — no change**, and a reviewer expected yet silent for a full round
is **dropped from re-request** (silence is not approval). Every summon / poll /
merge gate subtracts the derived union.
``--rr`` re-pings everyone: it clears the soft buckets (voluntarily-done +
polish + reviewed-no-change) at run start; the hard buckets are never cleared. ``--rr`` /
``--rr-active`` also widen the round-1 summon set (``--rr``) or exit clean when
nothing is active (``--rr-active``). ``--rr-none`` is the opposite pole: nobody
is summoned or polled (``expected_bots()`` is empty), the comments already on the
PR are still fixed and resolved, and the run merges on a clean exit (when auto-merge
is enabled) even with
zero reviews — the one explicit lift of the never-merge-unreviewed backstop.

Clock, sleep, the comment fetch, and the ``gh`` runner are all injectable —
the test suite drives rounds with a fake clock and never sleeps or touches the
network.
"""
from __future__ import annotations

import json
import math
import os
import re
import stat
import subprocess
import sys
import textwrap
import time
import unicodedata
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from buddhi_review import (
    commit_push, detectors, escalation_wait, gh_ingest, merge, polish_state, protections,
)
from buddhi_review.actuators import ActionResult, FixDispatch, act_on_result
from buddhi_review.actuators import _commented_line_from_hunk
from buddhi_review.adapter import ReviewAdapter
from buddhi_review.classify import DISCARD_LABELS, REWRITE_LABELS
from buddhi_review.config import (
    active_reviewers, auto_on_open, has_global_default, label_gated_ci,
    load_config, repo_entry,
)
from buddhi_review import loop
from buddhi_review.loop import Comment, CommentResult, process_comments
from buddhi_review.notifier import Ask
from buddhi_review.open_pr import OpenPrError, resolve_repo
from buddhi_review.transparency import _colour_enabled, automation_notice


def _env_int(name: str, default: int, floor: int = 1) -> int:
    try:
        return max(floor, int(os.environ.get(name, "")))
    except (TypeError, ValueError):
        return default


def _env_positive_or_default(name: str, default: int) -> int:
    """``name`` as a POSITIVE int, else ``default``. Unlike :func:`_env_int`
    (which floors to 1), a 0 or negative value falls back to ``default`` — a
    non-positive quiescence window is meaningless, so it means "use the default",
    not "poll every second"."""
    try:
        value = int(os.environ.get(name, ""))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _env_trigger(name: str, default: str) -> str:
    v = os.environ.get(name, "").strip()
    return v or default


# Round budget that didn't measure the diff falls back here; a non-finite /
# overflowing size maps to a high defensive backstop instead of crashing.
MAX_ROUNDS_FALLBACK = 10
_MAX_ROUNDS_BACKSTOP = 100

# A failed read of the PR description (a network blip, a rate limit) with no
# earlier good reading is tried again this many times in all, this many seconds
# apart, before the round is pinned unreadable — so one transient failure never
# holds back a round's edits on a PR that lists no protections.
PROTECTIONS_FETCH_ATTEMPTS = 3
PROTECTIONS_FETCH_RETRY_DELAY = 2.0

# ``ActionResult.final`` values that mean the loop genuinely FINISHED with a
# comment this run — a fix that landed, or a finding the loop dismissed as
# outdated / invalid / already-fixed / already-converged. Only a review thread
# whose root comment reached one of these is auto-resolved by the pre-merge
# thread gate. Deliberately EXCLUDED: ``rejected`` (a fix the verify pass
# refused — the finding still stands), ``escalated`` and ``deferred`` (handed to
# a human / postponed). A thread tied to one of THOSE, or to no comment the loop
# touched at all (a human's open thread), is never resolved and keeps the PR
# un-merge-ready — the point of the gate.
_RESOLVED_FINALS = frozenset({
    "fixed", "skipped", "skipped-invalid", "skipped-already-fixed",
    "already-resolved",
})


def pick_max_rounds(lines) -> int:
    """Diff size (added + deleted lines) → the review→fix round budget.

    +1 round per doubling of diff size, with a floor of 2 (one fix round + one
    confirmation round) and NO upper cap — a larger change earns proportionally
    more rounds rather than being squeezed into a fixed ceiling. Growth is
    logarithmic (a one-million-line diff still maps to only ~17 rounds), so the
    budget stays sane while scaling honestly with the work.

    Closed form: ``max(2, floor(log2(lines / 25)) + 2)``. ``lines`` below 25
    (including NaN and negatives) → 2; a non-finite or overflowing size → a high
    defensive backstop (unreachable for a real, finite diff)."""
    try:
        if isinstance(lines, float):
            if math.isnan(lines):
                return 2
            if math.isinf(lines):
                return _MAX_ROUNDS_BACKSTOP if lines > 0 else 2
            lines = int(lines)
        else:
            lines = int(lines)

        if lines < 25:
            return 2
        if lines.bit_length() > 1024:
            return _MAX_ROUNDS_BACKSTOP
        return (lines // 25).bit_length() + 1
    except (TypeError, ValueError):
        return 2


def _env_max_rounds() -> Optional[int]:
    """``BUDDHI_MAX_ROUNDS`` as a positive int, or None when unset/invalid.
    None (not a default) lets the resolver tell "override present" apart from
    "no override → auto-size from the diff"."""
    raw = os.environ.get("BUDDHI_MAX_ROUNDS")
    if raw in (None, ""):
        return None
    try:
        val = int(raw)
        return val if val > 0 else None  # 0/negative → treat as invalid → auto-size
    except (TypeError, ValueError):
        return None


def resolve_max_rounds(explicit: Optional[int], *, diff_lines: Optional[int] = None) -> int:
    """Resolve the round budget. Order: an explicit value → ``BUDDHI_MAX_ROUNDS``
    env → auto-size from the PR diff (:func:`pick_max_rounds`, uncapped) → the
    fallback used only when the diff size is unknown."""
    if explicit is not None:
        return max(1, explicit)
    env = _env_max_rounds()
    if env is not None:
        return env
    if diff_lines is not None:
        return pick_max_rounds(diff_lines)
    return MAX_ROUNDS_FALLBACK


def _parse_iso(stamp: Optional[str]) -> Optional[datetime]:
    """Parse an ISO-8601 stamp (``…Z`` normalised to ``+00:00``), or None when
    absent/unparseable. None drives the 'unparseable → stay excluded' rule."""
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except (ValueError, AttributeError, TypeError):
        return None


def _strictly_newer(new: Optional[str], old: Optional[str]) -> bool:
    """True ONLY when both stamps parse AND ``new`` is strictly after ``old``.
    Equal / missing / unparseable → False (conservative; keeps the bot excluded)
    and avoids the lexicographic mis-ordering of mixed offsets ('Z' vs '+00:00')."""
    n, o = _parse_iso(new), _parse_iso(old)
    if n is None or o is None:
        return False
    try:
        return n > o
    except TypeError:
        return False


def _supersedes(new: Optional[str], old: Optional[str]) -> bool:
    """True when a message stamped ``new`` is MORE RECENT than one stamped ``old``
    — strictly newer by the parsed instants, or the first DATED message to meet an
    undated one (GitHub always stamps; a missing stamp is a degraded payload and
    never outranks a real one). Equal instants → False, so the first message of a
    same-instant submission (a review body and its inline comments) is kept."""
    if _parse_iso(old) is None:
        return _parse_iso(new) is not None
    return _strictly_newer(new, old)


def _same_instant(new: Optional[str], old: Optional[str]) -> bool:
    """True ONLY when both stamps parse AND denote the SAME instant. Missing /
    unparseable → False (conservative). The errored comeback pairs this with
    :func:`_strictly_newer`: a review submission stamps its body and its inline
    comments with the SAME created_at, so equal stamps from the same bot are
    same-review evidence (the review that carried the false error signal also
    carried real output) — while a strictly-older comment still never retracts
    a newer error. Naive-vs-aware stamps compare unequal (excluded stays)."""
    n, o = _parse_iso(new), _parse_iso(old)
    if n is None or o is None:
        return False
    return n == o


def _utcnow() -> datetime:
    """Wall-clock now (UTC). The driver's ``clock`` seam is ``time.monotonic``
    for poll timing; the rate-limit comeback instead compares a wall-clock reset
    epoch, so it needs a distinct, separately-injectable wall-clock seam."""
    return datetime.now(timezone.utc)


# The claude-code-review.yml workflow (managed-version 2) surfaces a Claude
# usage-limit silence as a machine-readable PR marker comment authored by
# github-actions[bot] (deliberately NOT claude[bot] — bot_for_login never maps
# it, so it can never read as a posted review or a clean sentinel):
#   <!-- claude-review-unavailable-v1 type=rate_limited resets_at=<epoch> -->
#   <!-- claude-review-unavailable-v1 type=credits_exhausted -->
# The free loop acts on type=rate_limited ONLY: it releases claude from the wait
# and re-summons it once the reset instant passes. type=credits_exhausted is not
# acted on here (the workflow still emits it, but the loop has no
# billing-mode split, so it is logged and ignored — the reviewer falls through
# to the ordinary silent handling).
CLAUDE_UNAVAILABLE_MARKER_RE = re.compile(
    r"claude-review-unavailable-v1\s+type=(?P<type>rate_limited|credits_exhausted)"
    r"(?:\s+resets_at=(?P<resets_at>\d+))?")
CLAUDE_UNAVAILABLE_MARKER_AUTHOR = "github-actions[bot]"


@dataclass
class RoundTimes:
    """Round wait bounds — these defaults are the authoritative ones."""
    quiescence: float = float(_env_positive_or_default("BUDDHI_BOT_QUIESCENCE_SECS", 60))
    poll_interval: float = 30.0
    min_bot_wait: float = 420.0
    idle_timeout: float = 900.0
    max_wait_total: float = float(_env_int("BUDDHI_MAX_WAIT_TOTAL", 1800))
    # Beat between posting the round's re-requests and opening the poll window, so
    # the review triggers have time to register before the loop starts polling for
    # their output. Applied only when a summon actually landed.
    register_delay: float = 60.0


# Vendor re-request triggers — env-seamed so a vendor slug rename is config,
# not a source edit. Copilot is re-requested via the review-request API; the
# other three are comment-triggered.
COPILOT_REVIEWER_SLUG = _env_trigger("BUDDHI_TRIGGER_COPILOT", "copilot-pull-request-reviewer[bot]")
TRIGGER_COMMENTS: Dict[str, str] = {
    "gemini": _env_trigger("BUDDHI_TRIGGER_GEMINI", "/gemini review"),
    "codex": _env_trigger("BUDDHI_TRIGGER_CODEX", "@codex review"),
    "claude": _env_trigger("BUDDHI_TRIGGER_CLAUDE", "@claude review"),
}

# The display name the bundled claude-code-review.yml publishes as a PR check
# (line 1: `name: Claude Code Review`). The auth-failure probe resolves the
# Claude run id from `gh pr checks` by matching this name.
CLAUDE_REVIEW_CHECK_NAME = "Claude Code Review"


@dataclass
class BotState:
    last_seen: Optional[float] = None       # driver-clock stamp of the last contribution
    signal: Optional[str] = None            # clean | quota | pr-too-large | errored | retired
    error_created_at: Optional[str] = None  # ISO stamp of the errored signal (comeback rule)


@dataclass
class RunOutcome:
    status: str                 # clean | max-rounds | stopped | needs-human
    rounds: int = 0
    merged: bool = False
    actions: List[ActionResult] = field(default_factory=list)
    # rebase_skip: this hand-back is a dirty/diverged/unverifiable state that must
    #   NEVER be rebased + force-pushed on the way out — a poisoned worktree, a
    #   failed push (a local commit the remote never got), or a red-gate stop with
    #   uncommitted/unpushed residue. Set ONLY at those exits; the manual-landing
    #   exit-rebase honours it and skips entirely (commit_push.exit_rebase + its
    #   own clean-worktree guard are the second line of defence).
    rebase_skip: bool = False


# The §5 parity vocabulary: a run ends in exactly one of three terminal
# dispositions, and parity is graded against this 3-way (NOT the richer internal
# RunOutcome.status). The collapse keys ONLY off the public RunOutcome fields:
#   • merge             — status "clean" AND merged: the loop merged the PR itself
#                         (clean exit + auto-merge opted in).
#   • stop              — status "stopped": the OPERATOR chose to halt the run (a
#                         "Stop" answer to a failed-fix escalation, or a stop
#                         signalled mid-push).
#   • escalate-to-human — everything else: the loop handed the PR BACK for a human
#                         to act. This bucket spans an unanswered business question,
#                         a failed fix awaiting a human, a safety halt (push error /
#                         poisoned worktree — both surface as "needs-human", which
#                         is indistinguishable from an unanswered escalation by the
#                         public fields, so it lands here, not in "stop"),
#                         max-rounds exhaustion, and a clean review the operator
#                         must merge themselves (auto-merge off).
def run_terminal_disposition(outcome: Optional[RunOutcome]) -> str:
    """Collapse a :class:`RunOutcome` into the §5 parity 3-way
    (``merge`` / ``escalate-to-human`` / ``stop``). See the table above for the
    mapping rationale; this is the single source the verdict-parity suite grades
    a run's terminal disposition against."""
    if outcome is None:
        return "escalate-to-human"
    if outcome.status == "clean" and outcome.merged:
        return "merge"
    if outcome.status == "stopped":
        return "stop"
    # needs-human, max-rounds, or a clean-but-unmerged exit — all hand back to a
    # human (answer a question, take over a failed fix, or merge it yourself).
    return "escalate-to-human"


# ---------------------------------------------------------------- console render

# The single display order for every user-facing reviewer list (the "expecting"
# line, the round-summary table): Claude → Copilot → Codex → Gemini. This is a
# DISPLAY order only — it never changes which reviewers run or in what order they
# are summoned.
REVIEWER_ORDER: Tuple[str, ...] = ("claude", "copilot", "codex", "gemini")
_REVIEWER_LABEL: Dict[str, str] = {
    "claude": "Claude", "copilot": "Copilot", "codex": "Codex", "gemini": "Gemini",
}


def _canonical(bots: Iterable[str]) -> List[str]:
    """Order ``bots`` by :data:`REVIEWER_ORDER`; any reviewer outside that list
    keeps its given order, after the known ones. Also DEDUPLICATES (each reviewer
    appears at most once), so a config that lists a reviewer twice never
    double-renders a summary row or double-logs a skip."""
    bots = list(bots)
    known = [b for b in REVIEWER_ORDER if b in bots]
    seen = set(known)
    extra = []
    for b in bots:
        if b not in seen:
            seen.add(b)
            extra.append(b)
    return known + extra


# Classification label → the round-summary table column it tallies under.
_LABEL_COL: Dict[str, str] = {
    "SUBSTANTIVE": "sub",
    "COSMETIC": "cosm",
    "PR_DESCRIPTION": "prdesc",
    "OUTDATED": "outd",
    "INVALID": "inval",
    "BUSINESS_QUESTION": "biz",
    "CLASSIFICATION_FAILED": "fail",
}

# (header, display width) per column, left to right.
_TABLE_COLS: Tuple[Tuple[str, int], ...] = (
    ("Bot", 9), ("Posted", 6), ("Subst", 6), ("Cosm", 5), ("PR-d", 5),
    ("Outd", 5), ("Inval", 6), ("Biz", 4), ("Fail", 5), ("Status", 22),
)
_TABLE_COUNT_KEYS: Tuple[str, ...] = (
    "posted", "sub", "cosm", "prdesc", "outd", "inval", "biz", "fail",
)

# The classification labels that count as a "real finding" — a round in which a
# reviewer posted at least one of these keeps that reviewer in the re-request
# gate; a reviewer whose whole round was other labels is dropped as polish-only.
_REAL_FINDING_LABELS = frozenset({
    "SUBSTANTIVE", "BUSINESS_QUESTION", "CLASSIFICATION_FAILED",
})

# Why a reviewer is not in a round's expected set, keyed by a stable reason code.
# The long form is the honest skip-log line; the short form is the table cell.
_SKIP_LONG: Dict[str, str] = {
    "approved": "voluntarily done (LGTM)",
    "done": "voluntarily done (reviewed — no findings)",
    "retired": "announced its own permanent retirement — never re-requested",
    "quota": "quota exhausted",
    "pr-too-large": "PR too large",
    "errored": "errored (retractable on a newer comment)",
    "rate-limited": "rate-limited (usage window exhausted — re-requested after it resets)",
    "no-change": "every finding dismissed on reassessment — no change applied",
    "polish": "polishing only — no substantive findings left",
    "silent": "silent for a full round — dropped from re-request",
    "excluded": "excluded",
    "not-requested": "not requested (not in the enabled reviewer fleet)",
}
_STATUS_SHORT: Dict[str, str] = {
    # The canonical round-summary label set. Done-for-the-run reviewers split
    # three ways: an EXPLICIT all-clear (the "No issues found." sentinel / the
    # clean-review detector — a sign-off) is "Approved 👍"; a genuine review
    # with zero actionable findings but NO explicit sign-off is "Reviewed — no
    # findings ✓"; a reviewer whose substantive findings were ALL dismissed on
    # reassessment (fixer skip — no change applied) is "Reviewed — no change ✓"
    # (the same ✓ — functionally "reviewed, nothing to do").
    "approved": "Approved 👍",
    "done": "Reviewed — no findings ✓",
    "no-change": "Reviewed — no change ✓",
    # The reviewer announced its OWN PERMANENT SHUTDOWN. Ranked above every
    # other hard cause: it is the only one that NEVER recovers, so it is the
    # honest verdict in this and every later round. NEVER "Active ✅" — before
    # this cause existed the bot reached Active on the POSITIVE "it posted
    # something" signal, so the loop genuinely believed a dead reviewer was
    # engaged.
    "retired": "Retired ⛔",
    "quota": "Quota exhausted ⚠️",
    "pr-too-large": "PR too large 📦",
    "errored": "Could not review ❌",
    "rate-limited": "Rate-limited ⏳",
    "polish": "Polish-only 🧹",
    "silent": "No review posted 🔇",
    "excluded": "excluded",
    # A roster reviewer outside the enabled fleet this run — never summoned, so
    # its row is a quiet "for completeness" entry, distinct from the repo-gate
    # "Not configured (repo) 🔧" (cannot run here) and from "No review posted 🔇"
    # (was expected, stayed silent).
    "not-requested": "Not requested 🙅",
}
# Render-time statuses for reviewers with NO skip key (still expected).
# "Active ✅" only ever means "engaged this round"; an expected reviewer that
# posted nothing renders the same "No review posted 🔇" as a silent drop.
_STATUS_ACTIVE = "Active ✅"
_STATUS_NOT_CONFIGURED = "Not configured (repo) 🔧"

# The carve-out that is NOT a thumbs-up: an "I wasn't able to review …" body is
# a placeholder, not a review. The quota / PR-too-large / errored placeholders
# are filtered upstream (they detect as signals and never become actionable);
# this guards the SAME family phrased in ways those deliberately-narrow regexes
# don't match — it gates ONLY the reviewed-no-findings promotion (the safe
# direction: an over-match merely keeps today's behaviour, the bot stays
# expected), so a no-review apology is never crowned "reviewed — no findings"
# and silently dropped from re-summon.
_NOT_A_REVIEW_RE = re.compile(
    r"(?i)(?:"
    # negation → review/request: "wasn't able to review", "could not review",
    # "can't fulfill your request right now" (real overload copy apologises
    # about the REQUEST, not the review)
    r"\b(?:unable to|not able to|can[’']?t|cannot|won[’']?t|failed to|"
    r"skipped|(?:was|were|is|am|are)n[’']?t|"
    r"(?:could|did|do|does|will|would|has|have|had)(?:n[’']?t| not))\b"
    r"[^.!?\n]{0,60}\b(?:review|request)"
    # review → failure, any verb form: "Review skipped.", "review could not be
    # completed", "The review was not successful.", "Review generation stopped"
    r"|\breviews?\b[^.!?\n]{0,40}"
    r"\b(?:not|skipped|stopped|aborted|cancell?ed|failed)\b"
    # "No review was generated …"
    r"|\bno\s+reviews?\b"
    # zero files reviewed, any word order: "reviewed 0 out of 12 changed
    # files", "reviewed no files", "0 out of 12 files reviewed", "0 files …"
    r"|\breviewed\s+(?:0|no)\s"
    r"|\b0\s+(?:out\s+of\s+\d+\s+)?files?\b"
    # "your/the request could not be processed" — never an overview's PULL
    # request (the lookbehind excludes exactly that noun phrase)
    r"|(?<!pull )\brequests?\b[^.!?\n]{0,40}\b(?:could|can|did|will|would)\s+not\b"
    # "too complex/long/… to review" (too large/big already signals upstream)
    r"|\btoo\s+\w+\s+to\s+review\b"
    # the transient-failure family — overload / timeout / unavailability
    # apologies that never name the review at all
    r"|\btimed?\s+out\b|\bunavailable\b|\bhigh\s+(?:volume|demand)\b"
    r"|\btry\s+again\s+later\b"
    r")"
)


def _strip_cell_emoji(s: str) -> str:
    """Drop colour-emoji glyphs (plus variation selectors and ZWJ) from a table
    cell. A box-drawing table aligns by monospace cell, but a colour emoji renders
    at an inconsistent advance across terminals — one cell here, two there — which
    pushes the right border out of true. Stripping the decorative emoji leaves
    pure narrow text so the rectangle stays exact. CJK (legitimately two cells) is
    kept; only emoji ranges are removed."""
    out = []
    for ch in s:
        o = ord(ch)
        if (0x1F000 <= o <= 0x1FAFF        # pictographic supplementary plane
                or 0x2600 <= o <= 0x27BF    # misc symbols + dingbats
                or 0x2300 <= o <= 0x23FF    # technical (hourglass / watch / …)
                or 0x2B00 <= o <= 0x2BFF    # arrows / stars
                or 0x1F1E6 <= o <= 0x1F1FF  # regional indicators (flags)
                or o in (0xFE0F, 0xFE0E, 0x200D)):  # VS16 / VS15 / ZWJ
            continue
        out.append(ch)
    # Collapse the gap an interior emoji leaves ("a 👍 b" → "a b") and trim the
    # trailing space a end-of-cell emoji leaves; a blank/space-only cell is left
    # untouched.
    return re.sub(r" {2,}", " ", "".join(out)).rstrip() if s.strip() else s


def _display_width(s: str) -> int:
    """Monospace display width: East-Asian wide/fullwidth glyphs count as 2,
    combining marks as 0, everything else as 1."""
    w = 0
    for ch in s:
        if unicodedata.combining(ch):
            continue
        w += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return w


def _pad_cell(text: str, width: int) -> str:
    """Left-justify ``text`` to ``width`` display columns. Anything wider is
    truncated (with an ellipsis) so a cell can never push the right border out."""
    text = str(text)
    if _display_width(text) <= width:
        return text + " " * (width - _display_width(text))
    out = ""
    for ch in text:
        if _display_width(out + ch) > width - 1:  # leave one column for the ellipsis
            break
        out += ch
    out += "…"
    return out + " " * max(0, width - _display_width(out))


def _render_round_table(round_no: int, max_rounds: Optional[int], rows: List[dict]) -> None:
    """Print an aligned per-reviewer round-summary box table to stdout. Each row is
    a dict with ``bot_key``/``label``, the count keys in :data:`_TABLE_COUNT_KEYS`,
    and ``status``. A TOTAL row is appended automatically. Console only."""
    widths = [w for _, w in _TABLE_COLS]
    top = "┌" + "┬".join("─" * (w + 2) for w in widths) + "┐"
    mid = "├" + "┼".join("─" * (w + 2) for w in widths) + "┤"
    bottom = "└" + "┴".join("─" * (w + 2) for w in widths) + "┘"

    def _row(values: Sequence) -> str:
        out = "│"
        for val, w in zip(values, widths):
            out += " " + _pad_cell(_strip_cell_emoji(str(val)), w) + " │"
        return out

    of = f" of {max_rounds}" if max_rounds else ""
    print()
    print(f"Round {round_no}{of} summary")
    print(top)
    print(_row([h for h, _ in _TABLE_COLS]))
    print(mid)
    totals = {k: 0 for k in _TABLE_COUNT_KEYS}
    for r in rows:
        print(_row([r["label"]] + [r.get(k, 0) for k in _TABLE_COUNT_KEYS] + [r.get("status", "")]))
        for k in _TABLE_COUNT_KEYS:
            totals[k] += int(r.get(k, 0))
    print(mid)
    print(_row(["TOTAL"] + [totals[k] for k in _TABLE_COUNT_KEYS] + [""]))
    print(bottom)
    print()


# ----------------------------------------------------------- launch preflight
# Two console gates run BEFORE the round loop (wired from cli._review_pr):
#   • refuse_primary_checkout — never run fixers in the repo's PRIMARY checkout
#     while it sits on the PR branch; any uncommitted fix residue there could
#     strand on the default branch after the PR merges. Require a linked worktree.
#   • enforce_repo_confirmation_gate — reviewer availability is per-repo, so a
#     repo with no confirmed fleet AND no global default to fall back to is
#     refused rather than run on a guessed fleet.
# Both print to the console — no other channel.

# Cross-process refusal contract. When EITHER gate refuses, this exact phrase is
# emitted to stdout (via the gate's automation_notice, captured into the detached
# run-loop's log by launch-review.sh's `>"$LOG" 2>&1`). The launcher's foreground
# liveness-poll greps the log for this literal: a loop that died fast AND carries
# this marker is a startup-gate refusal, so the launcher surfaces a red panel in
# the user's session and exits 2 instead of a false "launched" notice. Keep this
# string in lockstep with the `grep` literal in launch-review.sh — the launcher
# subprocess test (test_launch_refusal_surface.py) imports this constant and
# builds its stub from it so the two can never drift.
REFUSED_TO_LAUNCH_MARKER = "refused to launch"


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _dim(text: str) -> str:
    """``text`` wrapped in the dim SGR when stdout is a colour TTY; plain text
    otherwise (honours ``NO_COLOR`` / ``BUDDHI_LOOP_NO_COLOR`` and non-TTY)."""
    if not _colour_enabled(sys.stdout):
        return text
    return f"\033[2m{text}\033[0m"


def _print_refusal_banner(title: str, body: str) -> None:
    """A loud red bordered console banner. Honours ``NO_COLOR`` /
    ``BUDDHI_LOOP_NO_COLOR`` and a non-TTY stream (the glyph + text still print,
    uncoloured)."""
    use = _colour_enabled(sys.stdout)
    red = "\033[31m" if use else ""
    bold = "\033[1m" if use else ""
    reset = "\033[0m" if use else ""
    bar = "═" * 74
    print(f"\n{red}{bar}{reset}")
    print(f"{red}{bold}✗ {title}{reset}")
    for line in textwrap.wrap(body, 72):
        print(f"{red}  {line}{reset}")
    print(f"{red}{bar}{reset}\n")


def _git_line(argv: Sequence[str], cwd: Optional[str], run) -> Optional[str]:
    """Run a git/gh command and return the first stripped stdout line, or None on
    any non-zero exit / error / empty output. Never raises."""
    try:
        proc = run(list(argv), cwd=cwd)
    except (subprocess.SubprocessError, OSError):
        return None
    if getattr(proc, "returncode", 1) != 0:
        return None
    out = (proc.stdout or "").strip()
    return out.splitlines()[0].strip() if out else None


def _lstat_identity(path: str) -> Optional[tuple]:
    """What ``lstat`` says about the entry at ``path`` itself — kind and permission
    bits, size, modification and change times in nanoseconds, inode and device —
    or None when nothing is there. Two equal readings bracketing a read of the
    entry show nobody wrote, chmodded or replaced it in between: every such change
    moves the change time, which ``utime`` cannot put back the way it can the
    modification time. Any other ``OSError`` propagates to the caller."""
    try:
        info = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return (info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
            info.st_ino, info.st_dev)


def _is_primary_checkout(cwd: str, run) -> bool:
    """True only when ``cwd`` is CONFIRMED to be the repository's PRIMARY working
    tree (the first ``git worktree list --porcelain`` entry), not a linked
    worktree. Any uncertainty (git error, not a repo, path mismatch) → False, so
    a probe failure never hard-blocks a legitimate run ("unknown" = not-primary).
    Compares git toplevels, so a ``cwd`` pointing at a SUBDIRECTORY of the primary
    checkout still resolves as primary."""
    try:
        proc = run(["git", "worktree", "list", "--porcelain"], cwd=cwd)
    except (subprocess.SubprocessError, OSError):
        return False
    if getattr(proc, "returncode", 1) != 0:
        return False
    primary = None
    for line in (proc.stdout or "").splitlines():
        if line.startswith("worktree "):
            primary = line[len("worktree "):].strip()
            break
    if not primary:
        return False
    toplevel = _git_line(["git", "rev-parse", "--show-toplevel"], cwd, run)
    if not toplevel:
        return False
    return os.path.realpath(toplevel) == os.path.realpath(primary)


def _pr_head_branch(pr, repo, cwd, run) -> Optional[str]:
    """The PR's head branch via ``gh pr view``, or None on any failure."""
    argv = ["gh", "pr", "view", str(pr), "--json", "headRefName",
            "-q", ".headRefName"]
    if repo:
        argv += ["-R", repo]
    return _git_line(argv, cwd, run)


# Head-sha seam — the sha in ``$BUDDHI_REVIEW_HEAD_SHA`` short-circuits the gh
# call, mirroring gh_ingest's COMMENTS_JSON_ENV / REACTIONS_JSON_ENV.
HEAD_SHA_ENV = "BUDDHI_REVIEW_HEAD_SHA"


def _pr_head_sha(pr, repo, cwd, run) -> str:
    """The PR's tip commit sha via ``gh api``, or ``""`` on ANY failure (missing
    gh, non-zero exit, empty output). The ONE head-sha reader: the same call
    stamps the polish state at a round's end and re-checks it on an ``--rr-active``
    restore, so write and restore can never disagree about what "the tip" is. An
    empty return is the fail-closed value — the caller never writes a stamp, and
    never restores against one, on an unknown tip."""
    seeded = os.environ.get(HEAD_SHA_ENV)
    if seeded is not None:
        return seeded.strip()
    argv = ["gh", "api", f"repos/{repo or '{owner}/{repo}'}/pulls/{pr}",
            "-q", ".head.sha"]
    return _git_line(argv, cwd, run) or ""


# ─────────────────────────── head-aware merge gate ──────────────────────────
# Two pure (I/O-free) functions ported from the reference loop's P2 gate. The
# caller (:meth:`RoundDriver._head_aware_merge_gate`) fetches the raw review /
# inline lists + the local git head and injects an ``is_ancestor`` closure.

def _genuine_review_shas_by_bot(top_level_reviews, inline_comments):
    """Map each bot key → the set of commit SHAs it GENUINELY reviewed.

    Head-aware refinement of the name-based ``reviewed_ever``: it answers not just
    WHICH bots reviewed but WHICH COMMIT each one reviewed, so the merge gate can
    ask "did a reviewer see the commit being merged?" rather than "did a reviewer
    ever see this PR?".

    A commit sha is credited to a bot only for a GENUINE review — never a can't-
    review placeholder. A quota / PR-too-large / transient-error top-level review
    body is a placeholder (matched regex-only, LLM-free, by
    :func:`detectors.is_placeholder_review_body`), NOT a review of its commit: it
    contributes its ``commit_id`` only when the body is NOT a placeholder AND is
    either non-empty or an explicit ``APPROVED`` (a clean +1 approval carries no
    body but IS a review of its commit; the inline path carries an empty-body
    wrapper review). Inline review comments are unconditionally genuine and anchor
    to ``original_commit_id`` (preferred) / ``commit_id``.

    FAIL-CLOSED: a genuine review whose body ECHOES placeholder vocabulary is
    regex-flagged and its sha dropped, so a false placeholder-match merely
    over-blocks (a recoverable handback), NEVER a false credit of an unreviewed
    head. Pure — the caller fetches the lists."""
    shas: Dict[str, Set[str]] = {}
    for review in (top_level_reviews or []):
        if not isinstance(review, dict):
            continue
        key = detectors.bot_for_login((review.get("user") or {}).get("login", "") or "")
        if not key:
            continue
        commit_id = review.get("commit_id")
        if not commit_id:
            continue
        body = review.get("body", "") or ""
        if not isinstance(body, str):
            # A non-string truthy body (malformed payload / test seam) can't be
            # regex-tested; treat it as empty rather than crashing the regex in
            # is_placeholder_review_body — falls through to the empty-body check
            # below, which fails closed (skip unless the state is APPROVED).
            body = ""
        state = (review.get("state") or "").upper()
        # a status table or can't-review placeholder → never a review of this commit
        if (detectors.review_status((review.get("user") or {}).get("login", ""), body)
                or detectors.is_placeholder_review_body(body)):
            continue
        # empty-body wrapper reviews are ambiguous (a reviewer posts one per inline
        # comment); require a real body OR an explicit APPROVED verdict, so the
        # inline path below carries the empty-wrapper case instead.
        if not body.strip() and state != "APPROVED":
            continue
        shas.setdefault(key, set()).add(commit_id)
    for comment in (inline_comments or []):
        if not isinstance(comment, dict):
            continue
        key = detectors.bot_for_login((comment.get("user") or {}).get("login", "") or "")
        if not key:
            continue
        anchored = comment.get("original_commit_id") or comment.get("commit_id")
        if isinstance(anchored, str) and anchored:
            shas.setdefault(key, set()).add(anchored)
    return shas


def _head_reviewed_blocks_merge(clean_exit, expected_bots, reviewed_shas_by_bot,
                                merged_head, last_substantive_head, is_ancestor):
    """Head-aware (SUBSTANTIVE-STRICT) generalization of the name-based
    never-merge-unreviewed backstop: True iff a would-be clean exit must be demoted
    to a manual handback because the COMMIT BEING MERGED carries substantive changes
    no expected reviewer has reviewed.

    RULE. The gate PASSES iff either:
      (1) some expected reviewer's genuine review is anchored to ``merged_head``
          (a reviewer reviewed the exact commit being merged), OR
      (2) some expected reviewer's genuine review is anchored to a commit R in the
          range ``[last_substantive_head, merged_head]`` — i.e. every commit after
          the most-recent reviewed head is one of THIS run's cosmetic-only fixes.

    ``last_substantive_head`` is the PR head after this run's most recent SUBSTANTIVE
    push, initialized to the process-start head; a commit whose provenance this run
    cannot establish (a prior crashed run's commits sit at/before process-start) is
    therefore SUBSTANTIVE and blocks (fail closed). A stale review of an OLDER head
    can never satisfy the gate once a substantive fix lands on top — the closing of
    the stale-approval hole a name-only gate leaves open.

    Fails closed at every step: an empty reviewed set blocks (nobody reviewed
    anything); an ``is_ancestor`` that errors / cannot resolve a sha returns False,
    so a reviewed sha it cannot place never grants a pass. Empty ``expected_bots``
    (the --rr-none / by-design zero-fleet case) short-circuits to False (no block),
    the deliberate lift. ``is_ancestor(a, b)`` must return True when ``a`` is an
    ancestor of OR equal to ``b``. Pure — no I/O."""
    if not (clean_exit and expected_bots and merged_head and last_substantive_head):
        return False
    reviewed: Set[str] = set()
    for bot in expected_bots:
        reviewed |= set(reviewed_shas_by_bot.get(bot) or set())
    if not reviewed:
        # No expected reviewer genuinely reviewed ANY commit — block.
        return True
    if merged_head in reviewed:
        # (1) a reviewer reviewed the exact commit being merged.
        return False
    for sha in reviewed:
        # (2) a reviewer reviewed a commit at/after the last substantive head and
        # at/before the merged head → the only commits it does not cover are this
        # run's cosmetic-only fixes → safe to merge.
        if is_ancestor(last_substantive_head, sha) and is_ancestor(sha, merged_head):
            return False
    return True


def refuse_primary_checkout(pr, repo, cwd, *, run=None,
                            notice: Callable[..., str] = automation_notice) -> Optional[str]:
    """Refuse to launch when ``cwd`` is the repo's PRIMARY checkout sitting on the
    PR head branch — fixers must run in a dedicated linked worktree, never a
    checkout whose uncommitted residue could strand on the default branch when it
    is switched back after the PR merges. Returns the refusal reason (the caller
    aborts) after printing a loud banner + a ``✗ [auto]`` console notice, or None
    to proceed. Fails OPEN on any uncertainty (git/gh error, detached HEAD,
    branch mismatch) so a legitimate run is never hard-blocked. Bypass:
    ``BUDDHI_ALLOW_PRIMARY_CHECKOUT=1``. Console only."""
    if _env_flag("BUDDHI_ALLOW_PRIMARY_CHECKOUT"):
        return None
    cwd = cwd or os.getcwd()
    run = run or commit_push._default_run
    if not _is_primary_checkout(cwd, run):
        return None
    head = _pr_head_branch(pr, repo, cwd, run)
    current = _git_line(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd, run)
    # Only the "primary checkout ON the PR head branch" case is dangerous; any
    # unknown (no head / detached / branch mismatch) proceeds.
    if not head or not current or head != current:
        return None
    reason = (
        f"Preflight check (a pre-launch safety check) failed — the loop is "
        f"pointed at the PRIMARY checkout ({cwd}), which is sitting "
        f"on the PR head branch {head}. Running fixers there risks leaking an "
        f"uncommitted fix edit onto the default branch after the PR merges. "
        f"Launch from a dedicated per-PR worktree (the open-pr / review-pr "
        f"flow builds one), or set BUDDHI_ALLOW_PRIMARY_CHECKOUT=1 to override.")
    _print_refusal_banner(f"PREFLIGHT — PRIMARY CHECKOUT — {repo or 'this repo'} on {head}", reason)
    notice("primary-checkout gate",
           f"{REFUSED_TO_LAUNCH_MARKER} in the primary checkout on {head} — fixers "
           f"need a dedicated worktree", status="stop",
           hint="run via open-pr / review-pr; bypass: BUDDHI_ALLOW_PRIMARY_CHECKOUT=1")
    return reason


def enforce_repo_confirmation_gate(repo, cfg, *, exit_fn=sys.exit,
                                   notice: Callable[..., str] = automation_notice) -> None:
    # exit_fn is injectable for unit tests (pass a raising stub or a spy); the
    # default sys.exit is intentional — the gate is wired exclusively from
    # cli._review_pr, so process-exit here is the correct outcome.  The module
    # comment above this block explains why both preflight gates live in
    # round_driver (testability, cohesion) rather than in cli.py.
    """Fail-closed unconfirmed-repo gate (console only). Reviewer availability is
    per-repo, so a repo with NO confirmed reviewer fleet AND no global default to
    fall back to is refused (loud banner + ``✗ [auto]`` notice + ``exit_fn(2)``).
    A repo with a global default proceeds on it with a ``⚠ [auto]`` fallback
    notice; a confirmed repo, ``repo=None``, or a probe error is a silent no-op.
    Bypass: ``BUDDHI_ALLOW_UNCONFIRMED_REPO=1`` (runs on the built-in defaults)."""
    allow = _env_flag("BUDDHI_ALLOW_UNCONFIRMED_REPO")
    try:
        unconfirmed = bool(repo) and repo_entry(cfg, repo) is None
        has_default = has_global_default(cfg)
    except Exception:
        return
    if not unconfirmed:
        return
    if not has_default and not allow:
        _print_refusal_banner(
            f"PREFLIGHT — REPO NOT CONFIRMED — {repo}",
            f"Preflight check (a pre-launch safety check) failed — "
            f"{repo} has no confirmed reviewer fleet and no global default to "
            f"fall back to. Reviewers are set up per repo, so the loop will not "
            f"guess a fleet for a repo you have not configured. Confirm reviewers "
            f"for {repo} (run the setup wizard), or set "
            f"BUDDHI_ALLOW_UNCONFIRMED_REPO=1 to run with the built-in defaults.")
        notice("repo-config gate",
               f"{REFUSED_TO_LAUNCH_MARKER} on {repo} — no confirmed reviewer fleet "
               f"and no global default", status="stop",
               hint="confirm reviewers via the setup wizard; "
                    "bypass: BUDDHI_ALLOW_UNCONFIRMED_REPO=1")
        exit_fn(2)
        return  # reached only if exit_fn is a non-raising test double
    # Proceeding on a fallback fleet — a convenience action taken without a
    # per-repo confirm, so record it on the ⚙ [auto] trail.
    fleet = ", ".join(active_reviewers(cfg, repo)) or "none"
    notice("repo-config fallback",
           f"{repo} has no confirmed reviewer fleet — using "
           + ("the global default" if has_default else "the built-in defaults")
           + f" ({fleet})", status="fallback",
           hint="confirm a per-repo fleet via the setup wizard")


class RoundDriver:
    def __init__(
        self,
        pr: str,
        *,
        repo: Optional[str] = None,
        cwd: Optional[str] = None,
        cfg: Optional[dict] = None,
        adapter: Optional[ReviewAdapter] = None,
        classify_runner: Callable[[str], str],
        fix_dispatch: Optional[FixDispatch] = None,
        clean_llm: Optional[Callable[[str], Optional[dict]]] = None,
        quota_llm: Optional[Callable[[str], Optional[dict]]] = None,
        fetch: Optional[Callable[..., List[Comment]]] = None,
        reactions_fetch: Optional[Callable[..., List["gh_ingest.Reaction"]]] = None,
        threads_fetch: Optional[Callable[..., List["gh_ingest.ReviewThread"]]] = None,
        resolve_thread: Optional[Callable[..., bool]] = None,
        reviews_fetch: Optional[Callable[..., Optional[List[dict]]]] = None,
        inline_fetch: Optional[Callable[..., Optional[List[dict]]]] = None,
        issue_fetch: Optional[Callable[..., Optional[List[dict]]]] = None,
        gh_run: Optional[Callable[..., "subprocess.CompletedProcess[str]"]] = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] = _utcnow,
        sleep: Callable[[float], None] = time.sleep,
        notice: Callable[..., str] = automation_notice,
        times: Optional[RoundTimes] = None,
        max_rounds: Optional[int] = None,
        diff_lines: Optional[int] = None,
        auto_merge: bool = False,
        rr: bool = False,
        rr_active: bool = False,
        rr_none: bool = False,
        preflight: bool = True,
        push: bool = True,
        test_gate: bool = True,
        answer_waiter: Optional[Callable[..., Dict[str, Optional[str]]]] = None,
        protections_fetch: Optional[Callable[[], Optional[str]]] = None,
        reply_post: Optional[Callable[..., bool]] = None,
        login_fetch: Optional[Callable[[], Optional[str]]] = None,
    ) -> None:
        self.pr = str(pr)
        self.repo = repo
        self.cwd = cwd or os.getcwd()
        # Lazily resolved by _polish_repo_key(): the owner/repo polish_state is
        # keyed on, memoized once per run so a bare (--repo-less) invocation does
        # not shell out to `gh repo view` on every read/write/clear.
        self._polish_repo_resolved = False
        self._polish_repo_cache: Optional[str] = None
        # True once an --rr-active restart has RESTORED a persisted polish verdict at
        # the current tip: this run's authority to CLEAR that verdict. A restored
        # reviewer that later posts a substantive finding is demoted out of
        # self.polishing (see _update_polishing), so _persist_polish_state must be
        # allowed to overwrite the now-invalid record with the empty set even on an
        # unadvanced HEAD — otherwise the stale verdict is restored again next restart.
        self._polish_restored = False
        self.cfg = cfg if cfg is not None else load_config()
        # An unconfirmed repo (no repos[<repo>] entry) with NO global default to
        # fall back to is running purely on the built-in default fleet. This flag
        # drives ONLY the one-time operator console notice below — it is a repo-
        # REGISTRATION fact, orthogonal to any per-reviewer availability, so it no
        # longer paints the round table (which would falsely badge the
        # undetectable Copilot/Codex/Gemini "Not configured"). The per-reviewer
        # table badge is driven by _repo_gate_excluded instead. The common
        # confirmed / global-default install is NOT flagged. (The launch gate only
        # lets this state through under the BUDDHI_ALLOW_UNCONFIRMED_REPO bypass.)
        self._repo_unconfigured = (
            bool(self.repo)
            and repo_entry(self.cfg, self.repo) is None
            and not has_global_default(self.cfg)
        )
        self.adapter = adapter or ReviewAdapter()
        self.classify_runner = classify_runner
        self.fix_dispatch = fix_dispatch
        self.clean_llm = clean_llm
        # The quota-detector seam (same shape as clean_llm): enables the tier-2
        # quota check for wording the deterministic regex misses. Left None in
        # tests → deterministic-only classification.
        self.quota_llm = quota_llm
        self.fetch = fetch or gh_ingest.fetch_comments
        # The PR-body reactions reader (same injectable/env-seamed shape as
        # ``fetch``): a bare +1 from a reviewer is a voluntarily-done signal that
        # never arrives as a comment, so it is read here instead.
        self.fetch_reactions = reactions_fetch or gh_ingest.fetch_reactions
        # The review-thread reader + resolver (same injectable/env-seamed shape as
        # ``fetch``): the pre-merge thread gate reads GitHub's per-thread resolved
        # state through ``fetch_threads`` and marks the run's own handled threads
        # resolved through ``resolve_thread``.
        self.fetch_threads = threads_fetch or gh_ingest.fetch_review_threads
        self.resolve_thread = resolve_thread or gh_ingest.resolve_review_thread
        # Head-aware merge-gate readers (same injectable/env-seamed shape): the RAW
        # review / inline payloads carry the server-set commit_id / original_commit_id
        # the gate maps to per-commit review anchoring — data the Comment ingest
        # drops. Each returns None on a gh failure so the gate fails CLOSED (blocks).
        self.reviews_fetch = reviews_fetch or gh_ingest.fetch_top_level_reviews
        self.inline_fetch = inline_fetch or gh_ingest.fetch_inline_comments
        self.issue_fetch = issue_fetch or gh_ingest.fetch_issue_comments
        # commit_push's runner accepts both cwd= and timeout=, so one injected
        # fake covers every gh/git/test spawn the driver makes.
        self.gh_run = gh_run or commit_push._default_run
        self.clock = clock
        self.wall_clock = wall_clock
        self.sleep = sleep
        self.notice = notice
        # ── Per-reviewer repo-availability gate ───────────────────────────────
        # Badge a reviewer that posted no review by what the loop can ACTUALLY,
        # RELIABLY detect with its user token. Only Claude is detectable (a
        # user-scoped Contents-API GET of claude-code-review.yml), so the gate set
        # can hold only "claude". It is populated ONCE before round 1 (see
        # _populate_repo_gate) and is monotonic for the run — never re-evaluated or
        # cleared mid-round. Empty until the probe runs.
        self._repo_gate_excluded: Set[str] = set()
        self._repo_gate_probed = False
        # Preserve the operator cue that a repo was never registered in Buddhi.
        # The per-reviewer gate badges ONLY Claude, so retiring the old blanket
        # "Not configured (repo)" table badge — which painted ALL four reviewers,
        # including the undetectable Copilot/Codex/Gemini — removes the only signal
        # that a repo has no confirmed fleet. Re-emit that signal ONCE here, as a
        # console notice (NOT a per-round table badge). Under the launch gate an
        # unregistered repo with no global default only reaches driver
        # construction via BUDDHI_ALLOW_UNCONFIRMED_REPO, so this cue rides that
        # bypass path.
        if self._repo_unconfigured:
            self.notice(
                "repo not registered",
                f"{self.repo} has no confirmed reviewer fleet and no global "
                f"default — running on the built-in default fleet. Reviewer "
                f"availability is only detectable for Claude here; a silent "
                f"Copilot/Codex/Gemini row reads 'No review posted', not "
                f"'Not configured'.",
                status="fallback",
                hint="confirm reviewers via the setup wizard",
            )
        self.times = times or RoundTimes()
        # Round budget: an explicit value wins; otherwise BUDDHI_MAX_ROUNDS env,
        # then auto-size from the diff (uncapped), then the fallback.
        self.max_rounds = resolve_max_rounds(max_rounds, diff_lines=diff_lines)
        self.auto_merge = auto_merge
        self.rr = rr
        self.rr_active = rr_active
        # --rr-none: summon nobody, poll nobody. expected_bots() returns [] so no
        # reviewer is nudged/polled/waited-on; existing comments are still fixed
        # (the first _wait_for_quiescence ingest returns them and all([]) quiesces
        # instantly), then _clean_exit merges even with zero reviews (when auto_merge
        # is set) — the one explicit lift of the never-merge-unreviewed block.
        self.rr_none = rr_none
        # Whether to snapshot the PR's pre-existing review state before round 1
        # (see _preflight_snapshot). On by default — a launched loop always meets
        # a PR that may already carry reviews. Off only skips that pre-pass; the
        # round loop is unchanged. The --rr / --rr-none modes skip preflight (they
        # redefine round 1 themselves); --rr-active runs it through
        # _rr_active_restore, the restart reconstruction.
        self.preflight = preflight
        self.push = push
        self.test_gate = test_gate
        self.answer_waiter = answer_waiter or escalation_wait.wait_for_delivered

        self.store = self.adapter.store
        self.done: Set[str] = set()           # voluntarily-done (clean review OR round-end promotion)
        # The explicit all-clear subset of `done` — reviewers whose clean
        # review the detector caught. Tracked as a set of its own (not just
        # BotState.signal) because a LATER hard signal (quota / errored /
        # PR-too-large placeholder) overwrites the mutable signal; the
        # sign-off already happened, so its "Approved 👍" label must not be
        # demoted to "Reviewed — no findings ✓" by a placeholder's arrival.
        self.approved: Set[str] = set()
        # Soft, run-scoped exclusion sets kept on the driver (NOT the ReviewStore
        # hard buckets), so they never touch the SAFETY / hard-cause reporting.
        # Cleared by --rr (re-requests everyone):
        #   polishing     — a reviewer whose round posted only non-substantive
        #                   comments (nothing left to fix); dropped from re-request.
        self.polishing: Set[str] = set()
        #   reviewed_no_change — a reviewer whose substantive comment(s) this
        #                   round were ALL dismissed on reassessment (fixer
        #                   skip — no change applied); dropped from re-request
        #                   so the run never loops re-asking a reviewer whose
        #                   findings it has already judged not worth changing.
        self.reviewed_no_change: Set[str] = set()
        # NOT cleared by --rr — a silent drop persists for the run; re-inclusion
        # fires in _classify_signal() when the bot posts a new comment mid-run:
        #   silent_dropped — a reviewer expected yet silent for a full round;
        #                   silence is not approval, so it is dropped mid-run.
        self.silent_dropped: Set[str] = set()
        self.bots: Dict[str, BotState] = {}
        self.processed_ids: Set[str] = set()
        # ── PR-state snapshot machinery ───────────────────────────────────────
        # _preflight_batch: actionable comments already on the PR before round 1
        #   (folded through _classify_signal at run start), processed in round 1
        #   without a poll window. Consumed once — cleared when round 1 reads it.
        self._preflight_batch: List[Comment] = []
        # _preflight_responders: every bot that posted ANYTHING at preflight
        #   (clean / finding / hard signal). Round 1 does not poll or re-summon
        #   these — they already gave their verdict this run and won't re-post
        #   until re-requested after a fix — so an already-reviewed PR never burns
        #   the min-bot wait. Their attendance is credited via responded_ever.
        self._preflight_responders: Set[str] = set()
        # _preflight_seen: every bot that posted ANYTHING at preflight (a verdict
        #   OR mere chatter). A chatter-only bot is NOT a responder (round 1 still
        #   polls it), but it WAS seen — round 1 stamps it seen so it quiesces on
        #   the normal window rather than holding the round open as a never-seen
        #   bot would (matching how a fresh-launch round treats a bot that spoke).
        self._preflight_seen: Set[str] = set()
        # _restart_reverify_ids: ids of the pre-existing findings folded by the
        #   --rr-active RESTART snapshot (empty on every other launch). A finding
        #   here that round 1's fixer reports `skipped-already-fixed` was fixed and
        #   PUSHED by the killed run but never re-reviewed — its reviewer must be
        #   re-requested to verify the fixed head, NOT folded to reviewed-no-change
        #   (which would let the clean exit merge the unverified fix). Round 1 only:
        #   later rounds carry fresh comment ids, so a reviewer that re-posts the
        #   same finding still drops to reviewed-no-change normally (no re-ask loop).
        self._restart_reverify_ids: Set[str] = set()
        # _reaction_baseline: reaction ids considered STALE — captured at
        #   preflight and re-captured before every re-request. A +1 whose id is in
        #   this set was left before the current review round (an earlier commit /
        #   a prior round) and never marks a bot done; a +1 with a fresh id does.
        #   None (the initial value) means "no baseline has been established yet"
        #   — DISTINCT from an empty set ("captured, zero reactions present"). A
        #   fold never treats any +1 as fresh while the baseline is None, so a
        #   failed capture can never let a stale +1 masquerade as fresh (fail
        #   closed, never fail open with no baseline).
        self._reaction_baseline: Optional[Set[str]] = None
        # _reaction_done: subset of `done` added via a +1 reaction fold (not a
        #   text-based clean review). Used by the between-rounds quota re-check to
        #   apply the ungated LLM pass even to reaction-done bots — their comment
        #   texts were NOT checked for quota in-round, so a novel-wording quota
        #   message the keyword gate missed must still be catchable here. Cleared
        #   by --rr alongside done / approved.
        self._reaction_done: Set[str] = set()
        # _round_baseline: per-bot comment/review ids known through the end of the
        #   last completed round (preflight seeds round 1's). An item whose id is
        #   NOT in its bot's baseline is new-since-the-last-re-request — the only
        #   items the between-rounds quota re-check reconsiders. Run-scoped.
        self._round_baseline: Dict[str, Set[str]] = {}
        # _round_new_comments: the fresh comments the CURRENT round's poll ingested
        #   (new since the last poll, by processed_ids). Reset each round; feeds
        #   the between-rounds quota re-check.
        self._round_new_comments: List[Comment] = []
        # _rate_limited_until: bot → the UTC datetime its provider usage
        #   window resets (from a workflow rate_limited marker). While an
        #   entry is present the bot is excluded from re-request; the timed
        #   comeback pops it once the reset instant passes. datetime.min
        #   marks an unknown reset → the plain next-round retry.
        self._rate_limited_until: Dict[str, datetime] = {}
        # _rederived_approval_stamps: bot → the effective stamp (updated_at or
        #   created_at) of the DATED sign-off _rederive_prior_approvals folded on
        #   an --rr-active restart. It is the recency yardstick a rate-limit marker
        #   with no reset time is measured against in _scan_unavailable_markers: an
        #   unknown-reset marker that pre-dates this sign-off is stale history (the
        #   window cleared, claude re-reviewed and approved after it), so it must not
        #   un-crown the approval. Empty on a default launch and for a bare-+1 fold
        #   (no dated message to compare) → the marker un-crowns as before.
        self._rederived_approval_stamps: Dict[str, Optional[str]] = {}
        # _restore_signal_stamps: bot → the timestamp the head-aware gate date-anchors
        #   an --rr-active re-derived sign-off on (its latest message's effective
        #   stamp, or a bare +1's reaction time). None → UNANCHORABLE: the gate will
        #   not credit that sign-off with reviewing the current head.
        self._restore_signal_stamps: Dict[str, Optional[str]] = {}
        self.actions: List[ActionResult] = []
        self._failed_fixes: Dict[Tuple[str, str, int], str] = {}  # see _note_failed_fixes

        # ── F5 run-cumulative review tracking (the SAFETY gate + silent-reviewer
        # warning) ──────────────────────────────────────────────────────────────
        # reviewed_ever: reviewers that GENUINELY reviewed this run — a clean
        #   approval / "No issues found." sentinel OR an actionable comment that
        #   flowed to the kernel. Accumulated in REAL TIME in _classify_signal.
        #   Quota / PR-too-large / errored placeholders are caught upstream (they
        #   detect as signals and return before the actionable add), so a
        #   placeholder can NEVER land here — it is a response, not a review.
        self.reviewed_ever: Set[str] = set()
        # responded_ever: reviewers that posted ANYTHING in any round (comment,
        #   clean approval, OR a quota/error placeholder). A single response in
        #   any round permanently protects a reviewer from the silent warning.
        self.responded_ever: Set[str] = set()
        # _retired: reviewers that announced their OWN PERMANENT SHUTDOWN
        #   ("…has been sunset. All code review activity has officially ceased.").
        #   The ONLY cause that is PERMANENT FOR THE RUN — nothing retracts it
        #   (contrast the errored cause, which a later genuine review clears via
        #   the comeback rule) — and it does two jobs:
        #     * the store's PERMANENT exclusion tier stops the loop summoning a
        #       reviewer that can never answer, so no round burns a trigger
        #       comment and a poll window on it;
        #     * it is subtracted from `reviewed_ever` at every merge-gate site
        #       (see _genuine_reviewers). A retirement notice is a RESPONSE, never
        #       a REVIEW: the message says the reviewer will never review again.
        #       Without the subtraction the bot flowed into `reviewed_ever` AND
        #       kept a `_clean_signal_head` anchor, so a reviewer announcing "all
        #       code review activity has officially ceased" contributed a "this
        #       bot reviewed the merged commit" signal to the
        #       never-merge-unreviewed gate — and on a repo where it is the ONLY
        #       configured reviewer, the gate then auto-merges code nobody read.
        self._retired: Set[str] = set()
        # requested_ever: reviewers the loop successfully re-requested at least
        #   once — so silence is the reviewer's, not a failed summon.
        self.requested_ever: Set[str] = set()
        # silent_rounds: per-reviewer count of rounds it was expected yet silent
        #   (drives the "never responded across N rounds" message).
        self.silent_rounds: Dict[str, int] = {}
        # _run_start_fleet: the expected fleet snapshotted at run start — the
        #   non-empty check that distinguishes "no reviewers by design" (quiet)
        #   from "reviewers expected but none reviewed" (loud block).
        self._run_start_fleet: Set[str] = set()
        # ── F2 head-aware merge gate state ────────────────────────────────────
        # _process_start_head: the local git HEAD at run start (immutable anchor).
        #   Everything already on the PR when this run began — a prior crashed run's
        #   fixes included — is unknown-provenance ⇒ treated as SUBSTANTIVE.
        self._process_start_head: Optional[str] = None
        # _last_substantive_head: the PR head after this run's most recent
        #   SUBSTANTIVE push; init to _process_start_head, advanced only on a
        #   substantive round — or on a round whose commit carried changes no fixer
        #   of that round made (already uncommitted in the worktree when it began,
        #   or written there while it ran), or whenever the head holds a commit the
        #   loop did not make itself (:meth:`_absorb_foreign_head`). Every commit
        #   after it is a loop-authored cosmetic-only fix holding only its own
        #   fixers' output. None (unresolvable local head) → the gate BLOCKS
        #   (fail-closed).
        self._last_substantive_head: Optional[str] = None
        # _own_commits: every commit this run's own commit step created and pushed
        #   (the round's ``commit_and_push``). The only commits allowed to sit between
        #   the boundary and the head being merged: anything else there — a fixer
        #   that committed (and pushed) by itself, an operator's commit, a rebase —
        #   moves the boundary onto the head (:meth:`_absorb_foreign_head`).
        self._own_commits: Set[str] = set()
        # _pushed_heads: every head a push by this run left on the PR branch. A head
        #   in it is on GitHub even while GitHub's API still reports an earlier one
        #   (the PR's head sha trails a push by a moment), so reviewers asked now see
        #   it.
        self._pushed_heads: Set[str] = set()
        # _vouched_head: the head the last :meth:`_commit_carries_foreign` call found
        #   to hold exactly what the round's fixers left on disk, else None.
        self._vouched_head: Optional[str] = None
        # _absorbed_head: the local head the last :meth:`_absorb_foreign_head` call
        #   checked; None when it could not be read (the boundary is then unset and
        #   the gate blocks) or when the PR's head on GitHub is a commit this
        #   worktree does not hold (the run hands back). The clean exit's merge gate
        #   judges exactly this head: a commit landing in the checkout after the
        #   check read it was never checked, so the re-read of the head just before
        #   the merge finds it moved and blocks.
        self._absorbed_head: Optional[str] = None
        # _carry_head: the boundary this run advanced to — a head carrying changes
        #   no reviewer had seen (a SUBSTANTIVE fix, a commit that carried content
        #   no fixer of its round wrote, or a commit the loop did not make). None
        #   until a round advances the boundary.
        #   While the merge gate still finds no review at or after it, every exit
        #   that would end the run looks for a fallback reviewer to ask
        #   (_readmit_fallback_reviewers).
        self._carry_head: Optional[str] = None
        # _fallback_readmitted: the reviewers already taken back for _carry_head —
        #   each is re-admitted at most once per carrying head, which is what bounds
        #   the fallback. Reset whenever a new carrying head is pushed.
        self._fallback_readmitted: Set[str] = set()
        # _round_review_head: the head reviewers check out this round, captured at
        #   its START (the loop pushes only at round end): the local HEAD when the
        #   PR on GitHub shows it too, else the PR's head on GitHub, else None
        #   (:meth:`_published_review_head`). A FRESH sha-less clean signal (approval
        #   reaction / issue-channel "no findings" sentinel — no commit_id) anchors
        #   here, to the commit the bot was actually asked to review; a local commit
        #   GitHub does not have is never credited with a review.
        self._round_review_head: Optional[str] = None
        # _round_review_head_time: the COMMITTER DATE of _round_review_head — the
        #   FRESHNESS CUTOFF a sha-less clean signal must post-date before it may be
        #   anchored to that commit. A signal older than the commit reviewed an
        #   EARLIER head, so crediting it would merge code nobody reviewed. None
        #   (unreadable) → nothing can be date-anchored to this head (fail-closed).
        self._round_review_head_time: Optional[str] = None
        # _round_summon_time: wall-clock instant this round SUMMONED reviewers against
        #   _round_review_head. The second half of the freshness cutoff: a commit
        #   exists (and is committer-dated) before it is pushed and before anyone is
        #   asked to review it, so a sign-off must post-date the SUMMON, not merely the
        #   commit, to be a response to it. None before any summon (preflight /
        #   restore), where the committer date alone is the cutoff.
        self._round_summon_time: Optional[datetime] = None
        # _clean_signal_head: bot → the head a PROVABLY-FRESH sha-less clean signal
        #   reviewed. Freshness (not "has no earlier real review") is the
        #   discriminator; the gate then setdefault-UNIONs these with the raw
        #   per-commit shas, exactly like the reference loop.
        self._clean_signal_head: Dict[str, str] = {}
        # ── Reviews the loop asked for (status-table reviewers only) ──────────
        # _asked: bot → {commit it was asked about: driver-clock time of the first
        #   ask}. _status_tables: the status tables in the latest comment read —
        #   kept out of the comments the loop acts on, since a table is never a
        #   review. _waived_noted: commits whose timed exception was announced.
        #   _review_still_running: the last merge gate blocked on a running review.
        #   _status_table_seen: reviewers whose own table was read this run — they
        #   are at work, so never reported as silent or not installed.
        self._asked: Dict[str, Dict[str, float]] = {}
        self._status_tables: List[Comment] = []
        self._status_table_seen: Set[str] = set()
        self._waived_noted: Set[str] = set()
        self._review_still_running = False
        # _premerge_ci_red: set when the pre-merge CI gate failed at a clean exit
        #   (the label-gated poll went red/never-settled, OR the non-label
        #   mergeability gate saw a failing/never-settling check) — used so a
        #   manual-landing rebase reports the honest state ("CI is red — merge at
        #   your discretion") instead of "ready to merge".
        self._premerge_ci_red: bool = False
        # _thread_gate_block_reason: set when the pre-merge thread gate blocked a
        #   clean exit — the string captures WHY it blocked ("a review thread is
        #   still unresolved", "could not check review threads (no owner/repo
        #   configured)", …). None when the gate never fired or the PR is merge-
        #   ready. Used so the manual-landing hand-back reports the honest reason.
        self._thread_gate_block_reason: Optional[str] = None
        # _handled_inline_ids: ids of the INLINE review comments the run genuinely
        #   finished (a resolving disposition). A review thread's ROOT is always an
        #   inline comment (a PullRequestReviewComment), a DISTINCT GitHub id
        #   namespace from review-body / conversation comments — so the thread gate
        #   matches thread roots against ONLY these ids, never a review-body id that
        #   could numerically collide with (and wrongly resolve) a human's thread.
        self._handled_inline_ids: Set[str] = set()
        # _claude_trigger_failed: True once an "@claude review" summon failed to
        #   post and was never later re-posted successfully. Drives the additive
        #   #g9a NOTIFICATION (never a block): a clean exit where the loop's
        #   primary reviewer never saw the code yet another reviewer did.
        self._claude_trigger_failed: bool = False
        # _silent_noted: bots that have already received the once-per-run per-round
        #   silent-reviewer guidance note (the dim [reviewer-silent] prerequisite
        #   hint that precedes the run-end persistent-silent banner).
        self._silent_noted: Set[str] = set()
        # ── Protections the PR description lists ("Protections this PR must keep")
        # protections_fetch() → the PR body ("" for an empty one) or None on a
        #   failed read. None disables the feature: no reading, no holds, every
        #   prompt and decision exactly as before.
        self.protections_fetch = protections_fetch
        # reply_post(root_id, body, *, inline) → True once GitHub accepted a reply
        #   on that root's review thread (inline) or on the PR conversation.
        self.reply_post = reply_post or (
            lambda root_id, body, *, inline: gh_ingest.post_protection_reply(
                self.pr, root_id, body, inline=inline, repo=self.repo, cwd=self.cwd,
                run=self.gh_run))
        # login_fetch() → the account the loop posts as, which alone may author a
        #   decision record the restore trusts.
        self.login_fetch = login_fetch or (
            lambda: gh_ingest.fetch_authenticated_login(cwd=self.cwd, run=self.gh_run))
        self._login_cache: Optional[str] = None
        # The run's last successful reading, and the one pinned for this round.
        self._protections_last_good: Optional[protections.Snapshot] = None
        self._round_protections: Optional[protections.Snapshot] = None
        self._protection_warned: Set[str] = set()   # W5 / W6 / W7, once per run
        # root comment id → its owner hold (protections.make_protection_hold),
        #   plus the request it holds and where its thread lives.
        self._protection_holds: Dict[str, dict] = {}
        # root → every (comment, result) its hold holds, which an Allow re-dispatches;
        #   a None result = restored from the comment a record names.
        self._protection_sources: Dict[str, List[Tuple[Comment, Optional[CommentResult]]]] = {}
        self._protection_ask_roots: Dict[str, str] = {}   # ask id → root, asked this run
        # This round's fixer-output fingerprint as an Allow re-dispatch keeps it
        #   current (:meth:`_redispatch_fix`): None once any part of it is unreadable
        #   or the tree changed outside the loop's own fixers. Only tracked while
        #   ``_round_fingerprinting`` (a round that started clean and pushes).
        self._round_fixer_output: Optional[Tuple[str, Dict[str, tuple]]] = None
        self._round_fingerprinting = False
        # True when the thread history or the loop's login could not be read: a hold
        #   may exist that the run cannot see, so merging waits.
        self._protection_history_unknown = False
        # A hold may stand: the latest reads show a record marker (whoever wrote it,
        #   valid or not), or one that would show it failed.
        self._history_may_hold = False
        self._kept_roots: Set[str] = set()       # Keep decided: the gate may resolve
        # inline comment id → (its thread root, its latest final) for every request
        #   the run processed: a kept or allowed thread is the run's to close only
        #   once every request it processed on that thread reached a resolved final.
        self._inline_finals: Dict[str, Tuple[str, str]] = {}
        self._round_held_ids: Set[str] = set()   # comment ids held this round
        self._edits_deferred = False             # a reviewer edit was held back unmade
        self._unsettled_roots: Set[str] = set()  # threads holding a request no hold names
        # Inline comment ids whose fix this round exists only in the worktree: not
        #   yet committed and pushed, so not yet on the PR.
        self._unpublished_fixed: Set[str] = set()
        # Kept threads whose resolution waits for this round's push: closing one
        #   before its fix is published would leave a resolved thread on the PR
        #   that a red gate or a hand-back keeps the fix from ever reaching.
        self._deferred_kept_roots: Set[str] = set()

    # ------------------------------------------------------------------ state

    def expected_bots(self) -> List[str]:
        """The expected-bot gate: enabled reviewers minus voluntarily-done, minus
        the soft driver drops (polish-only + silent + reviewed-no-change), minus the derived union of
        the three hard exclusion buckets."""
        if self.rr_none:
            # --rr-none: the operator asked for zero reviewers — so nobody is
            # expected. An empty set means _summon targets nobody, the poll never
            # waits (all([]) quiesces at once), and _run_start_fleet is empty,
            # which the _clean_exit rr-none gates read as an intentional (not
            # accidental) no-review merge.
            return []
        return [
            b for b in active_reviewers(self.cfg, self.repo)
            if b not in self.done
            and b not in self.polishing
            and b not in self.reviewed_no_change
            and b not in self.silent_dropped
            and b not in self._rate_limited_until
            and not self.store.is_excluded(b)
        ]

    def _bot_state(self, bot: str) -> BotState:
        return self.bots.setdefault(bot, BotState())

    def _genuine_reviewers(self) -> Set[str]:
        """``reviewed_ever`` minus the reviewers that announced their own
        PERMANENT retirement — the set every never-merge-unreviewed decision
        must read instead of ``reviewed_ever`` directly.

        The subtraction is applied HERE, at read time, rather than only at
        detection time, on purpose. :meth:`_record_retired` already discards the
        bot from ``reviewed_ever`` the moment the notice is classified, but
        several later paths re-add to that set from their own sources — the
        --rr-active restore fold, the reaction fold, an actionable comment — and
        a retirement notice must never be re-credited by any of them. Reading
        the difference makes the property hold for every writer, present and
        future, instead of depending on each one remembering to check.

        A retirement notice IS a response (``responded_ever`` still counts it,
        so the reviewer is not also reported as wastefully silent) but is NEVER
        a review: the message says the reviewer will never review again."""
        return self.reviewed_ever - self._retired

    def _record_retired(self, bot: str) -> None:
        """Record ``bot`` as PERMANENTLY RETIRED for this run and strip every
        review credit it may already hold.

        Two effects, both required:

        * the PERMANENT exclusion tier (never the transient one — nothing
          retracts this cause, and ``errored_comeback`` must not be able to
          reach it) drops the bot out of :meth:`expected_bots`, so the loop
          stops summoning a reviewer that can never answer;
        * every credit it already earned is revoked — its ``reviewed_ever``
          entry, its head-aware ``_clean_signal_head`` anchor, and any
          voluntarily-done / approved crown a clean-looking earlier message won
          it. A service that has announced its own shutdown did not review the
          code being merged, so none of those may survive into the merge gate.
          (:meth:`_genuine_reviewers` enforces the same property against later
          writers; this is the eager half.)"""
        st = self._bot_state(bot)
        st.signal = detectors.SIGNAL_RETIRED
        # Clear any pending errored stamp. The errored COMEBACK keys off
        # ``error_created_at is not None`` alone, so a bot that errored earlier
        # in the run and later announced its retirement would have its
        # ``signal`` reset to None by the first review-output comment processed
        # after the notice — leaving the summary row reading "excluded" instead
        # of "Retired ⛔". Safety is unaffected either way (``_retired`` and the
        # PERMANENT exclusion tier are what the merge gate and the summon gate
        # read, and neither is retractable), but the reported cause must stay
        # the honest one.
        st.error_created_at = None
        self._retired.add(bot)
        self.store.exclude_permanent(bot)
        self.reviewed_ever.discard(bot)
        self._clean_signal_head.pop(bot, None)
        self.done.discard(bot)
        self.approved.discard(bot)
        self._reaction_done.discard(bot)  # keep in sync with done
        self.notice(
            "exclusion",
            f"{bot} excluded for the run: it announced its own permanent "
            f"retirement — a retirement notice is not a review, and this is "
            f"never retracted. Turn this reviewer off in your config so future "
            f"runs stop summoning it",
            status="skip")

    # ----------------------------------------------------- skip reason + summary

    def _skip_key(self, bot: str) -> Optional[str]:
        """Why ``bot`` is not in this round's expected set → a stable reason code,
        or None when it is still expected (active). Done-for-the-run splits on
        HOW the reviewer got there: an explicit all-clear (the clean-review
        signal — sentinel / LGTM) is "approved"; the round-end promotion (a
        genuine review with zero findings and no sign-off) is "done"."""
        st = self._bot_state(bot)
        if bot in self.approved or st.signal == detectors.SIGNAL_CLEAN:
            return "approved"
        if bot in self.done:
            return "done"
        if bot in self.reviewed_no_change:
            return "no-change"
        if st.signal == detectors.SIGNAL_RETIRED:
            # Ranked FIRST among the hard causes because it is the only
            # PERMANENT one: quota / rate-limit recover on a clock, PR-too-large
            # recovers if the diff shrinks, and errored is round-scoped and
            # retractable by design. A retirement notice is true in this round
            # and in every round after it, so no other cause may mask it. It
            # stays BELOW the completed-review outcomes above: a genuine review
            # from an EARLIER round is a real review and outranks it.
            return "retired"
        if st.signal == detectors.SIGNAL_QUOTA:
            return "quota"
        if st.signal == detectors.SIGNAL_PR_TOO_LARGE:
            return "pr-too-large"
        if st.signal == detectors.SIGNAL_ERRORED:
            return "errored"
        if st.signal == detectors.SIGNAL_RATE_LIMITED:
            return "rate-limited"
        if bot in self.polishing:
            return "polish"
        if bot in self.silent_dropped:
            return "silent"
        if self.store.is_excluded(bot):
            return "excluded"
        if bot not in active_reviewers(self.cfg, self.repo):
            # Outside the enabled fleet — never summoned this run. Deliberately
            # the LOWEST-priority reason: any real state above (a sign-off, a
            # posted placeholder, a round-end demotion) outranks it, so a bot
            # that engaged anyway is never masked as merely not-requested.
            return "not-requested"
        return None

    def _log_skipped(self, expected: Sequence[str]) -> None:
        """Honest skip-reason logging: for every enabled reviewer NOT waited on
        this round, say WHY (done / quota / PR-too-large / errored / excluded) so
        a shorter expected set never reads as a silent disappearance."""
        expected_set = set(expected)
        for bot in _canonical(active_reviewers(self.cfg, self.repo)):
            if bot in expected_set:
                continue
            reason = _SKIP_LONG.get(self._skip_key(bot), "not expected")
            print(f"[round] skipping {bot}: {reason}")

    def _bot_status_text(self, bot: str, *, expected: Optional[Sequence[str]] = None,
                         posted: int = 0) -> str:
        """The round-summary Status cell for ``bot``.

        ``expected`` is THIS round's expected set as computed at round start
        (before any mid-round exclusion), ``posted`` this round's classified-
        comment count for ``bot`` — both feed the round-scoping of the errored
        label below. ``expected=None`` (a caller with no round context) keeps
        the label un-scoped."""
        key = self._skip_key(bot)
        if key is None:
            if self._bot_state(bot).last_seen is not None:
                return _STATUS_ACTIVE  # engaged this round
            # Idle reviewer, no lifecycle signal. Badge ONLY what the loop can
            # reliably detect per-reviewer with its user token. Claude alone is
            # detectable (a Contents-API GET of claude-code-review.yml), so an
            # absent workflow puts "claude" in _repo_gate_excluded → "Not
            # configured (repo) 🔧". Copilot/Codex/Gemini are NEVER in that set —
            # Copilot's summon 422 is overloaded (enabled-but-busy vs not-enabled,
            # and can succeed-silently, cli/cli#11245) and a Codex/Gemini App
            # install needs an App JWT the loop's user token cannot mint (GET
            # repos/{repo}/installation → 404) — so their silence is the ONLY
            # honest signal and MUST stay "No review posted 🔇", never a "Not
            # configured" the loop cannot verify.
            return (_STATUS_NOT_CONFIGURED if bot in self._repo_gate_excluded
                    else _STATUS_SHORT["silent"])
        if key == "not-requested" and self._bot_state(bot).last_seen is not None:
            # A not-summoned reviewer that posted anyway THIS round is engaged,
            # not absent — activity earns the same "Active ✅" an expected
            # reviewer gets, never the not-requested fallback.
            return _STATUS_ACTIVE
        if (key == "errored" and expected is not None
                and bot not in expected and posted == 0
                and self._bot_state(bot).last_seen is None):
            # ROUND-SCOPED (round-2 mislabel incident, 2026-07-04): "Could not
            # review ❌" describes an EVENT — the round's attempt produced an
            # error placeholder. In LATER rounds the bot is deliberately NOT
            # re-summoned (expected_bots subtracts the errored exclusion), so
            # the honest per-round verdict is "Not requested 🙅" — the same
            # rendering every other skipped bot gets (e.g. polish-only).
            # Unlike quota / PR-too-large — persistent STATE that stays true
            # each round — a transient error says nothing about a round in
            # which the bot never ran. In the round the error fired, the bot
            # is still in the round-START expected set, so the label renders
            # there. Two arms keep it honest when the bot DID act this round
            # without being expected: ``posted`` (a classified comment — a
            # genuine one retracts via the comeback before the table renders)
            # and ``last_seen`` (any contribution this round, reset per round
            # in _wait_for_quiescence — e.g. a re-posted error placeholder,
            # which is seen but not a classified comment). Either keeps
            # "Could not review ❌"; only a round the bot truly sat out reads
            # "Not requested 🙅".
            return _STATUS_SHORT["not-requested"]
        return _STATUS_SHORT.get(key, key)

    def _round_table_rows(self, actionable: Sequence[Comment],
                          results: Sequence[CommentResult],
                          expected: Optional[Sequence[str]] = None) -> List[dict]:
        """One summary row per reviewer (canonical order) from this round's
        classified comments + each reviewer's terminal status. The table is the
        COMPLETE view: every built-in reviewer gets a row every round — one
        outside the enabled fleet renders "Not requested 🙅" — plus a row for any
        reviewer that actually posted. Display only: summoning, polling, and
        expectation stay on the enabled fleet. ``expected`` is this round's
        round-start expected set (round-scopes the errored label)."""
        counts: Dict[str, Dict[str, int]] = {}
        for c, r in zip(actionable, results):
            bot = detectors.bot_for_login(c.source)
            if bot is None:
                continue
            d = counts.setdefault(bot, {})
            d["posted"] = d.get("posted", 0) + 1
            # A request held on a listed protection is the owner's question, whatever
            # its classifier label said.
            col = ("biz" if c.id in self._round_held_ids
                   else _LABEL_COL.get(r.classification.label))
            if col:
                d[col] = d.get(col, 0) + 1
        rows: List[dict] = []
        roster = _canonical(list(REVIEWER_ORDER)
                            + list(active_reviewers(self.cfg, self.repo))
                            + list(counts))
        for bot in roster:
            d = counts.get(bot, {})
            row = {"bot_key": bot, "label": _REVIEWER_LABEL.get(bot, bot.capitalize()),
                   "status": self._bot_status_text(
                       bot, expected=expected, posted=d.get("posted", 0))}
            for k in _TABLE_COUNT_KEYS:
                row[k] = d.get(k, 0)
            rows.append(row)
        return rows

    def _render_round(self, round_no: int, actionable: Sequence[Comment],
                      results: Sequence[CommentResult],
                      expected: Optional[Sequence[str]] = None) -> None:
        _render_round_table(round_no, self.max_rounds,
                             self._round_table_rows(actionable, results, expected))
        if expected is not None:
            self._emit_silent_reviewer_guidance(expected)

    def _emit_silent_reviewer_guidance(self, expected: Sequence[str]) -> None:
        """#50: a dim, once-per-run guidance NOTE for a reviewer that was expected
        this round yet posted nothing — the prerequisite-setup hint that precedes
        the run-end persistent-silent banner. Fires only for a GENUINELY-expected
        reviewer (summoned, or ``auto_on_open``): a reviewer that responded, is
        excluded for a known reason (quota / errored / rate-limited), or was never
        summonable is skipped. The wording forks on ``auto_on_open`` (summoned in
        round 1 vs. expected to review on PR open). This is guidance, not a status
        cell — the round table already renders such a reviewer "No review posted 🔇"."""
        for bot in _canonical(expected):
            if bot in self._silent_noted or bot in self._status_table_seen:
                continue
            if self._bot_state(bot).last_seen is not None:
                continue  # responded this round → not silent
            if self.store.is_excluded(bot) or bot in self._rate_limited_until:
                continue  # a known cause (quota / errored / rate-limited), not a setup gap
            if not self._was_review_expected(bot):
                continue  # never summonable → don't nag
            self._silent_noted.add(bot)
            label = _REVIEWER_LABEL.get(bot, bot.capitalize())
            try:
                auto = bool(auto_on_open(self.cfg, bot, self.repo))
            except Exception:
                auto = False
            if auto:
                note = (f"{label} is enabled but posted nothing within its review "
                        f"window. It is configured to review on PR open (not summoned "
                        f"by the loop), so confirm its prerequisites (app / plan / "
                        f"workflow / secret, whichever applies) are set on this repo "
                        f"AND that automatic review on open is actually enabled here.")
            else:
                note = (f"{label} was summoned this round but posted nothing. A silence "
                        f"here usually means its prerequisite setup is incomplete — "
                        f"confirm the app / plan / workflow / secret / trigger for this "
                        f"reviewer is configured on this repo.")
            print(_dim(f"  [reviewer-silent] {note}"))

    # ------------------------------------------------------------- re-request

    def _summon(self, round_no: int, expected: Sequence[str]) -> None:
        """Round 1 summons only ``auto_on_open: false`` reviewers (the others
        already review on PR open), resolved PER-REPO from the loop's bound repo
        so a reviewer's auto-review setting can differ across repos. ``--rr`` and
        ``--rr-active`` both widen round 1 to re-request the whole expected set —
        bots don't re-review an existing PR spontaneously, so the flag's
        re-request half must actually fire (``--rr-active`` additionally exits
        clean when nothing is active, handled in ``run``). Rounds ≥2 re-request
        every still-expected bot.

        After the re-requests are posted, wait ``register_delay`` for the review
        triggers to register before the caller opens the poll window — but only
        when a summon actually landed (an all-``auto_on_open`` round-1 with no
        summon does not wait)."""
        if round_no == 1:
            targets = [
                b for b in expected
                if self.rr or self.rr_active or not auto_on_open(self.cfg, b, self.repo)
            ]
        else:
            targets = list(expected)
        # NB: a list comprehension, not any(...) — every target must be summoned;
        # any() would short-circuit on the first success and skip the rest.
        summoned = [self._request_review(bot) for bot in targets]
        if any(summoned) and self.times.register_delay > 0:
            self.sleep(self.times.register_delay)

    def _request_review(self, bot: str) -> bool:
        """Post ``bot``'s re-request trigger. Returns True iff the trigger
        actually landed (so the caller knows whether to wait out the register
        delay)."""
        if bot == "copilot":
            argv = [
                "gh", "api", "-X", "POST",
                f"repos/{self.repo or '{owner}/{repo}'}/pulls/{self.pr}/requested_reviewers",
                "-f", f"reviewers[]={COPILOT_REVIEWER_SLUG}",
            ]
        else:
            trigger = TRIGGER_COMMENTS.get(bot)
            if not trigger:
                return False
            argv = ["gh", "pr", "comment", self.pr, "--body", trigger]
            if self.repo:
                argv += ["-R", self.repo]
        try:
            proc = self.gh_run(argv, cwd=self.cwd)
            if proc.returncode != 0:
                self.notice("re-request", f"{bot} re-request failed: "
                            f"{(proc.stderr or '').strip()[:120]}", status="fallback")
                if bot == "claude":
                    self._claude_trigger_failed = True  # #g9a: primary reviewer not summoned
                return False
            # The summon landed — so a later silence is the reviewer's, not a
            # failed request (never flag a bot we could not actually summon).
            self.requested_ever.add(bot)
            if bot in detectors.STATUS_TABLE_READERS:
                self._record_ask(bot, self._local_head_sha())
            if bot == "claude":
                self._claude_trigger_failed = False  # a later success clears the flag
            return True
        except (subprocess.SubprocessError, OSError) as exc:
            self.notice("re-request", f"{bot} re-request failed: {exc}", status="fallback")
            if bot == "claude":
                self._claude_trigger_failed = True
            return False

    # ------------------------------------------------- asked reviews in flight

    def _record_ask(self, bot: str, sha: Optional[str]) -> None:
        """Note that ``bot`` was asked to review ``sha``, keeping the first time."""
        if sha:
            self._asked.setdefault(bot, {}).setdefault(sha, self.clock())

    def _binding_asks(self, head: Optional[str]) -> Dict[str, Dict[str, float]]:
        """The asks that bind a merge of ``head``: those about it, or about a commit
        at or after the last substantive head and before it — a later cosmetic push
        does not release the review asked for on the fix."""
        boundary = self._last_substantive_head
        binding: Dict[str, Dict[str, float]] = {}
        for bot, asks in self._asked.items():
            for sha, at in asks.items():
                if sha == head or (boundary and head and self._is_ancestor(boundary, sha)
                                   and self._is_ancestor(sha, head)):
                    binding.setdefault(bot, {})[sha] = at
        return binding

    def _running_reviews(self, posts: Iterable[Tuple[str, str]],
                         asks: Dict[str, Dict[str, float]]
                         ) -> Dict[str, Dict[str, float]]:
        """The part of ``asks`` whose reviewer's own status table, among the
        ``(login, body)`` ``posts``, says that review is still running."""
        running: Dict[str, Dict[str, float]] = {}
        for login, body in posts:
            state = detectors.review_status(login, body)
            if not state:
                continue
            bot, status, commit = state
            if status != "running" or not commit:
                continue
            for sha, at in asks.get(bot, {}).items():
                if sha.startswith(commit):
                    running.setdefault(bot, {})[sha] = at
        return running

    # ------------------------------------------------------------- quiescence

    def _quiesced(self, bot: str, now: float, round_start: float) -> bool:
        st = self._bot_state(bot)
        if st.signal is not None or bot in self.done or self.store.is_excluded(bot):
            return True
        if st.last_seen is not None:
            return (now - st.last_seen) >= self.times.quiescence
        # A bot NOT seen this round never self-quiesces — it holds the round open
        # so a slow reviewer's output is never skipped past. The round is bounded
        # instead by the idle-timeout (after MIN_BOT_WAIT) and the max-wait
        # ceiling in _wait_for_quiescence.
        return False

    def _ingest_new(self) -> List[Comment]:
        comments = self.fetch(self.pr, repo=self.repo, cwd=self.cwd)
        # A record marker read here, whoever wrote it, may stand for a hold.
        if any(protections.MARKER in (c.text or "") for c in comments):
            self._history_may_hold = True
        # A status table is set aside here, so it is never a comment to act on, a
        # sign-off, or a reviewer's response; only its status is read.
        self._status_tables = [c for c in comments
                               if detectors.review_status(c.source, c.text)]
        self._status_table_seen.update(
            detectors.review_status(c.source, c.text)[0] for c in self._status_tables)
        fresh = [c for c in comments
                 if c.id not in self.processed_ids and c not in self._status_tables]
        for c in fresh:
            self.processed_ids.add(c.id)
        return fresh

    def _scan_unavailable_markers(self, fresh: Sequence[Comment]) -> None:
        """Act on a workflow-posted Claude usage-limit marker in this batch.

        The claude-code-review.yml workflow (managed-version 2) posts ONE marker
        PR comment when its Claude run died on a usage limit — a state that
        otherwise reads as plain reviewer silence and burns the full poll window.
        Only a comment authored EXACTLY by github-actions[bot] is trusted (a PR
        participant pasting the marker text cannot gate the reviewer). The free
        loop acts on ``type=rate_limited`` ONLY: it records the reset instant and
        releases claude from the wait so the window is not burned; the timed
        comeback re-summons it once the reset passes. ``type=credits_exhausted``
        is not acted on here (no billing-mode split) — logged and ignored,
        so claude falls through to the ordinary silent handling."""
        newest = None  # (parsed_datetime_or_None, match, created_at_str)
        for c in fresh:
            if c.source != CLAUDE_UNAVAILABLE_MARKER_AUTHOR:
                continue
            m = CLAUDE_UNAVAILABLE_MARKER_RE.search(c.text or "")
            if not m:
                continue
            key = _parse_iso(c.created_at)
            if newest is None or (key is not None and (newest[0] is None or key > newest[0])):
                newest = (key, m, c.created_at)
        if newest is None:
            return
        m = newest[1]
        mtype = m.group("type")
        if mtype != "rate_limited":
            self.notice("claude-review-unavailable",
                        f"marker type={mtype} ignored (the free loop handles "
                        f"rate_limited only)", status="skip")
            return
        # No early-return on "claude in done" here. An --rr-active restart re-derives a
        # PRIOR clean approval into done BEFORE this scan runs (see _rr_active_restore),
        # and a live marker that post-dates that approval means claude was re-requested
        # after signing off and hit the usage limit — so the approval is for a head it
        # never got to re-review. Recording the marker (and un-crowning below) lets the
        # never-merge-unreviewed gate see claude as PENDING rather than approved. The
        # stale-marker guard below still drops a marker whose window already reset, so a
        # genuine post-reset approval (claude cannot approve while rate-limited) is safe.
        epoch = int(m.group("resets_at") or 0)
        until = None
        # Guard the conversion: an implausibly large epoch (a future ms-scale
        # resetsAt from an SDK format change would pass the workflow's
        # digits-only sanitizer) makes datetime.fromtimestamp raise; this runs in
        # the poll hot path, so degrade a bad epoch to the unknown-reset
        # next-round-retry path rather than crash the run.
        if 0 < epoch <= 4102444800:  # <= year 2100 in seconds
            try:
                until = datetime.fromtimestamp(epoch, timezone.utc)
            except (ValueError, OverflowError, OSError):
                until = None
        if until is not None:
            when = until.isoformat()
            comeback = f"re-summons claude in the first round after {when}"
            # Stale marker: the reset window already elapsed before this loop
            # saw it. Quiescing the round on a past epoch would prematurely
            # close a round that may still have a real review in-flight.
            if until <= self.wall_clock():
                self.notice("claude-rate-limited",
                            f"stale rate-limit marker (resets_at {when} already "
                            f"elapsed) — ignoring", status="skip")
                return
        else:
            # No reset time in the marker, so the stale-window check above cannot
            # run — fall back to comparing the marker's post time against claude's
            # re-derived sign-off. An unknown-reset marker that PRE-DATES that
            # approval is stale history: the window cleared, claude re-reviewed and
            # signed off AFTER it, and un-crowning would discard a genuine verdict
            # for a head claude did review. Treat it exactly like the stale-window
            # marker above — ignore it (no un-crown, no _rate_limited_until entry, so
            # _rr_active_restore's own un-crown loop leaves the approval intact). A
            # live marker still un-crowns: one newer than the sign-off, and the poll's
            # fresh marker (no re-derived sign-off recorded → nothing to compare).
            # _strictly_newer is conservative (an unparseable/undated stamp on either
            # side → False → the marker un-crowns), matching the fail-safe direction.
            sign_off = self._rederived_approval_stamps.get("claude")
            if _strictly_newer(sign_off, newest[2]):
                self.notice("claude-rate-limited",
                            f"stale rate-limit marker (posted {newest[2]}, before "
                            f"claude's later sign-off {sign_off}) — ignoring", status="skip")
                return
            until = datetime.min.replace(tzinfo=timezone.utc)
            when = "an unknown time"
            comeback = "retries claude next round (no reset time in the marker)"
        # A live marker supersedes a sign-off an --rr-active restart (or an earlier
        # round) already folded into done/approved: un-crown claude so its stale
        # approval cannot feed reviewed_ever and satisfy the never-merge-unreviewed
        # gate for a head it never reviewed. The clean-fold in _classify_signal skips a
        # bot already in _rate_limited_until, so the preflight snapshot does not re-crown
        # it, and _rr_active_restore's un-crown loop drops it from the local
        # approved/restored sets so the reviewed_ever fold there does not re-add it.
        self.done.discard("claude")
        self.approved.discard("claude")
        self.polishing.discard("claude")
        self._reaction_done.discard("claude")
        self.reviewed_ever.discard("claude")
        # …and its head-aware anchor: a rate-limited claude did not review the current
        # head. The gate's reviewed_ever filter already excludes it, but dropping the
        # anchor here means a later genuine re-review cannot silently re-admit a STALE
        # one alongside it.
        self._clean_signal_head.pop("claude", None)
        self._rate_limited_until["claude"] = until
        self._bot_state("claude").signal = detectors.SIGNAL_RATE_LIMITED
        self.notice("claude-rate-limited",
                    f"subscription usage window exhausted (workflow marker) — "
                    f"released from this round's wait; resets {when}",
                    status="fallback", hint=comeback)

    def _apply_rate_limit_comeback(self) -> None:
        """Round-boundary comeback: pop every rate-limited bot whose reset instant
        has passed (datetime.min pops on the FIRST boundary → the plain next-round
        retry) and clear its released signal so it re-enters ``expected_bots``."""
        now = self.wall_clock()
        for bot in sorted(b for b, until in self._rate_limited_until.items() if until <= now):
            self._rate_limited_until.pop(bot, None)
            st = self._bot_state(bot)
            if st.signal == detectors.SIGNAL_RATE_LIMITED:
                st.signal = None
            # The rate-limit round quiesces without a real review from the bot,
            # so _record_round_attendance adds it to silent_dropped. Clear that
            # here so expected_bots() re-admits the bot after the reset.
            self.silent_dropped.discard(bot)
            self.silent_rounds[bot] = 0
            self.notice("rate-limited-comeback",
                        f"{bot} usage window has reset — re-requesting", status="done")

    # -------------------------------------------------------- reaction signals

    def _capture_reaction_baseline(self) -> None:
        """Snapshot the reaction ids currently on the PR as the STALE set. A +1
        whose id is in this baseline was left before the current re-request (an
        earlier commit or a prior round) and never marks a bot done; a +1 with a
        fresh id (added after this snapshot) does. Called at preflight and before
        every re-request. On a fetch error the baseline is set to None so the fold
        stays fail-closed until the next successful snapshot — a stale +1 that
        landed after the last good capture cannot masquerade as fresh."""
        try:
            reactions = self.fetch_reactions(self.pr, repo=self.repo, cwd=self.cwd)
        except (subprocess.SubprocessError, OSError, RuntimeError):
            self._reaction_baseline = None
            return
        self._reaction_baseline = {r.id for r in reactions}

    def _anchor_clean_signal(self, bot: str, *, stamp: Optional[str] = None,
                             proven_fresh: bool = False) -> None:
        """Record, for the head-aware merge gate, the head a bot's sha-less clean
        signal reviewed — an approval ``+1`` reaction, an issue-channel "No issues
        found." sentinel, or an --rr-active restored verdict — none of which carries
        a commit_id the raw review fetch could anchor.

        The anchor is the round-review head, and the signal must be shown to have
        actually reviewed it. A signal may only be anchored to a commit it demonstrably reviewed; crediting
        an older signal would merge code no reviewer ever saw (the stale-approval /
        crash-restart hole this gate exists to close). Without it, that is shown by:

        * a ``stamp`` at/after the CUTOFF — the LATER of the head's committer date and
          the instant this round SUMMONED reviewers against it. The committer date
          alone is not enough: a commit exists before it is pushed and before anyone is
          asked to look at it, so a sign-off computed against the PREVIOUS head but
          posted after the new commit was authored would otherwise be credited to a
          head it never saw. A sign-off predating the summon cannot be a response to it.
        * ``proven_fresh=True`` — a STRUCTURAL proof, which SHORT-CIRCUITS the date
          test: the reaction baseline (a ``+1`` whose id was absent from the snapshot
          taken immediately before this round's summon must have arrived after it).
          That is a clock-free ORDERING fact observed locally, and it is strictly
          stronger than the date test, which compares a GitHub ``created_at`` against a
          LOCAL ``git`` committer date and a LOCAL wall clock. Letting that cross-clock
          comparison veto the ordering proof would refuse an anchor to a genuinely
          fresh ``+1`` purely because GitHub's clock trails ours — i.e. the SAME signal
          would be accepted with no timestamp and refused with one, so more evidence
          would yield the worse outcome.

        An UNDATED signal with no structural proof is UNANCHORABLE and dropped, as is
        any signal when the head, its commit time, or the comparison is unusable.
        Dropping merely costs a handback; crediting it would cost an unreviewed merge.

        ACCEPTED RESIDUAL — a date is evidence, not proof. Post-dating the cutoff shows
        a signal COULD have reviewed this head, never that it DID, and the exposure
        differs by CALLER:

        * IN-ROUND folds (a summon floor is set): a reviewer run that started against
          the previous head and posts only after this round's trigger — a review in
          flight across the round boundary — is indistinguishable by any timestamp from
          a genuine response, and is credited. Bounded by needing a reviewer slower than
          a full fix+push+summon cycle, and the head in question is one this run just
          built.
        * PREFLIGHT / --rr-active RESTORE (no summon has happened, so no floor): the
          only bar is the head's COMMITTER DATE (``git show -s --format=%cI``), and the
          head is whatever local git points at — which may be an OUTSIDE commit (a human
          push, a rebase) the loop did not build. Any sha-less sign-off newer than that
          committer date is credited, and for an outside commit the commit→visible gap
          is unbounded.

        Note also that every date test here is CROSS-CLOCK — a GitHub ``created_at``
        against a local committer date and a local wall clock — so clock skew shifts
        the bar in both directions. It can only ever cost an anchor (a handback), never
        grant one, because a skew that matters makes the stamp look OLDER.

        Closing either would require refusing sha-less signals outright on any head the
        run advanced to, which is precisely the loop's MAINLINE — every actionable
        finding is inline, so a findings bot's later clean sign-off is sha-less by
        construction — and would hand back nearly every PR that ever had a finding. A
        reviewer that posts a COMMIT-ANCHORED review instead is unaffected either way:
        the raw fetch reads its sha directly and no inference is involved."""
        head = self._round_review_head
        if not head:
            return
        if not proven_fresh:
            ts = _parse_iso(stamp)
            if ts is None:
                return              # undated and unproven → unanchorable
            cutoff = _parse_iso(self._round_review_head_time)
            if cutoff is None:
                return              # cannot establish what the head's own date is
            try:
                if self._round_summon_time is not None:
                    cutoff = max(cutoff, self._round_summon_time)
                if ts < cutoff:
                    return          # predates the head / the summon → not a response
            except TypeError:
                return              # naive-vs-aware mix → unanchorable, fail closed
        self._clean_signal_head[bot] = head

    def _fold_reactions(self, now: float) -> bool:
        """Fetch the PR's reactions and fold every FRESH ``+1`` (id not in the
        stale baseline) from a recognized reviewer login into the SAME clean-review
        outcome the sentinel uses — the bot is voluntarily done (``Approved 👍``).
        A +1 NEVER overrides a hard cause (quota / PR-too-large / errored) or an
        already-recorded signal: the bot's state is checked first, exactly like the
        clean-review path. Returns True iff a fresh +1 was folded (round activity).
        Fail-CLOSED when no baseline has been established (``None``): without a
        real stale snapshot, fresh cannot be told from stale, so nothing is folded.
        Also fail-closed (no fold) on this fetch's own error."""
        if self._reaction_baseline is None:
            return False  # no baseline yet → cannot distinguish fresh from stale
        try:
            reactions = self.fetch_reactions(self.pr, repo=self.repo, cwd=self.cwd)
        except (subprocess.SubprocessError, OSError, RuntimeError):
            return False
        folded = False
        for r in reactions:
            if r.content != "+1" or r.id in self._reaction_baseline:
                continue  # not a thumbs-up, or a stale +1 from an earlier round
            bot = detectors.bot_for_login(r.source)
            if bot is None:
                continue
            st = self._bot_state(bot)
            # A +1 defers to any recorded state: a hard signal (quota / errored /
            # PR-too-large), an existing clean sign-off, or an already-done bot.
            if st.signal is not None or bot in self.done or self.store.is_excluded(bot):
                continue
            st.last_seen = now
            self.done.add(bot)
            self._reaction_done.add(bot)    # mark as reaction-done for quota re-check
            self.approved.add(bot)          # hard causes (quota/errored/PR-too-large) can still evict this
            st.signal = detectors.SIGNAL_CLEAN
            self.reviewed_ever.add(bot)     # a +1 IS a genuine clean review
            # Sha-less, but STRUCTURALLY fresh: this +1's id was absent from the
            # pre-summon baseline, so it arrived during THIS round and therefore saw
            # this round's head. That is a stronger proof than its timestamp.
            self._anchor_clean_signal(bot, stamp=r.created_at, proven_fresh=True)
            self.responded_ever.add(bot)
            if bot in self.silent_dropped:
                self.silent_dropped.discard(bot)
            folded = True
            print(f"[reaction] {bot}: +1 — voluntarily done")
        return folded

    # ----------------------------------------------------- round-baseline re-check

    def _note_baseline(self, comments: Sequence[Comment]) -> None:
        """Record each comment's id under its bot in the per-bot round baseline —
        the set of ids known through the end of the round that just ran (preflight
        seeds round 1's). Items already here are never re-checked for quota; items
        that arrive after are new-since-the-last-re-request."""
        for c in comments:
            bot = detectors.bot_for_login(c.source)
            if bot is not None:
                self._round_baseline.setdefault(bot, set()).add(c.id)

    def _recheck_quota_between_rounds(self, fresh: Sequence[Comment]) -> None:
        """Between-round quota re-check over this round's new-since-baseline items.

        The poll's inline quota detector reaches the model ONLY when the keyword
        gate fires (hot-path economy), so a quota message with novel wording can
        be classified as an ordinary finding in-round. Left unre-checked, the loop
        would keep re-requesting a bot that already signalled it is unavailable.
        This runs the landed LLM quota tier (``self.quota_llm`` — never a new
        model role) UNGATED over each still-expected, not-yet-excluded bot's
        new-since-baseline items; a quota verdict excludes the bot for the run and
        retracts its (mis-recorded) review from the merge gate. No-op when
        ``quota_llm`` is unset (deterministic runs are unchanged)."""
        if self.quota_llm is None:
            return
        for c in fresh:
            bot = detectors.bot_for_login(c.source)
            if bot is None:
                continue
            if c.id in self._round_baseline.get(bot, set()):
                continue  # known before this round's re-request — already handled
            if bot in self.done and bot not in self._reaction_done:
                continue  # text-based clean sign-off already passed quota check in-round
            st = self._bot_state(bot)
            already_excluded = self.store.is_excluded(bot)
            # Fast skip only when there is nothing left to do: already hard-excluded
            # AND not lingering in reviewed_ever. Do NOT skip merely because a
            # signal is set — a bot hard-excluded by ANOTHER comment in this batch
            # can still carry a novel-wording quota message the poll mis-recorded as
            # a review, and that entry must be purged or it satisfies the merge gate.
            if already_excluded and bot not in self.reviewed_ever:
                continue
            if detectors.quota_exhausted_via_llm(c.text, self.quota_llm):
                if not already_excluded:
                    self.store.exclude_quota(bot)
                    st.signal = detectors.SIGNAL_QUOTA
                # A quota message is never a review — drop the entry the poll
                # mis-recorded so it can never satisfy the never-merge gate, even
                # when the bot is already excluded for another comment this batch.
                self.reviewed_ever.discard(bot)
                # Drop its head-aware anchor too — same reason as the rate-limit
                # release: a quota message is not a review of any head.
                self._clean_signal_head.pop(bot, None)
                self.done.discard(bot)           # quota hard-cause evicts any prior clean fold
                self.approved.discard(bot)       # quota hard-cause wins over any prior +1 fold
                self._reaction_done.discard(bot)  # keep in sync with done
                self.notice("exclusion",
                            f"{bot} excluded for the run: quota exhausted "
                            f"(detected on a between-rounds re-check)", status="skip")

    def _classify_signal(self, comment: Comment, now: float,
                         batch_finding_stamps: Optional[Dict[str, List[Optional[str]]]] = None,
                         superseded: bool = False,
                         ) -> Optional[str]:
        """Fold one fresh comment into the per-bot state. Returns the bot name
        when the comment is ACTIONABLE (must flow to the kernel), else None.
        ``batch_finding_stamps`` — per-bot ``created_at`` stamps of the inline
        findings in the SAME fetch batch (computed by the poll loop) — feeds
        the errored record-time check: a review that arrives WITH same-instant
        findings is a completed review, never an error placeholder. Stamps
        (not a bare bot set), so a STALE finding swept up by round 1's
        full-history first poll can never shield a genuinely NEW placeholder.

        ``superseded`` — a strictly NEWER message from the same bot exists in this
        batch, so a clean-review verdict in THIS comment is stale and must not fold
        the bot voluntarily-done. Set only by the preflight snapshot, which ingests
        the PR's whole history at once in ENDPOINT order (not chronological): a
        reviewer that said "LGTM" and then posted real findings is still engaged,
        and an old sign-off must never silence it for the run. The poll never passes
        it — a comment arriving live IS the bot's latest message."""
        bot = detectors.bot_for_login(comment.source)
        if bot is None:
            return None  # humans and unknown logins don't drive bot state or rounds
        st = self._bot_state(bot)
        st.last_seen = now
        # PERMANENCE. A reviewer that announced its own shutdown does not come
        # back mid-run: nothing it posts afterwards is a review, so nothing it
        # posts may re-credit it. `last_seen` is set above (the message IS a
        # response — attendance and the silent-reviewer warning still see it),
        # but the fold stops here, BEFORE every add-site below: the clean-review
        # promotion (which would crown a dead reviewer "Approved 👍", re-enter
        # `reviewed_ever` and satisfy the merge gate), the actionable
        # `reviewed_ever` add, and the errored-comeback path the caller runs on
        # an actionable return. Contrast the errored cause, which a newer
        # comment deliberately DOES retract.
        if bot in self._retired:
            return None
        # Re-include immediately on any new comment — _record_round_attendance()
        # only iterates over expected_bots(), which excludes silent_dropped, so
        # the discard() there never fires for a dropped bot.
        if bot in self.silent_dropped:
            self.silent_dropped.discard(bot)
            self.notice("silent-reinclusion", f"{bot} posted a new comment — re-included",
                        status="done")

        # The errored comeback is NOT decided here: a bot is retracted only on a
        # comment carrying REVIEW OUTPUT (classified SUBSTANTIVE or COSMETIC —
        # either proves the bot produced a review) that is not older than the
        # error signal, and that label is not known until the kernel classifies
        # the comment. An errored bot's fresh comment still flows downstream as
        # actionable (below) → classified → `_maybe_errored_comeback` retracts.
        # An OUTDATED / INVALID / question comment is NOT proof of recovery, so
        # it never brings the bot back.
        if self.quota_llm is not None:
            pr_title, pr_body = self._fetch_pr_title_body()
        else:
            pr_title, pr_body = None, None
        signal = detectors.detect_signal(
            comment.text, quota_llm=self.quota_llm,
            pr_title=pr_title, pr_body=pr_body,
        )
        if signal == detectors.SIGNAL_ERRORED:
            # Record-time completed-review check: a body that IS an inline
            # finding, or that arrives alongside SAME-INSTANT findings from the
            # same bot (a review submission stamps its body and inline comments
            # alike), is REVIEW OUTPUT — the bot demonstrably reviewed, so no
            # errored signal is recorded and the comment flows on to the normal
            # handling below. Deliberately NOT accepted as evidence here:
            #   * clean-review phrasing in the SAME body — a real failure
            #     placeholder states its own zero output ("review run failed;
            #     no comments were posted"), and reading that as an all-clear
            #     would crown the failed bot "Approved", satisfy the merge
            #     gate, and auto-merge a PR nobody reviewed;
            #   * a same-batch finding with a DIFFERENT stamp — round 1's
            #     first poll ingests the PR's whole history, and a stale
            #     finding proves nothing about a new placeholder.
            same_submission_finding = any(
                _same_instant(stamp, comment.created_at)
                for stamp in (batch_finding_stamps or {}).get(bot, ()))
            if comment.path or comment.diff_hunk or same_submission_finding:
                # Body is shielded — the bot demonstrably reviewed — but keep a
                # flag so detect_clean_review is skipped below. An errored body
                # that also contains "no issues found" phrasing must NOT be read
                # as an approval: the bot errored, and its inline findings are
                # the actual review output.
                signal = None
                shielded_errored_body = True
            else:
                shielded_errored_body = False
        else:
            shielded_errored_body = False
        if signal == detectors.SIGNAL_RETIRED:
            self._record_retired(bot)
            return None
        if signal == detectors.SIGNAL_QUOTA:
            self.store.exclude_quota(bot)
            st.signal = signal
            self.notice("exclusion", f"{bot} excluded for the run: quota exhausted", status="skip")
            return None
        if signal == detectors.SIGNAL_PR_TOO_LARGE:
            self.store.exclude_pr_too_large(bot)
            st.signal = signal
            self.notice("exclusion", f"{bot} excluded for the run: PR too large", status="skip")
            return None
        if signal == detectors.SIGNAL_ERRORED:
            self.store.exclude_errored(bot)
            st.signal = signal
            st.error_created_at = comment.created_at
            self.notice("exclusion", f"{bot} excluded (errored — retractable on a newer comment)",
                        status="skip")
            return None
        if (not shielded_errored_body
                and detectors.detect_clean_review(comment.text, llm_json=self.clean_llm)):
            if superseded or bot in self._rate_limited_until:
                # A stale sign-off that a NEWER message from the same bot supersedes
                # is not a verdict — and it is not work either. It must RETURN here,
                # not fall through: an actionable return would put the bot in
                # _preflight_responders (dropping it from round 1's summon AND poll)
                # and let the round-end promotion fold it into `done` on the strength
                # of the very sign-off this flag exists to ignore. Its newer,
                # substantive message is what the loop acts on. A bot already released
                # rate-limited (a live usage-limit marker that post-dates this sign-off,
                # so it could not have reviewed the current head) is the same case: the
                # marker superseded the sign-off, so it must not be re-crowned done here.
                return None
            self.done.add(bot)
            self.approved.add(bot)  # sticky: a later hard signal must not
            st.signal = detectors.SIGNAL_CLEAN  # demote the sign-off's label
            # A clean approval / "No issues found." sentinel IS a genuine review —
            # it feeds the SAFETY gate's reviewed-set (a fleet that approves clean
            # with zero comments still merges; the critical no-false-positive case).
            self.reviewed_ever.add(bot)
            # An issue-channel sentinel carries no commit_id, so anchor its reviewed
            # head for the head-aware gate — but ONLY if it POST-DATES that head's
            # commit. Round 1's first poll (and the preflight snapshot) ingest the
            # PR's WHOLE history, so a sign-off left on an EARLIER head arrives here
            # too; date-anchoring is what stops it being credited with reviewing the
            # current head and merging an unreviewed fix.
            self._anchor_clean_signal(bot, stamp=comment.created_at)
            print(f"[clean-review] {bot}: nothing to flag — voluntarily done")
            return None
        # The PR conversation channel (issues/<pr>/comments) is scanned for the
        # clean sentinel + the signals above ONLY — never routed to the fixer.
        # Per claude-code-review.yml every actionable finding MUST be an inline
        # review comment; a substantive finding posted top-level is ignored by
        # contract, so top-level bot chatter (status/summary) must not be
        # classified and acted on as if it were a real finding.
        if comment.from_issue_channel:
            return None
        # An actionable inline / review-body comment is a genuine review (the
        # placeholders were already filtered above), so it feeds the SAFETY gate.
        self.reviewed_ever.add(bot)
        return bot

    def _promote_reviewed_no_findings(self, actionable: Sequence[Comment],
                                      results: Sequence[CommentResult]) -> None:
        """A GENUINE review with zero findings is done for the run — the same
        scheduling as an explicit clean sentinel, but a distinct label: with no
        explicit sign-off it renders "Reviewed — no findings ✓", never the
        sentinel's "Approved 👍". A bot
        qualifies when everything it posted this round is a top-level review body
        (no inline comment) and every one of those bodies classified into the
        discard labels (OUTDATED / INVALID) — i.e. the round generated NO work
        from it: nothing dispatched to the fixer, nothing escalated, nothing
        failed classification. It is promoted to voluntarily-done, so later
        rounds neither re-summon it (re-pinging the cleanest response of all,
        burning reviewer credits) nor render it back to "active" as if it had
        never responded.

        A placeholder can never qualify: quota / PR-too-large / errored bodies
        detect as signals upstream in ``_classify_signal`` and return before the
        actionable add, so they never reach this scan or ``reviewed_ever``; an
        "I wasn't able to review …" apology phrased past those regexes is caught
        by :data:`_NOT_A_REVIEW_RE` here — it keeps today's behaviour (expected,
        re-summoned, never labelled). The placeholder and errored-comeback
        machinery itself is untouched."""
        verdict: Dict[str, bool] = {}
        for c, r in zip(actionable, results):
            bot = detectors.bot_for_login(c.source)
            if bot is None:
                continue
            no_finding = (not c.path and not c.diff_hunk
                          and not _NOT_A_REVIEW_RE.search(c.text)
                          and c.id not in self._round_held_ids
                          and r.classification.label in DISCARD_LABELS)
            verdict[bot] = verdict.get(bot, True) and no_finding
        for bot in _canonical([b for b, ok in verdict.items() if ok]):
            if bot in self.done or self._bot_state(bot).signal is not None:
                continue
            if bot not in self._genuine_reviewers():
                continue  # only a genuine review promotes — never mere chatter
            self.done.add(bot)
            print(f"[round] → excluding {bot} from subsequent rounds this run "
                  f"(reviewed — no findings)")

    def _attempt_key(self, c: Comment) -> Optional[Tuple[str, str, int]]:
        """Same reviewer, file and anchored line (None without a line): how a re-raise is matched."""
        line = _commented_line_from_hunk(c.diff_hunk)
        return (c.source, c.path, line) if line else None

    def _prior_attempts(self, comments: Sequence[Comment]) -> Dict[str, str]:
        keys = {c.id: self._attempt_key(c) for c in comments}
        return {cid: self._failed_fixes[k] for cid, k in keys.items() if k in self._failed_fixes}

    def _note_failed_fixes(self, comments, actions: Sequence[ActionResult]) -> None:
        """Remember each fix of this round that was rejected or handed back; forget one that held."""
        for c, a in zip(comments, actions):
            key = self._attempt_key(c)
            if key and a.disposition == "fix" and a.final in ("rejected", "escalated"):
                self._failed_fixes[key] = (a.detail or a.final)[:300]
            elif key and a.disposition == "fix" and a.final == "fixed":
                self._failed_fixes.pop(key, None)

    def _maybe_errored_comeback(self, comment: Comment, result: CommentResult) -> None:
        """An errored-excluded bot comes back ONLY on a comment carrying REVIEW
        OUTPUT — classified SUBSTANTIVE or COSMETIC (a cosmetic finding proves
        the bot produced a review just as a substantive one does) — that is not
        older than its recorded error signal: strictly newer, or the SAME
        instant (a review submission stamps its body and inline comments alike,
        so an equal stamp from the same bot is same-review evidence; see
        :func:`_same_instant`). Runs post-classification, when the label is
        known. Older / missing / unparseable stamps keep it excluded
        (conservative); OUTDATED / INVALID / question output never retracts."""
        bot = detectors.bot_for_login(comment.source)
        if bot is None:
            return
        st = self._bot_state(bot)
        if st.error_created_at is None:
            return
        if result.classification.label not in ("SUBSTANTIVE", "COSMETIC"):
            return
        # An EDITED comment can prove recovery by its edit time, so the
        # candidate stamp is updated_at-then-created_at; the recorded error
        # stamp stays created_at. The recency gate is unchanged (conservative):
        # a strictly-older comment never retracts a newer error.
        candidate = comment.updated_at or comment.created_at
        if (_strictly_newer(candidate, st.error_created_at)
                or _same_instant(candidate, st.error_created_at)):
            self.store.errored_comeback(bot)
            st.signal = None
            st.error_created_at = None
            self.notice("errored-comeback", f"{bot} posted review output at or "
                        "after its error signal — back in the re-request gate",
                        status="done")

    def _wait_for_quiescence(self, expected: Sequence[str], round_start: float,
                             preseen: Iterable[str] = ()) -> List[Comment]:
        # Round-scope the silence timer: a re-requested bot is "not seen yet THIS
        # round" and must be held to MIN_BOT_WAIT, never instantly quiesced on a
        # last_seen stamp left over from a prior round. Without this every round
        # ≥2 would close on its first poll and could auto-merge un-reviewed
        # (the signal/done/excluded short-circuits in `_quiesced` are unaffected).
        # EVERY tracked reviewer resets, not just the expected set: the round
        # summary reads the stamp as "posted THIS round", so a not-summoned
        # bot's stale stamp must never render "Active ✅" in a round it sat out.
        for st in self.bots.values():
            st.last_seen = None
        # ``preseen`` bots (chatter-only preflight responders) DID speak before the
        # round — stamp them seen at round_start so they quiesce on the normal
        # window instead of holding the round open as a never-seen bot would. A
        # real review arriving during that window still resets the timer normally.
        for b in preseen:
            self._bot_state(b).last_seen = round_start
        actionable: List[Comment] = []
        asks: Optional[Dict[str, Dict[str, float]]] = None  # read once, when needed
        # Reset the round's new-comment record (feeds the between-rounds quota
        # re-check). Every comment the poll ingests this round lands here.
        self._round_new_comments = []
        last_activity = round_start
        while True:
            now = self.clock()
            fresh = self._ingest_new()
            self._round_new_comments.extend(fresh)
            # Workflow-surfaced Claude usage-limit marker (managed-version 2).
            # Scanned on the fresh batch (author-pinned to github-actions[bot],
            # which bot_for_login never maps, so the classify loop below can
            # never see it); _ingest_new's processed_ids de-dup makes it fire
            # exactly once, so no time-window freshness gate is needed.
            self._scan_unavailable_markers(fresh)
            # Inline-finding stamps per bot in this batch: a review submission
            # lands its body and inline comments together with the SAME
            # created_at, so the body of a findings-bearing review must not be
            # recorded as an error placeholder even when its text trips the
            # errored regex. Stamps, not a bot set — see _classify_signal.
            finding_stamps: Dict[str, List[Optional[str]]] = {}
            for c in fresh:
                if c.path or c.diff_hunk:
                    b = detectors.bot_for_login(c.source)
                    if b is not None:
                        finding_stamps.setdefault(b, []).append(c.created_at)
            for c in fresh:
                bot = self._classify_signal(c, now, batch_finding_stamps=finding_stamps)
                if bot is not None:
                    actionable.append(c)
            # A fresh +1 reaction (no comment) is a voluntarily-done signal — fold
            # it AFTER the comment classify so a hard signal on a comment wins, and
            # so the reacting bot quiesces (its round-open hold is released).
            # Skip the gh API call when no expected reviewer is still pending
            # (no signal, not done, not excluded) — it cannot produce a fold.
            if any(
                self._bot_state(b).signal is None
                and b not in self.done
                and not self.store.is_excluded(b)
                for b in expected
            ):
                reacted = self._fold_reactions(now)
            else:
                reacted = False
            if fresh or reacted:
                last_activity = now
            # A reviewer whose asked review is running is not quiet, however long
            # it has said nothing: only the max-wait ceiling ends the round then.
            running: Dict[str, Dict[str, float]] = {}
            if self._status_tables:
                if asks is None:
                    asks = self._binding_asks(self._local_head_sha())
                running = self._running_reviews(
                    ((c.source, c.text) for c in self._status_tables), asks)
            if not running and all(self._quiesced(b, now, round_start) for b in expected):
                return actionable
            # The idle-timeout only bounds the round AFTER MIN_BOT_WAIT — a
            # never-seen bot (which now holds the round open) still gets its
            # minimum wait before an idle window can close the round out from
            # under it.
            if (not running and (now - round_start) >= self.times.min_bot_wait
                    and (now - last_activity) >= self.times.idle_timeout):
                self.notice("round-wait", "idle timeout — closing the round", status="fallback")
                return actionable
            if (now - round_start) >= self.times.max_wait_total:
                self.notice("round-wait", "max round wait reached — closing the round",
                            status="fallback")
                return actionable
            self.sleep(self.times.poll_interval)

    def _update_polishing(self, actionable: Sequence[Comment],
                          results: Sequence[CommentResult],
                          actions: Sequence[ActionResult] = ()) -> None:
        """Round-end demotions (both soft, --rr-clearable):

        * **polish** — a reviewer whose comments this round were ALL
          non-substantive (none SUBSTANTIVE / BUSINESS_QUESTION /
          CLASSIFICATION_FAILED) has nothing left to fix; dropped from
          re-request for the rest of the run.
        * **reviewed — no change** — a reviewer whose real findings this round
          all ended dismissed with NO change applied (``final`` in
          ``{"skipped-invalid", "skipped-already-fixed"}``): the fixer judged
          the comment invalid / already-fixed / not applicable via a genuine
          validity judgment. A substantive comment the loop decided not to act
          on is not cosmetic — it gets its own label — and re-asking that
          reviewer would loop it against the same verdict, so it too is dropped
          from re-request. A fix-verify REJECT is NOT a dismissal (``final ==
          "rejected"``): the finding still stands, so its reviewer keeps its
          re-request slot and the REJECT is escalated at the round-level gate.

        A finding that was FIXED, rejected, escalated, or deferred keeps its
        reviewer in the re-request gate (a fix earns a re-review; a REJECT/
        escalation is still pending); CLASSIFICATION_FAILED counts as a real finding
        unconditionally (it rides the escalation exit). A reviewer that went
        voluntarily-done or is hard-excluded (quota / PR-too-large / errored)
        is never demoted here.

        On an ``--rr-active`` restart a deferred responder's pre-existing comments ARE
        its round-1 verdict, so they demote it exactly like any round: cosmetic-only →
        polish (left alone next round), dismissed real findings → reviewed-no-change,
        a surviving finding → keeps its slot and is re-requested by ``expected_bots()``.
        That is how the restart needs no separate summon debt. The ONE exception is a
        pre-existing finding the fixer reports ``skipped-already-fixed`` (its id is in
        ``self._restart_reverify_ids``): the killed run had already pushed that fix but
        the reviewer never re-reviewed it, so it is kept SURVIVING (re-requested to
        verify the fixed head) rather than dismissed — otherwise the clean exit would
        merge a fix no reviewer ever confirmed."""
        commented: Set[str] = set()
        surviving: Set[str] = set()   # ≥1 real finding still standing
        dismissed: Set[str] = set()   # ≥1 real finding reassessed away
        finals = {a.comment_id: a.final for a in actions}
        for c, r in zip(actionable, results):
            bot = detectors.bot_for_login(c.source)
            if bot is None:
                continue
            commented.add(bot)
            label = r.classification.label
            if c.id in self._round_held_ids:
                surviving.add(bot)   # an owner hold: the finding still stands
                continue
            if label not in _REAL_FINDING_LABELS:
                continue
            final = finals.get(c.id)
            # An --rr-active restart re-fixing a pre-existing finding whose fix the
            # killed run already pushed reports `skipped-already-fixed`, but the
            # reviewer never re-reviewed the fixed head. Keep it SURVIVING so
            # expected_bots() re-requests the reviewer to verify — folding it to
            # reviewed-no-change here would let the clean exit merge the unverified
            # fix. Scoped to the restart's round-1 findings (see _restart_reverify_ids),
            # so a re-posted finding next round still dismisses normally.
            restart_reverify = (final == "skipped-already-fixed"
                                and c.id in self._restart_reverify_ids)
            if (label != "CLASSIFICATION_FAILED"
                    and final in ("skipped-invalid", "skipped-already-fixed")
                    and not restart_reverify):
                dismissed.add(bot)
            else:
                surviving.add(bot)
        for bot in commented - surviving:
            if bot in self.done or self.store.is_excluded(bot):
                continue  # a clean / hard-cause reason already owns this reviewer
            if bot in dismissed:
                self.reviewed_no_change.add(bot)
                print(f"[round] → excluding {bot} from subsequent rounds this "
                      f"run (reviewed — no change: every finding dismissed on "
                      f"reassessment)")
            else:
                self.polishing.add(bot)
        # A bot with a SURVIVING finding this round must never stay parked in
        # self.polishing: an --rr-active restore can restore a polish verdict
        # stamped BEFORE the bot's later substantive comment on that same HEAD (the
        # disk state only proves the tip matches, not that no newer comment
        # arrived since the stamp was written). Without this discard, expected_bots()
        # would keep filtering the bot out forever even though this round just
        # dispatched a genuine fix for it that still needs verification.
        self.polishing -= surviving

    def _worktree_has_changes(self) -> bool:
        """True when the loop's worktree holds an uncommitted change BEYOND the new
        artifacts the staging guard deliberately withheld from the fix commit
        (:func:`commit_push._dirty_beyond_held_back`) — the has-file-changes probe
        for the substantive re-review gate when pushing is off (with pushing on, the
        commit step's result is authoritative). Any git error → False (no change
        proven, conservatively).

        Raw porcelain is deliberately NOT the predicate: a cold worktree's untracked
        ``node_modules/`` / ``target/`` / coverage tree is now held back
        PERMANENTLY, so it would read as "changed files" on every round forever —
        and since this is ``or``'d into ``take_substantive_round``, a round that
        committed nothing would still be taken as substantive and would advance
        ``_last_substantive_head`` to a head that never moved. ``-z
        --untracked-files=all`` matches the form that predicate expects."""
        return self._worktree_residue() is True

    def _worktree_residue(self) -> Optional[bool]:
        """Would the round's own commit stage anything the worktree holds right now?
        True / False by the staging guard's own residue predicate
        (:func:`commit_push._dirty_beyond_held_back`, the same ``-z
        --untracked-files=all`` read ``commit_and_push`` makes first), or None when
        git cannot answer. Each caller picks its own reading of None: the
        push-off progress probe (:meth:`_worktree_has_changes`) reads it as "no
        change proven", the round-start sample in :meth:`_run_loop` as "not
        provably clean". Unstaged content inside a submodule is ignored: it does
        not change the gitlink and ``git add -A`` cannot carry it in this round's
        commit."""
        try:
            proc = self.gh_run(
                ["git", "status", "--porcelain", "-z", "--untracked-files=all",
                 "--ignore-submodules=dirty"],
                cwd=self.cwd)
        # ``UnicodeDecodeError`` is a ValueError (neither of the other two) and is
        # reachable only via ``-z``, which emits a non-UTF-8 path's bytes verbatim
        # instead of C-quoting them into ASCII.
        except (subprocess.SubprocessError, UnicodeDecodeError, OSError):
            return None
        if getattr(proc, "returncode", 1) != 0:
            return None
        return commit_push._dirty_beyond_held_back(
            getattr(proc, "stdout", "") or "", self.cwd, run=self.gh_run)

    def _fixer_output_fingerprint(self) -> Optional[Tuple[str, Dict[str, tuple]]]:
        """What this round's fixers left on disk, read the moment the last of them
        returns: ``(HEAD, {path: identity})`` over every uncommitted path the
        round's commit could stage, or None when any part of it cannot be read.

        The identity is what git would record for the path: ``("file", blob, mode)``
        for a regular file (``git hash-object``, which applies the path's own
        filters exactly as ``git add`` does, plus the ``100644`` / ``100755`` mode
        ``git add`` would record from the file's executable bit — a blob sha alone
        does not see a chmod. When ``core.filemode`` is off ``git add`` ignores the
        disk's executable bit and keeps the INDEX's regular-file mode, so that is
        what the mode records: ``git update-index --chmod`` made after this read
        still changes what the commit stages, and must not read as the fixers'),
        ``("link", target)`` for a symlink (which
        hash-object would follow instead), ``("deleted",)`` for a path that is gone,
        and ``("other",)`` — matching nothing — for anything else, such as a
        submodule's directory. ``--no-renames`` reports a staged rename as its
        deletion plus its addition, the same two paths the commit's tree diff
        shows. The untracked artifacts the staging guard holds back
        (:func:`commit_push._held_back_new_artifacts`) are skipped so a cold
        worktree's ``node_modules/`` is never read; one of them that reaches the
        commit anyway is simply not vouched for (:meth:`_commit_carries_foreign`).

        Each identity is assembled from several reads of the path — an ``lstat``
        for its kind and executable bit, then ``hash-object`` or ``readlink`` for
        its content, and the index for its mode when ``core.filemode`` is off — so
        another process writing the path or the index between two of them would
        have its bytes recorded as the fixers'. Every one of them is therefore
        PROVEN STABLE across the whole read, or there is no fingerprint: the index
        modes are read before the first ``lstat`` and again after the last, and
        every path's lstat identity (:func:`_lstat_identity`, which a rewrite that
        keeps the size and puts the modification time back still changes) is taken
        before its content is read and again after. So is that of every folder from
        the top of the repository down to each path's parent, read once per folder:
        renaming a folder away, putting one holding other bytes in its place for the
        read and then renaming the first one back leaves the file's own identity
        untouched, but not the folders'. Any difference is None, the same as a read
        that fails, so a file another process creates or removes in one of those
        folders during the read also sends the commit to a reviewer. The listing
        itself needs no second read: a path it does not name is never vouched for,
        and neither is a held-back one.

        Known limits: an edit made WHILE a fixer runs lands in the same tree the
        fixer is writing and reads as that fixer's output, and so does one made
        before this read's first ``lstat`` — or, where the filesystem's clock ticks
        coarsely, a same-size rewrite within that tick of it. Folders above the top
        of the repository are not checked. Every window a human is actually handed —
        the escalation wait, the red test gate and its "I've fixed it" re-run —
        comes after this read."""
        head = self._local_head_sha()
        if head is None:
            return None
        try:
            proc = self.gh_run(
                ["git", "status", "--porcelain", "-z", "--untracked-files=all",
                 "--ignore-submodules=dirty", "--no-renames"],
                cwd=self.cwd)
            if getattr(proc, "returncode", 1) != 0:
                return None
            # Porcelain paths are repo-root-relative; ``cwd`` may be a subdirectory.
            cdup = self.gh_run(["git", "rev-parse", "--show-cdup"], cwd=self.cwd)
            if getattr(cdup, "returncode", 1) != 0:
                return None
            # ABSOLUTE, and resolved the way git resolves it: every path below is
            # read by this process AND handed to git running in ``cwd``, so a
            # relative root would name one file to ``lstat`` and another to
            # ``hash-object``. ``realpath`` rather than ``abspath`` because git
            # takes the ``..`` of ``--show-cdup`` from the directory it is really
            # in: through a symlink pointing INTO a subdirectory, a lexical ``..``
            # would land outside the repository.
            root = os.path.realpath(
                os.path.join(self.cwd, (getattr(cdup, "stdout", "") or "").strip()))
            # Exit 1 is "key unset", where git trusts the executable bit.
            filemode = self.gh_run(["git", "config", "--bool", "core.filemode"],
                                   cwd=self.cwd)
            if getattr(filemode, "returncode", 1) not in (0, 1):
                return None
            trust_mode = (getattr(filemode, "stdout", "") or "").strip().lower() != "false"
            entries = list(commit_push._iter_porcelain_z(getattr(proc, "stdout", "") or ""))
            source_dirs = commit_push._tracked_source_dirs(self.cwd, entries, run=self.gh_run)
            held_back = commit_push._held_back_new_artifacts(entries, source_dirs=source_dirs)
            paths = [path for xy, path in entries if not (xy == "??" and path in held_back)]
            full = {path: os.path.join(root, path) for path in paths}
            # The index read opens and closes the capture, so it brackets every
            # worktree read below as well as the blob it pairs a mode with.
            indexed: Optional[Dict[str, str]] = None
            if not trust_mode:
                indexed = self._indexed_file_modes(paths)
                if indexed is None:
                    return None
            # Every folder a path is reached through, each once: a folder already
            # collected has had its own parents collected too.
            folders = {root}
            for path in paths:
                folder = os.path.dirname(full[path])
                while folder not in folders and len(folder) > len(root):
                    folders.add(folder)
                    folder = os.path.dirname(folder)
            folders_before = {folder: _lstat_identity(folder) for folder in folders}
            before = {path: _lstat_identity(full[path]) for path in paths}
            identity: Dict[str, tuple] = {}
            regular: List[str] = []
            modes: Dict[str, str] = {}
            for path in paths:
                seen = before[path]
                if seen is None:
                    identity[path] = ("deleted",)
                elif stat.S_ISLNK(seen[0]):
                    identity[path] = ("link", os.readlink(full[path]))
                elif stat.S_ISREG(seen[0]):
                    regular.append(path)
                    if trust_mode:
                        modes[path] = "100755" if seen[0] & stat.S_IXUSR else "100644"
                else:
                    identity[path] = ("other",)
            if regular:
                hashed = commit_push._run_batched_stdout(
                    self.gh_run, ["git", "hash-object", "--"],
                    [full[p] for p in regular], cwd=self.cwd)
                shas = (hashed or "").split()
                if hashed is None or len(shas) != len(regular):
                    return None
            # Nothing may have moved while the content was read: the same entry
            # (kind, bits, size, times, inode) at every path and at every folder
            # above it, and the same index modes. Otherwise the bytes just read may
            # be another process's.
            if any(_lstat_identity(full[path]) != before[path] for path in paths):
                return None
            if any(_lstat_identity(folder) != seen
                   for folder, seen in folders_before.items()):
                return None
            if indexed is not None:
                closing = self._indexed_file_modes(paths)
                if closing != indexed:
                    return None
                modes.update((p, closing[p]) for p in regular)
            if regular:
                identity.update(
                    (p, ("file", sha, modes[p])) for p, sha in zip(regular, shas))
        # ``UnicodeDecodeError``: a non-UTF-8 path under ``-z`` (see
        # :meth:`_worktree_residue`). Any unreadable part → no fingerprint, which
        # :meth:`_commit_carries_foreign` reads as "not provably the fixers' own".
        except (subprocess.SubprocessError, UnicodeDecodeError, OSError, ValueError):
            return None
        return head, identity

    def _indexed_file_modes(self, paths: List[str]) -> Optional[Dict[str, str]]:
        """``{path: mode}`` that ``git add`` would record for each path in ``paths``
        (repo-root-relative), were it staged as a regular file while
        ``core.filemode`` is off: it keeps the mode of a merged (not conflicted)
        regular-file index entry and gives anything else — an untracked path, an
        unmerged one, a path the index holds as a symlink — plain ``100644``. None
        when git cannot answer.

        Each path is anchored at the top of the repository (``:(top,literal)``)
        instead of being joined onto a directory: ``ls-files`` answers a path that
        resolves outside the index with no output and exit 0, which would read
        every file as ``100644`` without a trace."""
        out = commit_push._run_batched_stdout(
            self.gh_run, ["git", "ls-files", "-s", "-z", "--full-name", "--"],
            [f":(top,literal){p}" for p in paths], cwd=self.cwd)
        if out is None:
            return None
        modes = {p: "100644" for p in paths}
        for record in out.split("\0"):
            # ``<mode> <sha> <stage>`` TAB ``<path>``
            meta, _, path = record.partition("\t")
            parts = meta.split()
            if len(parts) == 3 and parts[2] == "0" and parts[0] == "100755" and path in modes:
                modes[path] = "100755"
        return modes

    def _commit_carries_foreign(
            self, fixer_output: Optional[Tuple[str, Dict[str, tuple]]]) -> bool:
        """Did the commit(s) this round pushed carry anything its fixers did NOT
        leave on disk? Every path the pushed head changed relative to the head the
        fixers worked on must hold exactly the identity
        :meth:`_fixer_output_fingerprint` recorded for it; anything else — a path
        the fixers never touched, different content, a submodule pointer — is
        foreign. Fail-closed: no fingerprint, a head that moved under the fixers
        (someone committed mid-round), or any unreadable git answer counts as
        foreign, because nothing then shows the commit is the fixers' own.

        The commit is compared rather than the tree just before staging because it
        is what actually ships: it also covers an operator's own commit and the
        red gate's "I've fixed it" commit. The price is paid by a pre-commit hook
        that REWRITES what it commits (a formatter re-staging its output): that
        commit no longer matches the fixers' bytes, so the round takes one more
        review round — the fail-closed direction, never an unreviewed merge.

        The comparison is several reads too, so the same rule holds: the commit is
        resolved to its sha once and compared by that sha (a tree diff and blobs,
        which never change), and HEAD must still name it once every path has been
        checked. A commit landing while the comparison runs — a revert that makes
        the tree look like the fixers', or new content — counts as foreign.

        A commit it vouches for is recorded in ``_vouched_head``: the round then
        counts the commits up to it as the loop's own (:meth:`_note_own_commits`)."""
        self._vouched_head = None
        if fixer_output is None:
            return True
        base, identity = fixer_output
        if base != self._round_review_head:
            return True
        head = self._local_head_sha()
        if head is None:
            return True
        try:
            proc = self.gh_run(["git", "diff-tree", "-r", "-z", "--no-renames", base, head],
                               cwd=self.cwd)
        except (subprocess.SubprocessError, UnicodeDecodeError, OSError):
            return True
        if getattr(proc, "returncode", 1) != 0:
            return True
        # ``:<old mode> <new mode> <old sha> <new sha> <status>`` NUL ``<path>`` NUL,
        # one record per changed path (no rename/copy pairs under --no-renames).
        fields = (getattr(proc, "stdout", "") or "").split("\0")
        i = 0
        while i < len(fields):
            meta = fields[i]
            if not meta:
                i += 1
                continue
            parts = meta[1:].split()
            if (not meta.startswith(":") or len(parts) != 5 or i + 1 >= len(fields)
                    or parts[4][:1] in ("R", "C")):
                return True
            new_mode, new_sha, path = parts[1], parts[3], fields[i + 1]
            i += 2
            have = identity.get(path)
            if new_mode == "000000":
                ok = have == ("deleted",)
            elif new_mode == "120000":
                ok = (have is not None and have[0] == "link"
                      and self._blob_text(new_sha) == have[1])
            elif new_mode in ("100644", "100755"):
                # The mode is compared as well as the blob: a chmod made after the
                # fingerprint leaves the blob sha unchanged. With core.filemode off
                # the fingerprinted mode is the index's, not the disk's, so an
                # ``update-index --chmod`` after it is foreign too.
                ok = (have is not None and have[0] == "file" and have[1] == new_sha
                      and have[2] == new_mode)
            else:
                ok = False
            if not ok:
                return True
        if self._local_head_sha() != head:
            return True
        self._vouched_head = head
        return False

    def _blob_text(self, sha: str) -> Optional[str]:
        """The raw content of blob ``sha`` (a symlink blob is its target), or None."""
        try:
            proc = self.gh_run(["git", "cat-file", "blob", sha], cwd=self.cwd)
        except (subprocess.SubprocessError, UnicodeDecodeError, OSError):
            return None
        return (getattr(proc, "stdout", None)
                if getattr(proc, "returncode", 1) == 0 else None)

    # --------------------------------------------------- --rr-active restart

    def _head_sha(self) -> str:
        """This PR's live tip sha, or ``""`` when it cannot be read."""
        return _pr_head_sha(self.pr, self.repo, self.cwd, self.gh_run)

    def _local_head_sha(self) -> Optional[str]:
        """The loop worktree's LOCAL git HEAD (``git rev-parse HEAD`` in cwd), or
        None on any git failure. The head-aware merge gate reads the merged head +
        the substantive boundary from HERE — exact and race-free, NEVER nulled by a
        transient ``gh`` blip the way a GitHub round-trip is. None → the gate
        BLOCKS (fail-closed), never degrades to the weaker name-based check."""
        return _git_line(["git", "rev-parse", "HEAD"], self.cwd, self.gh_run)

    def _local_head_commit_time(self, sha: Optional[str] = None) -> Optional[str]:
        """The COMMITTER DATE (strict ISO-8601) of ``sha`` (default ``HEAD``), read
        from LOCAL git, or None on any failure. This is the FRESHNESS CUTOFF the
        head-aware gate anchors sha-less clean signals against: a signal must
        post-date the commit it is credited with reviewing. Read from local git —
        the same source as the merged head and the substantive boundary — so a
        transient ``gh`` blip can never move it, and None simply means nothing can
        be date-anchored to that commit (fail-closed)."""
        return _git_line(["git", "show", "-s", "--format=%cI", sha or "HEAD"],
                         self.cwd, self.gh_run)

    def _is_ancestor(self, ancestor_sha: Optional[str],
                     descendant_sha: Optional[str]) -> bool:
        """True iff ``ancestor_sha`` is an ancestor of OR equal to
        ``descendant_sha`` in cwd's local git history — backs the gate's "reviewed
        commit lies in [last_substantive_head, merged_head]" test. FAIL-CLOSED: a
        missing sha / git error / commit not present locally → False, so a reviewed
        sha the loop cannot place can never grant a cosmetic-tail pass (the safe
        direction — an over-block, never a merge of an unreviewed head)."""
        if not ancestor_sha or not descendant_sha:
            return False
        if ancestor_sha == descendant_sha:
            return True
        try:
            proc = self.gh_run(
                ["git", "merge-base", "--is-ancestor", ancestor_sha, descendant_sha],
                cwd=self.cwd)
        except (subprocess.SubprocessError, OSError):
            return False
        return getattr(proc, "returncode", 1) == 0

    # ------------------------------------------- heads the loop did not produce

    def _rev_list(self, base: str, head: str) -> Optional[List[str]]:
        """Every commit ``head`` has and ``base`` does not (``git rev-list
        base..head``) — after a rebase or a force-push, every rewritten commit — or
        None when git cannot answer."""
        try:
            proc = self.gh_run(["git", "rev-list", f"{base}..{head}", "--"], cwd=self.cwd)
        except (subprocess.SubprocessError, UnicodeDecodeError, OSError):
            return None
        if getattr(proc, "returncode", 1) != 0:
            return None
        return [line.strip() for line in (getattr(proc, "stdout", "") or "").splitlines()
                if line.strip()]

    def _remote_head_sha(self) -> Optional[str]:
        """The PR's head on GitHub, or None when it cannot be read (or reads as
        something git would take for an option)."""
        head = self._head_sha()
        return head if head and not head.startswith("-") else None

    def _note_own_commits(self, base: Optional[str], head: Optional[str]) -> None:
        """Count the commits from ``base`` (exclusive) to ``head`` as the loop's own:
        the round's commit step made and pushed them, and
        :meth:`_commit_carries_foreign` found ``head`` holding exactly what the
        round's fixers left on disk. Unreadable → nothing is counted, so those
        commits read as foreign and the head needs its own review (fail-closed)."""
        if not (base and head):
            return
        made = self._rev_list(base, head)
        if made is None:
            return
        self._own_commits.update(made)
        self._pushed_heads.add(head)

    def _published_review_head(self) -> Optional[str]:
        """The head reviewers asked now will check out: the local HEAD when GitHub
        shows it as the PR's head (or still shows an earlier head this run pushed
        past a moment ago), else the PR's head on GitHub — a commit only this
        worktree has is not something any reviewer can see. None when GitHub's
        head cannot be read: then nothing is credited to any head (fail-closed)."""
        remote = self._remote_head_sha()
        if not remote:
            return None
        local = self._local_head_sha()
        if local and (local == remote or (local in self._pushed_heads
                                          and self._is_ancestor(remote, local))):
            return local
        return remote

    def _head_provenance(self) -> Tuple[str, Optional[str]]:
        """Is the head the loop would merge made only of commits it made itself?

        Returns ``(verdict, head)``:

        * ``own`` — the local HEAD is on GitHub as the PR's head and every commit
          after the reviewed-commit boundary is one this run's own commit step made;
        * ``foreign`` — the local HEAD is on GitHub, but some commit after the
          boundary is not the loop's own (a fixer that committed and pushed by
          itself, an operator's commit or push from this checkout, a rebase or
          merge done here and force-pushed);
        * ``unpublished`` — the local HEAD has commits the PR on GitHub does not
          (a fixer or an operator committed here without pushing): no reviewer can
          see them;
        * ``diverged`` — the PR's head on GitHub is not the local HEAD nor an
          ancestor of it (a push, force-push, rebase or "Update branch" made
          somewhere else); ``head`` is the PR's head;
        * ``unset`` — the boundary itself is unset (an earlier read failed), which
          already blocks the merge gate;
        * ``unreadable`` — a head, or the commits between them, cannot be read.

        ``head`` is the local HEAD (None when unreadable) except for ``diverged``."""
        local = self._local_head_sha()
        remote = self._remote_head_sha()
        if not (local and remote):
            return "unreadable", local
        unpublished = False
        if remote != local:
            if not self._is_ancestor(remote, local):
                return "diverged", remote
            unpublished = local not in self._pushed_heads
        if unpublished:
            return "unpublished", local
        boundary = self._last_substantive_head
        if not boundary:
            return "unset", local
        since = self._rev_list(boundary, local)
        if since is None:
            return "unreadable", local
        if any(c not in self._own_commits for c in since):
            return "foreign", local
        return "own", local

    def _publish_head(self, sha: str) -> bool:
        """Push exactly ``sha`` to the PR branch (never forced) so reviewers can
        see it. False when the branch's push target cannot be resolved or the push
        fails."""
        remote, branch = commit_push._resolve_push_target(self.cwd, run=self.gh_run)
        if not (remote and branch):
            return False
        try:
            proc = self.gh_run(["git", "push", remote, f"{sha}:refs/heads/{branch}"],
                               cwd=self.cwd)
        except (subprocess.SubprocessError, OSError):
            return False
        if getattr(proc, "returncode", 1) != 0:
            return False
        self._pushed_heads.add(sha)
        return True

    def _absorb_foreign_head(self, *, may_publish: bool) -> Optional[str]:
        """Run at the end of every round and before every merge decision: when
        the head the loop would merge holds a commit it did not make itself, move
        the reviewed-commit boundary onto that head, so the merge gate demands a
        review of a head that contains the commit. The cosmetic exemption covers
        only the loop's own commits (``_own_commits``); nothing else may ride a
        review of an older head, whatever the round's labels were.

        Returns:

        * None — every commit is the loop's own; or the boundary is unset (an
          earlier read failed), or the worktree's own head cannot be read and the
          boundary is unset now. An unset boundary blocks the merge gate, and no
          further round is taken for it.
        * ``"carry"`` — the boundary moved; the caller takes another round while
          one remains, exactly as for a commit that carried residue.
        * ``"handback"`` — no review this run asks for could ever let the head
          merge: the PR's head on GitHub is a commit this worktree does not have,
          or a commit only this worktree has is not pushed for review. The caller
          hands back without the exit rebase, which would otherwise force-push over
          the head GitHub has, or push the unreviewed commit onto the PR.

        ``may_publish``: a round remains in which reviewers could look at a commit
        pushed now, so a commit only this worktree has is pushed (never forced);
        without one the loop pushes nothing it did not make.

        Fail-closed: when the PR's head on GitHub or the history cannot be read,
        the boundary moves onto the local head as if it held a foreign commit."""
        verdict, head = self._head_provenance()
        self._absorbed_head = head if verdict != "diverged" else None
        if verdict in ("own", "unset"):
            return None
        if verdict == "unreadable" and not head:
            # The worktree's own head cannot be read: nothing can be merged from it
            # and no review can be matched to it. The unset boundary blocks the gate
            # (``[gate-unverified]``); asking a reviewer again cannot change that.
            self._last_substantive_head = None
            return None
        if verdict == "diverged":
            print(f"[round] the PR's head on GitHub ({(head or '')[:7]}) is a commit "
                  "this worktree does not have — the branch was pushed to, "
                  "force-pushed or updated somewhere else. The loop merges only the "
                  "head it holds, so no review it asks for can land it — handing back")
            return "handback"
        if verdict == "unpublished":
            if not (may_publish and self.push):
                print(f"[round] {head[:7]} holds a commit that is only in this "
                      "worktree — no reviewer can see it, and no round remains in "
                      "which to ask one — handing back")
                return "handback"
            if not self._publish_head(head):
                print(f"[round] {head[:7]} holds a commit that is only in this "
                      "worktree, and pushing it for review failed — handing back")
                return "handback"
        self._last_substantive_head = head
        short = (head or "")[:7] or "the current head"
        if verdict == "unreadable":
            why = ("this worktree's head, the PR's head on GitHub or the commits "
                   "between them could not be read")
        elif verdict == "unpublished":
            why = ("it holds a commit that was only in this worktree, pushed now so "
                   "a reviewer can see it")
        else:
            why = "it holds a commit this run did not make itself"
        print(f"[round] {short}: {why} — no reviewer has seen that, so this head "
              "needs its own review")
        return "carry"

    def _fetch_reviews_raw(self) -> Optional[List[dict]]:
        """Raw top-level reviews for the gate, or None on failure (fail-closed)."""
        try:
            return self.reviews_fetch(self.pr, repo=self.repo, cwd=self.cwd)
        except (subprocess.SubprocessError, OSError, RuntimeError):
            return None

    def _fetch_inline_raw(self) -> Optional[List[dict]]:
        """Raw inline review comments for the gate, or None on failure (fail-closed)."""
        try:
            return self.inline_fetch(self.pr, repo=self.repo, cwd=self.cwd)
        except (subprocess.SubprocessError, OSError, RuntimeError):
            return None

    def _head_aware_merge_gate(self, clean_exit: bool, merged_head=None,
                               check_running: bool = True):
        """Return ``(blocked, reason, merged_head)`` for the PR head.

        ``merged_head`` defaults to a fresh ``git rev-parse HEAD``; the post-gate
        re-check passes the head it ALREADY read so the merged head and the
        substantive boundary it just set from the SAME sha can never diverge (a
        re-read here could otherwise pick up a head that moved between the two reads,
        collapsing the cosmetic-tail range against a stale boundary — correct-by-
        construction rather than relying on no I/O running in between).

        Self-contained + safe to RE-RUN: reads the local git HEAD + the substantive
        boundary + a FRESH GitHub review / inline fetch at call time, plus the
        run-scoped sha-less clean-signal anchors. FAIL-CLOSED — if the local head,
        the boundary, or the review data is unavailable, it BLOCKS with a
        ``[gate-unverified]`` reason; it NEVER degrades to the weaker name-based
        check a stale review would satisfy. A head
        that would pass is still blocked while a review the loop asked for is
        running (:meth:`_running_review_block`; ``check_running=False`` answers the
        "has it been reviewed" question alone). The
        name-based ``reviewed_ever`` only picks the reason string AFTER the block
        decision (no-reviewer vs unreviewed-head) — never grants a pass."""
        fleet = set(self._run_start_fleet)
        # Empty fleet (--rr-none / zero-fleet) → the deliberate lift: no block. Also
        # matches _head_reviewed_blocks_merge's own empty-expected_bots short-circuit.
        if not (clean_exit and fleet):
            return False, "", None
        if merged_head is None:
            merged_head = self._local_head_sha()
        reviews = self._fetch_reviews_raw()
        inline = self._fetch_inline_raw()
        if not (merged_head and self._last_substantive_head
                and reviews is not None and inline is not None):
            reason = ("[gate-unverified] Could not confirm the commit being merged "
                      "was reviewed (local head, substantive boundary, or GitHub "
                      "review data unavailable). Blocking auto-merge (fail-closed) — "
                      "re-run with /review-pr <repo> --rr, or review + merge by hand.")
            return True, reason, merged_head
        shas = _genuine_review_shas_by_bot(reviews, inline)
        # Admit the sha-less clean signals (approval reaction / issue-channel "no
        # findings" sentinel / restored verdict), each already anchored — at FOLD
        # time, against that head's commit date — to the head the bot actually
        # reviewed. setdefault-UNION, unconditionally: a bot that ALSO posted a
        # server-anchored review keeps BOTH shas. That union is load-bearing on the
        # loop's mainline path — every actionable finding is an INLINE comment (so a
        # findings bot always has a real sha) while its later clean sign-off arrives
        # sha-less on the issue channel, and dropping the sign-off would hand back
        # every PR that had a round-1 finding. Staleness is handled where it belongs,
        # by the freshness check in _anchor_clean_signal — NOT by "does this bot also
        # have an earlier real review", which is not the same question.
        for bot, anchor in self._clean_signal_head.items():
            if anchor:
                shas.setdefault(bot, set()).add(anchor)
        # Restrict to the loop's authoritative GENUINE-reviewer set: reviewed_ever
        # already dropped every placeholder — including a novel-wording quota the
        # regex filter above cannot catch but the LLM between-rounds re-check did
        # (and discarded). The raw fetch would otherwise re-credit that unreviewable
        # bot at its commit. This can only NARROW (it is a key-filter on a dict, and
        # both pass conditions are monotone in the reviewed set), so it can never
        # grant a pass — a bot in reviewed_ever with only a STALE sha still blocks.
        # RESIDUAL, accepted: it is not a PURE strengthening. A bot that genuinely
        # reviewed the merged head and is LATER un-crowned (a rate-limit release, the
        # between-rounds LLM quota re-check, an --rr-active hard cause) loses its sha
        # here and blocks where the reference loop merges — an over-block that hands
        # back, never an unreviewed merge.
        shas = {b: s for b, s in shas.items() if b in self._genuine_reviewers()}
        blocked = _head_reviewed_blocks_merge(
            clean_exit, fleet, shas, merged_head, self._last_substantive_head,
            self._is_ancestor)
        if not blocked:
            reason = (self._running_review_block(fleet, shas, merged_head)
                      if check_running else "")
            return bool(reason), reason, merged_head
        if not (fleet & self._genuine_reviewers()):
            # No expected reviewer genuinely reviewed ANYTHING this run.
            reason = ("[no-reviewer-reviewed] None of the expected reviewers "
                      f"({', '.join(_canonical(fleet))}) reviewed this PR — zero "
                      "reviews this run. Blocking auto-merge — install/enable the "
                      "reviewers (run the setup wizard), then re-run with "
                      "/review-pr <repo> --rr-active.")
        else:
            # A reviewer reviewed an OLDER head, but a substantive fix landed on top
            # that no reviewer saw.
            _mh = (merged_head or "")[:7]
            reason = ("[unreviewed-head] The commit being merged"
                      + (f" ({_mh})" if _mh else "")
                      + " carries substantive changes no expected reviewer "
                      f"({', '.join(_canonical(fleet))}) has reviewed — a fix landed "
                      "after the last review and was never re-reviewed. Blocking "
                      "auto-merge — re-run with /review-pr <repo> --rr to re-request "
                      "a review of the current head, or review + merge by hand.")
        return True, reason, merged_head

    def _running_review_block(self, fleet: Set[str], shas: Dict[str, Set[str]],
                              merged_head: str) -> str:
        """The reason not to merge a reviewed head because a review the loop asked
        for is still running, else "". The PR's comments are read afresh; an
        unreadable read blocks.

        One timed exception, for Codex only: another reviewer of the fleet has
        reviewed the head and the full max wait has passed since Codex was first
        asked. It then stops blocking and is credited with nothing."""
        self._review_still_running = False
        asks = self._binding_asks(merged_head)
        if not asks:
            return ""
        comments = self._fetch_issue_raw()
        if comments is None:
            return ("[gate-unverified] Could not read the PR's comments to see "
                    "whether a requested review is still running. Blocking "
                    "auto-merge (fail-closed) — re-run /review-pr <repo>, or review "
                    "+ merge by hand.")
        posts = [((c.get("user") or {}).get("login") or "", c.get("body"))
                 for c in comments if isinstance(c, dict)]
        self._status_table_seen.update(
            state[0] for state in (detectors.review_status(*p) for p in posts) if state)
        running = self._running_reviews(posts, asks)
        codex = running.get("codex")
        if codex:
            peers = [p for p in _canonical(fleet - set(running))
                     if not _head_reviewed_blocks_merge(
                         True, {p}, shas, merged_head, self._last_substantive_head,
                         self._is_ancestor)]
            waited = self.clock() - max(codex.values())
            if peers and waited >= self.times.max_wait_total:
                del running["codex"]
                short = ", ".join(sorted(sha[:7] for sha in codex))
                if short not in self._waived_noted:
                    self._waived_noted.add(short)
                    print(f"[round] codex did not respond — the requested review of "
                          f"{short} was still running after the full "
                          f"{int(self.times.max_wait_total)}s wait, and {', '.join(peers)} "
                          f"reviewed it; the ordinary merge gates decide")
        if not running:
            return ""
        self._review_still_running = True
        bot = sorted(running)[0]
        sha = min(running[bot], key=running[bot].get)
        return (f"[review-still-running] {bot}'s review of commit {sha[:7]} is still "
                f"running — its own status table says so, and the loop asked for "
                f"that review. Not merging over a review in progress — re-run "
                f"/review-pr <repo> once it has posted (the loop reads it then), or "
                f"review + merge manually.")

    def _fetch_issue_raw(self) -> Optional[List[dict]]:
        """Raw PR conversation comments for the gate, or None on failure."""
        try:
            return self.issue_fetch(self.pr, repo=self.repo, cwd=self.cwd)
        except (subprocess.SubprocessError, OSError, RuntimeError):
            return None

    def _polish_repo_key(self) -> Optional[str]:
        """The ``owner/repo`` :mod:`polish_state` keys its per-PR file on: ``self.repo``
        when explicit, else inferred from ``self.cwd``'s GitHub remote (mirroring
        :func:`open_pr.resolve_repo`), memoized for the run.

        A bare CLI invocation (``--repo`` omitted) leaves ``self.repo`` as ``None``;
        keying polish_state on that directly would fall back to a shared "local" file
        that collides across every repo run the same way, and would never match a
        state file a run with ``--repo`` explicitly passed had written for the SAME
        PR. Resolving here keeps the key consistent across restarts regardless of
        whether a given invocation happened to pass ``--repo``.

        Falls back to ``self.repo`` (possibly ``None``) when the cwd has no readable
        GitHub remote — polish_state's own repo+PR re-verify on read still keeps that
        fallback safe (it reads as "no state" rather than another repo's verdict)."""
        if not self._polish_repo_resolved:
            try:
                self._polish_repo_cache = resolve_repo(self.cwd, self.repo, self.gh_run)
            except OpenPrError:
                self._polish_repo_cache = self.repo
            self._polish_repo_resolved = True
        return self._polish_repo_cache

    def _rr_active_restore(self) -> None:
        """Reconstruct, before round 1, every verdict an ``--rr-active`` restart
        already holds — so the loop never spends a summon, a register delay, and a
        poll window re-asking a reviewer it has already heard from.

        Three verdicts are recovered, in this order:

        * **approved** — a reviewer whose LATEST message on the PR is a clean
          review, or that signed off with a bare ``+1``, is folded voluntarily-done
          (which alone suppresses both its summon and its poll). Re-derived from
          GitHub, never from disk: approvals live on the PR. This MUST precede the
          preflight snapshot below, whose reaction baseline stamps every
          pre-existing ``+1`` stale.
        * **polish-only** — restored from the persisted per-PR state, and ONLY when
          the PR's live HEAD still equals the tip that state was stamped against
          (see :mod:`buddhi_review.polish_state`).
        * **already-responded** — the preflight snapshot folds the comments already on
          the PR, so a responder is
          neither re-summoned nor polled in round 1; its pre-existing comments are
          processed as its round-1 verdict instead. After that NOTHING is special: the
          existing ``expected_bots()`` + end-of-round rules decide round 2 — a
          substantive finding re-requests its bot to verify the fix, a cosmetic one
          lands in ``self.polishing`` and is left alone, an approval is done. There is
          no summon debt; the correct behaviour falls out of the rules the loop already
          runs.

        The restored / re-derived reviewers are folded into ``reviewed_ever``: they
        genuinely reviewed this PR, so a restart of an all-approved / all-polish PR
        must still clear the never-merge-unreviewed gate and auto-merge."""
        approved = self._rederive_prior_approvals()
        restored = self._restore_polish_state()
        deferred: Set[str] = set()
        # Run the restart snapshot at EVERY max_rounds — it is what defers a
        # verdict-in-hand bot out of round 1's summon and poll. The restart principle
        # ("round 1 summons only active bots whose verdict is not in hand") carries no
        # round-budget condition: at max_rounds == 1, summoning a deferred bot would
        # only re-review the OLD head anyway (round 1 is the last round), so deferring
        # is strictly more efficient with no safety change, and the reconstruction runs
        # unconditionally on the restart path. After the snapshot NOTHING is
        # special: expected_bots() and the round-end rules decide any further round — a
        # substantive comment re-requests its bot (it is in none of the exclusion sets),
        # a cosmetic one lands in self.polishing and is left alone, an approval is done.
        # No summon debt.
        if self.preflight:
            self._preflight_snapshot(restart=True)
            deferred = set(self._preflight_responders)
            # The pre-existing findings this restart just folded. If round 1's fixer
            # reports one `skipped-already-fixed` (the killed run had already pushed
            # its fix), _update_polishing + the substantive-progress gate consult this
            # set to re-request the reviewer for one verification round instead of
            # merging the unverified fix. See _restart_reverify_ids.
            self._restart_reverify_ids = {c.id for c in self._preflight_batch}
            # A HARD CAUSE or a live rate-limit marker always wins over a re-derived
            # verdict. The snapshot reads every comment through the full exclusion path,
            # so it can hard-exclude (quota / PR-too-large / errored) a reviewer whose
            # message the re-derive above read as a sign-off — a failure placeholder
            # states its own zero output and so reads "clean" on its own text — and
            # _scan_unavailable_markers can release a reviewer a live usage-limit marker
            # post-dating its sign-off rate-limited. Un-crown such a reviewer here,
            # BEFORE the reviewed_ever fold below: a placeholder, or a head claude was
            # rate-limited out of re-reviewing, is not a review of the current code, and
            # counting it would satisfy the never-merge-unreviewed gate and merge a PR
            # nobody actually looked at.
            for bot in sorted(approved | restored):
                if not (self.store.is_excluded(bot) or bot in self._rate_limited_until):
                    continue
                approved.discard(bot)
                restored.discard(bot)
                self.done.discard(bot)
                self.approved.discard(bot)
                self.polishing.discard(bot)
                self.reviewed_ever.discard(bot)
        fleet = set(self._run_start_fleet)
        # A preserved approval / polish verdict IS a genuine review (restricted to
        # the run-start fleet, mirroring the gate's own universe). Without this fold
        # an all-approved restart reaches the clean exit with an empty reviewed_ever
        # and the SAFETY gate would block the very auto-merge it should allow.
        self.reviewed_ever |= (approved | restored) & fleet
        # F2: a restored verdict is sha-less, so anchor it to the run-start head for
        # the head-aware gate — but only when its FRESHNESS is established, since a
        # restart is exactly where a stale approval would otherwise be credited with
        # reviewing a head a prior run pushed past.
        #   * restored POLISH gets NO synthetic anchor. A polish verdict is formed from
        #     ACTIONABLE comments, which are never issue-channel, so every one carries a
        #     server-set commit id and the raw fetch anchors it to the exact head that
        #     reviewer saw — authoritative, needing no date or provenance inference, and
        #     (unlike a persisted head) unable to drift forward as later rounds
        #     re-process the same comments against a newer tip.
        #     CONSEQUENCE, deliberate: those comments anchor to the PRE-fix head, while
        #     a restart's boundary is the POST-fix tip the verdict was stamped against.
        #     So a restored verdict reliably suppresses the RE-SUMMON (its whole point),
        #     but it only clears the MERGE gate when the killed run pushed nothing after
        #     those comments. If it did push, that commit is unknown-provenance and
        #     nobody reviewed it, so the handback is correct — synthesising an anchor at
        #     the tip to merge anyway is exactly the false credit this removal kills.
        #   * a re-derived APPROVAL is date-anchored on the sign-off's own timestamp
        #     (its latest message, or the bare +1's reaction time). An approval with
        #     NO usable timestamp is UNANCHORABLE and is dropped — the merge then
        #     hands back rather than landing a head nobody demonstrably reviewed.
        # (approved and restored are disjoint by construction: _restore_polish_state
        # skips any bot already in self.done, which _rederive_prior_approvals fills.)
        for bot in approved & fleet:
            self._anchor_clean_signal(bot, stamp=self._restore_signal_stamps.get(bot))
        # Remember that this run restored a polish verdict (post hard-cause un-crown):
        # if a restored reviewer later posts a substantive finding and is demoted, the
        # end-of-round persist must be allowed to clear the invalidated record at this
        # same tip rather than being blocked by write_polish_state's empty no-clobber.
        self._polish_restored = bool(restored)
        parts = []
        if approved:
            parts.append(f"approved={sorted(approved)}")
        if restored:
            parts.append(f"polish-only={sorted(restored)}")
        if deferred:
            parts.append(f"already-responded={sorted(deferred)}")
        if parts:
            self.notice("rr-active-restore",
                        f"PR #{self.pr}: not re-asking reviewers whose verdict is "
                        f"already in hand — {'; '.join(parts)}", status="skip",
                        hint="re-run with --rr to re-ping every reviewer anyway")

    def _rederive_prior_approvals(self) -> Set[str]:
        """Fold every reviewer that has ALREADY signed off into voluntarily-done,
        re-derived live from GitHub. Returns the set folded here.

        **The latest SIGNAL wins.** A reviewer's most-recent message across all
        three channels (inline comments, review bodies, PR conversation) decides:
        only a LATEST message that is a clean review folds it. A stale LGTM
        followed by substantive feedback — including an inline comment, the
        channel a conversation-only scan would miss — must NOT silence a reviewer
        that is still engaged. A bare ``+1`` (the sign-off of a reviewer that
        posts no message at all) folds on its own; a ``+1`` posted AFTER a
        substantive latest message also folds it, on the same ``_supersedes``
        freshness rule the live ``_fold_reactions`` path applies to every
        reaction — GitHub reaction payloads carry a real ``created_at``, so a
        fresh +1 is compared against the message's stamp rather than assumed
        undatable. A tie (same instant, or the +1 undated) does NOT outrank the
        message.

        Deliberately NOT ``_fold_reactions``: that reads ``+1`` reactions only, and
        fails closed while the reaction baseline is unset — which it is here, since
        this runs BEFORE the preflight snapshot captures it. Fail-soft on a reader
        error: whatever could not be read simply is not folded (the reviewer is
        re-summoned — the safe direction), with a warning naming the source."""
        fleet = set(self._run_start_fleet)
        if not fleet:
            return set()
        failures: List[str] = []
        # bot -> (effective ordering stamp, text, created_at). The ordering stamp is
        # updated_at-or-created_at (an EDIT proves recency for "which message is
        # latest"); created_at is kept separately because the merge gate must date a
        # sign-off by when it was WRITTEN — an edit re-dates a message without
        # re-reviewing anything.
        latest: Dict[str, Tuple[Optional[str], str, Optional[str]]] = {}
        comments_read = True
        try:
            comments = self.fetch(self.pr, repo=self.repo, cwd=self.cwd)
        except Exception:
            comments = []
            comments_read = False
            failures.append("comments")
        for c in comments:
            bot = detectors.bot_for_login(c.source)
            if bot is None or detectors.review_status(c.source, c.text):
                continue
            # updated_at-then-created_at (the same effective-stamp rule the errored
            # comeback and the preflight snapshot's newest map both use): an inline
            # finding EDITED after an older LGTM must prove its recency by its edit
            # time, or the LGTM's created_at would still read as this bot's latest
            # message and wrongly fold it voluntarily-done while the edited finding
            # is still outstanding.
            stamp = c.updated_at or c.created_at
            known = latest.get(bot)
            if known is None or _supersedes(stamp, known[0]):
                latest[bot] = (stamp, c.text or "", c.created_at)
        # bot → the +1's reaction timestamp (None when the payload omits it). The
        # timestamp is what date-anchors a bare +1 sign-off for the head-aware gate;
        # membership alone still drives the voluntarily-done fold below.
        plus_one: Dict[str, Optional[str]] = {}
        try:
            for r in self.fetch_reactions(self.pr, repo=self.repo, cwd=self.cwd):
                if r.content != "+1":
                    continue
                b = detectors.bot_for_login(r.source)
                if b is not None and (b not in plus_one or plus_one[b] is None):
                    plus_one[b] = r.created_at
        except Exception:
            failures.append("reactions")
        if failures:
            self.notice("rr-active-restore",
                        f"could not read {' + '.join(failures)} — a prior approval "
                        f"from that source is not preserved; the reviewer is "
                        f"re-summoned", status="fallback")
        folded: Set[str] = set()
        for bot in sorted(fleet):
            st = self._bot_state(bot)
            # Defer to any recorded state, exactly like the clean-review path: a
            # hard cause (quota / PR-too-large / errored) or an existing sign-off
            # is never overwritten by this fold.
            if st.signal is not None or bot in self.done or self.store.is_excluded(bot):
                continue
            newest = latest.get(bot)
            reaction_stamp = plus_one.get(bot)
            # A +1 posted STRICTLY AFTER the bot's latest message outranks that
            # message, mirroring the live _fold_reactions path: a fresh reaction is
            # folded as approval there regardless of what the bot said before, so a
            # restart must honor the same fresh reaction rather than re-summon a
            # reviewer whose verdict (a later +1 on the fixed head) is already in
            # hand. _supersedes ties go to the message: a same-instant stamp is not
            # proof the +1 came AFTER the message was posted/read.
            reaction_wins = newest is not None and _supersedes(reaction_stamp, newest[0])
            if newest is None or reaction_wins:
                # A bare +1 (or a +1 that outranks the latest message) signs off
                # only when the loop KNOWS the comment read succeeded. If that read
                # FAILED, "no later message" is ignorance, not evidence: an unread
                # message could be a failure placeholder or a fresh finding, and a
                # +1 must never crown such a reviewer "Approved" (which would
                # satisfy the never-merge-unreviewed gate). Fail closed → it is
                # re-summoned.
                signed_off = comments_read and bot in plus_one
            else:
                signed_off = self._is_sign_off(newest[1])
            if not signed_off:
                continue
            self.done.add(bot)
            self.approved.add(bot)
            st.signal = detectors.SIGNAL_CLEAN
            self.responded_ever.add(bot)
            if newest is not None and not reaction_wins:
                # Record the sign-off's effective stamp so a no-reset-time
                # rate-limit marker can test whether it pre-dates this approval
                # before un-crowning it (see _scan_unavailable_markers). A bare +1
                # (newest is None), or a +1 that outranked an older message, carries
                # no dated MESSAGE to record here, so none is recorded and the
                # marker un-crowns conservatively — mirroring the bare-+1 case.
                self._rederived_approval_stamps[bot] = newest[0]
            # F2: the timestamp the head-aware gate date-anchors this sign-off on —
            # the latest message's effective stamp, or (for a bare +1, or a +1 that
            # outranked an older message) the reaction's own time. None →
            # UNANCHORABLE, so the gate refuses to credit it with reviewing the
            # current head. Kept separate from _rederived_approval_stamps, whose
            # rate-limit-marker semantics deliberately record nothing for a
            # reaction-only fold.
            # created_at, NOT the updated_at-or-created_at ORDERING stamp: an EDIT
            # re-dates a message without re-reviewing anything, so an old sign-off
            # edited after the current head would otherwise read as fresh for it.
            self._restore_signal_stamps[bot] = (
                newest[2] if (newest is not None and not reaction_wins) else reaction_stamp)
            if newest is None or reaction_wins:
                # Folded on a reaction (bare, or one that outranked an older
                # message), so NO text of this bot's sign-off was ever
                # quota-checked by _is_sign_off. Mark it reaction-done exactly as
                # the poll's own +1 fold does, so the between-rounds quota
                # re-check still reconsiders anything it posts later: a
                # novel-wording quota message must be able to evict this sign-off
                # rather than ride it into the merge gate.
                self._reaction_done.add(bot)
            folded.add(bot)
            print(f"[rr-active] {bot}: already approved this PR — not re-requesting")
        return folded

    def _is_sign_off(self, text: str) -> bool:
        """True only for a message that is a GENUINE clean review — the same
        signal-first precedence ``_classify_signal`` applies, with the same
        classification context, and for the same reason: a FAILURE placeholder states
        its own zero output ("the review run failed; no comments were posted", "I've
        used all of my requests for this month, so no comments were generated") and
        therefore reads CLEAN to the clean-review detector on its own. A placeholder
        is a response, not a review — crowning it "Approved" would satisfy the
        never-merge-unreviewed gate and auto-merge a PR nobody reviewed.

        The quota model tier (``quota_llm``) and the PR subject are passed exactly as
        the poll passes them: the deterministic regexes miss real quota wordings that
        only the model tier catches, and a detector that is BLINDER here than the one
        the preflight snapshot uses would crown a bot the snapshot then hard-excludes.
        Any hard signal (quota / PR-too-large / errored), or the "wasn't able to
        review" apology those regexes do not catch, is therefore NOT a sign-off."""
        if self.quota_llm is not None:
            pr_title, pr_body = self._fetch_pr_title_body()
        else:
            pr_title, pr_body = None, None
        if detectors.detect_signal(text, quota_llm=self.quota_llm,
                                   pr_title=pr_title, pr_body=pr_body) is not None:
            return False
        if _NOT_A_REVIEW_RE.search(text or ""):
            return False
        return detectors.detect_clean_review(text, llm_json=self.clean_llm)

    def _restore_polish_state(self) -> Set[str]:
        """Restore the persisted polish-only reviewers, but ONLY when the PR's live
        HEAD still equals the tip they were stamped against. Returns the set
        restored (empty when the tip is unknown, no state exists, the state is
        unreadable, or HEAD has moved).

        HEAD-guarded because the polish verdict is tied to the diff the reviewer
        actually saw: once HEAD advances past it (a human's commit, a rebase, a
        fix from a run whose stamp never landed) the reviewer may have real
        findings on the new code, so it is re-summoned rather than restored."""
        head = self._head_sha()
        if not head:
            return set()   # unknown live HEAD → never restore (fail-closed)
        state = polish_state.read_polish_state(self.pr, self._polish_repo_key())
        if not state or state.get("tip_sha") != head:
            return set()
        # Restricted to the run-start fleet: a stale file must never resurrect a
        # reviewer the operator has since disabled, nor override a hard exclusion.
        restored = {b for b in state["bots"]
                    if b in self._run_start_fleet and b not in self.done
                    and self._bot_state(b).signal is None
                    and not self.store.is_excluded(b)}
        self.polishing |= restored
        for bot in sorted(restored):
            print(f"[rr-active] {bot}: polish-only at this HEAD — not re-requesting")
        return restored

    def _persist_polish_state(self, *, readmitted: bool = False) -> None:
        """Stamp the run's CURRENT polish-only set against the tip this round
        leaves behind — called at every round end, AFTER the round's fixes are
        pushed, so the tip is the one the loop carries into the next round (and the
        one a restart would meet as live HEAD). Fail-closed: an unreadable tip
        writes nothing, so a later restore can never match a stamp taken on an
        unknown head. Best-effort — a failed write only costs a re-summon.

        ``readmitted``: this run has just taken parked reviewers back at an
        unmoved tip (:meth:`_readmit_fallback_reviewers`). The record at this tip
        is the one this run stamped at its last round end, so the smaller set —
        even an empty one — replaces it; otherwise a restart would restore the
        re-admitted reviewers as polish-only and skip them again."""
        tip = self._head_sha()
        if not tip:
            return
        # restored_prior lets an --rr-active run that restored then legitimately cleared
        # a verdict overwrite it with the empty set at the same unadvanced tip; a run
        # that restored nothing keeps write_polish_state's empty no-clobber guard.
        polish_state.write_polish_state(
            self.pr, self._polish_repo_key(), tip, sorted(self.polishing),
            restored_prior=self._polish_restored or readmitted)

    def _fallback_candidates(self) -> Set[str]:
        """The reviewers the run set aside that could still be asked to review:
        enabled reviewers parked polish-only or reviewed — no change, or done (a
        sign-off, or a review with nothing to act on). One that has since hit a
        quota / PR-too-large / errored exclusion or is inside a usage-limit window
        is not: it cannot answer. (A reviewer dropped for silence is never in
        these sets — it was expected, not set aside.)"""
        pool = self.polishing | self.reviewed_no_change | self.done
        enabled = set(active_reviewers(self.cfg, self.repo))
        return {
            b for b in pool
            if b in enabled
            and b not in self._rate_limited_until
            and not self.store.is_excluded(b)
        }

    def _readmit(self, bots: Iterable[str]) -> None:
        """Take ``bots`` back into the re-request gate: un-park them, and drop a
        done reviewer's sign-off (and its "approved" crown) exactly as ``--rr``
        does, so ``expected_bots()`` asks it again and its next verdict folds
        fresh. ``reviewed_ever`` and the head-aware anchors stay — the earlier
        reviews were genuine, and the merge gate compares their heads with the
        boundary."""
        for b in bots:
            self.polishing.discard(b)
            self.reviewed_no_change.discard(b)
            if b in self.done:
                self.done.discard(b)
                self.approved.discard(b)
                self._reaction_done.discard(b)
                if self._bot_state(b).signal == detectors.SIGNAL_CLEAN:
                    self._bot_state(b).signal = None

    def _readmit_fallback_reviewers(self) -> Set[str]:
        """At an exit that would end the run: when this run pushed a head carrying
        changes no reviewer had seen (``_carry_head``) and the head it would now
        hand to the merge gate is still unreviewed, take the fallback reviewers
        back so the caller can run one more round. Returns the reviewers taken back
        — empty when there is nothing to do, and the caller exits as before.

        "Unreviewed" is the merge gate's own answer (:meth:`_head_aware_merge_gate`),
        so the loop asks for exactly the review the gate will demand: the reviewer
        that was expected may have stayed silent, sent only a can't-review notice
        (quota, PR too large, errored, a usage-limit marker), or answered with a
        comment written against an older head. A head nobody pushed changes onto —
        a COSMETIC-only run on a clean tree — never arms this, so nobody is asked
        again for polish.

        Each fallback reviewer is taken back at most once per carrying head, so
        the fallback ends: it either produces a review of the head or runs out of
        reviewers, and the gate then blocks the merge as before."""
        if not self._carry_head:
            return set()
        fallback = self._fallback_candidates() - self._fallback_readmitted
        if not fallback:
            return set()
        blocked, _, head = self._head_aware_merge_gate(clean_exit=True,
                                                       check_running=False)
        if not blocked:
            return set()
        self._readmit(fallback)
        self._fallback_readmitted |= fallback
        self._persist_polish_state(readmitted=True)
        print("[round] no reviewer has reviewed "
              + (head[:7] if head else "the current head")
              + ", which carries changes none of them has seen; re-asking "
              + ", ".join(sorted(fallback)))
        return fallback

    # ------------------------------------------------------------------- run

    def _preflight_snapshot(self, restart: bool = False) -> None:
        """Before round 1, ingest every review/comment already on the PR and fold
        it through the SAME classification path the poll uses, so the loop starts
        already knowing who responded. Seeds ``self.done`` / ``self.approved``
        (clean reviews), the store's hard buckets (quota / PR-too-large / errored),
        ``reviewed_ever`` / ``responded_ever``, and ``self._rate_limited_until`` —
        reusing the poll's own code, so preflight and the poll can never diverge in
        how they read a comment. Actionable pre-existing comments are collected
        into ``self._preflight_batch`` (processed in round 1 with no poll wait);
        every responding bot is recorded in ``self._preflight_responders`` so
        round 1 neither re-summons nor waits on a reviewer that already spoke.

        Runs on a default launch AND on the ``--rr-active`` RESTART path (through
        ``_rr_active_restore``, at every ``max_rounds``) — there its responders are
        deferred out of round 1's summon and poll, but never out of the RUN: their
        pre-existing comments are processed as their round-1 verdict, and the existing
        end-of-round re-request rules then decide round 2 (a substantive finding →
        re-requested to verify the fix, a cosmetic one → polish, an approval → done).
        ``--rr`` and ``--rr-none`` skip it and keep their round-1 semantics untouched.
        ``processed_ids`` de-dup guarantees the round-1 poll never re-processes a folded
        comment, and the marker scan here fires at most once across preflight + poll.

        ``restart`` — the ``--rr-active`` RESTART reading of the PR's history, and the
        ONLY caller that gets the two rules below. A default launch is left exactly as
        it was, deliberately: both rules depend on round 1 actually SUMMONING the
        reviewer they release, which only ``--rr`` / ``--rr-active`` do (a default
        round 1 summons ``auto_on_open: false`` reviewers only, so an ``auto_on_open``
        reviewer released here would be polled-but-never-asked — silently silent for a
        whole round).

        * **Already-resolved inline findings are skipped.** On a restart they are
          FINISHED work, not a fresh verdict: folding them would defer their author
          out of round 1, re-fix its stale comments to "already fixed", demote it to
          reviewed-no-change, and drop it from re-request for the whole run — the
          reviewer would never be asked at all.
        * **Latest message wins for the clean fold** (``superseded``). Preflight reads
          the whole history at once in ENDPOINT order, which is not chronological, so
          an old "LGTM" could otherwise crown a reviewer voluntarily-done even though
          it has since posted real findings. A finding wins a TIE, too: a sign-off body
          sharing its instant with an inline finding from the same bot (one review
          submission stamps its body and inline comments alike) is that review's
          summary, not proof the finding is resolved, so it never crowns the bot while
          its own same-submission finding is still outstanding."""
        now = self.clock()
        fresh = self._ingest_new()
        # Establish the stale-reaction baseline: every reaction already on the PR
        # predates the loop's first re-request, so a +1 here never marks a bot done.
        self._capture_reaction_baseline()
        if not fresh:
            return
        # RESTART only (see the docstring): skipping a resolved root keeps its author
        # OUT of the responder set, and round 1 under --rr-active summons the whole
        # expected fleet — so the reviewer is genuinely asked about the current head
        # rather than replaying finished work. A default launch does NOT summon an
        # auto_on_open reviewer in round 1, so releasing it there would leave it
        # polled-but-never-asked; that path keeps its existing fold.
        resolved_comment_ids = self._resolved_thread_comment_ids() if restart else set()
        skipped_resolved = 0
        # Honour a pre-existing rate-limit marker BEFORE round 1 (so claude is
        # released ahead of the poll, not first seen inside it). Same fresh batch,
        # so _ingest_new's processed_ids de-dup makes it fire exactly once.
        self._scan_unavailable_markers(fresh)
        # Per-bot inline-finding stamps (identical to the poll) for the errored
        # record-time completed-review check.
        finding_stamps: Dict[str, List[Optional[str]]] = {}
        # Each bot's most-recent stamp in this batch — the RESTART-only
        # LATEST-MESSAGE-WINS rule for the clean fold (see the docstring).
        newest: Dict[str, Optional[str]] = {}
        for c in fresh:
            b = detectors.bot_for_login(c.source)
            if b is None:
                continue
            if c.path or c.diff_hunk:
                finding_stamps.setdefault(b, []).append(c.created_at)
            # updated_at-then-created_at (the same effective-stamp rule the errored
            # comeback and the approval re-derive path below both use): an inline
            # finding EDITED after an older LGTM must prove its recency by its edit
            # time, or the LGTM's created_at would still win "newest" and wrongly
            # fold the bot voluntarily-done while the edited finding is processed
            # as actionable in the same preflight batch.
            effective = c.updated_at or c.created_at
            if restart and _supersedes(effective, newest.get(b)):
                newest[b] = effective
        for c in fresh:
            # Only INLINE comments (thread roots AND their replies) live in review
            # threads, so only they can match the resolved set — which now holds
            # EVERY comment id in a resolved thread, not just the root, so a resolved
            # thread's follow-up reply is skipped too rather than re-folded as fresh
            # work. A review body / issue-channel comment (a clean sentinel, a quota
            # marker) has no thread and folds normally — no sign-off, exclusion, or
            # reviewed_ever seeding is lost.
            if c.path and c.id in resolved_comment_ids:
                skipped_resolved += 1
                # Resolution ends the FINDING, not the reviewer's stated inability to
                # review: a quota / PR-too-large placeholder is still true after
                # someone ticks its thread resolved. Fold the hard signal (which
                # excludes the bot) but never the work — the comment itself is done.
                self._fold_hard_signal(c)
                continue
            rb = detectors.bot_for_login(c.source)
            # A body sign-off (no path/diff_hunk) that shares its instant with an inline
            # finding from the SAME bot is one review submission's SUMMARY, not a verdict
            # that the finding is resolved: GitHub stamps a review body and its inline
            # comments with the same created_at, and ``_supersedes`` reads equal instants
            # as a tie (False), so the strictly-newer rule below never demotes such a
            # body. The finding must win that tie — fold the body as superseded so a
            # same-submission "LGTM" never crowns the bot voluntarily-done while its own
            # finding is still outstanding. Without this the finding is fixed in round 1
            # but its author lands in ``done``, is dropped from ``expected_bots()``, and
            # the fixed head is never re-requested for verification — the stale approval
            # then satisfies the auto-merge review gate. Only a BODY yields here: the
            # finding comment itself is actionable regardless of this flag (``superseded``
            # gates only the clean-review branch of ``_classify_signal``).
            same_submission_finding = (
                rb is not None and not (c.path or c.diff_hunk)
                and any(_same_instant(stamp, c.created_at)
                        for stamp in finding_stamps.get(rb, ())))
            # _supersedes, NOT _strictly_newer — the same predicate that BUILT
            # ``newest``, so the rule is symmetric. It differs in exactly one case:
            # an UNDATED comment (a degraded payload — GitHub always stamps). There a
            # dated message must still win, or an undated stale "LGTM" would fold its
            # author voluntarily-done, and the reviewer whose newest message is a real
            # finding would never be summoned at all.
            bot = self._classify_signal(
                c, now, batch_finding_stamps=finding_stamps,
                superseded=rb is not None and (
                    _supersedes(newest.get(rb), c.created_at) or same_submission_finding))
            if bot is not None:
                self._preflight_batch.append(c)
            if rb is not None:
                # Posted something at preflight → responded (protects it from the
                # persistent-silent warning), and was SEEN (so round 1 treats it
                # like a bot that already spoke this round — it quiesces on the
                # normal window instead of holding the round open as a never-seen
                # bot would).
                self.responded_ever.add(rb)
                self._preflight_seen.add(rb)
                # But it counts as an already-given VERDICT — one round 1 need not
                # wait on — only if it reached a terminal state (a clean sign-off,
                # a hard/rate exclusion) or handed over an actionable finding.
                # Mere issue-channel chatter is NOT a verdict: that bot stays in
                # the round-1 poll so its real review is still awaited.
                if (bot is not None or rb in self.done
                        or self.store.is_excluded(rb) or rb in self._rate_limited_until):
                    self._preflight_responders.add(rb)
        # An --rr-active restart may re-derive a reviewer's LATEST verdict as a clean
        # approval while OLDER inline findings from it still sit on the PR. `superseded`
        # gates only the clean-review branch of _classify_signal, so a non-clean older
        # finding falls through as actionable above and would re-dispatch the fixer
        # against feedback the reviewer has already withdrawn. Drop those findings here —
        # AFTER the whole history is folded, so the approval is definitely in
        # `self.approved` even though the endpoint-ordered loop may fold it AFTER the
        # finding. Scoped to a bot the restart folded APPROVED, and to a finding its
        # newest message supersedes: a genuinely fresh finding IS the bot's newest
        # message (never superseded) and its author never lands in `approved`, so its
        # re-request slot is left untouched.
        if restart and self._preflight_batch:
            kept = []
            for c in self._preflight_batch:
                b = detectors.bot_for_login(c.source)
                # updated_at-then-created_at (the same effective-stamp rule the errored
                # comeback uses): an EDITED finding must prove its recency by its edit
                # time, or a stale approval posted between its original post and its
                # edit would still crown it "newer" and this finding would be dropped as
                # stale even though the edit postdates the approval.
                if b in self.approved and _supersedes(newest.get(b), c.updated_at or c.created_at):
                    continue  # stale finding under this bot's newer approval — not re-fixed
                kept.append(c)
            self._preflight_batch = kept
        # The between-round quota re-check must cover the preflight batch too: a
        # novel-wording quota message already on the PR would otherwise be recorded
        # as a genuine review and satisfy the never-merge gate. Run it BEFORE the
        # baseline is seeded (the re-check skips already-baselined ids), so the same
        # safety net the poll path enjoys applies to pre-existing comments.
        self._recheck_quota_between_rounds(fresh)
        # These pre-existing comments are round 1's baseline — new comments that
        # arrive after are attributed to (and re-checked in) the round they land in.
        self._note_baseline(fresh)
        # last_seen is a round-scoped stamp; clear the marks the fold set so the
        # first real round starts clean (round 1's poll resets them too, but a
        # round-1 fast exit — empty fleet — skips that reset).
        for st in self.bots.values():
            st.last_seen = None
        if skipped_resolved:
            print(f"[preflight] {skipped_resolved} already-resolved comment(s) "
                  f"skipped — their reviewers are summoned normally")
        if self._preflight_batch:
            print(f"[preflight] {len(self._preflight_batch)} pre-existing comment(s) "
                  f"to process in round 1 without waiting")

    def _fold_hard_signal(self, comment: Comment) -> None:
        """Apply ONLY the hard-cause exclusions (retired / quota / PR-too-large) from a comment
        whose WORK is finished — an inline finding on a RESOLVED review thread, which
        the preflight fold skips. The exclusion outlives the resolution: a reviewer
        that said it was out of quota is still out of quota, and re-summoning it would
        burn a round on a bot that cannot answer.

        ERRORED is deliberately not recordable here, exactly as in ``_classify_signal``:
        an INLINE comment IS review output, so a body that trips the errored regex on a
        thread root is a finding, never a failure placeholder — and only inline roots
        reach this method.

        RETIREMENT is the one cause that must be read even when a state is ALREADY
        recorded — see the guard below."""
        bot = detectors.bot_for_login(comment.source)
        if bot is None:
            return
        st = self._bot_state(bot)
        # A cause (or a sign-off) is already recorded — never overwrite it, with
        # ONE carve-out: RETIREMENT, the only PERMANENT cause. Under --rr-active
        # the restore runs BEFORE this snapshot, so a newer clean sign-off has
        # already set st.signal = CLEAN by the time an OLDER retirement notice on
        # a RESOLVED thread reaches here — and a resolved comment's only reader is
        # this method. Returning early there left the dead reviewer crowned and
        # folded into reviewed_ever, where it satisfied the never-merge-unreviewed
        # gate alone. The equivalent LIVE run records the notice first and no later
        # clean comment can retract it, so the restart must reach the same state.
        #
        # Admission is the DETERMINISTIC retirement regex, which detect_signal
        # requires before it can ever return SIGNAL_RETIRED — a necessary
        # condition, so no retirement is lost, and any other body still short-
        # circuits here without paying for the full (model-gated) classification.
        # Already-retired is nothing to redo. Anything admitted that the full path
        # then reads as NOT retirement re-asserts the guard below.
        recorded = st.signal is not None or self.store.is_excluded(bot)
        if recorded and (st.signal == detectors.SIGNAL_RETIRED
                         or not detectors.is_retired_message(comment.text)):
            return
        if self.quota_llm is not None:
            pr_title, pr_body = self._fetch_pr_title_body()
        else:
            pr_title, pr_body = None, None
        signal = detectors.detect_signal(
            comment.text, quota_llm=self.quota_llm, pr_title=pr_title, pr_body=pr_body)
        if signal == detectors.SIGNAL_RETIRED:
            # First, and recordable here unlike ERRORED: an inline comment being
            # review OUTPUT is what makes an errored body a finding rather than a
            # placeholder, but a retirement notice says the reviewer will never
            # review AGAIN — that outlives the finding it is attached to exactly
            # as a quota cap does, and re-summoning a shut-down service would
            # burn every remaining round on a bot that cannot answer.
            # _record_retired overwrites any weaker state on purpose: it upgrades
            # the bot to the PERMANENT exclusion tier and revokes every review
            # credit a clean-looking earlier message (or a restored sign-off) won.
            self._record_retired(bot)
        elif recorded:
            # Only the retirement carve-out above got this comment past the
            # already-recorded guard, and the full classification disagreed — so
            # the cause already on record stands, untouched.
            return
        elif signal == detectors.SIGNAL_QUOTA:
            self.store.exclude_quota(bot)
            st.signal = signal
            self.notice("exclusion", f"{bot} excluded for the run: quota exhausted",
                        status="skip")
        elif signal == detectors.SIGNAL_PR_TOO_LARGE:
            self.store.exclude_pr_too_large(bot)
            st.signal = signal
            self.notice("exclusion", f"{bot} excluded for the run: PR too large",
                        status="skip")

    def _resolved_thread_comment_ids(self) -> Set[str]:
        """Every comment id — root AND replies — in every review thread GitHub reports
        RESOLVED. A resolved thread is FINISHED work: the root finding is done and so is
        every follow-up reply inside it, so on a restart NONE of its comments should be
        re-folded as fresh work. Matching only the root would leave a reply looking
        active — making its author a preflight responder, reprocessing the stale reply,
        and dropping it from round 1's summon (exactly the skip this guard exists for).
        Fail-SOFT: any reader error (a gh/GraphQL blip, no owner/repo configured, a
        malformed node) degrades to an empty set — i.e. exactly today's behaviour, where
        no comment is filtered — and never crashes the preflight fold."""
        try:
            threads = self.fetch_threads(self.pr, repo=self._polish_repo_key(), cwd=self.cwd)
            ids: Set[str] = set()
            for t in threads:
                if t.is_resolved:
                    ids |= set(t.comment_ids)
            return ids
        except Exception:
            return set()

    def _populate_repo_gate(self) -> None:
        """Populate ``self._repo_gate_excluded`` ONCE, before round 1, from the
        per-reviewer availability probe. Only Claude is reliably detectable with
        the loop's user token (a Contents-API GET of claude-code-review.yml), so
        an ABSENT workflow excludes "claude" — its idle row badges "Not configured
        (repo) 🔧". Copilot/Codex/Gemini are NEVER probed here and never enter the
        set: Copilot's summon 422 is overloaded (enabled-but-busy vs not-enabled,
        and it can succeed-silently — cli/cli#11245) and a Codex/Gemini App
        install can only be read with an App JWT the loop's user token cannot mint
        (GET repos/{repo}/installation → 404), so their silence is the ONLY honest
        signal. Monotonic for the run: guarded so it never re-evaluates or flips a
        badge mid-round. Fail-closed — the probe treats any gh/auth/timeout error
        as an absent workflow."""
        if self._repo_gate_probed:
            return
        self._repo_gate_probed = True
        # Skip the gh probe entirely when Claude is not in the enabled fleet —
        # _bot_status_text's "not-requested" path never reads _repo_gate_excluded.
        if "claude" not in active_reviewers(self.cfg, self.repo):
            return
        if not detectors.detect_claude_workflow_present(
                self.repo, cwd=self.cwd, run=self.gh_run):
            self._repo_gate_excluded.add("claude")

    # ------------------------------------------- protections + owner holds

    def _refresh_protections(self) -> Optional[protections.Snapshot]:
        """Read the PR description afresh and pin THIS round's protections. A failed
        read — the fetch, or a description whose protections cannot be read — reuses
        the run's last good reading (over-limit state included); with none, the round
        is unreadable and reviewer edits wait. W5–W7 print once per run. None when
        the feature is not wired."""
        if self.protections_fetch is None:
            return None
        body = self._fetch_protections_body()
        # With no earlier good reading, a failed fetch would pin the round
        # unreadable and defer every reviewer edit — on ANY PR, protections listed
        # or not — so a transient failure is retried first. Only the fetch is
        # retried: a description whose protections cannot be read reads the same
        # every time. With an earlier reading, the reuse below is already safe.
        for _ in range(PROTECTIONS_FETCH_ATTEMPTS - 1):
            if isinstance(body, str) or self._protections_last_good is not None:
                break
            self.sleep(PROTECTIONS_FETCH_RETRY_DELAY)
            body = self._fetch_protections_body()
        snap = None
        if isinstance(body, str):
            try:
                snap = self._protections_last_good = protections.snapshot_from_body(body)
            except protections.ProtectionReadError:
                pass
        if snap is None:
            snap = (protections.UNREADABLE if self._protections_last_good is None
                    else replace(self._protections_last_good, reused=True))
        for key, text in protections.round_warnings(snap):
            if key in self._protection_warned:
                continue
            self._protection_warned.add(key)
            print(text, flush=True)
            if key == "W5":
                # Also on the Clearance surface; informational, so nothing waits on it.
                self.adapter.escalation.notifier.send(Ask(id="protection-limit", question=text))
        self._round_protections = snap
        return snap

    def _fetch_protections_body(self) -> Optional[str]:
        try:
            return self.protections_fetch()
        except Exception:
            return None

    def _round_prompt_protections(self) -> Tuple[str, ...]:
        snap = self._round_protections
        return snap.blocks if snap is not None and snap.readable else ()

    def _login(self) -> Optional[str]:
        if self._login_cache is None:
            try:
                login = self.login_fetch()
            except Exception:
                login = None
            self._login_cache = login if isinstance(login, str) and login else None
        return self._login_cache

    def _thread_history(self) -> Optional[List["gh_ingest.ReviewThread"]]:
        """Every review thread with its complete history, or None when any of it
        could not be read — never a partial list mistaken for the whole."""
        try:
            threads = self.fetch_threads(self.pr, repo=self._polish_repo_key(), cwd=self.cwd)
        except Exception:
            return None
        if any(not getattr(t, "complete", True) for t in threads):
            return None
        return list(threads)

    @staticmethod
    def _hold_key(root: str, inline: bool) -> str:
        """Holds are keyed apart by kind: a review-body finding's id and an inline
        comment's id are separate GitHub id spaces and may coincide."""
        return root if inline else f"review:{root}"

    def _comment_key(self, comment: Comment) -> str:
        return self._hold_key(comment.root_id, bool(comment.path))

    def _hold_blocks(self, key: str, comment: Comment) -> bool:
        hold = self._protection_holds.get(key)
        if hold is None:
            return False
        # A request an earlier Keep on this root refused stays refused whatever a
        # later hold on the reopened thread is now — pending, kept or allowed.
        if comment.id in protections.kept_after(hold):
            return True
        if hold["state"] not in ("pending", "keep", "manual"):
            return False
        # Keep refuses exactly the requests it held (the root, for a record naming
        # none); any other comment on the thread is a request of its own.
        return hold["state"] != "keep" or comment.id in (hold.get("sources") or [hold["root_id"]])

    def _allowances(self, key: str) -> Tuple[str, ...]:
        """The owner's waivers for this hold that still match a listed protection
        word for word; a waiver whose text has since changed waives nothing."""
        hold = self._protection_holds.get(key) or {}
        listed = set(self._round_prompt_protections())
        return tuple(a for a in hold.get("allowances") or () if a in listed)

    def _comment_allowances(self, comment: Comment) -> Tuple[str, ...]:
        """The waivers that reach ``comment``: its hold's, but none for a request a
        Keep on its root refused — a later request's Allow never covers it."""
        key = self._comment_key(comment)
        if comment.id in protections.kept_after(self._protection_holds.get(key) or {"root_id": ""}):
            return ()
        return self._allowances(key)

    def _adopt_hold(self, hold: dict, *, request: str, reviewer: Optional[str], inline: bool,
                    path: Optional[str] = None, diff_hunk: Optional[str] = None) -> str:
        hold.update(request=request or "", reviewer=reviewer or "reviewer", inline=inline,
                    path=path, diff_hunk=diff_hunk)
        key = self._hold_key(hold["root_id"], inline)
        self._protection_holds[key] = hold
        if hold["state"] == "keep" and inline:
            self._kept_roots.add(hold["root_id"])
        return key

    def _adopt_restored(self, hold: dict, by_id: Dict[str, Comment], *, inline: bool) -> None:
        """Adopt a restored hold with the requests its records name, read back from
        those very comments. A pending hold whose root or any of whose requests
        cannot be found (a deleted or emptied comment, which no decision can then
        be recorded against) is unavailable: it blocks, but is never asked about or
        re-dispatched by guesswork."""
        names = hold.get("sources") or []
        found = [by_id[s] for s in names if s in by_id]
        if len(found) < len(names) or hold["root_id"] not in by_id:
            hold["unavailable"] = True          # read only by the pending-hold ask
        # A hold naming no request (an older or another author's marker) whose root
        # reads is still asked about, quoting it; its Allow re-sends nothing.
        first = (found or [by_id.get(hold["root_id"]) or Comment(id=hold["root_id"], text="")])[0]
        key = self._adopt_hold(hold, request=first.text, reviewer=first.source,
                               inline=inline, path=first.path, diff_hunk=first.diff_hunk)
        self._protection_sources[key] = [(c, None) for c in found]

    def _restore_protection_holds(self) -> None:
        """Rebuild every owner hold from the records the loop's own account posted —
        on review threads, and on the PR conversation for review-body findings —
        before any resolved-thread filtering. An unreadable login or history leaves
        the run unable to rule a hold out, so merging waits."""
        login = self._login()
        threads = self._thread_history()
        try:
            comments = self.fetch(self.pr, repo=self.repo, cwd=self.cwd)
        except Exception:
            comments = None
        bodies = ([c.body or "" for t in threads or () for c in t.comments]
                  + [c.text or "" for c in comments or ()])
        self._history_may_hold = (threads is None or comments is None
                                  or any(protections.MARKER in b for b in bodies))
        if login is None or threads is None or comments is None:
            self._protection_history_unknown = True
            return
        self._protection_history_unknown = False
        firsts = {t.comments[0].id for t in threads if t.comments}
        for t in threads:
            if not t.comments:
                continue
            # A deleted root's authentic records still name it: its hold is restored
            # from the thread that carries them, as is the thread's first comment's.
            # Another author's marker for a root that is not there claims nothing.
            named = {d["root"] for d in (protections.parse_record(c.body)
                                         for c in t.comments if c.author == login) if d}
            for root_id in [t.comments[0].id] + sorted(named - firsts):
                hold = protections.restore_protection_hold(
                    root_id=root_id, login=login,
                    history=[{"root_id": root_id, "body": c.body, "author": c.author}
                             for c in t.comments])
                if hold is not None:
                    self._adopt_restored(hold, {c.id: Comment(
                        id=c.id, text=c.body, source=c.author or "reviewer", path=c.path,
                        diff_hunk=c.diff_hunk, in_reply_to=None if c.id == root_id else root_id)
                        for c in t.comments}, inline=True)
        bodies = {c.id: c for c in comments if not c.path and not c.from_issue_channel}
        records = [c for c in comments if c.from_issue_channel and protections.MARKER in c.text]
        for root_id in sorted({d["root"] for d in map(protections.claimed_record,
                                                       (c.text for c in records)) if d}):
            if self._hold_key(root_id, False) in self._protection_holds:
                continue
            # A review whose body is gone, blank or lost to another id still has its
            # authentic records: the hold stands, unavailable. Another author's
            # marker for a review that is not there claims nothing.
            root = bodies.get(root_id)
            if root is None and not any(
                    c.source == login and (protections.parse_record(c.text) or {}).get("root")
                    == root_id for c in records):
                continue
            history = [] if root is None else [
                {"root_id": root_id, "body": root.text, "author": root.source}]
            hold = protections.restore_protection_hold(
                root_id=root_id, login=login,
                history=history + [{"root_id": root_id, "body": c.text, "author": c.source}
                                   for c in records])
            if hold is not None:
                self._adopt_restored(hold, {root_id: root} if root else {}, inline=False)

    def _protections_at_start(self) -> None:
        """Pin the first reading and restore every hold already recorded on the PR —
        whatever the description lists now: a hold outlives an edited heading."""
        if self.protections_fetch is None:
            return
        self._refresh_protections()
        self._restore_protection_holds()

    def _history_blocks_edits(self) -> bool:
        """The hold history could not be read where a hold may stand — the
        description lists protections, a marker was read, or a read that would
        show one failed — so no reviewer edit may land until it reads. A login
        failure alone, with complete marker-free reads, changes nothing."""
        snap = self._round_protections
        return self._protection_history_unknown and (
            self._history_may_hold or (snap is not None and snap.found))

    def _unasked_hold_comments(self, present: Iterable[str]) -> List[Comment]:
        """A comment standing for each pending hold not yet asked this run (a
        restored one), so the round asks it even when nothing new arrived."""
        present = set(present)
        out = []
        for key, hold in self._protection_holds.items():
            if not self._askable(hold) or key in present:
                continue
            if protections.protection_ask(hold, reviewer="", request="").id in \
                    self._protection_ask_roots:
                continue
            out.append(Comment(id=hold["root_id"], text=hold.get("request") or "",
                               source=hold.get("reviewer") or "reviewer",
                               path=hold.get("path") if hold.get("inline", True) else None,
                               diff_hunk=hold.get("diff_hunk")))
        return out

    def _post_record(self, hold: dict, body: str, *, require_open: bool = False) -> bool:
        """Post one record on the hold's root thread. ``require_open``: only while
        GitHub shows that thread open (the manual choice)."""
        root, inline = hold["root_id"], hold.get("inline", True)
        if require_open and inline:
            threads = self._thread_history()
            thread = next((t for t in threads or () if t.root_comment_id == root), None)
            if thread is None or thread.is_resolved:
                return False
        try:
            return self.reply_post(root, body, inline=inline) is True
        except Exception:
            return False

    @staticmethod
    def _askable(hold: dict) -> bool:
        """A pending hold the owner can be asked about: its record is on GitHub and
        every request it holds is known."""
        return (hold["state"] == "pending" and not hold.get("unposted")
                and not hold.get("unavailable"))

    def _ask_hold(self, key: str) -> None:
        hold = self._protection_holds[key]
        ask = protections.protection_ask(hold, reviewer=hold.get("reviewer") or "reviewer",
                                         request=hold.get("request") or "")
        if ask.id in self._protection_ask_roots:
            return
        self._protection_ask_roots[ask.id] = key
        self.adapter.escalation.delivered.append(ask)
        self.adapter.escalation.notifier.send(ask)

    def _open_protection_holds(self, comments: Sequence[Comment],
                               results: Sequence[CommentResult],
                               actions: Sequence[ActionResult]) -> None:
        """Turn this round's protection conflicts into owner holds: post the pending
        record (W1) on the root thread, then ask (W2). Each held request gets its
        own pending record, naming its comment, and is never recorded twice; a
        second request on a still-pending root joins its hold, widening it to any
        new protection. A hold whose pending record cannot be posted is not asked —
        an answer the thread cannot carry would not survive a restart — and stays
        pending."""
        for c, r, a in zip(comments, results, actions):
            info = a.protection_hold
            if not info:
                continue
            key, origin = self._comment_key(c), info["origin"]
            texts = list(info["protection_texts"])
            prior = self._protection_holds.get(key)
            pending = prior is not None and prior["state"] == "pending"
            # A comment on a pending hold's thread is held, never classified, so
            # each request reaches here once while its hold is open.
            sources = self._protection_sources.get(key, []) if pending else []
            self._protection_sources[key] = sources + [(c, r)]
            if pending and (prior["origin"], prior["protection_texts"]) == (origin, texts):
                hold = prior
            else:
                if pending:
                    texts = list(dict.fromkeys(prior["protection_texts"] + texts))
                    if protections.GUARD in (origin, prior["origin"]):
                        origin = protections.GUARD
                hold = protections.make_protection_hold(root_id=c.root_id, origin=origin,
                                                        protection_texts=texts)
                hold["allowances"] = list((prior or {}).get("allowances") or [])
                hold["kept"] = protections.kept_after(prior) if prior else []
                hold["sources"] = list(prior["sources"]) if pending else []
                hold["unposted"] = pending and prior.get("unposted", False)
                self._adopt_hold(hold, request=c.text, reviewer=c.source, inline=bool(c.path),
                                 path=c.path, diff_hunk=c.diff_hunk)
            hold["sources"] = hold["sources"] + [c.id]
            record = protections.record_body("pending", hold["root_id"], hold["origin"],
                                             hold["protection_texts"], c.id)
            # W1 before any question; one retry, then the hold waits unasked.
            if not (self._post_record(hold, record) or self._post_record(hold, record)):
                hold["unposted"] = True
        for key, hold in list(self._protection_holds.items()):
            if self._askable(hold):
                self._ask_hold(key)

    def _thread_requests_resolved(self, root: str, refused: Iterable[str] = ()) -> bool:
        """Every request the run processed on this inline thread — bar the ones a
        Keep refused — reached a resolved final, and none waits unsettled. A thread
        whose own root fix was rejected is never closed on a reply's decision."""
        if root in self._unsettled_roots:
            return False
        refused = set(refused)
        return all(final in _RESOLVED_FINALS for cid, (r, final) in self._inline_finals.items()
                   if r == root and cid not in refused)

    def _kept_sources(self, root: str) -> List[str]:
        """The requests a Keep on ``root`` refused. Only a Keep refuses: once the
        thread reopened, a later hold's own requests (pending, or allowed and
        re-run) are not refused, so a rejected fix among them keeps it open."""
        hold = self._protection_holds.get(root)
        if not hold:
            return [root]
        return protections.kept_after(dict(hold, root_id=root))

    def _settled_hold_roots(self) -> Set[str]:
        """Inline threads an owner decision made the run's to close: a kept one, and
        an allowed one whose held requests were all re-run to a resolved final — in
        both, only once every other request processed on the thread is resolved."""
        out = {r for r in self._kept_roots
               if self._thread_requests_resolved(r, self._kept_sources(r))}
        for hold in self._protection_holds.values():
            if not hold.get("inline", True) or hold["state"] != "allow":
                continue
            root = hold["root_id"]
            held = hold.get("sources") or [root]
            if (all(s in self._inline_finals for s in held)
                    and self._thread_requests_resolved(root, protections.kept_after(hold))):
                out.add(root)
        return out

    def _resolve_kept_root(self, hold: dict) -> None:
        """Keep closes only an inline root's own thread; a review-body finding has
        no thread, and its id must never be matched against a thread root. A thread
        with another request still unresolved stays open for the merge gate."""
        if not hold.get("inline", True) or hold["root_id"] in self._unsettled_roots:
            return
        root = hold["root_id"]
        self._kept_roots.add(root)
        refused = protections.kept_after(dict(hold, state="keep"))
        if not self._thread_requests_resolved(root, refused):
            return
        if any(r == root and cid not in refused and cid in self._unpublished_fixed
               for cid, (r, _final) in self._inline_finals.items()):
            # A request on this thread was fixed this round but is not yet on the
            # PR: the thread closes once the round's push lands it, never before.
            self._deferred_kept_roots.add(root)
            return
        self._resolve_root_threads(root)

    def _publish_round_fixes(self) -> None:
        """This round's fixes are on the PR (pushed, or nothing to publish): close
        the kept threads that were waiting for them."""
        self._unpublished_fixed.clear()
        deferred, self._deferred_kept_roots = self._deferred_kept_roots, set()
        for root in sorted(deferred):
            if root in self._unsettled_roots or not self._thread_requests_resolved(
                    root, self._kept_sources(root)):
                continue
            self._resolve_root_threads(root)

    def _resolve_root_threads(self, root: str) -> None:
        for t in self._thread_history() or ():
            if t.root_comment_id == root and not t.is_resolved:
                try:
                    self.resolve_thread(t.id, cwd=self.cwd)
                except Exception:
                    pass

    def _edits_blocked(self) -> bool:
        snap = self._round_protections
        return (snap is not None and snap.blocked) or self._history_blocks_edits()

    def _blocked_action(self, comment: Comment) -> ActionResult:
        snap = self._round_protections
        why = ("" if not snap.blocked
               else protections.W7 if not snap.readable
               else protections.W5.format(n=snap.count, m=snap.chars))
        # Never cleared, and the comment is never re-queued, on purpose: a blocked
        # round defers EVERY fix it holds, so it lands nothing and the run ends at
        # the clean exit — no later round exists to re-make the edit, and merging a
        # PR whose requested change was never made would be wrong. A transient read
        # failure is absorbed earlier instead (_refresh_protections retries it).
        self._edits_deferred = True
        return ActionResult(comment.id, "fix", "deferred", why)

    def _redispatch_allowed(self, key: str, actionable: List[Comment],
                            results: List[CommentResult],
                            round_actions: List[ActionResult]) -> None:
        """The owner allowed this root's change: re-run every request its hold holds
        through the same fixer and verification gates, waiving ONLY the allowed
        texts. Never on a worktree a rollback this round could not prove clean: the
        round halts before its push instead, and the recorded Allow is honoured on
        the next run."""
        if any(a.rollback_failed for a in round_actions):
            return
        allow = self._allowances(key)
        blocks = self._round_prompt_protections()
        for c, r in self._protection_sources.get(key, []):
            # A classifier-origin hold (kernel_status PROTECTION_HOLD, with or
            # without named conflicts) never reached the kernel: the Allow waives
            # the protection, not the label, so the request is classified again
            # with the waiver and the kernel decides its disposition — an INVALID or
            # OUTDATED request is still discarded, a question still escalated. Only
            # a fixer / verifier hold already carries the kernel's own "fix".
            if r is None or r.kernel_status == loop.PROTECTION_HOLD:
                r = process_comments([c], adapter=self.adapter,
                                     classify_runner=self.classify_runner,
                                     max_rounds=self.max_rounds, protections=blocks,
                                     allowances={c.id: allow})[0]
            else:
                r = replace(r, disposition="fix", protections=blocks, allowances=allow,
                            protection_conflicts=())
            if self._edits_blocked() and r.disposition == "fix":
                a = self._blocked_action(c)
            elif r.disposition == "fix":
                a = self._redispatch_fix(c, r)
            else:
                a = act_on_result(c, r, adapter=self.adapter, fix_dispatch=self.fix_dispatch)
            print(f"  [{a.final:16}] comment {a.comment_id} ({a.disposition})"
                  + (f" — {a.detail}" if a.detail else ""))
            ids = [x.id for x in actionable]
            if c.id in ids:
                k = ids.index(c.id)
                old = round_actions[k]
                results[k], round_actions[k] = r, a
                self.actions = [a if x is old else x for x in self.actions]
            else:
                actionable.append(c)
                results.append(r)
                round_actions.append(a)
                self.actions.append(a)
            if c.path:
                self._inline_finals[c.id] = (c.root_id, a.final)
                if a.final == "fixed" and self.push:
                    self._unpublished_fixed.add(c.id)
            if c.path and a.final in _RESOLVED_FINALS:
                self._handled_inline_ids.add(c.id)
            if a.protection_hold:
                self._round_held_ids.add(c.id)
                self._open_protection_holds([c], [r], [a])

    def _redispatch_fix(self, comment: Comment, result: CommentResult) -> ActionResult:
        """Run an allowed request's fix, keeping the round's fixer-output fingerprint
        current. The re-dispatch runs after the round's fingerprint was taken (and
        after the escalation wait), so its edit would otherwise read as foreign at
        commit time. Fail-closed: the tree must still be exactly what the round's
        fixers left — nothing at all when none fixed — before this fixer runs, or
        the fingerprint is dropped for the round; an edit made during the wait is
        therefore never vouched for. Taken again once the fixer returns."""
        if not self._round_fingerprinting:
            return act_on_result(comment, result, adapter=self.adapter,
                                 fix_dispatch=self.fix_dispatch)
        expected = self._round_fixer_output
        if expected is not None and self._fixer_output_fingerprint() != expected:
            expected = None
        a = act_on_result(comment, result, adapter=self.adapter, fix_dispatch=self.fix_dispatch)
        self._round_fixer_output = (self._fixer_output_fingerprint()
                                    if expected is not None else None)
        return a

    def _settle_protection_answers(self, answers: Dict[str, Optional[str]],
                                   actionable: List[Comment], results: List[CommentResult],
                                   round_actions: List[ActionResult]) -> None:
        login = self._login()
        for ask_id, raw in answers.items():
            key = self._protection_ask_roots.get(ask_id)
            hold = self._protection_holds.get(key) if key is not None else None
            if hold is None or hold["state"] != "pending":
                continue
            probe = protections.protection_ask(hold, reviewer="", request="")
            if probe.id != ask_id:
                continue   # an answer to an earlier, superseded question
            action = protections.decode_protection_answer(probe, raw)
            refix: List[str] = []
            settled = protections.settle_protection_hold(
                hold, answer=raw, login=login,
                post_reply=lambda body, h=hold, act=action: self._post_record(
                    h, body, require_open=(act == "manual")),
                resolve_thread=lambda root, h=hold: self._resolve_kept_root(h),
                refix=lambda root, k=key: refix.append(k))
            self._protection_holds[key] = settled
            for k in refix:
                self._redispatch_allowed(k, actionable, results, round_actions)

    def _has_pending_hold(self) -> bool:
        return any(h["state"] == "pending" for h in self._protection_holds.values())

    def _protections_permit_merge(self) -> bool:
        """Every merge route — automatic, attended, no reviewers left — asks this
        first. Merging waits while the protections are unreadable with no earlier
        reading or over the limit, after any reviewer edit was held back unmade, while
        the hold history could not be read where a hold may stand, while any hold is
        unanswered, and while a manual hold's thread has not since been resolved by
        the account the loop runs as."""
        if self.protections_fetch is None:
            return True
        snap = self._refresh_protections()
        if snap.blocked or self._edits_deferred or self._unsettled_roots:
            return False
        if self._protection_history_unknown:
            self._restore_protection_holds()
            if self._history_blocks_edits():
                return False
        if self._has_pending_hold():
            return False
        manual = [h for h in self._protection_holds.values() if h["state"] == "manual"]
        if not manual:
            return True
        login = self._login()
        threads = self._thread_history()
        if not login or threads is None:
            return False
        by_root = {t.root_comment_id: t for t in threads}
        for hold in manual:
            t = by_root.get(hold["root_id"])
            if not (hold.get("inline", True) and t is not None and t.is_resolved
                    and t.resolved_by == login):
                return False
        return True

    def run(self) -> RunOutcome:
        """Snapshot the run-start fleet (for the SAFETY gate's empty-vs-silent
        distinction), drive the round loop, and ALWAYS emit the persistent
        silent-reviewer warning at run end (every exit path, via ``finally``)."""
        # Probe per-reviewer availability ONCE, before round 1 — its result is
        # monotonic for the run (see _populate_repo_gate).
        self._populate_repo_gate()
        # Owner holds on the PR's listed protections are restored before anything
        # reads, filters or resets reviewer state — in every launch mode.
        self._protections_at_start()
        if self.rr:
            # --rr re-pings everyone: clear the SOFT exclusions (voluntarily-done
            # + polish-only + reviewed-no-change) so a previously-satisfied
            # reviewer is summoned again. The hard buckets (quota / PR-too-large
            # / errored) are never cleared.
            self.done.clear()
            self._reaction_done.clear()
            self.approved.clear()
            self.polishing.clear()
            self.reviewed_no_change.clear()
            # The on-disk polish record is the CROSS-RESTART form of self.polishing —
            # a soft exclusion that outlives the process — so drop it too. Otherwise a
            # --rr run that ends at an unadvanced HEAD with an empty polish set cannot
            # erase it: write_polish_state's empty no-clobber refuses that same-tip
            # write, and --rr never sets _polish_restored (it skips both the preflight
            # and _rr_active_restore that would). The stale verdict would then survive
            # for a later --rr-active restart to restore — re-skipping the very reviewer
            # --rr was explicitly used to re-include.
            polish_state.clear_polish_state(self.pr, self._polish_repo_key())
        # Snapshot the run-start fleet BEFORE preflight folds responders into
        # done/exclusions, so the SAFETY gate still measures the FULL expected
        # fleet: a PR everyone already approved has an empty round-1 expected set
        # but a non-empty run-start fleet + reviewed_ever, so it merges (case c)
        # rather than reading as "no reviewers configured" (case a).
        self._run_start_fleet = set(self.expected_bots())
        # F2: anchor the head-aware merge gate to the run-start LOCAL head. Read
        # once, before any fix lands, from `git rev-parse HEAD` (exact, race-free).
        # None only when the worktree head is unresolvable → the gate blocks
        # (fail-closed). The substantive boundary starts here (everything already on
        # the PR is unknown-provenance ⇒ substantive), as does round 1's review head.
        self._process_start_head = self._local_head_sha()
        self._last_substantive_head = self._process_start_head
        # A reviewer that reviews on open was asked about the starting head by the
        # PR itself; a re-request run records its own asks when it summons.
        if not (self.rr or self.rr_active):
            for bot in sorted(self._run_start_fleet):
                if (bot in detectors.STATUS_TABLE_READERS
                        and auto_on_open(self.cfg, bot, self.repo)):
                    self._record_ask(bot, self._process_start_head)
        # Preflight / restore signals are credited to the head reviewers could
        # see — a commit only this worktree has (a fixer's unpushed commit left
        # by an earlier run) never is.
        self._round_review_head = self._published_review_head()
        # The freshness cutoff preflight / restore signals are date-anchored against:
        # a sign-off older than the run-start commit reviewed an EARLIER head.
        self._round_review_head_time = (
            self._local_head_commit_time(self._round_review_head)
            if self._round_review_head else None)
        if self.preflight and not (self.rr or self.rr_active or self.rr_none):
            self._preflight_snapshot()
        elif self.preflight and self.rr_active:
            # --rr-active is the RESTART flag: reconstruct what the killed run
            # already knew, so no reviewer whose verdict is already in hand is
            # re-asked. Runs strictly AFTER the run-start fleet snapshot above —
            # folding first would shrink the fleet and silently weaken the
            # never-merge-unreviewed SAFETY gate at the clean exit.
            self._rr_active_restore()
        try:
            outcome = self._run_loop()
            # On a manual-landing hand-back, rebase the loop's OWN branch onto the
            # latest base + --force-with-lease push it, so the operator can merge a
            # current PR. No-op on a merged run; skips dirty/diverged Bucket-C
            # states; reports the HONEST post-rebase state (see _maybe_exit_rebase).
            self._maybe_exit_rebase(outcome)
            return outcome
        finally:
            self._warn_persistently_silent()

    def _run_loop(self) -> RunOutcome:
        for round_no in range(1, self.max_rounds + 1):
            self._apply_rate_limit_comeback()
            # One protections reading pinned for this whole round (round 1's was
            # taken at run start); every classifier, fixer and verifier call reads it.
            if round_no > 1:
                self._refresh_protections()
                if self._protection_history_unknown:
                    self._restore_protection_holds()
            self._round_held_ids = set()
            # F2: capture the round-START head reviewers check out this round (the
            # loop pushes fixes only at round end, so the local head at round top
            # is normally the previous round's pushed tip): the local head when
            # GitHub shows it, else GitHub's (:meth:`_published_review_head`). A
            # fresh sha-less clean signal folded this round anchors to it — the
            # commit the bot was actually asked to review, never a mid-round head
            # and never a commit only this worktree has.
            self._round_review_head = self._published_review_head()
            # …and its commit time, the cutoff a sha-less clean signal folded THIS
            # round must post-date. Re-read per round: the head advances on each
            # substantive push, so a sign-off written against the PREVIOUS head is
            # stale for this one and must not be credited with reviewing it.
            self._round_review_head_time = (
                self._local_head_commit_time(self._round_review_head)
                if self._round_review_head else None)
            expected = _canonical(self.expected_bots())
            # Round 1 consumes the preflight batch — actionable comments already on
            # the PR, folded through _classify_signal at run start. Consumed once;
            # later rounds always see an empty batch.
            preflight_batch: List[Comment] = []
            if round_no == 1 and self._preflight_batch:
                preflight_batch = self._preflight_batch
                self._preflight_batch = []
            # A restored owner hold nobody has been asked about yet this run rides
            # the round as its root comment, so it is asked even if nothing is new.
            held_batch = self._unasked_hold_comments(self._comment_key(c) for c in preflight_batch)
            # A round with no expected reviewer AND no pre-existing work left is a
            # clean finish. Preflight having folded every responder into
            # done/exclusions is exactly how an already-reviewed PR reaches this
            # with round_no == 1, so the poll wait is skipped entirely.
            if not expected and not self.rr_none and not preflight_batch and not held_batch:
                # …unless a head carrying changes no reviewer has seen is still
                # unreviewed: then this round asks the reviewers the run set aside
                # (_readmit_fallback_reviewers) instead of ending there.
                if self._readmit_fallback_reviewers():
                    expected = _canonical(self.expected_bots())
                if not expected:
                    if self.rr_active and round_no == 1:
                        print("[round] --rr-active: no still-active reviewers — clean exit")
                    return self._clean_exit(round_no - 1)

            if self.rr_none:
                # --rr-none: no reviewer is summoned or polled (expected is empty).
                # The first _wait_for_quiescence ingest still returns the comments
                # already on the PR, and all([]) quiesces the round instantly, so
                # existing comments are fixed and the run then merges via the
                # _clean_exit rr-none gates. Skip the skipped-reviewer log + the
                # "expecting" banner: every reviewer is sidelined on purpose, which
                # is not the silent disappearance those lines exist to explain.
                if round_no == 1:
                    print("[round] --rr-none: summoning no reviewers — fixing any "
                          "comments already on the PR, then merging on a clean exit")
            else:
                self._log_skipped(expected)  # honest skip-reason logging
                print(f"[round] Round {round_no} of {self.max_rounds} — expecting: "
                      f"{', '.join(expected)}")
            # Round 1 neither re-summons nor waits on a preflight responder — it
            # already gave its verdict this run and will not re-post until it is
            # re-requested after a fix, so polling it would burn the min-bot wait
            # on an already-reviewed PR. Later rounds re-request + poll it as usual.
            poll_expected = ([b for b in expected if b not in self._preflight_responders]
                             if round_no == 1 else list(expected))
            # Was the worktree ALREADY carrying uncommitted content when this round
            # began, before any fixer of this round could write to it? Sampled here,
            # ahead of the summon, the poll and the fix batch — sampled any later it
            # would read this round's own fixes and every round would count as dirty.
            #
            # Why it matters: the round's commit stages the whole tree, and a
            # COSMETIC-only round's commit keeps the review already in hand. Content
            # left behind earlier — a SUBSTANTIVE fix stranded uncommitted when the
            # operator stopped on a red test gate (or left it unanswered), a fix a
            # pre-commit hook rejected, a run that was killed mid-round — would ride
            # that commit onto the PR and merge on a review of an older head that
            # never contained it. A round that STARTED dirty therefore does not get
            # the cosmetic exemption for its commit (see ``carried_residue`` below).
            #
            # The predicate is "would the round's commit stage any of it", the staging
            # guard's own, so a cold worktree's permanently held-back runner output
            # (``node_modules/``, ``target/``, coverage) never reads as dirty. An
            # unreadable status is not provably clean and counts as dirty.
            #
            # This is only the FIRST of two samples: the summon, the poll and the
            # classification pass below can take many minutes, and the shared
            # checkout may be edited in that window, so the sample is taken again
            # just before the first fixer (see below). What reaches the tree AFTER
            # the fixers is caught by comparing the commit with what they left on
            # disk (``fixer_output`` below).
            round_start_dirty = self._worktree_residue() is not False
            # Snapshot the stale-reaction set before re-requesting: a +1 already on
            # the PR is stale; one arriving after the re-request is a fresh signal.
            self._capture_reaction_baseline()
            # The instant reviewers are asked to look at _round_review_head — captured
            # BEFORE _summon, which ends by sleeping out the register delay. Taking it
            # after would put the floor a full register_delay AFTER the trigger landed
            # and refuse an anchor to every sign-off arriving in that window, blocking
            # a fully-reviewed PR. A sign-off predating the TRIGGER cannot be a response
            # to it; one arriving just after falls inside the accepted in-flight
            # residual documented on _anchor_clean_signal.
            self._round_summon_time = self.wall_clock()
            self._summon(round_no, poll_expected)
            # A chatter-only preflight bot that is still polled this round was seen
            # before it (it spoke at preflight), so it must not hold the round open
            # as a never-seen bot — stamp it seen at the poll's start.
            preseen = (self._preflight_seen & set(poll_expected)) if round_no == 1 else ()
            polled = self._wait_for_quiescence(poll_expected, self.clock(), preseen=preseen)
            self._record_round_attendance(poll_expected)  # silent-streak bookkeeping

            # Pre-existing comments need no poll window — they ride this round with
            # whatever the poll surfaced.
            actionable = list(preflight_batch) + polled
            seen_ids = {c.id for c in actionable}
            actionable += [c for c in held_batch if c.id not in seen_ids]
            # Their authors posted (at preflight); stamp them seen so the round
            # table renders them engaged rather than silent.
            for c in preflight_batch:
                b = detectors.bot_for_login(c.source)
                if b is not None:
                    self._bot_state(b).last_seen = self.clock()
            # Between-round quota re-check over this round's new-since-baseline
            # items, then fold those ids into the baseline for the next round.
            self._recheck_quota_between_rounds(self._round_new_comments)
            self._note_baseline(self._round_new_comments)

            if not actionable:
                self._render_round(round_no, [], [], expected)  # status-only round summary
                # Nothing was fixed, but the head may still have moved while the
                # round polled: a fixer of an earlier round, an operator or another
                # process committed or pushed. A commit the loop did not make needs
                # its own review — asked for while a round remains.
                moved = self._absorb_foreign_head(may_publish=round_no < self.max_rounds)
                if moved == "handback":
                    return self._handback("needs-human", round_no, rebase_skip=True)
                if moved == "carry":
                    self._carry_head = self._last_substantive_head
                    self._fallback_readmitted = set()
                    if round_no < self.max_rounds:
                        continue
                    return self._clean_exit(round_no)
                # Nothing to act on — but the reviewer this round asked may have
                # stayed silent or sent only a can't-review notice, leaving a head
                # that carries unseen changes unreviewed. Ask the fallback while a
                # round remains; with none left, the merge gate blocks as before.
                if round_no < self.max_rounds and self._readmit_fallback_reviewers():
                    continue
                return self._clean_exit(round_no)

            # A comment whose thread already carries an unsettled or owner-decided
            # hold is the owner's, not re-classified; an Allowed thread is classified
            # with exactly its waived texts.
            held_ids = {c.id for c in actionable if self._hold_blocks(self._comment_key(c), c)}
            # A held comment that is not one of its hold's requests is never asked about
            # here: its thread stays open, for the run after the hold is settled.
            self._unsettled_roots |= {
                c.root_id for c in actionable if c.id in held_ids
                and all(c is not h for h in held_batch)
                and c.id not in (self._protection_holds[self._comment_key(c)]["sources"]
                                 or [c.root_id])
                and c.id not in protections.kept_after(
                    self._protection_holds[self._comment_key(c)])}
            allow_map = {c.id: self._comment_allowances(c) for c in actionable
                         if self._comment_key(c) in self._protection_holds}
            results = process_comments(
                actionable, adapter=self.adapter, classify_runner=self.classify_runner,
                max_rounds=self.max_rounds, prior_attempts=self._prior_attempts(actionable),
                protections=self._round_prompt_protections(), allowances=allow_map,
                held_ids=held_ids,
            )
            # Second residue sample, after the summon, the poll and the (model-bound,
            # possibly slow) classification pass, and still ahead of every fixer of
            # this round — classification only decides, it never writes. An edit
            # that landed in the worktree DURING that wait (an operator or a
            # background process on the shared checkout) is as unreviewed as one
            # left behind by an earlier run, and this round's commit would stage it
            # just the same. Either sample reading dirty makes the round dirty;
            # sampling any later would read this round's own fixes.
            round_start_dirty = round_start_dirty or self._worktree_residue() is not False
            round_actions = []
            for c, r in zip(actionable, results):
                self._maybe_errored_comeback(c, r)  # review-output retract (subst/cosmetic)
                if c.id in held_ids:
                    round_actions.append(ActionResult(c.id, "escalate", "escalated"))
                elif self._edits_blocked() and r.disposition == "fix":
                    # Over the limit, unreadable with no earlier reading, or a hold
                    # history that could not be read: no reviewer edit may be made,
                    # kept or committed this round.
                    round_actions.append(self._blocked_action(c))
                else:
                    round_actions.append(
                        act_on_result(c, r, adapter=self.adapter, fix_dispatch=self.fix_dispatch))
            self.actions.extend(round_actions)
            self._round_held_ids = held_ids | {
                a.comment_id for a in round_actions if a.protection_hold}
            # Post each new hold's pending record on its thread, then ask the owner.
            self._open_protection_holds(actionable, results, round_actions)
            self._note_failed_fixes(actionable, round_actions)
            # What this round's fixers left on disk, read the moment the last one
            # returns — BEFORE the escalation wait and the commit step's test gate,
            # each of which can hand the tree to a human for many minutes: a failed
            # fix offers "apply the change manually", and a red gate's "I've fixed
            # it" commits the operator's own edits along with the round's fixes.
            # The pushed commit is compared with it below (``carried_residue``), so
            # anything it carries that the fixers did not write moves the boundary.
            # Only a round that started clean and is about to commit needs it — a
            # dirty start already denies the commit the cosmetic exemption.
            self._round_fingerprinting = not round_start_dirty and self.push
            fixer_output = (self._fixer_output_fingerprint()
                            if (self._round_fingerprinting
                                and any(a.final == "fixed" for a in round_actions))
                            else None)
            # An Allow settled below re-dispatches its fix after this read; it keeps
            # the fingerprint current from here (:meth:`_redispatch_fix`). With no
            # fix yet, the fixers left nothing: a clean tree at the reviewed head.
            self._round_fixer_output = (
                fixer_output if any(a.final == "fixed" for a in round_actions)
                else (self._round_review_head, {}))
            # Record which INLINE comments (path-anchored — the only comments that
            # are review-thread ROOTS) the run genuinely finished, so the pre-merge
            # thread gate resolves ONLY the run's own inline threads and can never
            # match a review-body / conversation id against a thread root.
            for c, a in zip(actionable, round_actions):
                # A held comment's outcome is its hold's (owner) decision, not a
                # request the run processed: an Allow records it once re-run.
                if c.path and c.id not in held_ids:
                    self._inline_finals[c.id] = (c.root_id, a.final)
                    if a.final == "fixed" and self.push:
                        self._unpublished_fixed.add(c.id)
                if c.path and a.final in _RESOLVED_FINALS:
                    self._handled_inline_ids.add(a.comment_id)
            for a in round_actions:
                print(f"  [{a.final:16}] comment {a.comment_id} ({a.disposition})"
                      + (f" — {a.detail}" if a.detail else ""))
            # A summary-only genuine review (zero findings) is done for the run —
            # decided AFTER classification, BEFORE the table renders its status.
            # A deferred responder's pre-existing comments ARE its round-1 verdict on
            # the restart path, so they drive these demotions like any round's: a
            # cosmetic-only responder lands in self.polishing and is left alone next
            # round (the whole point — the loop already knows not to re-ask a polish
            # bot), and a substantive one is re-requested by expected_bots() to verify
            # the fix. That is why the deferral needs no summon debt.
            self._promote_reviewed_no_findings(actionable, results)
            # Round-end demotions BEFORE the table renders, so a reviewer about
            # to be dropped shows its actual next-round disposition (Polish-only
            # / Reviewed — no change) instead of a stale "Active": a reviewer
            # whose whole round was non-substantive has nothing left to fix, and
            # one whose real findings were ALL dismissed on reassessment must
            # not be re-asked (it would loop against the same verdict).
            self._update_polishing(actionable, results, round_actions)
            self._render_round(round_no, actionable, results, expected)  # per-reviewer round summary

            # A settled Allow re-dispatches its request, which may raise a new hold
            # (or an ordinary escalation) to answer before the commit: bounded.
            for _ in range(protections.MAX_PROTECTIONS + 1):
                if not self.adapter.escalation.delivered:
                    break
                answers = self.answer_waiter(self.adapter.escalation)
                self.adapter.escalation.delivered.clear()
                if any(k.startswith("fix-") and (v or "").strip() == "3"
                       for k, v in answers.items()):
                    print("[round] operator chose stop on a failed-fix escalation")
                    return self._handback("stopped", round_no)
                # Owner decisions first: each is posted on its thread before it acts.
                self._settle_protection_answers(answers, actionable, results, round_actions)
                if any(v is None for k, v in answers.items()
                       if not k.startswith("protection-")):
                    print("[round] unanswered escalation(s) — handing over for manual review")
                    return self._handback("needs-human", round_no)
            if self.adapter.escalation.delivered:
                # The bound ran out with a question still delivered (a re-dispatch
                # raised another hold or an ordinary escalation): it was never
                # answered, so nothing of this round may be committed past it.
                print("[round] unanswered escalation(s) — handing over for manual review")
                return self._handback("needs-human", round_no)
            # Include any fix an Allow re-dispatched after the fingerprint above.
            fixer_output = (self._round_fixer_output
                            if (self._round_fingerprinting
                                and any(a.final == "fixed" for a in round_actions))
                            else None)
            self._round_fingerprinting = False
            if self._has_pending_hold():
                # An owner hold is unanswered (or its decision could not be posted):
                # nothing of this round is committed, pushed or merged.
                print("[round] unanswered escalation(s) — handing over for manual review")
                return self._handback("needs-human", round_no)

            # Poisoned-worktree gate (orthogonal to disposition): if ANY fix this
            # round could not prove a clean rollback, un-rolled-back residue may be
            # sitting in the shared worktree, where the per-round ``git add -A``
            # would sweep it onto the PR. Halt for a human BEFORE the push —
            # regardless of each comment's `final`, so a terminal "rejected" (or
            # "skipped-invalid") whose cleanup failed cannot leak silently. This
            # sits after the escalation gate above, so an explicit operator "stop"
            # is still reported as "stopped" rather than "needs-human".
            if any(a.rollback_failed for a in round_actions):
                print("[round] a fixer rollback could not be proven clean — "
                      "poisoned worktree, halting before push for manual review")
                # Bucket C: a poisoned worktree must never be rebased/force-pushed.
                return self._handback("needs-human", round_no, rebase_skip=True)

            committed_changes = False
            if any(a.final == "fixed" for a in round_actions) and self.push:
                pushed = commit_push.commit_and_push(
                    self.cwd,
                    message=f"fix: address review comments (round {round_no})",
                    repo=self.repo,
                    run=self.gh_run,
                    notifier=self.adapter.escalation.notifier,
                    answer_wait=lambda n, ask: escalation_wait.wait_for_answer(
                        n, ask, sleep=self.sleep, clock=self.clock),
                    test_gate=self.test_gate,
                    notice=self.notice,
                )
                if pushed == "stopped":
                    # Stopped on a red gate with uncommitted/unpushed round residue
                    # → Bucket C: do not rebase/force-push an unverified tree.
                    return self._handback("stopped", round_no, rebase_skip=True)
                if pushed == "error":
                    # push failed: local commit exists but remote never got it;
                    # continuing could lead to squash_merge on stale remote code.
                    # Bucket C: local/remote diverged — never rebase/force-push it.
                    return self._handback("needs-human", round_no, rebase_skip=True)
                committed_changes = (pushed == "pushed")
            # Every fix of this round is now on the PR (or none needed pushing):
            # close the kept threads that waited for it.
            self._publish_round_fixes()

            # A pushed commit may have carried content no fixer of this round wrote
            # and no reviewer has seen: the round STARTED dirty (see
            # ``round_start_dirty`` above), or the commit holds something other than
            # what the fixers left on disk (``fixer_output`` above — an edit made
            # during the escalation wait or the test gate, including the operator's
            # own "I've fixed it" repair). That commit never rides the review
            # already in hand, whatever this round's labels: it moves the head-aware
            # boundary below exactly like a substantive fix, so the merge gate
            # demands a review of this exact head, and the run takes another round
            # to ask for one. One anchored review of the new head is all the gate
            # needs, so while some reviewer is still expected the parks stand; when
            # nobody is, the set-aside reviewers that spoke THIS round are re-asked
            # at once instead of the round asking nobody. They were parked
            # polish-only, or with every finding dismissed, by this round or by an
            # earlier one whose delayed comment reached this round's batch, or are
            # already done (an actionable cosmetic comment plus a clean signal in
            # the same round — ``_update_polishing`` leaves it in neither parking
            # set); either way their verdicts were reached on the head the commit
            # replaced. Un-parked before the stamp below, their verdict is never
            # recorded against the new tip. The other set-aside reviewers are kept
            # as the fallback: should the round that follows still leave this head
            # unreviewed — the expected reviewer stays silent or sends only a
            # can't-review notice — they are asked then
            # (``_readmit_fallback_reviewers``). A round that started clean and
            # committed only its fixers' output keeps the cosmetic exemption
            # untouched.
            carried_residue = committed_changes and (
                round_start_dirty or self._commit_carries_foreign(fixer_output))
            if committed_changes and not carried_residue:
                # The pushed commits hold exactly this round's fixers' output: they
                # are the loop's own, the only commits the cosmetic exemption covers.
                self._note_own_commits(fixer_output[0], self._vouched_head)
            # Whatever this round committed, the head may hold a commit the loop did
            # not make: a fixer that committed (and pushed) by itself — the round's
            # commit step then finds a clean tree and pushes nothing — or an
            # operator's or another process's commit, push, rebase or force-push.
            # Such a commit moves the boundary exactly like a carrying commit.
            moved = self._absorb_foreign_head(may_publish=round_no < self.max_rounds)
            if moved == "handback":
                return self._handback("needs-human", round_no, rebase_skip=True)
            head_carried = moved == "carry"
            # The cosmetic exemption also needs that no code fixer ran this round
            # for a finding labelled other than COSMETIC, whatever became of it: a
            # commit made while such a finding was dismissed, rejected or left
            # unfixed is reviewed like a fix for it. The commit is still the loop's
            # own (noted above); only the boundary moves.
            left_unfixed = committed_changes and not carried_residue and any(
                a.disposition == "fix" and a.final not in ("fixed", "deferred")
                and r.classification.label != "COSMETIC"
                and r.classification.label not in REWRITE_LABELS
                for r, a in zip(results, round_actions))
            reask: Set[str] = set()
            if carried_residue or left_unfixed or head_carried:
                if not self.expected_bots():
                    spoke = {detectors.bot_for_login(c.source) for c in actionable}
                    reask = self._fallback_candidates() & spoke
                    self._readmit(reask)
                if carried_residue:
                    print("[round] this round's commit carried "
                          + ("uncommitted changes that were already in the worktree "
                             "when the round began" if round_start_dirty else
                             "changes that do not match what this round's fixers left "
                             "on disk")
                          + " — no reviewer has seen them, so this head needs its own "
                            "review"
                          + (f"; re-asking {', '.join(sorted(reask))}" if reask else ""))
                elif left_unfixed:
                    print("[round] this round's commit was made while a real finding "
                          "was dismissed or left unfixed, so it needs a review"
                          + (f"; re-asking {', '.join(sorted(reask))}" if reask else ""))
                elif reask:
                    print(f"[round] re-asking {', '.join(sorted(reask))}")

            # Persist this round's polish-only verdicts against the tip the loop
            # now carries — AFTER the fixes are pushed, so the stamp names the head
            # a restart would meet. A polish-only reviewer is sticky within a run
            # (never re-summoned even as later fixes advance HEAD), so stamping the
            # POST-fix tip and restoring only at that tip reproduces exactly that
            # stickiness across a restart; a PRE-fix stamp would never match.
            self._persist_polish_state()

            # ── Substantive-progress gate ─────────────────────────────────────
            # Request another review round ONLY when this round produced real
            # substantive progress: at least one SUBSTANTIVE-labeled comment whose
            # fix actually LANDED (final == "fixed") AND changed files — or when it
            # pushed a commit while a code fixer had run for a real finding and not
            # fixed it (``left_unfixed`` above). A cosmetic / PR-description /
            # outdated / invalid-only round — or a substantive comment the fixer
            # skipped with nothing pushed, or a substantive fix that changed
            # nothing — is a clean finish: the applied fixes were committed above,
            # so exit clean without re-summoning anyone. (A verify-REJECT does NOT reach
            # here as a clean finish: it escalated at the round-level gate above,
            # so an unanswered/stop REJECT already handed back or stopped the run.)
            # The file-change check reads the commit result when pushing
            # (``pushed`` = real changes committed); with pushing off it probes
            # the worktree directly.
            # DELIBERATE (operator decision, 2026-09-26): cosmetic code fixes are
            # NOT re-reviewed. A COSMETIC-only round's commit does not move the
            # head-aware merge boundary and the PR merges on the review already in
            # hand. Nothing here looks inside the commit, so a production edit
            # applied under a COSMETIC label merges unseen — an accepted hole,
            # pinned by a documented-decision test, not a defect to re-wire. The
            # exemption covers the round's OWN fixes only: a commit carrying changes
            # no fixer of the round wrote — the tree was already dirty when it
            # began, or was edited after its fixers finished — moves the boundary
            # (``carried_residue`` above), and so does any commit on the head the
            # loop did not make itself (``head_carried`` above).
            round_substantive = any(
                r.classification.label == "SUBSTANTIVE" and a.final == "fixed"
                for r, a in zip(results, round_actions)
            )
            # An --rr-active restart re-fixed a pre-existing finding whose fix the
            # killed run already pushed and the reviewer never re-reviewed: the fixer
            # reports `skipped-already-fixed`, so NO new fix landed this round and the
            # substantive gate above would clean-exit and merge the unverified fix.
            # Take one more round instead — _update_polishing kept the reviewer in
            # expected_bots, so it is re-requested to verify the fixed head. Scoped to
            # the restart's round-1 findings (later rounds carry fresh ids), so a
            # re-posted finding still exits normally next round (no re-ask loop).
            restart_reverify = any(
                a.final == "skipped-already-fixed"
                and a.comment_id in self._restart_reverify_ids
                and r.classification.label in _REAL_FINDING_LABELS
                for r, a in zip(results, round_actions)
            )
            take_substantive_round = (round_substantive and (
                committed_changes or self._worktree_has_changes())) or carried_residue \
                or left_unfixed or head_carried
            if take_substantive_round:
                # F2: this round pushed a SUBSTANTIVE fix, or a commit that carried
                # content no fixer of the round wrote, or a commit made while a real
                # finding went unfixed, or the head holds a commit the loop did not
                # make — the head now carries commits no reviewer has seen. Advance the head-aware
                # boundary so the gate requires a review at/after this head; only a
                # cosmetic-only tail after it may ride an earlier reviewed head. Read
                # from LOCAL git (None on failure → the gate blocks, fail-closed).
                self._last_substantive_head = self._local_head_sha()
                # Until some reviewer reviews this head, the reviewers set aside so
                # far stay the fallback, each asked at most once for it; the ones
                # this round already re-asked have had their turn.
                self._carry_head = self._last_substantive_head
                self._fallback_readmitted = set(reask)
            if round_no >= self.max_rounds and restart_reverify:
                # Final round, but the restart's re-fixed pre-existing finding was never
                # re-reviewed and no verification round remains. A `continue` here would
                # only end the for-loop and fall through to the budget-reached clean
                # exit below, auto-merging the unverified fix. Hand back instead — a
                # re-run (typically --rr-active) then completes the verification. Never
                # reached on a standard PR: restart_reverify requires
                # _restart_reverify_ids, populated only on the --rr-active preflight path.
                return self._handback("max-rounds", round_no)
            if take_substantive_round or restart_reverify:
                continue
            # A clean finish — unless this round acted only on comments written
            # against an OLDER head (a late one, or one from a reviewer parked
            # earlier) while the head carrying unseen changes is still unreviewed:
            # then the fallback is asked while a round remains.
            if round_no < self.max_rounds and self._readmit_fallback_reviewers():
                continue
            return self._clean_exit(round_no)

        # The round budget is spent and the final round completed cleanly — no
        # unanswered escalation, no poisoned worktree, no failed push, no operator
        # stop (each of those returns above). Route the exit through the normal
        # clean-exit gates (SAFETY + optional CI + merge) rather than an
        # unconditional hand-back: a run that did its budgeted work and left
        # nothing outstanding is merge-eligible exactly like a naturally-clean
        # finish.
        print(f"[round] round budget ({self.max_rounds}) reached with the final "
              f"round clean — routing through the clean-exit gates")
        return self._clean_exit(self.max_rounds)

    def _handback(self, status: str, rounds: int, *, rebase_skip: bool = False) -> RunOutcome:
        """A NON-clean hand-back (operator stop, unanswered escalation, poisoned
        worktree, failed push). Stamps the run's polish-only verdicts before
        returning: every one of these exits is followed by the operator fixing
        something and re-running — most often ``--rr-active`` right after answering an
        escalated question — and a verdict this run genuinely reached must survive
        that, or the restart re-summons the very reviewers it should skip. Stamped
        against the LIVE PR head, which is the head the restart will meet (these exits
        fire before, or instead of, the round's push)."""
        self._persist_polish_state()
        return RunOutcome(status, rounds, False, self.actions, rebase_skip=rebase_skip)

    def _clean_exit(self, rounds: int) -> RunOutcome:
        # Before any merge decision: a commit on the head the loop did not make
        # itself moves the boundary onto the head (the gate below then demands a
        # review of it), and a PR head this worktree does not hold, or a commit
        # only this worktree has, can never be merged from here — hand back without
        # the exit rebase, which would force-push over the head GitHub has, or
        # push the unreviewed local commit onto the PR.
        if self._absorb_foreign_head(may_publish=False) == "handback":
            return self._handback("needs-human", rounds, rebase_skip=True)
        # Every merge route below (automatic, attended, no reviewers left) waits on
        # the PR's listed protections: an unreadable or over-limit list, a hold
        # history that could not be read, an unanswered hold, or a manual hold the
        # loop's own account has not since resolved hands the PR back instead.
        if not self._protections_permit_merge():
            return self._handback("needs-human", rounds)
        print("[round] clean — every expected reviewer is done/excluded and "
              "no actionable comments remain")
        # #g9a NOTIFICATION (never a block, never gates the flow below): if the
        # loop's primary reviewer (@claude) was expected but its trigger never
        # landed and it never reviewed — yet another reviewer did — say so loudly.
        self._maybe_warn_claude_never_reviewed()
        if self.auto_merge:
            # ── SAFETY gate (parity of the reference loop's never-merge-unreviewed
            # backstop): never auto-merge code that no expected reviewer actually
            # reviewed. Three-way distinction (the run-start fleet snapshot is the
            # discriminator) ─────────────────────────────────────────────────────
            fleet = set(self._run_start_fleet)
            if not fleet and not self.rr_none:
                # (a) zero reviewers by design → quiet no-auto-merge. There is
                #     nothing to gate on, so leaving the PR open is the safe,
                #     unalarming outcome (no review ever happened). EXCEPTION:
                #     under --rr-none the empty fleet is the operator's explicit
                #     "resolve existing comments and merge" request, so it falls
                #     through to the merge below instead of this skip.
                self.notice("squash-merge",
                            f"no reviewers configured for this repo — leaving "
                            f"PR #{self.pr} open (nothing reviewed it)",
                            status="skip",
                            hint="add reviewers via the setup wizard, or merge by hand")
                return RunOutcome("clean", rounds, False, self.actions)
            # (b/c) ── HEAD-AWARE SAFETY gate (F2) ────────────────────────────────
            # Never auto-merge a commit no expected reviewer reviewed. SUBSTANTIVE-
            # STRICT: a review of an OLDER head no longer satisfies the gate once a
            # substantive fix lands on top — it passes only when the merged head
            # ITSELF was reviewed, or every commit after the last-reviewed head is one
            # of this run's cosmetic-only fixes. FAIL-CLOSED (a None local head /
            # boundary / review fetch BLOCKS — never degrades to the name-based
            # check). This SUBSUMES the old name-based (b)/(c): reviewed_ever now only
            # picks the block REASON, never grants a pass. The empty-fleet --rr-none
            # lift is handled inside the gate (empty fleet → no block).
            # The gate judges the head the pre-merge check above vetted, never a
            # fresh read: a commit made in the checkout while that check was
            # reading GitHub would otherwise be judged against the boundary the
            # check left in place and could merge on an older review. A later move
            # is caught by the re-read before the merge and by the merge's pin.
            blocked, reason, merged_head = self._head_aware_merge_gate(
                clean_exit=True, merged_head=self._absorbed_head)
            if blocked:
                self._block_unreviewed_merge(fleet, reason)
                return RunOutcome("clean", rounds, False, self.actions)
            # The head the gate signed off on — pins the squash-merge below so an
            # unreviewed push landing after the gate can never be the merged head.
            verified_merge_head = merged_head
            # ── Thread-resolution gate ───────────────────────────────────────────
            # GitHub must confirm zero unresolved review threads before this PR is
            # merge-ready. Runs AFTER the SAFETY gate above (so an unreviewed PR is
            # already blocked and never reaches here) and BEFORE the label /
            # non-label pre-merge fork below, so ONE gate guards both pre-merge
            # paths. It first resolves the threads THIS run genuinely handled, then
            # re-confirms; a thread the loop did not touch (a human's open thread)
            # or could not finish (a rejected fix) keeps the PR un-merge-ready.
            if not self._thread_gate_ok():
                return RunOutcome("clean", rounds, False, self.actions)
            if label_gated_ci(self.cfg, self.repo):
                ci_ok = merge.wait_for_ci_green(
                    self.pr, repo=self.repo, cwd=self.cwd, run=self.gh_run,
                    notice=self.notice, sleep=self.sleep,
                )
                if not ci_ok:
                    # CI red / never-settled — hand the PR back, do not merge. Flag
                    # it so the manual-landing rebase reports the honest state.
                    self._premerge_ci_red = True
                    return RunOutcome("clean", rounds, False, self.actions)
            else:
                # #43/#44: without label-gated CI the label path's `wait_for_ci_green`
                # never runs, so this general mergeability gate is the pre-merge guard
                # on the non-label auto-merge path — it blocks a conflicted / draft /
                # behind / blocked / red PR, and waits out an in-flight check on the
                # last fix push before merging.
                if not self._premerge_gate_ok():
                    return RunOutcome("clean", rounds, False, self.actions)
            # ── Post-gate re-gate (F2 invariant 3) ───────────────────────────────
            # A content-introducing push may have landed AFTER the head-aware gate (a
            # CI fix / conflict rebase, or an external push) while the thread / CI
            # gates ran. Re-read the local head; if it moved, the new head carries
            # UNREVIEWED content — advance the substantive boundary to it and RE-RUN
            # the gate, blocking if the new head is unreviewed. (The --match-head-commit
            # pin below is the second guard: GitHub aborts the merge if the head moved
            # past the verified head.)
            #
            # DELIBERATE: unlike the reference loop there is no content-PRESERVING
            # branch here (which would merely re-pin after a clean, zero-conflict
            # rebase). OSS pushes and rebases NOTHING between the gate and the merge,
            # so any move in this window is an OUTSIDE push of unknown provenance and
            # must read as substantive — fail-closed. If a future change ever pushes
            # in this window (a fix-on-red-CI, a base-sync rebase), this becomes a
            # hard over-block and needs the content-preserving branch added.
            cur_head = self._local_head_sha()
            if cur_head and verified_merge_head and cur_head != verified_merge_head:
                # Advance the boundary to the head we just read AND re-gate against
                # that SAME sha (passed in, not re-read) so boundary == merged head
                # by construction — the range collapses to [cur_head, cur_head] and
                # only a review of cur_head itself passes, no matter what runs next.
                self._last_substantive_head = cur_head
                blocked, reason, remerge_head = self._head_aware_merge_gate(
                    clean_exit=True, merged_head=cur_head)
                if blocked:
                    self._block_unreviewed_merge(fleet, reason)
                    return RunOutcome("clean", rounds, False, self.actions)
                verified_merge_head = remerge_head
            merged = merge.squash_merge(
                self.pr, repo=self.repo, enabled=True, cwd=self.cwd,
                match_head=verified_merge_head,
                run=self.gh_run, notice=self.notice,
            )
            return self._merged_outcome(rounds, merged)
        # ── auto-merge OFF ──────────────────────────────────────────────────────
        # #g9b: when running attended (a TTY), offer an interactive squash-merge
        # after confirming GitHub would accept it; a headless run (nohup / CI,
        # stdin not a terminal) never prompts — no input() is called — and simply
        # leaves the PR open for the operator to land.
        if sys.stdin.isatty():
            merged = self._interactive_merge_prompt()
            return self._merged_outcome(rounds, merged)
        merged = merge.squash_merge(
            self.pr, repo=self.repo, enabled=False, cwd=self.cwd,
            run=self.gh_run, notice=self.notice,
        )
        return self._merged_outcome(rounds, merged)

    def _merged_outcome(self, rounds: int, merged: bool) -> RunOutcome:
        """The clean-exit outcome + the landed-PR cleanup: once the PR is merged its
        persisted polish state is dead, so drop the file. A PR handed BACK (blocked
        gate, red CI, an unresolved thread) keeps its state — that is the restart the
        state exists for.

        A PR the loop did not merge itself may still have LANDED — the operator merged
        it by hand while the run was finishing, or GitHub's own auto-merge did. Probe
        for that (best-effort; an unreadable state simply keeps the stamp) so a landed
        PR never leaves a stamp behind to age out."""
        if merged or self._pr_is_merged():
            polish_state.clear_polish_state(self.pr, self._polish_repo_key())
        return RunOutcome("clean", rounds, merged, self.actions)

    def _pr_is_merged(self) -> bool:
        """True only when GitHub CONFIRMS the PR is merged. Any failure (no gh, a
        non-zero exit, unreadable output) → False: an unconfirmed state keeps the
        polish stamp, which costs nothing but a stale file."""
        state = _git_line(
            ["gh", "pr", "view", str(self.pr), "--json", "state", "-q", ".state"]
            + (["-R", self.repo] if self.repo else []),
            self.cwd, self.gh_run)
        return (state or "").strip().upper() == "MERGED"

    def _thread_gate_ok(self) -> bool:
        """Pre-merge review-thread gate. Returns True iff the merge may proceed on
        thread state. Resolves the review threads THIS run genuinely handled (their
        root is an INLINE comment the loop brought to a ``_RESOLVED_FINALS``
        disposition — tracked in ``_handled_inline_ids``), then confirms GitHub
        reports zero unresolved threads.

        Never auto-resolves a thread the loop did not handle: a human's still-open
        thread, or a comment whose fix the verify pass rejected, is left untouched
        and BLOCKS the merge (the whole point of the gate). The blocking decision
        for such a thread rides the FIRST (successful) read — no re-query is needed
        for a thread we never touched — so a later transient error can never let it
        slip through. Fail-soft everywhere else: a ``gh`` / GraphQL read error (the
        reader raises) is NOT an unresolved thread, so it logs and proceeds,
        mirroring ``check_pr_mergeable``'s fail-open contract — a transient blip
        never wedges a mergeable PR.

        The one exception to fail-soft is the confirming re-query: it fails open ONLY
        when every ``resolve_thread`` call reported success. If a resolve mutation
        FAILED (the resolver returns False on a gh error) and the re-read ALSO errors,
        the threads' true state is genuinely unconfirmed, so the gate blocks rather
        than laundering unconfirmed state into a merge."""
        try:
            threads = self.fetch_threads(self.pr, repo=self.repo, cwd=self.cwd)
        except (subprocess.SubprocessError, OSError):
            # Fail-soft: a transient read error is NOT an unresolved thread, so it
            # must never wedge a mergeable PR. A plain console warning (not an
            # auto-action notice) — the gate simply could not run, it took no
            # merge decision, mirroring the silent degrade of the reaction fold.
            print(f"[thread-gate] could not read PR #{self.pr} review threads — "
                  f"proceeding (a transient read error is not an unresolved thread)")
            return True
        except gh_ingest.RepoNotConfiguredError:
            # A missing or malformed repo string is a non-transient configuration
            # error — gh_ingest.fetch_review_threads needs owner/repo for GraphQL
            # variables and cannot degrade gracefully. Block rather than silently
            # skip the thread check and allow an auto-merge with open threads.
            self._thread_gate_block_reason = (
                "could not check review threads (no owner/repo configured)")
            self.notice("thread-gate",
                        f"PR #{self.pr}: cannot check review threads — "
                        f"no owner/repo configured for GraphQL thread reader",
                        status="stop",
                        hint="re-run with --repo owner/name to enable the thread gate")
            return False
        except gh_ingest.IncompleteThreadsError as exc:
            threads = exc.threads      # decided on what was read, as before the read stopped
        except RuntimeError:
            # Other RuntimeErrors (GraphQL blips, gh network failures) are transient.
            print(f"[thread-gate] could not read PR #{self.pr} review threads — "
                  f"proceeding (a transient read error is not an unresolved thread)")
            return True
        unresolved = [t for t in threads if not t.is_resolved]
        if not unresolved:
            return True
        # The run's OWN threads: an unresolved thread whose root comment the loop
        # brought to a genuine done verdict this run. ``_handled_inline_ids`` is
        # scoped to INLINE comment ids (the only comments that are thread roots),
        # so a review-body / conversation id can never match a thread root here.
        # Everything else unresolved is "foreign" — a human's open thread or a
        # rejected fix — never touched. A thread whose root carries an unanswered or
        # manual protections hold is never the run's to close, whatever an earlier
        # outcome on it was; one the owner kept the protection on, or allowed and saw
        # fixed, is — but only once every request the run processed on it resolved.
        # A root that carries ANY inline hold closes only through that settled check,
        # even when the root's own fix landed: a reply allowed later whose re-run fix
        # was rejected must keep the thread open, not ride the root's earlier done.
        held_roots = {h["root_id"] for h in self._protection_holds.values()
                      if h.get("inline", True)}
        handled = (((self._handled_inline_ids - held_roots) | self._settled_hold_roots())
                   - {h["root_id"] for h in self._protection_holds.values()
                      if h.get("inline", True) and h["state"] in ("pending", "manual")})
        own = [t for t in unresolved
               if t.root_comment_id is not None and t.root_comment_id in handled]
        foreign = [t for t in unresolved if t not in own]
        all_resolves_ok = True
        for t in own:
            try:
                # The resolver reports failure by RETURNING False (it swallows gh /
                # GraphQL errors internally), not by raising — so track the return
                # value, not just exceptions. A failed resolve means the thread may
                # still be unresolved; the re-query below is normally the source of
                # truth, but if it ALSO errors we must not fail-open (see below).
                if not self.resolve_thread(t.id, cwd=self.cwd):
                    all_resolves_ok = False
            except (subprocess.SubprocessError, OSError, RuntimeError):
                # A raising resolve is likewise unconfirmed.
                all_resolves_ok = False
        if foreign:
            # An unresolved thread the loop never handled → definitely not merge-
            # ready, decided on the first (good) read; no re-query, so a transient
            # error at re-query time can never launder it into a merge.
            self._thread_gate_block_reason = "a review thread is still unresolved"
            self.notice("thread-gate",
                        f"PR #{self.pr}: {len(foreign)} review thread(s) still "
                        f"unresolved that the loop did not address — not merging; "
                        f"handing back", status="stop",
                        hint="resolve the open thread(s) on GitHub, then re-run")
            return False
        # Only the run's own threads were unresolved — re-query to confirm the
        # resolve mutations actually landed on GitHub.
        try:
            threads2 = self.fetch_threads(self.pr, repo=self.repo, cwd=self.cwd)
        except (subprocess.SubprocessError, OSError, RuntimeError):
            if all_resolves_ok:
                # Fail-soft on the confirming re-query too: every resolve mutation
                # reported success, so the run's own threads ARE resolved on GitHub;
                # a transient re-read blip must not wedge the now-clean PR.
                print(f"[thread-gate] could not re-read PR #{self.pr} review threads "
                      f"after resolving — proceeding (all resolve mutations succeeded)")
                return True
            # A resolve mutation reported failure AND the confirming re-read errored:
            # the thread's true state is genuinely unconfirmed. Do NOT fail-open into
            # a merge on unconfirmed state — block and hand back instead.
            self._thread_gate_block_reason = "a review thread is still unresolved"
            self.notice("thread-gate",
                        f"PR #{self.pr}: could not confirm this run's review-thread "
                        f"resolution (a resolve call failed and the confirming re-read "
                        f"also errored) — not merging; handing back", status="stop",
                        hint="resolve the open thread(s) on GitHub, then re-run")
            return False
        remaining = [t for t in threads2 if not t.is_resolved]
        if remaining:
            self._thread_gate_block_reason = "a review thread is still unresolved"
            self.notice("thread-gate",
                        f"PR #{self.pr}: {len(remaining)} review thread(s) still "
                        f"unresolved after resolving this run's own — not merging; "
                        f"handing back", status="stop",
                        hint="resolve the open thread(s) on GitHub, then re-run")
            return False
        return True

    def _premerge_gate_ok(self) -> bool:
        """#43/#44 non-label pre-merge gate. Returns True iff the merge may proceed.
        Blocks (False) on a GitHub-side non-mergeable state — conflicts / draft /
        behind / blocked / failing checks — and, when checks are still in flight
        from the last fix push, waits them out before allowing the merge. Fail-soft:
        an errored/unreadable ``gh`` read never blocks (``check_pr_mergeable``
        returns mergeable). A CI-red / never-settling block also sets
        ``_premerge_ci_red`` so the manual-landing hand-back reports 'CI is red'; a
        structural block (conflict / behind / …) leaves the flag unset so the
        post-rebase live re-check reports the honest current reason (a rebase may
        even have resolved a 'behind')."""
        ok, reason = merge.check_pr_mergeable(
            self.pr, repo=self.repo, cwd=self.cwd, run=self.gh_run)
        if ok:
            return True
        if merge.reason_is_pending_checks(reason):
            self.notice("premerge-check",
                        f"PR #{self.pr}: {reason} — waiting for CI to settle "
                        f"before merge", status="do")
            if not merge.wait_for_ci_settle(
                    self.pr, repo=self.repo, cwd=self.cwd, run=self.gh_run,
                    notice=self.notice, sleep=self.sleep):
                self._premerge_ci_red = True  # CI failed / never settled
                return False
            # CI settled green — re-check full mergeability: BLOCKED (missing required
            # reviews) is evaluated after pending checks in check_pr_mergeable, so the
            # initial pass may have short-circuited on "pending" before reaching it.
            ok, reason = merge.check_pr_mergeable(
                self.pr, repo=self.repo, cwd=self.cwd, run=self.gh_run)
            if ok:
                return True
            # not mergeable after settle — fall through to the shared hand-back below
        if reason.startswith("checks failing"):
            self._premerge_ci_red = True  # a red check → the 'CI is red' hand-back
        self.notice("premerge-check",
                    f"PR #{self.pr} is not mergeable ({reason}) — not merging; "
                    f"handing back", status="stop",
                    hint="resolve it on GitHub, then re-run")
        return False

    def _review_permits_merge(self) -> bool:
        """The never-merge-unreviewed backstop's verdict, independent of the merge
        trigger: True iff at least one expected reviewer genuinely reviewed, OR the
        operator deliberately expected none (``--rr-none``). False when a configured
        fleet was expected but nobody reviewed, or no reviewers exist and it was not
        a deliberate ``--rr-none`` — in both, a merge would land code nothing saw.
        This is the same three-way distinction the auto-merge SAFETY gate applies;
        the interactive path consults it so an attended merge is offered only for a
        PR that was actually reviewed."""
        if self.rr_none:
            return True
        fleet = set(self._run_start_fleet)
        if not fleet:
            return False  # (a) no reviewers configured → nothing reviewed
        return bool(fleet & self._genuine_reviewers())  # (c) someone reviewed vs (b) nobody

    def _interactive_merge_prompt(self) -> bool:
        """#g9b: auto-merge is off and we are attached to a terminal — offer to
        squash-merge now, but only for a PR that was actually reviewed and that
        GitHub would accept. Returns True iff the operator confirmed AND the merge
        landed. The caller gates on ``sys.stdin.isatty()``, so a headless run never
        reaches here."""
        # The never-merge-unreviewed backstop applies to the interactive path too:
        # do not offer to merge a PR that no expected reviewer reviewed (a configured
        # fleet that stayed silent, or no reviewers at all). Auto-merge OFF used to
        # always leave the PR open, so this keeps the interactive convenience from
        # inviting a merge of code nothing saw.
        if not self._review_permits_merge():
            self.notice("merge-prompt",
                        f"PR #{self.pr} was not reviewed by any expected reviewer — "
                        f"not offering an interactive merge; leaving it open",
                        status="skip",
                        hint="review it yourself, then `gh pr merge` when ready")
            return False
        ok, reason = merge.check_pr_mergeable(
            self.pr, repo=self.repo, cwd=self.cwd, run=self.gh_run)
        if not ok:
            self.notice("merge-prompt",
                        f"PR #{self.pr} is not mergeable yet ({reason}) — not "
                        f"offering an interactive merge; handing it back",
                        status="skip")
            return False
        # The HEAD-AWARE gate guards the ATTENDED path too. The name-based backstop
        # above only asks whether anyone EVER reviewed; it would happily prompt a
        # human to merge a head carrying substantive changes nobody reviewed, with no
        # indication. So run the real gate, surface its reason BEFORE the prompt (the
        # human decides, but never blind), and PIN the merge to the head the gate
        # verified so an unreviewed push cannot land under the operator's "yes".
        gate_blocked, gate_reason, verified_head = self._head_aware_merge_gate(
            clean_exit=True)
        if gate_blocked:
            print(f"\n⚠️  {gate_reason}")
        try:
            suffix = f" ({self.repo})" if self.repo else ""
            answer = input(f"Merge PR #{self.pr}{suffix} now? (yes/no): ").strip().lower()
        except (EOFError, OSError):
            print("stdin lost — skipping the interactive merge prompt.")
            return False
        if answer not in ("yes", "y"):
            print("Merge skipped — run `gh pr merge` when ready.")
            return False
        if not verified_head:
            # The gate could not resolve a local head to pin the merge to (its
            # own git read failed) — an unpinned squash_merge here would let a
            # push racing this very prompt land under the operator's "yes"
            # with no --match-head-commit guard at all. Hand back instead of
            # merging blind.
            self.notice("merge-prompt",
                        f"PR #{self.pr} — could not resolve a local head to pin "
                        f"the merge to; not merging unpinned",
                        status="skip",
                        hint="verify the head yourself, then `gh pr merge` when ready")
            return False
        return merge.squash_merge(
            self.pr, repo=self.repo, enabled=True, cwd=self.cwd,
            match_head=verified_head, run=self.gh_run, notice=self.notice)

    def _maybe_warn_claude_never_reviewed(self) -> None:
        """#g9a NOTIFICATION (never a block): the loop's primary reviewer (@claude)
        was expected but its review trigger never landed and it never reviewed —
        yet at least one OTHER expected reviewer did, so the run reaches a clean
        exit with the strongest reviewer having never seen the code. Emit a loud
        console banner so the operator knows; the run still finishes normally (the
        generalized SAFETY gate already guarantees SOMEONE reviewed). Distinct from
        the auth-failure banner (a 401 AFTER the trigger posted) and the persistent-
        silent banner (a summonable reviewer that stayed quiet)."""
        fleet = set(self._run_start_fleet)
        if not self._claude_trigger_failed:
            return
        if "claude" not in fleet or "claude" in self._genuine_reviewers():
            return
        if not (fleet & self._genuine_reviewers()):
            return  # nobody reviewed → the SAFETY gate handles that (block), not this note
        _print_refusal_banner(
            f"PRIMARY REVIEWER SKIPPED — @claude never reviewed PR #{self.pr}",
            f"The '@claude review' trigger could not be posted, so Claude — the "
            f"loop's primary reviewer — never saw this code. Another reviewer did "
            f"review it, so the run is finishing normally, but the strongest review "
            f"was missed. Confirm '@claude review' can be posted on this repo (the "
            f"Claude GitHub App is installed and the CLAUDE_CODE_OAUTH_TOKEN secret "
            f"is set) before relying on this PR's review.")

    # --------------------------------------------------- PR metadata (lazy, cached)

    def _fetch_pr_title_body(self) -> Tuple[Optional[str], Optional[str]]:
        """Best-effort (pr_title, pr_body) from ``gh pr view``, fetched at most
        once per run. Returns (None, None) on any failure so the quota
        second-pass simply doesn't arm (deterministic verdict holds)."""
        if not hasattr(self, "_pr_meta_cache"):
            title = body = None
            try:
                argv = ["gh", "pr", "view", str(self.pr), "--json", "title,body"]
                if self.repo:
                    argv += ["-R", self.repo]
                proc = self.gh_run(argv, cwd=self.cwd)
                if getattr(proc, "returncode", 1) == 0:
                    data = json.loads(getattr(proc, "stdout", "") or "{}")
                    if isinstance(data, dict):
                        title = data.get("title") or None
                        body = data.get("body") or None
            except Exception:
                pass
            self._pr_meta_cache: Tuple[Optional[str], Optional[str]] = (title, body)
        return self._pr_meta_cache

    # --------------------------------------------------- manual-landing exit-rebase

    def _base_branch(self) -> Optional[str]:
        """The PR's base branch via ``gh pr view``, or None on any failure (the
        caller then skips the rebase — it can't rebase onto an unknown base)."""
        argv = ["gh", "pr", "view", str(self.pr), "--json", "baseRefName",
                "-q", ".baseRefName"]
        if self.repo:
            argv += ["-R", self.repo]
        return _git_line(argv, self.cwd, self.gh_run)

    def _handback_caution_reason(self, outcome: RunOutcome) -> Optional[str]:
        """Why a rebased hand-back is NOT 'ready to merge' (Bucket B), or None when
        it genuinely is ready (Bucket A: a real review happened and nothing is
        wrong). Read only on a successful rebase to phrase the honest outcome."""
        if outcome.status == "stopped":
            return "the run was stopped before a clean finish"
        if outcome.status == "max-rounds":
            return "the review did not reach a clean finish within the round budget"
        if outcome.status == "needs-human":
            return "a review thread or fix still needs you"
        # A clean, unmerged exit: ready ONLY if a real review happened and the
        # pre-merge CI (when gated) was not red.
        if self._premerge_ci_red:
            return "the pre-merge CI is red"
        if self._thread_gate_block_reason is not None:
            return self._thread_gate_block_reason
        if self._review_still_running:
            return "a requested review is still running"
        if self.rr_none:
            # --rr-none asked for no review by design, so an empty fleet here is
            # not "unconfigured" — the comments were fixed and the PR is ready.
            # (Only reached when auto-merge is off; the auto-merge path merges.)
            return None
        fleet = set(self._run_start_fleet)
        if not fleet:
            return "no reviewers are configured for this repo"
        if not (fleet & self._genuine_reviewers()):
            return "no expected reviewer actually reviewed this PR"
        # #52: a genuine review happened and no cached CI-red flag fired — but
        # GitHub itself may still refuse the merge (conflicts / behind / branch
        # protection / a red or pending check). On the non-label / auto-merge-off
        # path nothing set _premerge_ci_red, so consult GitHub live here: a
        # hand-back is called "ready to merge" only when GitHub truly would merge
        # it. Fail-soft (check_pr_mergeable returns mergeable on any gh error), so
        # a transient blip never downgrades a genuinely-ready PR.
        ok, reason = merge.check_pr_mergeable(
            self.pr, repo=self.repo, cwd=self.cwd, run=self.gh_run)
        if not ok:
            return f"GitHub will not merge it yet ({reason})"
        return None  # Bucket A — a genuine clean review, GitHub-mergeable; ready to merge

    def _maybe_exit_rebase(self, outcome: RunOutcome) -> None:
        """Exit-rebase wrapper that can never lose the run's outcome: the rebase is
        a courtesy on the way out, so ANY unexpected error degrades to a console
        note and the hand-back still returns normally."""
        try:
            self._exit_rebase_impl(outcome)
        except Exception as exc:  # never let the courtesy rebase crash the run
            self.notice("manual-landing",
                        f"manual-landing rebase skipped after an unexpected error "
                        f"({exc}) — merge PR #{self.pr} by hand", status="fallback")

    def _exit_rebase_impl(self, outcome: RunOutcome) -> None:
        """On a manual-landing hand-back, rebase the loop's OWN branch onto the
        latest base and ``--force-with-lease`` push it so the operator can merge a
        current PR (NEW capability — see :func:`commit_push.exit_rebase`).

        Buckets: rebase the A+B hand-backs; SKIP Bucket C (poisoned worktree /
        push-failed / unverifiable — ``outcome.rebase_skip``). A merged run and a
        push-disabled run are no-ops, and an already-current branch is never
        force-pushed. After a clean rebase the hand-back line states the REAL
        state — 'ready to merge' ONLY when a real review happened and nothing is
        wrong (Bucket A); otherwise 'merge at your discretion' with the reason
        (Bucket B). Never relabels a Bucket-B PR as ready."""
        if run_terminal_disposition(outcome) == "merge":
            return  # the loop merged it — nothing to rebase
        if not self.push:
            return  # pushing is off for this run — never force-push
        if outcome.rebase_skip:
            self.notice("manual-landing",
                        f"not rebasing PR #{self.pr} for manual landing — the "
                        f"worktree/branch is in an unverifiable state (uncommitted "
                        f"residue or an unpushed commit); resolve it by hand before "
                        f"merging", status="skip")
            return
        base = self._base_branch()
        if not base:
            self.notice("manual-landing",
                        f"could not determine PR #{self.pr}'s base branch — not "
                        f"rebasing for manual landing", status="skip")
            return
        # Guard: verify the worktree is on the PR's own feature branch before
        # force-pushing — a mis-pointed worktree would otherwise rebase+push
        # whichever unrelated branch happens to be checked out in cwd.
        # Fails CLOSED: if either value is unresolvable we cannot confirm we
        # are on the right branch, so we skip rather than risk force-pushing
        # an unrelated branch under a transient gh/git failure.
        pr_head = _pr_head_branch(self.pr, self.repo, self.cwd, self.gh_run)
        current_branch = _git_line(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], self.cwd, self.gh_run)
        if not pr_head or not current_branch:
            self.notice("manual-landing",
                        f"could not verify the worktree branch for PR "
                        f"#{self.pr} — not rebasing until branch identity "
                        f"can be confirmed", status="skip")
            return
        if pr_head != current_branch:
            self.notice("manual-landing",
                        f"not rebasing PR #{self.pr} — the worktree is on "
                        f"{current_branch!r} but the PR head is {pr_head!r}; "
                        f"resolve by hand", status="skip")
            return
        # Pass self.repo so exit_rebase resolves the base remote the SAME way the
        # behind-drift check (merge._branch_is_behind_base) did — matching the PR's
        # base repo to a configured remote's URL. Without it, a fork PR found behind
        # upstream/main could be rebased onto the fork's stale origin/main (or
        # reported "current"), leaving a behind+red PR stuck on the next pass.
        status, detail = commit_push.exit_rebase(
            self.cwd, base=base, repo=self.repo, run=self.gh_run, notice=self.notice)
        if status == "rebased":
            reason = self._handback_caution_reason(outcome)
            if reason is None:
                self.notice("manual-landing",
                            f"PR #{self.pr} rebased onto the latest {base} — "
                            f"ready to merge", status="done")
            else:
                self.notice("manual-landing",
                            f"PR #{self.pr} rebased onto the latest {base}, but "
                            f"{reason} — merge at your discretion", status="fallback")
        elif status == "current":
            self.notice("manual-landing",
                        f"PR #{self.pr} is already up to date with {base} — nothing "
                        f"to rebase", status="skip")
        elif status == "conflict":
            self.notice("manual-landing",
                        f"PR #{self.pr} could not be rebased for manual landing: "
                        f"{detail}", status="stop")
        elif status == "skipped":
            self.notice("manual-landing",
                        f"PR #{self.pr} left as-is for manual landing — {detail}",
                        status="skip")
        else:  # "error"
            self.notice("manual-landing",
                        f"PR #{self.pr} — {detail}", status="fallback")

    def _block_unreviewed_merge(self, fleet: Set[str],
                                reason: Optional[str] = None) -> None:
        """Loud console handback when a would-be clean auto-merge is refused by the
        head-aware SAFETY gate. ``reason`` is the gate's own string, whose
        ``[...]`` tag selects the banner:

          * ``[unreviewed-head]`` — a reviewer saw an OLDER head, but a substantive
            fix landed on top that no reviewer reviewed;
          * ``[review-still-running]`` — a review the loop asked for is in progress;
          * ``[gate-unverified]`` — the local head / boundary / GitHub review data
            could not be read, so the gate fails CLOSED;
          * ``[no-reviewer-reviewed]`` (or ``reason`` omitted) — the legacy case:
            NONE of the expected reviewers reviewed the PR at all.

        Names the configured fleet so the admin sees which reviewers to check; the
        per-reviewer 'never responded' banner (run end) carries the actionable fix."""
        names = ", ".join(_canonical(fleet)) or "the configured fleet"
        tag = ""
        if reason:
            end = reason.find("]")
            tag = reason[1:end] if reason.startswith("[") and end != -1 else ""
        if tag == "unreviewed-head":
            _print_refusal_banner(
                f"NOT MERGING — UNREVIEWED HEAD — PR #{self.pr}", reason)
            return
        if tag == "review-still-running":
            _print_refusal_banner(
                f"NOT MERGING — REVIEW STILL RUNNING — PR #{self.pr}", reason)
            return
        if tag == "gate-unverified":
            _print_refusal_banner(
                f"NOT MERGING — GATE UNVERIFIED — PR #{self.pr}", reason)
            return
        # no-reviewer-reviewed / legacy: NONE of the expected reviewers reviewed.
        _print_refusal_banner(
            f"NOT MERGING — NO REVIEW — PR #{self.pr}",
            f"The review round is clean, but NONE of the expected reviewers "
            f"({names}) actually reviewed this PR — no comment and no clean "
            f"approval. Auto-merging now would land code that no reviewer ever "
            f"saw, so the loop is leaving PR #{self.pr} open and handing it back. "
            f"Install/enable the reviewers (run the setup wizard) so a real "
            f"review arrives, or merge it yourself after reviewing by hand.")

    def _emit_auth_failure_banner(self, bot: str) -> None:
        """Loud, actionable console banner when a silent reviewer's run failed
        AUTHENTICATION — an invalid / expired / wrong ``CLAUDE_CODE_OAUTH_TOKEN``
        (a 401). Distinct from the persistent-silent banner (which says "turn the
        reviewer off"): here the reviewer IS wired up and the fix is to RE-MINT
        the token. Emitted in place of the silent banner when ``_detect_auth_
        failure`` finds the token-invalid signature in the reviewer's failed
        check-run log. The free product ships no settings UI, so the call to
        action is the setup entry point (``/review-pr setup``)."""
        label = _REVIEWER_LABEL.get(bot, bot.capitalize())
        _print_refusal_banner(
            f"REVIEWER AUTH FAILED — '{bot}' token invalid or expired",
            f"The {label} review ran but its model call returned 401 (an invalid "
            f"or expired bearer token), so it posted no review while the GitHub "
            f"job still concluded — which is why this looked like silence. This is "
            f"NOT a reviewer to turn off and NOT a setup step left half-wired: the "
            f"CLAUDE_CODE_OAUTH_TOKEN credential itself is bad. Re-mint and "
            f"re-store it — run /review-pr setup, which re-mints via `claude "
            f"setup-token` and re-stores the CLAUDE_CODE_OAUTH_TOKEN repo secret. "
            f"Until the token is re-minted, {label} cannot review this or any PR.")

    # ---- auth-failure check-run probe (the FREE twin of the loop's 401 signal) ----
    # round_driver ingests only PR comments (gh_ingest.fetch_comments), and a real
    # 401 posts ZERO comments while the GitHub job concludes — so the failure is
    # NOT observable in comments. The bundled claude-code-review.yml's post-step
    # makes the job RED on the token-invalid signature (reading the action's
    # execution_file), and emits its own ``::error`` line into the run log. That
    # ``::error`` survives ``show_full_output: false`` (which redacts only the
    # claude-code-action SDK output, not a later step's stdout), so the failure IS
    # observable in the failed run log. This probe reads it: a SILENT reviewer
    # whose "Claude Code Review" run carries the auth signature is a 401, not an
    # uninstalled bot — so we point the operator at re-minting, not removal.

    def _pr_checks_rows(self) -> List[dict]:
        """``gh pr checks`` rows for this PR, or [] on any error. Never raises.
        ``gh pr checks`` exits non-zero when checks are pending or failing (the
        normal case when a Claude review 401'd), so returncode is NOT consulted —
        rows are parsed from stdout regardless (same approach as merge._fetch_pr_checks)."""
        argv = ["gh", "pr", "checks", self.pr,
                "--json", "name,workflow,link,bucket,state"]
        if self.repo:
            argv += ["-R", self.repo]
        try:
            proc = self.gh_run(argv, cwd=self.cwd)
        except (subprocess.SubprocessError, OSError):
            return []
        try:
            rows = json.loads((proc.stdout or "").strip() or "[]")
        except (ValueError, TypeError):
            return []
        return rows if isinstance(rows, list) else []

    def _claude_review_run_id(self, rows: List[dict]) -> Optional[str]:
        """The workflow run id of the "Claude Code Review" check, REGARDLESS of
        conclusion, parsed from the run link. None on no match."""
        for key in ("name", "workflow"):
            for row in rows or []:
                if isinstance(row, dict) and row.get(key) == CLAUDE_REVIEW_CHECK_NAME:
                    m = re.search(r"/runs/(\d+)(?:/|$)", row.get("link") or "")
                    if m:
                        return m.group(1)
        return None

    def _fetch_run_log(self, run_id: str) -> str:
        """The failed-step log (then the full log) of run ``run_id``, or "" on any
        error. ``--log-failed`` is small and carries the post-step's ``::error``
        on an auth failure (the post-step is the step that exits non-zero)."""
        for extra in (["--log-failed"], ["--log"]):
            argv = ["gh", "run", "view", str(run_id), *extra]
            if self.repo:
                argv += ["-R", self.repo]
            try:
                proc = self.gh_run(argv, cwd=self.cwd)
            except (subprocess.SubprocessError, OSError):
                continue
            if getattr(proc, "returncode", 1) == 0 and (proc.stdout or "").strip():
                return proc.stdout
        return ""

    def _detect_auth_failure(self, bot: str) -> bool:
        """Best-effort: True iff ``bot``'s "Claude Code Review" run carries the
        token-invalid 401 signature. Scoped to ``claude`` (the only reviewer that
        authenticates with CLAUDE_CODE_OAUTH_TOKEN; the others use the GitHub App).
        Any missing repo / gh / network error → False (fall back to the generic
        silent banner). Never raises."""
        if bot != "claude" or not self.repo:
            return False
        if bot in self._rate_limited_until:
            return False
        try:
            run_id = self._claude_review_run_id(self._pr_checks_rows())
            if run_id is None:
                return False
            log = self._fetch_run_log(run_id)
            # A cleanly-successful result in the log (``"is_error": false``) means
            # the run worked and any 401 phrase is quoted review content, not a
            # real auth failure — short-circuit before the signature test.
            return (bool(log)
                    and not detectors.CLEAN_RESULT_RE.search(log)
                    and bool(detectors.AUTH_FAILED_RE.search(log)))
        except Exception:
            return False

    # ------------------------------------------------- silent-reviewer warning

    def _record_round_attendance(self, expected: Sequence[str]) -> None:
        """Round-end bookkeeping for the persistent-silent-reviewer warning AND the
        mid-run silent drop. For every reviewer EXPECTED this round: if it posted
        anything (its round-scoped ``last_seen`` is set — a comment, clean
        approval, OR a quota/error placeholder all count) it has responded, is
        permanently protected from the warning, and is re-included if it had been
        dropped; otherwise its consecutive-silent round count is bumped and — if
        the loop genuinely expected it (summoned, or auto_on_open) — it is dropped
        from re-request for the rest of the run (silence is not approval).
        Reviewers not expected this round (done / excluded) are left untouched."""
        for bot in expected:
            if self._bot_state(bot).last_seen is not None:
                self.responded_ever.add(bot)
                self.silent_rounds[bot] = 0        # responded → the streak resets
                # Defensive no-op for silent_dropped bots: expected_bots() already
                # filters them out, so they are never in `expected` — real
                # re-inclusion fires in _classify_signal() when they post again.
                self.silent_dropped.discard(bot)
            else:
                self.silent_rounds[bot] = self.silent_rounds.get(bot, 0) + 1
                if self._was_review_expected(bot):
                    self.silent_dropped.add(bot)

    def _was_review_expected(self, bot: str) -> bool:
        """True iff the loop genuinely EXPECTED a review from ``bot`` — it was
        successfully summoned at least once, OR it is configured
        ``auto_on_open=true`` (the loop deliberately does not summon such a bot;
        it is expected to review on PR open, so total silence is still meaningful
        — the new-repo uninstalled-fleet case). Never flags a bot the loop could
        not summon."""
        if bot in self.requested_ever:
            return True
        try:
            return bool(auto_on_open(self.cfg, bot, self.repo))
        except Exception:
            return False

    def _warn_persistently_silent(self) -> None:
        """Run-end: for every run-start reviewer that was genuinely expected yet
        NEVER responded in any round (and has no other known reason — not
        quota/PR-too-large/errored-excluded), emit a loud console warning naming
        the reviewer and the rounds it was silent. The free product ships no
        settings UI, so the call to action points at the setup wizard / config."""
        for bot in _canonical(self._run_start_fleet):
            if bot in self.responded_ever:
                continue  # responded at least once → not wastefully silent
            if bot in self._status_table_seen:
                continue  # its status table was read → installed and at work
            if self.store.is_excluded(bot):
                continue  # quota / PR-too-large / errored — a known reason, not silence
            if bot in self._rate_limited_until:
                continue  # rate-limited by a workflow marker — not a setup failure
            if not self._was_review_expected(bot):
                continue  # never actually summonable → don't penalize
            rounds = self.silent_rounds.get(bot, 0)
            if rounds < 1:
                continue
            # A silent reviewer can mean two very different things with opposite
            # fixes: (1) not installed/enabled → remove it / install it, or (2)
            # installed but its credential 401'd (the run posted nothing yet the
            # job concluded green-and-silent). Before the generic "remove it"
            # banner, probe the reviewer's failed check-run for the token-invalid
            # signature; if found, emit the RE-MINT banner instead — same silence,
            # opposite remediation.
            if self._detect_auth_failure(bot):
                self._emit_auth_failure_banner(bot)
            else:
                self._emit_silent_banner(bot, rounds)

    def _emit_silent_banner(self, bot: str, rounds: int) -> None:
        """Loud, actionable console banner for a configured reviewer that never
        responded across the run — it wasted loop time and is almost certainly not
        installed/enabled on this repo. Mirrors the reference loop's persistent-
        silent escalation; the CTA names the setup wizard / config (the free
        product ships no settings UI)."""
        label = _REVIEWER_LABEL.get(bot, bot.capitalize())
        n = max(1, int(rounds))
        rnd = "round" if n == 1 else "rounds"
        _print_refusal_banner(
            f"REVIEWER SILENT — '{bot}' never responded across {n} {rnd}",
            f"The loop expected a review from {label} and waited, but it posted "
            f"nothing — no comment and no clean approval. That wasted loop time "
            f"on a reviewer that is almost certainly not installed/enabled on "
            f"this repo. Remove '{bot}' from your reviewer fleet (run the setup "
            f"wizard, or edit active_reviewers in your config) until its app / "
            f"workflow / secret is installed — or, if it should auto-review on PR "
            f"open, install it and enable that setting. The loop will keep "
            f"requesting and waiting on it every run until you do.")

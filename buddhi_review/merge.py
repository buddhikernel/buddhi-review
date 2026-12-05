"""Opt-in squash-merge on clean exit — with a ``⚙ [auto]`` transparency notice.

The squash-merge is the opt-in action; it never rebases, force-pushes, or
re-checks CI on your behalf. Disabled is the default; every path announces
itself via :func:`buddhi_review.transparency.automation_notice`.

When the repo opts into **label-gated CI** (``config.label_gated_ci``), CI is
deferred to a ``ready-for-ci`` label instead of running on every push. The
round driver calls :func:`wait_for_ci_green` at clean exit, BEFORE the merge:
it attaches the label (creating it if absent, retrying a transient label-add
blip), then polls ``gh pr checks`` to a GREEN verdict and only then lets the
merge proceed. A red, never-settling, or absent check set blocks the merge (the
loop hands the PR back) — the gate never false-greens on an ABSENT rollup (a
non-empty all-skipped rollup DOES count as green — CI ran, every job was
intentionally skipped), and it is bounded so it can never deadlock.

On a repo WITHOUT label-gated CI, :func:`check_pr_mergeable` is the general
pre-merge gate: it asks GitHub whether the PR is mergeable (conflicts / draft /
behind / branch-protection / failing or pending checks) before the merge, and
:func:`wait_for_ci_settle` waits out an in-flight check on the last fix push.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from typing import Callable, List, Optional, Sequence

from buddhi_review.transparency import automation_notice

_GH_TIMEOUT = 120


def _default_run(argv: Sequence[str], *, cwd: Optional[str] = None) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        list(argv), capture_output=True, text=True, timeout=_GH_TIMEOUT,
        stdin=subprocess.DEVNULL, cwd=cwd,
    )


# ── Label-gated CI (the pre-merge `ready-for-ci` gate) ──────────────────────────
# Mirrors the reference loop's pre-merge CI gate, scaled down to one OSS function:
# attach the `ready-for-ci` label so the label-gated workflow fires, then poll
# `gh pr checks` to green before letting the merge proceed.
_CI_SETTLE_SECS = 15.0     # let GitHub register the label-triggered check run
_CI_POLL_ATTEMPTS = 30     # 30 × 30s ≈ 15 min ceiling (bounded — never deadlocks)
_CI_POLL_INTERVAL = 30.0
# The `ready-for-ci` label add is one `gh pr edit` call and can hit a transient
# GitHub blip; retry it a few times before declaring the gate un-attachable (a
# failed attach means the label-gated workflow never fires, which blocks merge).
# Only the ADD retries — the `gh label create` bootstrap stays one best-effort call.
LABEL_ADD_ATTEMPTS = 3
LABEL_ADD_BACKOFF_S = 2.0

# `gh pr checks --json … bucket` collapses each check to one of five buckets;
# the raw `state` is the fallback when a row omits the bucket. A NON-EMPTY rollup
# with nothing failing and nothing still settling is GREEN — even when every row
# is SKIPPED (CI ran and every job was intentionally skipped by path filters /
# conditional matrices; that must not wedge the merge forever). An ABSENT / empty
# rollup is NOT green — it means the checks never registered, so the gate keeps
# waiting (then times out and blocks) rather than merging blind.
_FAIL_BUCKETS = {"fail", "cancel"}
_PASS_BUCKETS = {"pass"}
_SKIP_BUCKETS = {"skipping"}
_FAIL_STATES = {"failure", "timed_out", "cancelled", "action_required",
                "startup_failure", "error", "stale"}
_PASS_STATES = {"success", "neutral"}
_SKIP_STATES = {"skipped"}


def _ci_verdict(rows: Optional[List[dict]]) -> str:
    """Collapse one ``gh pr checks`` poll into ``red`` / ``green`` / ``pending``.

    * ``red``     — any check is failing/cancelled/errored (fail FAST, even while
      others are still running).
    * ``green``   — a NON-EMPTY rollup with nothing failing and nothing pending,
      i.e. every real check has resolved to pass OR skip. An all-SKIPPED rollup is
      green (CI ran, every job was intentionally skipped — it must not wedge the
      merge forever).
    * ``pending`` — anything else: a check still running, OR an empty/absent
      rollup (checks not registered yet). NEVER green on absent checks, so the
      gate can never merge code CI never actually ran on."""
    if not rows:
        return "pending"  # no checks registered yet — never treat absence as green
    saw_pass = False
    saw_skip = False
    saw_pending = False
    for r in rows:
        if not isinstance(r, dict):
            continue
        bucket = (r.get("bucket") or "").lower()
        state = (r.get("state") or "").lower()
        if bucket in _FAIL_BUCKETS or state in _FAIL_STATES:
            return "red"
        if bucket in _PASS_BUCKETS or (not bucket and state in _PASS_STATES):
            saw_pass = True
        elif bucket in _SKIP_BUCKETS or (not bucket and state in _SKIP_STATES):
            saw_skip = True  # skipped: a real, resolved check — counts toward "CI ran"
        else:
            saw_pending = True  # pending bucket, unknown bucket, or empty state
    if saw_pending:
        return "pending"
    # Non-empty (guarded above), nothing failing, nothing pending → GREEN, even if
    # every row was skipped. A rollup that yielded no recognizable check row at all
    # (e.g. only malformed entries) stays pending — we green only on a real pass or
    # a real skip.
    return "green" if (saw_pass or saw_skip) else "pending"


def _fetch_pr_checks(
    pr: str, repo: Optional[str], cwd: Optional[str],
    run: Callable[..., "subprocess.CompletedProcess[str]"],
) -> List[dict]:
    """Fetch ``gh pr checks --json name,state,bucket`` rows. ``gh`` exits non-zero
    when checks are pending or failing (and when none are reported), so the
    return code is NOT consulted — the rows are parsed from stdout. Any error /
    empty / unparseable output → ``[]`` (read by the caller as 'still pending')."""
    cmd = ["gh", "pr", "checks", str(pr), "--json", "name,state,bucket"]
    if repo:
        cmd += ["-R", repo]
    try:
        proc = run(cmd, cwd=cwd)
    except (subprocess.SubprocessError, OSError):
        return []
    raw = (getattr(proc, "stdout", "") or "").strip()
    if not raw:
        return []
    try:
        rows = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return []
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _attach_ready_for_ci(
    pr: str, *, repo: Optional[str], cwd: Optional[str],
    run: Callable[..., "subprocess.CompletedProcess[str]"],
    sleep: Callable[[float], None] = time.sleep,
    attempts: int = LABEL_ADD_ATTEMPTS,
    backoff_s: float = LABEL_ADD_BACKOFF_S,
) -> bool:
    """Attach the ``ready-for-ci`` label so the label-gated CI workflow fires.
    Self-bootstrapping: creates the label (neutral gray) first — ``gh label
    create`` exits non-zero when it already exists (the steady state), which is
    ignored; the add is authoritative. Idempotent (``--add-label`` is a no-op
    when already present). The label ADD is retried up to ``attempts`` times with
    a linear backoff (``backoff_s * attempt`` between failed tries) so a transient
    GitHub blip does not wrongly block the merge; the ``gh label create`` bootstrap
    stays a single best-effort call. Returns True iff an add succeeded."""
    create = ["gh", "label", "create", "ready-for-ci", "--color", "cccccc"]
    edit = ["gh", "pr", "edit", str(pr), "--add-label", "ready-for-ci"]
    if repo:
        create += ["-R", repo]
        edit += ["-R", repo]
    try:
        run(create, cwd=cwd)  # already-exists exit is fine; the add below is authoritative
    except (subprocess.SubprocessError, OSError):
        pass  # create failure is non-fatal — the add surfaces a real problem
    attempts = max(1, attempts)
    for attempt in range(1, attempts + 1):
        try:
            proc = run(edit, cwd=cwd)
        except (subprocess.SubprocessError, OSError):
            proc = None
        if proc is not None and getattr(proc, "returncode", 1) == 0:
            return True
        if attempt < attempts:
            sleep(backoff_s * attempt)  # transient blip — linear backoff, then retry
    return False


def wait_for_ci_green(
    pr: str,
    *,
    repo: Optional[str] = None,
    cwd: Optional[str] = None,
    run: Callable[..., "subprocess.CompletedProcess[str]"] = _default_run,
    notice: Callable[..., str] = automation_notice,
    sleep: Callable[[float], None] = time.sleep,
    settle_secs: float = _CI_SETTLE_SECS,
    attempts: int = _CI_POLL_ATTEMPTS,
    interval: float = _CI_POLL_INTERVAL,
) -> bool:
    """Pre-merge label-gated CI gate: attach ``ready-for-ci`` + poll CI to green.

    Returns True ONLY when CI is GREEN (the caller may merge); False on a failed
    label attach, a red verdict, or a poll that never settles (the caller blocks
    the merge and hands the PR back). The poll is bounded by ``attempts`` so it
    can never deadlock, an absent rollup is treated as pending (never green), and a
    non-empty all-skipped rollup is treated as green (CI ran; every job intentionally
    skipped). ``run`` / ``sleep`` are injectable so the round driver can drive it on
    a fake clock."""
    if not _attach_ready_for_ci(pr, repo=repo, cwd=cwd, run=run, sleep=sleep):
        notice("premerge-ci",
               f"could not attach `ready-for-ci` label to PR #{pr} — label-gated "
               f"CI would not fire; not merging", status="stop",
               hint="check `gh` auth / repo permissions, or disable label-gated CI")
        return False
    notice("premerge-ci",
           f"label-gated CI: attached `ready-for-ci` to PR #{pr}, polling "
           f"`gh pr checks` to green before merge", status="do",
           hint="disable: label_gated_ci off in config / the setup wizard")
    if settle_secs > 0:
        sleep(settle_secs)
    attempts = max(1, attempts)
    for attempt in range(1, attempts + 1):
        verdict = _ci_verdict(_fetch_pr_checks(pr, repo, cwd, run))
        if verdict == "green":
            notice("premerge-ci", f"PR #{pr} CI is green — proceeding to merge",
                   status="done")
            return True
        if verdict == "red":
            notice("premerge-ci",
                   f"PR #{pr} CI is red — not merging; handing back for a human",
                   status="stop", hint="fix the failing checks, then re-run")
            return False
        if attempt < attempts:  # pending → wait and re-poll
            sleep(interval)
    notice("premerge-ci",
           f"PR #{pr} CI did not settle (still pending after {attempts} polls) — "
           f"not merging; handing back", status="stop",
           hint="check the PR's checks on GitHub, then re-run")
    return False


# ── General pre-merge mergeability gate (the NON-label-CI path) ─────────────────
# GitHub check-rollup conclusions, bucketed. A CheckRun carries `conclusion` (or
# null + `status` while running); a StatusContext carries `state`. SKIPPED is in
# NEITHER set — a skipped check neither fails nor blocks (consistent with the
# all-skipped-is-green rule above).
_ROLLUP_FAIL = {"FAILURE", "ERROR", "TIMED_OUT", "ACTION_REQUIRED",
                "CANCELLED", "STARTUP_FAILURE", "STALE"}
_ROLLUP_PENDING = {"PENDING", "IN_PROGRESS", "QUEUED", "EXPECTED", "WAITING", "REQUESTED"}
_PENDING_REASON_PREFIX = "checks still pending"


def _inspect_rollup(rollup: Optional[Sequence[dict]]) -> "tuple[List[str], int]":
    """Bucket ``statusCheckRollup`` rows into (failing_names, pending_count).
    A non-required check that is FAILING or IN_PROGRESS keeps ``mergeStateStatus``
    CLEAN/UNSTABLE, so the rollup is inspected directly rather than trusting the
    state. Skipped checks fall through (they neither fail nor block)."""
    failing: List[str] = []
    pending = 0
    for c in rollup or []:
        if not isinstance(c, dict):
            continue
        conc = (c.get("conclusion") or c.get("state") or c.get("status") or "").upper()
        if conc in _ROLLUP_FAIL:
            failing.append(c.get("name") or c.get("context") or "?")
        elif conc in _ROLLUP_PENDING:
            pending += 1
    return failing, pending


def reason_is_pending_checks(reason: str) -> bool:
    """True iff a :func:`check_pr_mergeable` reason denotes only in-flight checks
    (as opposed to a terminal block like a conflict). The caller waits those out
    via :func:`wait_for_ci_settle` rather than handing the PR back immediately."""
    return bool(reason) and reason.startswith(_PENDING_REASON_PREFIX)


_GIT_URL_OWNER_REPO_RE = re.compile(r"(?:^|[:/])([^/:]+/[^/:]+?)(?:\.git)?/?$")
_GIT_URL_HOST_RE = re.compile(
    r"^(?P<scheme>[a-zA-Z][a-zA-Z0-9+.-]*://)?(?:[^@/]+@)?(?P<host>[^/:]+)"
    r"(?(scheme)(?::\d+)?/|[:/])[^/:]+/[^/:]+?(?:\.git)?/?$"
)


def _owner_repo(text: str) -> Optional[str]:
    """Normalise a git remote URL (SSH or HTTPS, ``.git`` suffix optional) or a
    ``gh``-style ``[HOST/]OWNER/REPO`` string down to a lowercase ``owner/repo``
    for comparison, or ``None`` if it does not look like one. The host, if any,
    is dropped here — use :func:`_host` alongside this when host disambiguation
    matters (see :func:`_remote_for_repo`)."""
    m = _GIT_URL_OWNER_REPO_RE.search(text.strip())
    return m.group(1).lower() if m else None


def _host(text: str) -> Optional[str]:
    """Extract the lowercase host from a git remote URL (SSH or HTTPS,
    optionally with an explicit ``:port``) or a ``gh``-style
    ``HOST/OWNER/REPO`` string, or ``None`` when the input has no host
    component (e.g. a bare ``OWNER/REPO``, which ``gh``'s ``[HOST/]``
    makes optional)."""
    m = _GIT_URL_HOST_RE.match(text.strip())
    return m.group("host").lower() if m else None


def _remote_for_repo(
    repo: str,
    *,
    cwd: Optional[str],
    run: Callable[..., "subprocess.CompletedProcess[str]"],
) -> Optional[str]:
    """Find the local remote (if any) whose URL resolves to the same
    ``owner/repo`` as ``repo`` (the ``-R``/``--repo`` target that
    :func:`check_pr_mergeable` queried) by matching ``git remote -v`` output.
    This is the AUTHORITATIVE base-remote signal: ``repo`` is the exact repo the
    PR's base branch lives on, so a match here is correct regardless of what
    ``branch.<base>.remote`` says (or whether it is even set). Returns ``None``
    on any git error or no match, so the caller can fall back.

    When ``repo`` carries an explicit host (``gh``'s ``[HOST/]OWNER/REPO``
    form, e.g. from a GitHub Enterprise checkout), the matched remote's URL
    must resolve to that SAME host — otherwise a checkout with remotes for the
    same ``owner/repo`` on two different hosts (``github.com`` and an
    Enterprise host) could match the wrong one. A host-less ``repo`` (the
    common bare ``owner/repo`` case) keeps matching by ``owner/repo`` alone,
    same as before."""
    target = _owner_repo(repo)
    if not target:
        return None
    target_host = _host(repo)
    try:
        r = run(["git", "remote", "-v"], cwd=cwd)
    except (subprocess.SubprocessError, OSError):
        return None
    if getattr(r, "returncode", 1) != 0:
        return None
    for line in (getattr(r, "stdout", "") or "").splitlines():
        parts = line.split()
        if len(parts) < 3 or parts[2] != "(fetch)":
            continue
        name, url = parts[0], parts[1]
        if _owner_repo(url) != target:
            continue
        if target_host and _host(url) != target_host:
            continue
        return name
    return None


def _base_remote(
    base_branch: str,
    *,
    cwd: Optional[str],
    run: Callable[..., "subprocess.CompletedProcess[str]"],
    repo: Optional[str] = None,
) -> str:
    """Resolve the remote that hosts ``base_branch``.

    ``repo`` (the exact ``owner/repo`` the PR's base lives on, passed through
    from :func:`check_pr_mergeable`) is tried FIRST via :func:`_remote_for_repo`
    — matching a configured remote's URL is authoritative, unlike guessing from
    local branch config. When ``repo`` is absent or matches no configured
    remote, this falls back to ``branch.<base>.remote`` (the same lookup
    :func:`buddhi_review.commit_push.exit_rebase` uses), and finally to
    ``origin``. The fallback chain still exists for callers that cannot supply
    ``repo`` (e.g. a bare checkout with no PR context), but in a fork checkout
    where the PR base is ``upstream/main``, the ``repo`` match now identifies
    ``upstream`` directly instead of guessing ``origin`` and risking a compare
    against the contributor's own stale fork copy of the base branch."""
    if repo:
        matched = _remote_for_repo(repo, cwd=cwd, run=run)
        if matched:
            return matched
    try:
        r = run(["git", "config", "--get", f"branch.{base_branch}.remote"], cwd=cwd)
        val = (getattr(r, "stdout", "") or "").strip()
        if getattr(r, "returncode", 1) == 0 and val:
            return val
    except (subprocess.SubprocessError, OSError):
        pass
    return "origin"


# ── The trusted base commit for the .claude settings guard ────────────────────────
_PR_URL_RE = re.compile(r"^(.*)/pull/\d+/?$")
_REF_NAME_RE = re.compile(r"[A-Za-z0-9._/+-]+")
_SHA_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


class _Unresolved(Exception):
    pass


class PullRequestBase:
    """The commit whose ``.claude`` settings a PR's ``claude`` spawns may trust:
    the merge-base of ``HEAD`` and ``refs/remotes/<remote>/<base>``, where
    ``<base>`` is the PR's ``baseRefName`` and ``<remote>`` is the configured
    remote whose URL names the PR's repository (see :meth:`_remote`).

    The run-loop entry installs one with
    :func:`buddhi_review.claude_settings_guard.install_base_resolver`. It is called
    with a checkout path and returns a full sha, or ``None`` with
    :attr:`last_error` saying why.

    * The repository is ``repo`` (``--repo``), else the PR's own URL minus its
      ``/pull/<n>`` tail. ``gh pr view`` has no base-repository field, and
      ``headRepository`` names the fork on a cross-repo PR, so neither is used.
    * Every ref is fully qualified. A PR branch named ``origin/main`` creates
      ``refs/heads/origin/main``, which git prefers for the short name
      ``origin/main`` — that would make the PR its own "base". There is no
      fallback to a local branch or a guessed ``origin``.
    * Just the base branch is fetched. When the fetch fails (offline, say), the
      existing remote-tracking ref is used only if it is exactly the PR's
      ``baseRefOid``: a stale ref may predate a hook the base has since removed,
      and a PR restoring that hook would then look base-identical. Any other
      failed fetch is a failure.
    * A success is cached for the run. A failure is retried on a bounded schedule
      (after 30 s, 60 s, 120 s, then every 300 s), so a ``gh`` blip never darkens
      a whole run and a dead ``gh`` never costs a stall on every spawn."""

    RETRY_DELAYS = (30.0, 60.0, 120.0, 300.0)

    def __init__(
        self,
        pr,
        repo: Optional[str],
        *,
        run: Callable[..., "subprocess.CompletedProcess[str]"] = _default_run,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.pr = str(pr)
        self.repo = repo or ""
        self._run = run
        self._clock = clock
        self._resolved: dict = {}
        self._failures = 0
        self._next_try = 0.0
        self.last_error: Optional[str] = None

    def __call__(self, checkout: str) -> Optional[str]:
        if checkout in self._resolved:
            return self._resolved[checkout]
        now = self._clock()
        if self._failures and now < self._next_try:
            return None
        try:
            sha = self._resolve(checkout)
        except _Unresolved as exc:
            self.last_error = str(exc)
            delays = self.RETRY_DELAYS
            self._next_try = now + delays[min(self._failures, len(delays) - 1)]
            self._failures += 1
            return None
        self._resolved[checkout] = sha
        self._failures = 0
        self.last_error = None
        return sha

    def _output(self, argv: List[str], checkout: str, what: str) -> str:
        try:
            r = self._run(argv, cwd=checkout)
        except (subprocess.SubprocessError, OSError) as exc:
            raise _Unresolved(f"{what} could not run ({exc})")
        if getattr(r, "returncode", 1) != 0:
            lines = (getattr(r, "stderr", "") or "").strip().splitlines()
            raise _Unresolved(f"{what} failed" + (f": {lines[0][:200]}" if lines else ""))
        return getattr(r, "stdout", "") or ""

    def _remote(self, repo: str, pr_host: Optional[str], checkout: str) -> str:
        """The remote whose URL names ``repo``'s owner/repo (and its host, when
        ``repo`` names one). One such remote is used whatever its host — an SSH
        host alias such as ``github-work`` included. Among several, those on the
        PR's own host are preferred, never a same-named mirror on another host; and
        when several match on no single host, nothing is guessed."""
        target, host = _owner_repo(repo), _host(repo)
        listing = self._output(["git", "remote", "-v"], checkout, "git remote")
        matches = []
        for line in listing.splitlines():
            parts = line.split()
            if (len(parts) >= 3 and parts[2] == "(fetch)" and target
                    and _owner_repo(parts[1]) == target
                    and (not host or _host(parts[1]) == host)):
                matches.append((parts[0], _host(parts[1])))
        if len(matches) == 1:
            return matches[0][0]
        on_pr_host = [name for name, h in matches if pr_host and h == pr_host]
        if on_pr_host:
            return on_pr_host[0]  # the same repository on the same host: any will do
        if matches and len({h for _, h in matches}) == 1:
            return matches[0][0]
        raise _Unresolved(f"no configured git remote points at {repo}" if not matches
                          else f"several git remotes on different hosts point at {repo}")

    def _base_tip(self, remote: str, base: str, current: object,
                  checkout: str) -> str:
        """The commit ``refs/remotes/<remote>/<base>`` holds once just ``base`` is
        fetched into it. When the fetch fails, the existing tracking ref is
        trusted only if it is exactly `current`, the PR's ``baseRefOid``: a stale
        one may predate a hook (or a rule) the base has since removed. Raises
        :class:`_Unresolved` otherwise."""
        tracking = f"refs/remotes/{remote}/{base}"
        try:
            fetched = self._run(["env", "GIT_TERMINAL_PROMPT=0",  # never wait on a credential prompt
                                 "git", "fetch", "--no-tags", "--quiet", remote,
                                 f"+refs/heads/{base}:{tracking}"], cwd=checkout)
            fetch_ok = getattr(fetched, "returncode", 1) == 0
        except (subprocess.SubprocessError, OSError):
            fetch_ok = False
        # ``show-ref --verify`` takes the ref name EXACTLY: ``rev-parse`` would fall
        # back to ``refs/heads/refs/remotes/<remote>/<base>`` — a branch the PR itself
        # can create — when the tracking ref does not exist.
        try:
            tip = self._output(["git", "show-ref", "--verify", "--hash", tracking],
                               checkout, "git show-ref").strip()
        except _Unresolved:
            raise _Unresolved(f"{tracking} does not exist")
        if not _SHA_RE.fullmatch(tip):
            raise _Unresolved(f"{tracking} does not exist")
        if not fetch_ok:
            # An unfetched ref is trusted only when GitHub vouches for it: a stale one
            # may predate a hook the base removed, which the PR could then restore.
            if not isinstance(current, str) or not _SHA_RE.fullmatch(current):
                raise _Unresolved(f"could not fetch {base}, and the PR names no base commit")
            if tip != current:
                raise _Unresolved(f"could not fetch {base}, and {tracking} is stale")
        return tip

    def _resolve(self, checkout: str) -> str:
        argv = ["gh", "pr", "view", self.pr, "--json", "baseRefName,baseRefOid,url"]
        if self.repo:
            argv += ["-R", self.repo]
        try:
            data = json.loads(self._output(argv, checkout, "gh pr view"))
        except ValueError:
            raise _Unresolved("gh pr view did not return JSON")
        if not isinstance(data, dict):
            raise _Unresolved("gh pr view did not return a PR")
        base = data.get("baseRefName")
        if (not isinstance(base, str) or not _REF_NAME_RE.fullmatch(base)
                or base.startswith("-") or ".." in base):
            raise _Unresolved("the PR names no usable base branch")
        m = _PR_URL_RE.match(str(data.get("url") or ""))
        from_url = m.group(1) if m else ""
        repo = self.repo or from_url
        if not repo:
            raise _Unresolved("cannot tell which repository the PR belongs to")
        remote = self._remote(repo, _host(from_url), checkout)
        if not _REF_NAME_RE.fullmatch(remote) or remote.startswith("-"):
            raise _Unresolved(f"no usable git remote points at {repo}")
        tip = self._base_tip(remote, base, data.get("baseRefOid"), checkout)
        sha = self._output(["git", "merge-base", "HEAD", tip], checkout,
                           "git merge-base").strip()
        if not _SHA_RE.fullmatch(sha):
            raise _Unresolved("git merge-base returned no commit")
        return sha


def _branch_is_behind_base(
    base_branch: str,
    *,
    cwd: Optional[str] = None,
    run: Callable[..., "subprocess.CompletedProcess[str]"] = _default_run,
    repo: Optional[str] = None,
) -> bool:
    """True iff the checkout at ``cwd`` (the PR branch) is behind the base
    branch by >= 1 commit, decided by GIT independently of GitHub's
    ``mergeStateStatus``. The remote is resolved by :func:`_base_remote`
    — matched against ``repo`` (the exact base repo, when the caller has it)
    first, then ``branch.<base_branch>.remote``, then ``origin`` — so a fork
    worktree whose PR base is ``upstream/main`` is checked against ``upstream``
    rather than the fork's ``origin``.

    ``mergeStateStatus`` is single-valued: when a PR is BOTH behind its base AND
    has a failing check, GitHub reports UNSTABLE/BLOCKED (the red check), which
    MASKS BEHIND. :func:`check_pr_mergeable` would then report "checks failing"
    and the branch would never reach the exit-rebase path even though a rebase
    onto the fixed base can clear the red. This git behind-count is the
    CI-independent signal.

    Fail-safe: ANY git error (fetch/rev-list non-zero, missing git, timeout,
    non-int output) returns False — never claim a drift we could not verify, so a
    transient failure never triggers a blind force-push. A missing ``cwd`` also
    returns False rather than counting in whatever directory the process happens
    to be in (production callers always thread the checkout's path)."""
    if not cwd:
        return False
    try:
        base_remote = _base_remote(base_branch, cwd=cwd, run=run, repo=repo)
        fetched = run(["git", "fetch", base_remote, base_branch], cwd=cwd)
        if getattr(fetched, "returncode", 1) != 0:
            return False
        # Count against FETCH_HEAD, not `<base_remote>/<base_branch>`: in a
        # checkout whose `remote.<name>.fetch` does not map the base branch
        # (e.g. a shallow/single-branch clone tracking only the PR head), the
        # fetch above can succeed while the remote-tracking ref stays
        # absent/stale. FETCH_HEAD is exactly what that fetch just wrote,
        # independent of refspec config. Detection is deliberately NOT tied to
        # the ref exit-rebase resolves: `exit_rebase` (commit_push.py) rebases
        # onto `<base_remote>/<base>`, so in that rare missing-refspec case it
        # cleanly reports "skipped" with a manual-rebase hint rather than
        # force-pushing onto a stale/absent ref — detection here is the strictly
        # more sensitive signal, and a hand-back is the safe degradation.
        counted = run(
            ["git", "rev-list", "--count", "HEAD..FETCH_HEAD"], cwd=cwd)
        if getattr(counted, "returncode", 1) != 0:
            return False
        return int((getattr(counted, "stdout", "") or "0").strip() or "0") > 0
    except (subprocess.SubprocessError, OSError, TypeError, ValueError):
        return False


def check_pr_mergeable(
    pr: str,
    *,
    repo: Optional[str] = None,
    cwd: Optional[str] = None,
    run: Callable[..., "subprocess.CompletedProcess[str]"] = _default_run,
) -> "tuple[bool, str]":
    """Best-effort pre-merge safety gate: ask GitHub whether the PR is mergeable
    before firing ``gh pr merge``. Returns ``(ok, reason)`` — ``ok=True`` means
    it is safe to proceed; ``ok=False`` means GitHub would refuse the merge and
    the loop should hand the PR back (``reason`` names why).

    Blocks on: a draft PR, merge conflicts (``mergeable=CONFLICTING`` /
    ``mergeStateStatus=DIRTY``), a base branch that is ahead (``BEHIND`` — needs a
    rebase), branch protection (``BLOCKED``), any FAILING rollup check, and any
    still-PENDING rollup check. Fail-SOFT: any ``gh`` error / non-zero exit /
    unparseable output returns ``(True, "")`` — a transient blip must never wedge
    a mergeable PR, and ``gh pr merge`` stays the authoritative final check."""
    cmd = ["gh", "pr", "view", str(pr), "--json",
           "mergeable,mergeStateStatus,statusCheckRollup,isDraft,baseRefName"]
    if repo:
        cmd += ["-R", repo]
    try:
        proc = run(cmd, cwd=cwd)
    except (subprocess.SubprocessError, OSError):
        return True, ""
    if getattr(proc, "returncode", 1) != 0:
        return True, ""
    try:
        data = json.loads((getattr(proc, "stdout", "") or "{}"))
    except (json.JSONDecodeError, TypeError, ValueError):
        return True, ""
    if not isinstance(data, dict):
        return True, ""
    mergeable = (data.get("mergeable") or "").upper()
    state = (data.get("mergeStateStatus") or "").upper()
    base = (data.get("baseRefName") or "").strip()
    if data.get("isDraft"):
        return False, "the PR is still a draft"
    if mergeable == "CONFLICTING" or state == "DIRTY":
        return False, "merge conflicts"
    if state == "BEHIND":
        return False, "base branch ahead — needs rebase/update"
    failing, pending = _inspect_rollup(data.get("statusCheckRollup") or [])
    if failing:
        joined = " | ".join(failing[:3])
        tail = f" (+{len(failing) - 3} more)" if len(failing) > 3 else ""
        # A failing check masks BEHIND in the single-valued mergeStateStatus, so a
        # PR that is BOTH behind base AND red reports "checks failing" and never
        # reaches the exit-rebase path — even though rebasing onto the fixed base
        # may clear the red. Detect behind independently (git) and route it to the
        # SAME drift reason as the BEHIND state above, so the branch is rebased
        # first; a genuine failure survives the rebase and hands back next pass.
        if base and _branch_is_behind_base(base, cwd=cwd, run=run, repo=repo):
            return False, "base branch ahead — needs rebase/update"
        return False, f"checks failing: {joined}{tail}"
    if pending:
        return False, f"{_PENDING_REASON_PREFIX} ({pending})"
    if state == "BLOCKED":
        return False, "blocked by branch protection (reviews or required checks)"
    return True, ""


def wait_for_ci_settle(
    pr: str,
    *,
    repo: Optional[str] = None,
    cwd: Optional[str] = None,
    run: Callable[..., "subprocess.CompletedProcess[str]"] = _default_run,
    notice: Callable[..., str] = automation_notice,
    sleep: Callable[[float], None] = time.sleep,
    attempts: int = _CI_POLL_ATTEMPTS,
    interval: float = _CI_POLL_INTERVAL,
) -> bool:
    """Non-label pre-merge CI wait: after the last fix push the checks may still be
    in flight, so poll ``_ci_verdict(_fetch_pr_checks(...))`` until it settles.
    Returns True on ``green`` (safe to merge), False on ``red`` or on a poll that
    never settles (hand the PR back). Bounded by ``attempts`` (same 30×30s ceiling
    as the label path) so it can never deadlock; ``run``/``sleep`` are injectable
    for a fake clock."""
    attempts = max(1, attempts)
    for attempt in range(1, attempts + 1):
        verdict = _ci_verdict(_fetch_pr_checks(pr, repo, cwd, run))
        if verdict == "green":
            notice("premerge-ci", f"PR #{pr} CI settled green — proceeding to merge",
                   status="done")
            return True
        if verdict == "red":
            notice("premerge-ci",
                   f"PR #{pr} CI is red — not merging; handing back for a human",
                   status="stop", hint="fix the failing checks, then re-run")
            return False
        if attempt < attempts:  # pending → wait and re-poll
            sleep(interval)
    notice("premerge-ci",
           f"PR #{pr} CI did not settle (still pending after {attempts} polls) — "
           f"not merging; handing back", status="stop",
           hint="check the PR's checks on GitHub, then re-run")
    return False


def squash_merge(
    pr: str,
    *,
    repo: Optional[str] = None,
    enabled: bool = False,
    cwd: Optional[str] = None,
    match_head: Optional[str] = None,
    run: Callable[..., "subprocess.CompletedProcess[str]"] = _default_run,
    notice: Callable[..., str] = automation_notice,
) -> bool:
    """Squash-merge ``pr`` + delete its branch, iff opted in. Returns True only
    on a completed merge. Never rebases, never force-pushes — a dirty/behind PR
    simply fails the merge and is reported as a fallback.

    ``match_head`` (the head-aware merge gate's verified reviewed head): when set,
    ``gh pr merge --match-head-commit <sha>`` makes GitHub ABORT the merge if the PR
    head has moved past that commit between the gate and the merge — so an unreviewed
    push that lands in that window can never be the merged head. A rejected pin is
    reported as a fallback (the loop hands the PR back rather than merging a head no
    reviewer signed off on)."""
    if not enabled:
        notice(
            "squash-merge", f"PR #{pr} left open",
            status="skip", hint="enable: --auto-merge",
        )
        return False
    # Visual break — the squash-merge / landing is its own block, separated from
    # the round loop's clean-exit line. Bare blank line, not a notice, so
    # the auto-action trail stays exactly do → done.
    print(flush=True)
    notice("squash-merge", f"landing PR #{pr} — squash-merge + delete branch", status="do",
           hint="disable: --no-auto-merge")
    argv = ["gh", "pr", "merge", str(pr), "--squash", "--delete-branch"]
    if match_head:
        argv += ["--match-head-commit", match_head]
    if repo:
        argv += ["-R", repo]
    try:
        proc = run(argv, cwd=cwd)
    except (subprocess.TimeoutExpired, OSError) as exc:
        notice("squash-merge", f"merge failed: {exc}", status="fallback")
        return False
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:200]
        low = detail.lower()
        if match_head and ("match-head-commit" in low or "head branch was modified" in low
                           or "not the most recent" in low):
            notice("squash-merge",
                   f"merge aborted: PR #{pr} head moved past the reviewed commit "
                   f"{match_head[:7]} (--match-head-commit guard) — a push landed after "
                   f"the review; handing back", status="fallback")
            return False
        notice("squash-merge", f"merge failed: {detail}", status="fallback")
        return False
    notice("squash-merge", f"PR #{pr} landed — squash-merged, branch deleted", status="done")
    return True

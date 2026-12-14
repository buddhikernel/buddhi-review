"""F1 — the unclaimed-command fallback seam + the plain error (OSS front door).

A command word that is not one of the skill's own free subcommands is intercepted
in ``cli.main`` BEFORE argparse (which would ``SystemExit(2)`` on it). It is routed
to a separately-installed backend that CLAIMS it via the optional ``claimed_commands``
hook — or, with no active claimant (the normal free-only state, and equally a plain
typo), answered with a plain "not a command" error and exit 2. This suite pins:

  * a known free command is unaffected (never reaches the fallback);
  * an unknown command with no backend / an inactive backend → notice + exit 2;
  * an unknown command with an active claimant → the trailing argv is forwarded
    verbatim and unparsed to ``run_command(name, argv)``;
  * the notice echoes the runtime command string and passes the publish gate;
"""
import io
import sys
from pathlib import Path

import pytest

from buddhi_review import backends, cli

# The forbidden-vocabulary gate, imported exactly as the OSS-purity suite does.
_PUBLIC = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PUBLIC / "tools"))
import publish_gate as g  # noqa: E402


# ── Test doubles ──────────────────────────────────────────────────────────────────

class ClaimingBackend:
    """A backend that claims one or more commands that are not built in (the installed-backend shape)."""

    def __init__(self, *, commands=("extra-cmd",), active=True, priority=0,
                 name="claimer", rec=None):
        self._commands = tuple(commands)
        self._active = active
        self.priority = priority
        self.name = name
        self.rec = rec if rec is not None else []

    def is_active(self):
        return self._active

    def claimed_commands(self):
        return self._commands

    def run_command(self, name, argv):
        self.rec.append((name, list(argv)))
        return 0

    def run_review_loop(self, pr, repo, cwd, **opts):  # completeness (shared commands)
        return 0


class ClaimsButCannotRun:
    """Claims a command but exposes NO ``run_command`` — must NOT be selected."""

    name = "half"
    priority = 100

    def is_active(self):
        return True

    def claimed_commands(self):
        return ("extra-cmd",)

    def run_review_loop(self, pr, repo, cwd, **opts):  # pragma: no cover
        return 0


class BoomOnActive:
    name = "boom-active"
    priority = 100

    def is_active(self):
        raise RuntimeError("boom")

    def claimed_commands(self):
        return ("extra-cmd",)

    def run_command(self, name, argv):  # pragma: no cover
        return 0

    def run_review_loop(self, pr, repo, cwd, **opts):  # pragma: no cover
        return 0


class BoomOnClaim:
    name = "boom-claim"
    priority = 100

    def is_active(self):
        return True

    def claimed_commands(self):
        raise RuntimeError("boom")

    def run_command(self, name, argv):  # pragma: no cover
        return 0

    def run_review_loop(self, pr, repo, cwd, **opts):  # pragma: no cover
        return 0


_FREE = backends.FreeBackend


# ── _split_command: the pre-parse positional split ─────────────────────────────────

@pytest.mark.parametrize("argv, expected", [
    ([], (None, [])),
    (["--version"], (None, [])),
    (["-h"], (None, [])),
    (["--help"], (None, [])),
    (["--help", "extra-cmd"], (None, [])),        # -h/--help/--version win
    (["extra-cmd"], ("extra-cmd", [])),
    (["extra-cmd", "--repo", "x"], ("extra-cmd", ["--repo", "x"])),
    (["review-pr", "7", "--rr"], ("review-pr", ["7", "--rr"])),  # known cmds split too
    (["bogus", "--a", "b", "c"], ("bogus", ["--a", "b", "c"])),
])
def test_split_command(argv, expected):
    assert cli._split_command(argv) == expected


def test_split_command_returns_a_fresh_trailing_list():
    argv = ["extra-cmd", "--repo", "x"]
    _, trailing = cli._split_command(argv)
    trailing.append("mutated")
    assert argv == ["extra-cmd", "--repo", "x"]  # caller's argv is not aliased


# ── _known_commands: the single source of truth ────────────────────────────────────

def test_known_commands_reads_off_the_parser():
    known = cli._known_commands(cli.build_parser())
    assert {"self-check", "review-pr", "run-loop", "open-pr", "setup", "status"} <= known
    assert "extra-cmd" not in known  # a backend-claimed command is NOT a built-in subcommand


def test_no_builtin_subcommand_is_a_restricted_name():
    """No registered subcommand may carry a restricted name (this includes the
    historical backend command, whose digest is in the publish gate's table); the
    check is the gate's own substring scan over every registered name."""
    known = cli._known_commands(cli.build_parser())
    assert [c for c in sorted(known) if g.scan_strict(c)] == []


def test_the_subcommand_check_fails_when_a_restricted_command_is_registered(monkeypatch):
    """Self-test of the check above with a synthetic restricted name: registering it
    on the parser makes the check fail (so the real check cannot pass vacuously)."""
    monkeypatch.setattr(g, "_STRICT_RULES", g.Matcher.from_terms(substr=("zqsyn-cmd",)))
    parser = cli.build_parser()
    sub = next(a for a in parser._actions if getattr(a, "choices", None) and "setup" in a.choices)
    sub.add_parser("zqsyn-cmd")
    known = cli._known_commands(parser)
    assert [c for c in sorted(known) if g.scan_strict(c)] == ["zqsyn-cmd"]


# ── select_command_backend: claim + active + runnable ──────────────────────────────

def test_select_returns_active_claimant():
    claimer = ClaimingBackend(active=True)
    got = backends.select_command_backend("extra-cmd", backends=[claimer, _FREE()])
    assert got is claimer


def test_select_skips_inactive_claimant():
    assert backends.select_command_backend(
        "extra-cmd", backends=[ClaimingBackend(active=False), _FREE()]) is None


def test_select_none_when_free_only_claims_nothing():
    # FreeBackend has no claimed_commands hook at all → claims nothing.
    assert backends.select_command_backend("extra-cmd", backends=[_FREE()]) is None


def test_select_none_when_command_not_claimed():
    claimer = ClaimingBackend(commands=("other-cmd",), active=True)
    assert backends.select_command_backend("extra-cmd", backends=[claimer]) is None


def test_select_prefers_highest_priority_claimant():
    lo = ClaimingBackend(active=True, priority=1, name="lo")
    hi = ClaimingBackend(active=True, priority=50, name="hi")
    assert backends.select_command_backend("extra-cmd", backends=[lo, hi]) is hi


def test_select_rejects_claimant_without_run_command():
    # Claims + active but no run_command → treated as not claiming (never selected).
    assert backends.select_command_backend(
        "extra-cmd", backends=[ClaimsButCannotRun()]) is None


def test_select_survives_a_backend_that_errors_on_is_active():
    claimer = ClaimingBackend(active=True, priority=1, name="ok")
    got = backends.select_command_backend("extra-cmd", backends=[BoomOnActive(), claimer])
    assert got is claimer  # the erroring one is skipped, the good one still wins


def test_select_survives_a_backend_that_errors_on_claimed_commands():
    claimer = ClaimingBackend(active=True, priority=1, name="ok")
    got = backends.select_command_backend("extra-cmd", backends=[BoomOnClaim(), claimer])
    assert got is claimer


class RunsWhenInactive(ClaimingBackend):
    """Claims commands and runs some of them even while it is not active."""

    def __init__(self, *, when_inactive=("second-cmd",), **kw):
        kw.setdefault("commands", ("second-cmd", "extra-cmd"))
        kw.setdefault("active", False)
        super().__init__(**kw)
        self._when_inactive = when_inactive

    def claimed_commands_when_inactive(self):
        if isinstance(self._when_inactive, BaseException):
            raise self._when_inactive
        return self._when_inactive


def test_an_inactive_claimant_runs_only_the_commands_it_runs_when_inactive():
    backend = RunsWhenInactive()
    assert backends.select_command_backend("second-cmd", backends=[_FREE(), backend]) is backend
    assert backends.select_command_backend("extra-cmd", backends=[_FREE(), backend]) is None


def test_a_command_run_when_inactive_must_also_be_claimed():
    backend = RunsWhenInactive(commands=("extra-cmd",), when_inactive=("second-cmd",))
    assert backends.select_command_backend("second-cmd", backends=[backend]) is None


def test_a_backend_that_errors_listing_inactive_commands_is_skipped():
    backend = RunsWhenInactive(when_inactive=RuntimeError("boom"))
    assert backends.select_command_backend("second-cmd", backends=[backend]) is None


class _RaisesOnLookup(RunsWhenInactive):
    """A backend one of whose optional hooks raises when it is merely looked up."""

    def __init__(self, hook, **kw):
        super().__init__(**kw)
        self._raising_hook = hook

    def __getattribute__(self, name):
        if name == object.__getattribute__(self, "_raising_hook"):
            raise RuntimeError(f"boom looking up {name}")
        return object.__getattribute__(self, name)


@pytest.mark.parametrize("hook", ["claimed_commands_when_inactive", "claimed_commands",
                                  "run_command"])
def test_a_backend_whose_hook_raises_on_lookup_is_skipped(hook):
    """Looking an optional hook up can raise (a property, a lazy import): that backend
    is skipped, and an active claimant beside it still runs the command."""
    broken = _RaisesOnLookup(hook, priority=100, name="broken")
    active = ClaimingBackend(commands=("second-cmd",), active=True, priority=1, name="active")
    assert backends.select_command_backend("second-cmd", backends=[active, broken]) is active
    assert backends.select_command_backend("second-cmd", backends=[broken]) is None


def test_an_active_claimant_comes_before_an_inactive_one():
    inactive = RunsWhenInactive(priority=100, name="inactive")
    active = ClaimingBackend(commands=("second-cmd",), active=True, priority=1, name="active")
    assert backends.select_command_backend("second-cmd", backends=[inactive, active]) is active


def test_the_front_door_runs_a_command_an_inactive_backend_runs_when_inactive(capsys):
    rec = []
    backend = RunsWhenInactive(rec=rec)
    assert cli._dispatch_unclaimed_command("second-cmd", ["release", "2"],
                                           backends=[_FREE(), backend]) == 0
    assert rec == [("second-cmd", ["release", "2"])] and capsys.readouterr().err == ""


# ── _dispatch_unclaimed_command: forward vs notice ─────────────────────────────────

def test_active_claimant_gets_the_trailing_argv_verbatim():
    rec = []
    claimer = ClaimingBackend(active=True, rec=rec)
    trailing = ["--repo", "o/r", "--dry-run", "positional"]
    rc = cli._dispatch_unclaimed_command("extra-cmd", trailing, backends=[claimer, _FREE()])
    assert rc == 0
    assert rec == [("extra-cmd", ["--repo", "o/r", "--dry-run", "positional"])]


def test_no_claimant_prints_notice_and_exits_2():
    buf = io.StringIO()
    rc = cli._dispatch_unclaimed_command("extra-cmd", ["--repo", "x"],
                                         backends=[_FREE()], stream=buf)
    assert rc == 2
    out = buf.getvalue()
    assert out.rstrip("\n") == cli._UNCLAIMED_COMMAND_NOTICE.format(command="extra-cmd")
    assert "extra-cmd" in out


def test_inactive_backend_falls_through_to_the_notice():
    buf = io.StringIO()
    rc = cli._dispatch_unclaimed_command("extra-cmd", [],
                                         backends=[ClaimingBackend(active=False)], stream=buf)
    assert rc == 2
    assert "is not a command" in buf.getvalue()


def test_notice_echoes_a_typod_command_verbatim():
    # The built-in CLI ships no list of backend commands, so a typo and an unavailable
    # command are indistinguishable; the notice must echo whatever was typed, not a fixed name.
    buf = io.StringIO()
    cli._dispatch_unclaimed_command("extra-cmdd", [], backends=[_FREE()], stream=buf)
    assert "'extra-cmdd'" in buf.getvalue()


def test_claimant_run_command_exception_does_not_crash_the_cli():
    # An installed backend is third-party code; a bug in its run_command() must not
    # propagate and crash the free front door — it gets a warning and a non-zero exit.
    class BoomOnRun(ClaimingBackend):
        def run_command(self, name, argv):
            raise RuntimeError("kaboom")

    buf = io.StringIO()
    rc = cli._dispatch_unclaimed_command("extra-cmd", [], backends=[BoomOnRun()], stream=buf)
    assert rc != 0
    assert rc != 2  # distinct from the no-claimant notice path
    out = buf.getvalue()
    assert "extra-cmd" in out
    assert "kaboom" in out


# ── main(): end-to-end wiring through the front door ───────────────────────────────

def test_main_routes_unknown_command_to_active_claimant(monkeypatch):
    rec = []
    claimer = ClaimingBackend(active=True, priority=100, rec=rec)
    monkeypatch.setattr(backends, "discover_backends", lambda **k: [claimer, _FREE()])
    rc = cli.main(["extra-cmd", "extra", "--flag", "val"])
    assert rc == 0
    assert rec == [("extra-cmd", ["extra", "--flag", "val"])]


def test_main_unknown_command_no_backend_prints_notice(monkeypatch, capsys):
    monkeypatch.setattr(backends, "discover_backends", lambda **k: [_FREE()])
    rc = cli.main(["extra-cmd", "--repo", "x"])
    assert rc == 2
    err = capsys.readouterr().err
    assert err.rstrip("\n") == cli._UNCLAIMED_COMMAND_NOTICE.format(command="extra-cmd")


def test_main_known_command_never_reaches_the_fallback(monkeypatch):
    called = []
    monkeypatch.setattr(cli, "_dispatch_unclaimed_command",
                        lambda *a, **k: called.append((a, k)) or 99)
    monkeypatch.setattr(cli, "_self_check", lambda: 0)
    assert cli.main(["self-check"]) == 0
    assert called == []  # a known subcommand bypasses the seam entirely


def test_main_no_args_prints_help_not_the_fallback(monkeypatch, capsys):
    called = []
    monkeypatch.setattr(cli, "_dispatch_unclaimed_command",
                        lambda *a, **k: called.append(1) or 99)
    assert cli.main([]) == 0
    assert called == []
    assert "usage:" in capsys.readouterr().out.lower()


def test_main_version_defers_to_argparse_not_the_fallback(monkeypatch):
    called = []
    monkeypatch.setattr(cli, "_dispatch_unclaimed_command",
                        lambda *a, **k: called.append(1) or 99)
    with pytest.raises(SystemExit):     # argparse prints the version and exits
        cli.main(["--version"])
    assert called == []


# ── The notice passes the publish gate (vocabulary assertion) ──────────────────────

def test_notice_text_is_publish_clean():
    rendered = cli._UNCLAIMED_COMMAND_NOTICE.format(command="extra-cmd")
    assert g.scan_restricted(rendered) == [], rendered
    assert g.scan_entitlement(rendered) == [], rendered


def test_notice_hardcodes_no_command_name():
    # The template carries only the {command} placeholder — the OSS tree ships no
    # backend command name (echoing only the runtime string keeps §E's no-enumeration
    # rule intact).
    assert "{command}" in cli._UNCLAIMED_COMMAND_NOTICE
    assert "extra-cmd" not in cli._UNCLAIMED_COMMAND_NOTICE
    # The historical backend command name is in the publish gate's table (as a
    # digest), so the substring scan of the template covers it.
    assert g.scan_strict(cli._UNCLAIMED_COMMAND_NOTICE) == []


def test_cli_module_source_is_publish_clean():
    src = Path(cli.__file__).read_text(encoding="utf-8")
    assert g.scan_restricted(src) == []
    assert g.scan_entitlement(src) == []

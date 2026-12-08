from __future__ import annotations

from typing import Any

import pytest

from firstlight.config import Settings, parse_config
from firstlight.engine import (
    Engine,
    JobStatus,
    MachineState,
    RunOptions,
    parse_probe,
    worst_exit_code,
)
from firstlight.errors import ExitCode
from firstlight.secrets import SecretResolver
from tests.fakes import FakeConnector, FakeHost


def machine(*jobs: dict[str, Any], name: str = "lab"):
    cfg = parse_config({"machines": {name: {"host": "h", "user": "root", "jobs": list(jobs)}}})
    return cfg.machine(name)


def job(name: str, after=(), check=None, run=None, **extra) -> dict[str, Any]:
    return {
        "name": name,
        "check": check or f"test {name}",
        "run": run or f"set {name}",
        "after": list(after),
        **extra,
    }


CHAIN = (job("unlock"), job("mount", after=["unlock"]), job("containers", after=["mount"]))


def engine(host: FakeHost, env: dict[str, str] | None = None, interactive=False, prompt=None):
    resolver = SecretResolver(
        interactive=interactive, env=env or {}, prompt=prompt or (lambda q: "")
    )
    return Engine(FakeConnector({"lab": host}), Settings(), resolver)


def statuses(report) -> dict[str, JobStatus]:
    return {j.job: j.status for j in report.jobs}


# --------------------------------------------------------------------------- status


async def test_status_fresh_boot_is_pending_and_blocks_dependents():
    host = FakeHost()
    report = await engine(host).status(machine(*CHAIN))
    assert statuses(report) == {
        "unlock": JobStatus.UNSATISFIED,
        "mount": JobStatus.SKIPPED,
        "containers": JobStatus.SKIPPED,
    }
    assert report.jobs[1].reason == "blocked by unlock"
    assert report.state is MachineState.PENDING
    assert report.exit_code == ExitCode.PENDING
    # status is read-only: only the probe and one check ran
    assert host.run_commands() == []
    assert [c for c, _ in host.calls if c.startswith("test")] == ["test unlock"]


async def test_status_partial_and_ready():
    host = FakeHost(flags={"unlock"})
    report = await engine(host).status(machine(*CHAIN))
    assert report.state is MachineState.PARTIAL
    assert report.exit_code == ExitCode.PARTIAL
    host.flags |= {"mount", "containers"}
    report = await engine(host).status(machine(*CHAIN))
    assert report.state is MachineState.READY
    assert report.exit_code == ExitCode.READY
    assert report.probe.boot_id == host.boot_id


async def test_status_offline():
    host = FakeHost(reachable=False)
    report = await engine(host).status(machine(*CHAIN))
    assert report.state is MachineState.OFFLINE
    assert report.exit_code == ExitCode.OFFLINE
    assert "no route" in report.error
    assert report.jobs == []


async def test_machine_without_jobs_is_ready():
    report = await engine(FakeHost()).status(machine())
    assert report.state is MachineState.READY


# --------------------------------------------------------------------------- run


async def test_run_only_runs_what_is_not_satisfied():
    host = FakeHost(flags={"unlock"})
    report = await engine(host).run(machine(*CHAIN), RunOptions())
    assert statuses(report) == {
        "unlock": JobStatus.OK,
        "mount": JobStatus.RAN,
        "containers": JobStatus.RAN,
    }
    assert host.run_commands() == ["set mount", "set containers"]
    assert report.exit_code == ExitCode.READY


async def test_run_is_idempotent():
    host = FakeHost(flags={"unlock", "mount", "containers"})
    report = await engine(host).run(machine(*CHAIN), RunOptions())
    assert all(j.status is JobStatus.OK for j in report.jobs)
    assert host.run_commands() == []


async def test_run_follows_dag_order_not_declaration_order():
    jobs = (job("containers", after=["mount"]), job("mount", after=["unlock"]), job("unlock"))
    host = FakeHost()
    await engine(host).run(machine(*jobs), RunOptions())
    assert host.run_commands() == ["set unlock", "set mount", "set containers"]


async def test_failed_job_skips_dependents_but_not_independent_jobs():
    jobs = (
        job("unlock", run="fail"),
        job("mount", after=["unlock"]),
        job("containers", after=["mount"]),
        job("tailscale-serve"),
    )
    host = FakeHost()
    report = await engine(host).run(machine(*jobs), RunOptions())
    assert statuses(report) == {
        "unlock": JobStatus.FAILED,
        "mount": JobStatus.SKIPPED,
        "containers": JobStatus.SKIPPED,
        "tailscale-serve": JobStatus.RAN,
    }
    assert report.jobs[0].reason == "run: exit 1"
    assert report.jobs[0].run.stderr == "boom"
    assert report.exit_code == ExitCode.FAILED
    assert host.run_commands() == ["fail", "set tailscale-serve"]


async def test_recheck_is_the_source_of_truth():
    # run "succeeds" but nothing changed -> failed
    host = FakeHost()
    report = await engine(host).run(machine(job("a", run="set other")), RunOptions())
    assert report.jobs[0].status is JobStatus.FAILED
    assert "check still fails" in report.jobs[0].reason
    # run exits non-zero but the check passes afterwards -> ran
    host = FakeHost()
    report = await engine(host).run(machine(job("a", run="noisy-fail a")), RunOptions())
    assert report.jobs[0].status is JobStatus.RAN
    assert "but the check passes" in report.jobs[0].reason


async def test_timeout_is_a_failure():
    host = FakeHost()
    report = await engine(host).run(machine(job("a", run="hang", timeout=5)), RunOptions())
    assert report.jobs[0].status is JobStatus.FAILED
    assert "timed out" in report.jobs[0].reason


async def test_force_runs_satisfied_job_only():
    host = FakeHost(flags={"unlock", "mount", "containers"})
    report = await engine(host).run(machine(*CHAIN), RunOptions(force=frozenset({"mount"})))
    assert statuses(report)["mount"] is JobStatus.RAN
    assert host.run_commands() == ["set mount"]


async def test_only_limits_what_runs_and_blocks_dependents():
    host = FakeHost()
    report = await engine(host).run(machine(*CHAIN), RunOptions(only=frozenset({"mount"})))
    # mount's dependency is not satisfied and --only does not run it
    assert statuses(report) == {
        "unlock": JobStatus.SKIPPED,
        "mount": JobStatus.SKIPPED,
        "containers": JobStatus.SKIPPED,
    }
    assert report.jobs[0].reason == "not selected"
    assert report.jobs[1].reason == "blocked by unlock"
    assert host.run_commands() == []

    host = FakeHost(flags={"unlock"})
    report = await engine(host).run(machine(*CHAIN), RunOptions(only=frozenset({"mount"})))
    assert statuses(report)["mount"] is JobStatus.RAN
    assert statuses(report)["containers"] is JobStatus.SKIPPED
    assert host.run_commands() == ["set mount"]


async def test_dry_run_changes_nothing_and_previews_the_chain():
    host = FakeHost()
    report = await engine(host).run(machine(*CHAIN), RunOptions(dry_run=True))
    assert [j.status for j in report.jobs] == [JobStatus.WOULD_RUN] * 3
    assert host.run_commands() == []
    assert report.state is MachineState.PENDING  # reality didn't change


async def test_manual_jobs_need_approval():
    jobs = (job("unlock", mode="manual"), job("mount", after=["unlock"]))
    host = FakeHost()
    report = await engine(host).run(machine(*jobs), RunOptions())
    assert statuses(report) == {"unlock": JobStatus.PENDING, "mount": JobStatus.SKIPPED}
    assert "--yes" in report.jobs[0].reason
    assert host.run_commands() == []
    assert report.exit_code == ExitCode.PENDING

    async def no(job):
        return False

    report = await engine(host).run(machine(*jobs), RunOptions(confirm=no))
    assert report.jobs[0].reason == "declined"

    asked = []

    async def yes(job):
        asked.append(job.name)
        return True

    report = await engine(host).run(machine(*jobs), RunOptions(confirm=yes))
    assert asked == ["unlock"]
    assert statuses(report) == {"unlock": JobStatus.RAN, "mount": JobStatus.RAN}


async def test_yes_includes_manual_jobs_without_asking():
    host = FakeHost()
    report = await engine(host).run(
        machine(job("unlock", mode="manual")), RunOptions(include_manual=True)
    )
    assert report.jobs[0].status is JobStatus.RAN


async def test_connection_lost_mid_run():
    jobs = (job("a"), job("b", run="drop"), job("c"))
    host = FakeHost()
    report = await engine(host).run(machine(*jobs), RunOptions())
    assert report.state is MachineState.OFFLINE
    assert report.exit_code == ExitCode.OFFLINE
    assert statuses(report) == {"a": JobStatus.RAN, "b": JobStatus.SKIPPED, "c": JobStatus.SKIPPED}
    assert "connection lost" in report.error


# --------------------------------------------------------------------------- secrets


SECRET = "hunter2-correct-horse"


async def test_secret_is_sent_on_stdin_only():
    # The fake host sets the flag only if stdin carries exactly this value. Here the
    # expected value appears in the fake's command, which is fine; the next test
    # checks a real command that never mentions the secret.
    j = job("unlock", run=f"set-if-stdin unlock {SECRET}", secret="env:LAB_KEY")
    host = FakeHost()
    report = await engine(host, env={"LAB_KEY": SECRET}).run(machine(j), RunOptions())
    assert report.jobs[0].status is JobStatus.RAN
    stdins = [(c, s) for c, s in host.calls if s is not None]
    assert stdins == [(f"set-if-stdin unlock {SECRET}", SECRET + "\n")]
    # checks never receive the secret
    assert all(s is None for c, s in host.calls if c.startswith("test"))


async def test_secret_never_in_command_and_redacted_from_output():
    j = job("unlock", run="echo-stdin", secret="env:LAB_KEY")
    host = FakeHost()
    report = await engine(host, env={"LAB_KEY": SECRET}).run(machine(j), RunOptions())
    outcome = report.jobs[0]
    assert outcome.status is JobStatus.FAILED
    assert SECRET not in outcome.run.stdout
    assert SECRET not in outcome.run.stderr
    assert "***" in outcome.run.stdout
    assert all(SECRET not in c for c, _ in host.calls)


async def test_missing_secret_fails_job_without_running():
    j = job("unlock", secret="env:NOPE")
    host = FakeHost()
    report = await engine(host).run(machine(j), RunOptions())
    assert report.jobs[0].status is JobStatus.FAILED
    assert "NOPE is not set" in report.jobs[0].reason
    assert host.run_commands() == []


async def test_prompt_secret_needs_terminal():
    j = job("unlock", secret="prompt", mode="manual")
    host = FakeHost()
    report = await engine(host).run(machine(j), RunOptions(include_manual=True))
    assert "interactive terminal" in report.jobs[0].reason
    host = FakeHost()
    j["run"] = f"set-if-stdin unlock {SECRET}"
    report = await engine(host, interactive=True, prompt=lambda q: SECRET).run(
        machine(j), RunOptions(include_manual=True)
    )
    assert report.jobs[0].status is JobStatus.RAN


# --------------------------------------------------------------------------- misc


def test_parse_probe():
    p = parse_probe("abc-def\n1234.56 999.00\n")
    assert (p.boot_id, p.uptime) == ("abc-def", 1234.56)
    with pytest.raises(ValueError):
        parse_probe("only-one-line\n")


@pytest.mark.parametrize(
    ("codes", "expected"),
    [
        ([], 0),
        ([0, 0], 0),
        ([0, 3], 3),
        ([3, 4], 4),
        ([4, 1], 1),
        ([1, 5, 0], 5),
    ],
)
def test_worst_exit_code(codes, expected):
    assert worst_exit_code(codes) == expected

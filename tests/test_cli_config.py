import json
from pathlib import Path

from typer.testing import CliRunner

from firstlight.cli.app import app

runner = CliRunner()


def fl(*args: str):
    return runner.invoke(app, list(args))


def test_machine_and_job_lifecycle(config_path: Path):
    r = fl(
        "machine",
        "add",
        "lab",
        "--host",
        "lab.ts.net",
        "--user",
        "root",
        "--mac",
        "aa:bb:cc:dd:ee:ff",
    )
    assert r.exit_code == 0, r.output
    r = fl(
        "job",
        "add",
        "lab",
        "unlock",
        "--check",
        "test -e /k",
        "--run",
        "load",
        "--mode",
        "manual",
        "--secret",
        "env:LAB_KEY",
    )
    assert r.exit_code == 0, r.output
    r = fl(
        "job",
        "add",
        "lab",
        "mount",
        "--check",
        "mountpoint -q /m",
        "--run",
        "mount /m",
        "--after",
        "unlock",
    )
    assert r.exit_code == 0, r.output

    r = fl("job", "ls", "lab", "--json")
    assert r.exit_code == 0
    jobs = json.loads(r.stdout)
    assert [j["name"] for j in jobs] == ["unlock", "mount"]
    assert jobs[0]["secret"] == "env:LAB_KEY"
    assert jobs[1]["after"] == ["unlock"]

    r = fl("machine", "ls", "--json")
    assert json.loads(r.stdout)[0]["jobs"] == ["unlock", "mount"]

    assert fl("job", "rm", "lab", "unlock").exit_code == 2  # still a dependency
    assert fl("job", "rm", "lab", "mount").exit_code == 0
    assert fl("machine", "disable", "lab").exit_code == 0
    assert "enabled: false" in config_path.read_text()
    assert fl("machine", "enable", "lab").exit_code == 0
    assert "enabled" not in config_path.read_text()
    assert fl("machine", "rm", "lab").exit_code == 0
    assert json.loads(fl("machine", "ls", "--json").stdout) == []


def test_after_accepts_comma_list(config_path: Path):
    fl("machine", "add", "m", "--host", "h", "--user", "u")
    for name in ("a", "b"):
        fl("job", "add", "m", name, "--check", "true", "--run", "true")
    r = fl("job", "add", "m", "c", "--check", "true", "--run", "true", "--after", "a,b")
    assert r.exit_code == 0, r.output
    assert "after: [a, b]" in config_path.read_text()


def test_invalid_additions_exit_2_and_leave_file(config_path: Path):
    fl("machine", "add", "m", "--host", "h", "--user", "u")
    before = config_path.read_text()
    r = fl("job", "add", "m", "x", "--check", "c", "--run", "r", "--after", "ghost")
    assert r.exit_code == 2
    assert "unknown job 'ghost'" in r.stderr
    r = fl("machine", "add", "m", "--host", "h", "--user", "u")
    assert r.exit_code == 2
    assert "already exists" in r.stderr
    r = fl("machine", "add", "z", "--host", "h", "--user", "u", "--mac", "zz")
    assert r.exit_code == 2
    assert config_path.read_text() == before


def test_config_validate(example_config: Path):
    r = fl("config", "validate")
    assert r.exit_code == 0
    example_config.write_text("machines:\n  lab:\n    host: h\n")
    r = fl("config", "validate")
    assert r.exit_code == 2
    assert "missing required key 'user'" in r.stderr


def test_config_flag_overrides_env(tmp_path: Path):
    other = tmp_path / "other.yaml"
    r = fl("--config", str(other), "machine", "add", "m", "--host", "h", "--user", "u")
    assert r.exit_code == 0
    assert other.exists()

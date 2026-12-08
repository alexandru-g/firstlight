from pathlib import Path

import pytest

from firstlight.config import ConfigStore, JobMode, parse_config
from firstlight.config import store as cfgstore
from firstlight.errors import ConfigError, UsageError


def _machine(**extra):
    base = {"host": "h", "user": "root", "jobs": []}
    base.update(extra)
    return base


def _problems(raw) -> list[str]:
    with pytest.raises(ConfigError) as exc:
        parse_config(raw)
    return exc.value.problems


def test_example_config_parses(example_config: Path):
    cfg = ConfigStore(example_config).load()
    assert cfg.settings.poll_interval == 30
    lab = cfg.machine("lab")
    assert lab.mac == "aa:bb:cc:dd:ee:ff"
    unlock = lab.job("unlock-secure")
    assert unlock.mode is JobMode.MANUAL
    assert unlock.secret is not None and unlock.secret.kind == "cmd"
    assert unlock.secret.arg == "op read op://homelab/tank-secure/password"
    assert lab.job("mount-secure").after == ("unlock-secure",)


def test_missing_file_is_empty_config(config_path: Path):
    cfg = ConfigStore(config_path).load()
    assert cfg.machines == {}


def test_duplicate_job_names():
    job = {"name": "a", "check": "true", "run": "true"}
    problems = _problems({"machines": {"m": _machine(jobs=[job, dict(job)])}})
    assert any("duplicate job name 'a'" in p for p in problems)


def test_unknown_after_target():
    jobs = [{"name": "a", "check": "true", "run": "true", "after": ["ghost"]}]
    problems = _problems({"machines": {"m": _machine(jobs=jobs)}})
    assert problems == ["machines.m.jobs[0].after: unknown job 'ghost'"]


def test_cycle_reported():
    jobs = [
        {"name": "a", "check": "c", "run": "r", "after": ["b"]},
        {"name": "b", "check": "c", "run": "r", "after": ["a"]},
    ]
    problems = _problems({"machines": {"m": _machine(jobs=jobs)}})
    assert any("dependency cycle" in p for p in problems)


def test_self_dependency():
    jobs = [{"name": "a", "check": "c", "run": "r", "after": ["a"]}]
    problems = _problems({"machines": {"m": _machine(jobs=jobs)}})
    assert any("cannot run after itself" in p for p in problems)


def test_auto_job_with_prompt_secret_rejected():
    jobs = [{"name": "a", "check": "c", "run": "r", "secret": "prompt"}]
    problems = _problems({"machines": {"m": _machine(jobs=jobs)}})
    assert any("'prompt' secrets need a human" in p for p in problems)


def test_manual_job_with_prompt_secret_ok():
    jobs = [{"name": "a", "check": "c", "run": "r", "secret": "prompt", "mode": "manual"}]
    cfg = parse_config({"machines": {"m": _machine(jobs=jobs)}})
    assert cfg.machine("m").job("a").secret.interactive


@pytest.mark.parametrize(
    ("secret", "fragment"),
    [
        ("vault:x", "unknown secret reference"),
        ("env:1BAD", "variable name"),
        ("cmd:", "needs a command"),
        ("cmd:op read 'unterminated", "cannot be parsed"),
    ],
)
def test_bad_secret_refs(secret, fragment):
    jobs = [{"name": "a", "check": "c", "run": "r", "secret": secret, "mode": "manual"}]
    problems = _problems({"machines": {"m": _machine(jobs=jobs)}})
    assert any(fragment in p for p in problems), problems


def test_collects_multiple_problems_and_unknown_keys():
    raw = {
        "machines": {
            "m": {
                "host": "h",
                "port": 70000,
                "mac": "nope",
                "hostname": "typo",
                "jobs": [{"name": "bad name!", "run": "r", "mode": "sometimes"}],
            }
        }
    }
    problems = _problems(raw)
    joined = "\n".join(problems)
    for fragment in (
        "missing required key 'user'",
        "port: must be an integer",
        "invalid MAC",
        "unknown key 'hostname'",
        "invalid name 'bad name!'",
        "missing required key 'check'",
        "must be 'auto' or 'manual'",
    ):
        assert fragment in joined


def test_wake_via_must_exist():
    problems = _problems({"machines": {"m": _machine(wake_via="relay")}})
    assert problems == ["machines.m.wake_via: unknown machine 'relay'"]


def test_notifiers_validated():
    raw = {
        "notifiers": [
            {"type": "ntfy", "topic": "t", "events": ["ready", "bogus"]},
            {"type": "webhook"},
            {"type": "mqtt"},
            {"type": "carrier-pigeon"},
        ],
        "machines": {},
    }
    joined = "\n".join(_problems(raw))
    assert "unknown events ['bogus']" in joined
    assert "notifiers[1]: missing required key 'url'" in joined
    assert "'mqtt' is not implemented yet" in joined
    assert "notifiers[3].type" in joined


def test_round_trip_preserves_comments(example_config: Path):
    store = ConfigStore(example_config)
    doc = store.load_raw()
    cfgstore.add_job(
        doc,
        "lab",
        {
            "name": "containers",
            "check": "docker ps",
            "run": "docker compose up -d",
            "after": ["mount-secure"],
            "mode": "auto",
            "timeout": 120.0,
        },
    )
    cfgstore.add_machine(
        doc, "nas", {"host": "nas.ts.net", "user": "admin", "mac": "00:11:22:33:44:55"}
    )
    store.save(doc)
    text = example_config.read_text()
    assert "# my homelab" in text
    assert "# tailscale" in text
    assert "# mount after unlock" in text
    assert "after: [mount-secure]" in text
    assert "timeout: 120\n" in text
    assert 'mac: "00:11:22:33:44:55"' in text
    cfg = store.load()
    assert [j.name for j in cfg.machine("lab").jobs][-1] == "containers"
    assert cfg.machine("nas").mac == "00:11:22:33:44:55"


def test_save_refuses_invalid_document(example_config: Path):
    store = ConfigStore(example_config)
    before = example_config.read_text()
    doc = store.load_raw()
    cfgstore.add_job(doc, "lab", {"name": "x", "check": "c", "run": "r", "after": ["nope"]})
    with pytest.raises(ConfigError):
        store.save(doc)
    assert example_config.read_text() == before


def test_remove_job_with_dependents_refused(example_config: Path):
    doc = ConfigStore(example_config).load_raw()
    with pytest.raises(UsageError, match="mount-secure"):
        cfgstore.remove_job(doc, "lab", "unlock-secure")
    cfgstore.remove_job(doc, "lab", "mount-secure")
    cfgstore.remove_job(doc, "lab", "unlock-secure")
    assert list(doc["machines"]["lab"]["jobs"]) == []


def test_remove_relay_machine_refused():
    doc = ConfigStore(Path("/nonexistent/x.yaml")).load_raw()
    cfgstore.add_machine(doc, "relay", {"host": "r", "user": "u"})
    cfgstore.add_machine(doc, "pc", {"host": "p", "user": "u", "wake_via": "relay"})
    with pytest.raises(UsageError, match="wake relay"):
        cfgstore.remove_machine(doc, "relay")


def test_yaml_syntax_error(config_path: Path):
    config_path.write_text("machines: [unclosed\n")
    with pytest.raises(ConfigError, match="YAML syntax error"):
        ConfigStore(config_path).load()


def test_new_file_created_private(config_path: Path):
    store = ConfigStore(config_path)
    doc = store.load_raw()
    cfgstore.add_machine(doc, "lab", {"host": "h", "user": "u"})
    store.save(doc)
    assert config_path.stat().st_mode & 0o777 == 0o600

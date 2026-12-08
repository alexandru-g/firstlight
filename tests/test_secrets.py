import pickle
import subprocess

import pytest

from firstlight.secrets import Redactor, Secret, SecretError, SecretResolver, parse_secret_ref
from firstlight.ssh import wrap_command


def test_secret_never_prints():
    s = Secret("topsecret")
    assert "topsecret" not in repr(s)
    assert "topsecret" not in str(s)
    assert "topsecret" not in f"{s} {s!r}"
    with pytest.raises(TypeError):
        pickle.dumps(s)
    assert s.reveal() == "topsecret"


def test_redactor_replaces_all_occurrences_and_lines():
    r = Redactor()
    assert r("nothing to hide") == "nothing to hide"
    r.add("s3cr3t\n")
    r.add("line-one\nline-two")
    text = "key=s3cr3t; again s3cr3t; line-one and line-two"
    assert r(text) == "key=***; again ***; *** and ***"


def test_redactor_prefers_longest_match():
    r = Redactor()
    r.add("abc")
    r.add("abcdef")
    assert r("xabcdefx abc") == "x***x ***"


async def test_cmd_provider_strips_only_trailing_newline():
    res = SecretResolver(interactive=False)
    s = await res.resolve(parse_secret_ref("cmd:printf ' pass word \\n'"), "t")
    assert s.reveal() == " pass word "
    assert res.redactor("x pass word y") == "x *** y"


async def test_cmd_provider_failure_does_not_echo_stdout():
    res = SecretResolver(interactive=False)
    ref = parse_secret_ref("cmd:sh -c 'echo leaked-value; echo nope >&2; exit 3'")
    with pytest.raises(SecretError) as exc:
        await res.resolve(ref, "unlock secret")
    msg = str(exc.value)
    assert "exited 3" in msg and "nope" in msg
    assert "leaked-value" not in msg


async def test_cmd_provider_missing_binary_and_empty_output():
    res = SecretResolver(interactive=False)
    with pytest.raises(SecretError, match="cannot run"):
        await res.resolve(parse_secret_ref("cmd:/nonexistent/op read x"), "t")
    with pytest.raises(SecretError, match="printed nothing"):
        await res.resolve(parse_secret_ref("cmd:true"), "t")


async def test_cmd_provider_timeout():
    res = SecretResolver(interactive=False, cmd_timeout=0.2)
    with pytest.raises(SecretError, match="timed out"):
        await res.resolve(parse_secret_ref("cmd:sleep 5"), "t")


async def test_env_provider():
    res = SecretResolver(interactive=False, env={"K": "v4lue"})
    assert (await res.resolve(parse_secret_ref("env:K"), "t")).reveal() == "v4lue"
    with pytest.raises(SecretError, match="not set"):
        await res.resolve(parse_secret_ref("env:MISSING"), "t")


async def test_prompt_provider():
    asked = []
    res = SecretResolver(interactive=True, prompt=lambda q: asked.append(q) or "typed")
    s = await res.resolve(parse_secret_ref("prompt:ZFS passphrase"), "t")
    assert s.reveal() == "typed"
    assert asked == ["ZFS passphrase: "]
    with pytest.raises(SecretError, match="interactive"):
        await SecretResolver(interactive=False).resolve(parse_secret_ref("prompt"), "t")


@pytest.mark.parametrize(
    "command",
    [
        "echo hi",
        "printf '%s\\n' \"$HOME\" | wc -l",
        "echo 'single' \"double\" `echo back` $(echo sub); exit 3",
        "cat",  # reads stdin
    ],
)
@pytest.mark.parametrize("timeout", [None, 10])
def test_wrap_command_runs_the_command_verbatim_under_sh(command, timeout):
    direct = subprocess.run(["sh", "-c", command], input="in\n", capture_output=True, text=True)
    wrapped = subprocess.run(
        ["sh", "-c", wrap_command(command, timeout=timeout)],
        input="in\n",
        capture_output=True,
        text=True,
    )
    assert (wrapped.returncode, wrapped.stdout) == (direct.returncode, direct.stdout)


def test_wrap_command_remote_timeout():
    wrapped = wrap_command("sleep 5", timeout=1)
    proc = subprocess.run(["sh", "-c", wrapped], capture_output=True, timeout=20)
    assert proc.returncode == 124

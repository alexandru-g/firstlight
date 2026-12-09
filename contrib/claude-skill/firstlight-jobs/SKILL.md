---
name: firstlight-jobs
description: Add, change, test or remove post-boot jobs in firstlight (`fl`), the tool that brings the user's homelab machines back to a working state after a reboot. Use it whenever something has to happen after a machine boots, or should be re-established if it stops being true: unlock or mount a ZFS/LUKS dataset, start docker compose stacks or containers, start a systemd service, mount a share, load a module, start a VM, run a one-shot setup script. Also use it when the user says "make sure X is running after reboot", "add this to firstlight", "fl job", or asks to register a machine with firstlight, even if they don't name the tool. Prefer it over writing ad-hoc systemd units, cron @reboot entries or rc.local hacks on the user's machines.
---

# Adding post-boot jobs with firstlight (`fl`)

firstlight runs on one machine, the **controller** (usually the one you're on). For
every machine it knows, it keeps a list of **jobs**. Each job is a pair of shell commands:

- `check`: exit 0 means "already satisfied". It is the only source of truth: firstlight
  stores no "done" flag, it just asks the check again.
- `run`: makes the check pass. It runs only when the check fails, and then the check is
  re-run; a job counts as done only if that re-check passes.

Jobs are ordered with `after` (a DAG). If a job fails, everything after it is skipped.

A daemon, `firstlight-watch` (systemd user service), polls every enabled machine, notices
reboots, and runs the failing **auto** jobs by itself, with backoff and notifications.
**Manual** jobs are never run by the daemon; it only notifies the user, who runs
`fl run <machine>` and answers a confirmation.

The config is `~/.config/firstlight/config.yaml`. The daemon reloads it within a poll
interval (60 s by default) whenever it changes. The full reference is
the project README (https://github.com/alexandru-g/firstlight); read its Configuration section if you need a
field not covered here.

## The workflow

### 1. Look before you add

```bash
fl machine ls --json          # machines, local or user@host, their job names
fl job ls <machine> --json    # existing jobs in run order (check, run, after, mode...)
```

Reuse an existing job as an `after` dependency instead of duplicating it (for example,
a compose stack that lives on `tank/secure` should come after the job that mounts it).

If the machine isn't there yet, see "Adding a machine" below.

### 2. Try the commands by hand first

**Adding an auto job is effectively running it**: within about a minute the daemon
evaluates the check, and if it fails, runs `run` on the real machine. So before adding,
run the check yourself on the target and make sure it reports the current state truthfully.
Run the `run` command only when it's safe to do so now (the user asked for it to happen,
or it's harmless and idempotent).

- Remote machine: `ssh <user>@<host> '<command>'` (same user firstlight uses).
- Local machine (`local: true`, the controller itself): run it in a clean shell, because that's what the job gets:
  `env -i PATH="$PATH" HOME="$HOME" USER="$USER" XDG_RUNTIME_DIR="$XDG_RUNTIME_DIR" DBUS_SESSION_BUS_ADDRESS="$DBUS_SESSION_BUS_ADDRESS" sh -c '<command>'`

When you can't safely test it (no access, or it would do something the user hasn't
approved yet), add the job with `--mode manual` even if the user asked for it to be
unattended, tell the user, and say how to switch it to auto after the first good run:
edit `mode: manual` to `mode: auto` in the config and run `fl config validate` (there is
no `fl job edit`, and `fl job rm` is refused while other jobs depend on it). Jobs after a
manual one can stay auto when they're harmless: they wait for it anyway.

A newly added remote machine usually can't be reached yet because its host key isn't
known: check with `ssh-keygen -F <host>`. If it's missing, add the machine and its jobs
(manual for anything you couldn't test) and ask the user to `ssh` in once.

### 3. Add it

```bash
fl job add <machine> <job-name> \
  --check '<command: exit 0 = satisfied>' \
  --run '<command that makes the check pass>' \
  [--after other-job,another-job] \
  [--mode auto|manual] \
  [--secret 'cmd:...' | --secret 'env:VAR' | --secret prompt] \
  [--timeout 120] \
  [--description 'One line a human will see in notifications']
```

Job names: letters, digits, `.`, `_`, `-`; unique per machine. Use short kebab-case
names describing the end state: `unlock-secure`, `mount-media`, `media-stack`.
`--timeout` is for `run` (default 300 s); checks get 30 s (`settings.check_timeout`).

`fl job add` validates the whole config before writing, so a bad `after`, a cycle, a
duplicate name or `auto` + `prompt` is refused with a message and exit code 2, and the
file is left untouched.

Single-quote the commands for your own shell. Inside, use double quotes or `$(...)`
freely: firstlight passes the command as one argument to `sh -c`, whatever the target
user's login shell is.

### 4. Verify

```bash
fl config validate            # exit 0 = config OK
fl run <machine> --dry-run    # evaluates checks, shows what would run; changes nothing
fl status <machine> --json    # the state firstlight sees right now
```

`--dry-run` is the most useful: it shows each job as `ok` (check passes), `would-run`,
or `skipped`, and the run order. If you already ran the commands by hand in step 2,
everything shows `ok`, which proves the checks pass but not that firstlight can run the
jobs. When the state is cheap and safe to undo (a directory, a stopped container),
undo it and run `fl run <machine> --only <job>` once to exercise the real path.

To run a job now: `fl run <machine> --only <job>` (add `--yes` for a manual job; without
a TTY a manual job is reported as pending instead of prompting).

Exit codes for `status` and `run`: 0 ready, 1 a job failed, 2 bad usage or config,
3 partial, 4 pending (nothing satisfied), 5 offline. Don't pipe these commands through
`tail` or `head` when you care about the exit code, or check `${PIPESTATUS[0]}`.

To see what happened later, including runs by the daemon:

```bash
fl logs <machine> <job> -v    # history, with the (redacted) output of the last failure
journalctl --user -u firstlight-watch -n 50
```

### 5. Changing or removing a job

There is no `fl job edit`. Either remove and re-add it:

```bash
fl job rm <machine> <job>     # refused if another job lists it in `after`
```

or edit `~/.config/firstlight/config.yaml` by hand (comments are preserved) and then run
`fl config validate`. Hand edits skip the write-time validation, so always validate after.

## Writing good checks

The check decides everything, so it has to be precise, fast and side-effect free.

- **Test the end state, not that a command once ran.** "Is the stack running?" not
  "did `up -d` exit 0". Never use a marker file the run command touches: it survives a
  reboot or lies when the thing later stops.
- **Make it fail on errors.** `[ "$(cmd)" = expected ]` is better than `cmd | grep -q x`
  when `cmd` can fail silently. Use `grep -qx` for an exact line.
- **Keep it quiet and quick** (under a few seconds; the limit is 30 s). Checks run on
  every daemon poll, once a minute per machine.
- **Never needs a secret.** Checks never get stdin or secrets.
- **The run must be idempotent too**: it can be retried with backoff after a failure.

Good patterns:

| End state | check | run |
|---|---|---|
| ZFS key loaded | `[ "$(zfs get -H -o value keystatus tank/secure)" = available ]` | `zfs load-key tank/secure` (secret on stdin) |
| ZFS dataset mounted | `[ "$(zfs get -H -o value mounted tank/secure)" = yes ]` | `zfs mount tank/secure` |
| LUKS volume open | `test -b /dev/mapper/vault` | `cryptsetup open /dev/disk/by-uuid/<uuid> vault` (secret on stdin) |
| Directory exists | `test -d /srv/cache/thumbs` | `mkdir -p /srv/cache/thumbs` |
| Symlink points at X | `[ "$(readlink /srv/current)" = /srv/cache ]` | `ln -sfnT /srv/cache /srv/current` |
| Mount point mounted | `mountpoint -q /mnt/media` | `mount /mnt/media` |
| Compose stack up | `[ -n "$(docker compose -f /srv/media/compose.yaml ps --status running -q)" ]` | `docker compose -f /srv/media/compose.yaml up -d` |
| One container running | `[ "$(docker inspect -f '{{.State.Running}}' jellyfin 2>/dev/null)" = true ]` | `docker start jellyfin` |
| systemd unit active | `systemctl is-active --quiet foo.service` | `systemctl start foo.service` |
| User unit active (local) | `systemctl --user is-active --quiet foo.service` | `systemctl --user start foo.service` |
| HTTP service healthy | `curl -fsS -m 5 http://localhost:8096/health >/dev/null` | `docker restart jellyfin` |
| VM running (libvirt) | `virsh domstate win11 \| grep -qx running` | `virsh start win11` |

Symlinks are easy to get wrong: `test -e`/`test -d` follow the link and pass for a
link to the wrong place, and `ln -sf` without `-nT` drops a new link *inside* an
existing directory instead of replacing the link.

Device names like `/dev/sdb1` can change between boots; prefer `/dev/disk/by-uuid/...`
or `/dev/disk/by-id/...` in post-boot jobs.

If a job starts a service that needs an earlier job's mount, that service should
normally not also be enabled at boot (it would start first and serve an empty mount
point). Point this out to the user rather than disabling it yourself.

Use absolute paths (or `$HOME/...`) in commands. `~` works in `sh` too, but absolute
paths make it clear which user's home it is, which matters on remote machines that
run as root.

For a compose stack where *every* service must run, compare counts instead:
`[ "$(docker compose -f F ps --status running -q | wc -l)" -eq "$(docker compose -f F config --services | wc -l)" ]`.

## Auto or manual

- **auto** (default): the daemon runs it unattended after each boot. Use it for anything
  safe to do without a human: starting services, mounting already-unlocked datasets.
- **manual**: the daemon only notifies the user (ntfy) that it is pending. Use it for
  jobs that need the user present (`--secret prompt`), that are risky or disruptive, or
  that you couldn't test. Jobs after a manual job wait for it; the user's `fl run`
  then runs them too, and if the manual job gets done some other way, the daemon picks
  them up on its next poll.

## Secrets

Never put a secret value in a command or in the config. Give a **reference** with
`--secret`, and write the `run` command so it reads the secret from **stdin**: firstlight
writes the value plus a newline to the run command's stdin, then closes it. It never
passes secrets as arguments, environment variables or files, and it redacts the value
from all captured output.

| Reference | Meaning | Allowed in auto jobs |
|---|---|---|
| `prompt` or `prompt:<label>` | Ask the user on the terminal, no echo | No (manual only) |
| `cmd:<command>` | Run a command on the controller (as the user running `fl`), use its stdout, e.g. `cmd:op read op://homelab/tank/password`, `cmd:age -d -i /home/me/.age/key.txt /home/me/.config/firstlight/tank.age` | Yes |
| `env:<VAR>` | Environment variable of the `fl` process | Yes |

For an **auto** job, the secret is resolved by the daemon, not by your shell:

- `env:VAR` must be set in the service's environment (for example a drop-in with
  `EnvironmentFile=` in `~/.config/systemd/user/firstlight-watch.service.d/`), not just in
  your terminal.
- `cmd:` runs with no TTY and the service's environment, so password managers that need an
  interactive session (`op`, `bw`) usually fail there. An `age` file decrypted with a key
  only the controller's user can read is the common unattended choice.

Don't set any of this up silently: unattended unlock is a security decision. If the job
needs a secret and the user hasn't said how it should be provided, make it
`--mode manual --secret prompt` and ask.

Commands that read a secret from stdin: `zfs load-key` (with `keylocation=prompt`),
`cryptsetup open <dev> <name>` (*without* `--key-file=-`, which would keep the trailing
newline as part of the key and never match a typed passphrase), or in plain sh:
`IFS= read -r pw; ...use "$pw"...`.

`cmd:` is split like a shell command line but **not run through a shell**: `~`, `$HOME`,
pipes and redirects don't work. Use absolute paths, or wrap it explicitly:
`cmd:sh -c 'age -d -i ~/.age/key.txt ~/.config/firstlight/tank.age'`. Check that the
command works before referencing it (without printing the secret), e.g.
`age -d -i /home/me/.age/key.txt /home/me/.config/firstlight/tank.age | wc -c`.

## Local vs remote machines

- **Local (`local: true`)**: jobs run directly as the user running `fl`, with no SSH,
  in a clean environment: `PATH`, `HOME`, `USER`, `LOGNAME`, `SHELL`, `LANG`/`LC_*`, `TZ`,
  `XDG_RUNTIME_DIR`, `DBUS_SESSION_BUS_ADDRESS`, `DOCKER_HOST`, `DOCKER_CONFIG`,
  `SSH_AUTH_SOCK`. Anything else (tokens, `PYTHONPATH`, ...) isn't there. Use absolute
  paths for things not on the default PATH. The cwd is `$HOME`.
- **Root on the controller**: jobs never get root automatically. A local job that needs
  root needs one of these, and the user must set it up (it touches sudoers or root's SSH): a NOPASSWD sudoers rule for exactly that command,
  used as `sudo -n <command>` in the job, or a separate SSH machine for `root@localhost`.
  Don't write `sudo` without `-n`: it would hang until the timeout.
- **Remote**: jobs run over SSH as the machine's `user`, in a non-interactive shell (no
  `.bashrc` aliases or PATH additions). Use full paths when unsure (`/usr/sbin/zfs`).

## Adding a machine

```bash
fl machine add server --host server.tailnet-name.ts.net --user root [--mac 'aa:bb:cc:dd:ee:ff']
fl machine add home --local   # the controller itself, if it needs jobs
fl status server              # 5 = offline / can't connect
```

Host keys are checked strictly against `~/.ssh/known_hosts`. If `fl status` reports an
unknown host key, ask the user to run `ssh <user>@<host>` once and confirm the
fingerprint. Don't add keys with `ssh-keyscan` yourself, because that would trust
whatever answered. `~/.ssh/config` applies (aliases, ports, keys). `--mac` enables
`fl wake <machine>`.

## Example

The user says: "after server reboots, the media stack on tank/media should come up; the
dataset is encrypted and I'll type the passphrase myself."

```bash
fl job ls server --json   # nothing yet for tank/media

ssh root@server 'zfs get -H -o value keystatus,mounted tank/media'   # see current state

fl job add server unlock-media --mode manual --secret prompt --timeout 60 \
  --description 'Load the ZFS key for tank/media' \
  --check '[ "$(zfs get -H -o value keystatus tank/media)" = available ]' \
  --run 'zfs load-key tank/media'
fl job add server mount-media --after unlock-media \
  --check '[ "$(zfs get -H -o value mounted tank/media)" = yes ]' \
  --run 'zfs mount tank/media'
fl job add server media-stack --after mount-media --timeout 600 \
  --check '[ -n "$(docker compose -f /tank/media/compose.yaml ps --status running -q)" ]' \
  --run 'docker compose -f /tank/media/compose.yaml up -d'

fl config validate && fl run server --dry-run
```

After the next reboot, the user gets a "manual job pending" notification (the daemon
skips the two jobs after it). They run `fl run server`, confirm, type the passphrase, and
that same run mounts the dataset and starts the stack.

## Report back

Tell the user, briefly:
- which jobs you added (machine, name, auto or manual, `after`);
- what `fl run <machine> --dry-run` showed;
- anything they have to do themselves: a manual job to run, a sudoers rule, a
  known_hosts entry, or a secret to provide.

# firstlight

`fl` tracks and runs post-boot tasks on homelab machines over SSH. When `server` reboots, firstlight notices: the machine's `boot_id` changes. It then runs that machine's jobs in dependency order, for example unlock the encrypted ZFS dataset, mount it, then start containers. It tells you when something needs a human.

- **No agent on the targets.** Plain SSH from one controller box. Tailscale hostnames work fine.
- **Checks are the source of truth.** Every job has a `check` command; exit 0 means already done. A machine is *bootstrapped* when every check passes, right now. Stored history is never used to decide that.
- **Secrets stay on the controller.** They are resolved at run time and sent only on the SSH channel's stdin.

## Install

```bash
uv tool install git+https://github.com/alexandru-g/firstlight   # or: uv tool install .
fl --help
```

Requires Python 3.12+ on the controller. Targets need `sh`, and ideally `timeout(1)` (coreutils or BusyBox) so stuck jobs are also killed on the remote side.

## Quick start

```bash
fl machine add server --host server.tailnet-name.ts.net --user root --mac aa:bb:cc:dd:ee:ff
fl job add server unlock-secure --mode manual \
  --check '[ "$(zfs get -H -o value keystatus tank/secure)" = available ]' \
  --run 'zfs load-key tank/secure' \
  --secret 'cmd:op read op://homelab/tank-secure/password'
fl job add server mount-secure --after unlock-secure \
  --check '[ "$(zfs get -H -o value mounted tank/secure)" = yes ]' \
  --run 'zfs mount tank/secure'
fl job add server containers --after mount-secure \
  --check 'docker compose -f /tank/secure/stack/compose.yaml ps --status running -q | grep -q .' \
  --run 'docker compose -f /tank/secure/stack/compose.yaml up -d'

fl status            # what's satisfied right now (read-only)
fl run server --dry-run # what would run
fl run server           # run what's missing; asks before manual jobs
fl logs server          # history
```

SSH uses your normal OpenSSH setup: `~/.ssh/config`, the agent, and **strict** `~/.ssh/known_hosts`. A host that has never been verified is refused. Run `ssh root@server.tailnet-name.ts.net` once to check and record its key.

## Commands

| Command | What it does |
|---|---|
| `fl machine add <name> --host H --user U [--port --identity --mac --wake-via --wake-broadcast --disabled]` | Add a remote machine (SSH) |
| `fl machine add <name> --local` | Add this host: its jobs run directly, without SSH |
| `fl machine rm <name>` / `ls` / `enable` / `disable` | Manage machines (`ls --json`) |
| `fl job add <machine> <name> --check C --run R [--after a,b] [--mode auto\|manual] [--secret REF] [--timeout S] [--description D]` | Add a job |
| `fl job rm <machine> <name>` / `fl job ls <machine>` | Manage jobs (`ls` shows run order; `--json`) |
| `fl status [machine] [--json]` | Evaluate checks. Default: every enabled machine. Read-only. |
| `fl run <machine> [--dry-run] [--only J] [--force J] [--yes] [--json]` | Run failing jobs in DAG order |
| `fl watch [--once] [--log-level L] [--print-unit]` | Polling daemon |
| `fl wake <machine> [--timeout S] [--no-run] [--yes]` | Wake-on-LAN, wait for SSH, then `fl run` |
| `fl logs <machine> [job] [-n N] [-v] [--json]` | Run history |
| `fl config validate` / `fl config path` | Check the config file |

### `fl run` semantics

1. Connect, read `/proc/sys/kernel/random/boot_id` and uptime.
2. Walk jobs in dependency order. For each:
   - If a dependency isn't satisfied, the job is **skipped**.
   - Otherwise run its `check`. If it passes, the job is **ok** and nothing runs.
   - Otherwise run `run` (with the secret on stdin, if any), then run `check` again. Only a passing re-check makes it **ran**; anything else is **failed**. A `run` that exits non-zero but leaves the check passing counts as ran.
3. **Manual** jobs ask first (interactive terminal), run with `--yes`, or stay **pending**.

Options:
- `--only J` (repeatable) runs only those jobs. Their dependencies are checked, never run.
- `--force J` runs J even if its check passes.
- `--dry-run` changes nothing.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | ready: every job's check passes |
| 1 | a job failed during `fl run` |
| 2 | usage error or invalid config |
| 3 | partial: some jobs satisfied |
| 4 | pending: no job satisfied |
| 5 | offline: unreachable (or connection lost) |

With several machines, the worst wins: offline > failed > pending > partial > ready. So `fl status && echo all good` works in scripts.

## Configuration

`~/.config/firstlight/config.yaml`. Override it with `--config PATH` or `FIRSTLIGHT_CONFIG`. The CLI edits this file in place and preserves your comments, ordering and quoting. You can also edit it by hand: the daemon reloads it when it changes. Every write is validated first; an invalid file is never saved.

```yaml
settings:                 # all optional; defaults shown
  poll_interval: 60       # seconds between daemon polls (per-machine override below)
  connect_timeout: 10     # SSH TCP connect timeout; login timeout is twice this
  check_timeout: 30       # per check command
  job_timeout: 300        # per run command, unless the job sets `timeout`
  history_days: 90        # run history retention
  max_backoff: 3600       # cap for retrying a failing auto job
  remind_after: null      # seconds between repeated "manual job pending" notifications

notifiers:
  - type: ntfy
    url: https://ntfy.sh              # default; self-hosted works too
    topic: homelab-firstlight
    token: "env:NTFY_TOKEN"           # optional; literal or cmd:/env: reference
    priority: 4                       # optional; default depends on the event
    tags: [homelab]                   # optional, added to the event's own tag
    events: [new_boot, manual_pending, job_failed, ready]   # default: all
  - type: webhook
    name: home-assistant              # optional; default "<type>-<index>"
    url: https://ha.lan/api/webhook/firstlight
    method: POST                      # or PUT
    headers:
      Authorization: "cmd:op read op://homelab/ha-webhook/header"
    events: [job_failed, manual_pending]

machines:
  server:
    host: server.tailnet-name.ts.net
    user: root
    port: 22                          # optional (else ~/.ssh/config / 22)
    identity: ~/.ssh/id_ed25519       # optional (else agent / ~/.ssh/config)
    mac: "aa:bb:cc:dd:ee:ff"          # optional, for Wake-on-LAN
    wake_via: router                  # optional: send WoL from this machine over SSH
    wake_broadcast: 192.168.1.255     # optional, default 255.255.255.255
    enabled: true                     # disabled machines are ignored by status/watch
    poll_interval: 30                 # optional override
    shell: sh                         # shell that runs check/run commands
    jobs:
      - name: unlock-secure
        description: Load the ZFS key for tank/secure
        check: '[ "$(zfs get -H -o value keystatus tank/secure)" = available ]'
        run: zfs load-key tank/secure
        secret: "cmd:op read op://homelab/tank-secure/password"
        mode: manual                  # auto (default) | manual
        timeout: 60
      - name: mount-secure
        after: [unlock-secure]
        check: '[ "$(zfs get -H -o value mounted tank/secure)" = yes ]'
        run: zfs mount tank/secure
```

Validation catches:
- unknown keys (typos)
- duplicate machine or job names
- `after` pointing at a job that doesn't exist, or at the job itself
- dependency cycles (the cycle is printed)
- malformed MACs, ports, broadcast addresses and secret references
- `mode: auto` combined with `secret: prompt`

Job and machine names use letters, digits, `.`, `_` and `-`.

Commands run as `sh -c '<your command>'` on the target, whatever the user's login shell is. Your command is only ever a single quoted argument. Remote commands get a `timeout(1)` wrapper when the target has one, plus a client-side timeout.

### The controller's own jobs (`local: true`)

The controller can have jobs too: `fl machine add controller --local`. A local machine has no `host`, `user`, `port`, `identity` or `mac`. Its jobs run as the user running `fl`, via `sh -c`, with the same timeouts, secret-on-stdin delivery, redaction, boot detection and history as remote ones.

```yaml
machines:
  controller:
    local: true
    jobs:
      - name: media-stack
        check: docker compose -f ~/stacks/media/compose.yaml ps --status running -q | grep -q .
        run: docker compose -f ~/stacks/media/compose.yaml up -d
```

- **Environment:** local jobs get a clean environment, not the daemon's: `PATH`, `HOME`, `USER`, `LOGNAME`, `SHELL`, `LANG`/`LC_*`, `TZ`, `XDG_RUNTIME_DIR`, `DBUS_SESSION_BUS_ADDRESS`, `DOCKER_HOST`, `DOCKER_CONFIG` and `SSH_AUTH_SOCK`. Tokens the daemon holds for `env:` secrets or notifiers are never visible to jobs.
- **Root:** jobs don't get root automatically. For a job that needs it, either add a narrowly scoped `NOPASSWD` sudoers rule for that exact command and use `sudo -n …` in the job, or add a second, SSH-based machine for `root@localhost`.
- **At boot:** under the systemd user service with lingering, the daemon starts at boot without a login. It sees the new boot_id and runs the controller's auto jobs like any other machine's.

### Secret references

| Reference | Resolved by |
|---|---|
| `cmd:<command>` | Running a local command on the controller and taking its stdout, minus the trailing newline. It is split shell-style but **not** run through a shell. Examples: `cmd:op read op://vault/item/field`, `cmd:bw get password tank`, `cmd:age -d -i /root/.age/key.txt /etc/firstlight/tank.age` |
| `env:<VAR>` | Reading an environment variable of the `fl` process |
| `prompt` / `prompt:<label>` | Asking on the terminal with no echo. Interactive `fl run` only; not allowed for `mode: auto` |

## State and history

SQLite at `~/.local/state/firstlight/state.db` (override the directory with `FIRSTLIGHT_STATE_DIR`). The file is mode `0600` and stores:
- the last seen `boot_id` and uptime per machine
- every boot seen, with when it became ready
- every `fl run` and every daemon run that changed something, with per-job results and the last 4 KiB of output
- which notifications were sent

It is a record, not a source of truth. Deleting it loses history and notification dedupe, nothing else.

## The daemon: `fl watch`

Every `poll_interval` seconds, for each enabled machine:

1. **Probe and run auto jobs.** Read `boot_id`, evaluate checks, and run the failing `mode: auto` jobs whose dependencies are satisfied. This is the same algorithm as `fl run`, without manual jobs.
2. **Notify.** Each kind of notification goes out at most once per boot:

   | Notification | When |
   |---|---|
   | `new_boot` | The boot_id changed, or this is the first time the daemon sees the machine and it booted within the last 10 minutes |
   | `job_failed` | An auto job failed. It is retried with exponential backoff (poll × 2ⁿ, up to `max_backoff`); a reboot resets the backoff. |
   | `manual_pending` | A manual job is unsatisfied and unblocked. You run `fl run <machine>` yourself. Repeated every `remind_after` if set. |
   | `ready` | Every check passes |

   If a notifier fails, the notification is retried on the next poll.
3. **Coexist with `fl run`.** A per-machine lock stops the daemon and `fl run` from working on the same machine at once. The daemon simply skips that poll.

4. **Publish its view.** After every poll the daemon rewrites `~/.local/state/firstlight/status.json` (in `$FIRSTLIGHT_STATE_DIR` if set). The write is atomic and the file is mode `0600`. Status bars, Stream Deck keys and scripts can read it instead of re-running every check over SSH. The file is deleted when the daemon stops, so if it is missing, fall back to `fl status --json`.

`fl watch --once` does a single pass and exits: 0 if everything is ready, 3 otherwise. It works from cron, or for testing. It does not write `status.json`.

#### `status.json`

```json
{
  "version": 1,
  "updated_at": 1765220000.123,
  "pid": 12345,
  "machines": [
    {
      "machine": "server", "state": "partial", "reachable": true, "error": null,
      "boot_id": "0f3c9a2e-…", "uptime_seconds": 9916.2,
      "new_boot": false, "previous_boot_id": "…", "exit_code": 3,
      "polled_at": 1765220000.1, "poll_interval": 60,
      "waiting": ["unlock-secure"],
      "failing": [],
      "jobs": [
        {"name": "unlock-secure", "status": "pending", "satisfied": false, "manual": true,
         "reason": "manual job: use --yes or a terminal",
         "waiting": true, "failing": false, "failures": 0, "retry_at": null},
        {"name": "mount-secure", "status": "skipped", "satisfied": false, "manual": false,
         "reason": "blocked by unlock-secure",
         "waiting": false, "failing": false, "failures": 0, "retry_at": null}
      ]
    }
  ]
}
```

- **`machines`:** every enabled machine that has been polled, in config order. Each entry has the same fields as `fl status --json`, without command output (use `fl logs` for that).
- **Timestamps:** Unix seconds. A machine's entry is as old as its `polled_at`. If that is much older than `poll_interval`, the daemon is stuck on that machine. A poll skipped because `fl run` held the machine leaves the previous entry in place.
- **`waiting`:** manual jobs that are unsatisfied and unblocked. The daemon won't run them; run `fl run <machine>` yourself.
- **`failing`:** auto jobs that failed on this poll, or are still in backoff after a failure this boot. A job in backoff shows `status: skipped`, but `failing: true` with `failures` and `retry_at`.
- **Offline machines:** `reachable: false`, `state: "offline"`, `error`, and no jobs.
- **Job `status` values from the daemon:**
  - `ok`: the check passes
  - `ran`: ran, and the re-check passes
  - `failed`
  - `pending`: manual, waiting
  - `skipped`: blocked by a dependency, or in backoff

  `fl status --json` only evaluates checks, so it reports just `ok`, `unsatisfied` and `skipped`.

### systemd (user service)

```bash
uv tool install .                                   # puts `fl` in ~/.local/bin
mkdir -p ~/.config/systemd/user
fl watch --print-unit > ~/.config/systemd/user/firstlight-watch.service
systemctl --user daemon-reload
systemctl --user enable --now firstlight-watch
loginctl enable-linger "$USER"                      # keep it running without a login session
journalctl --user -u firstlight-watch -f
```

The unit is also in [`contrib/systemd/firstlight-watch.service`](contrib/systemd/firstlight-watch.service). If your SSH key or secrets come from an agent, set `SSH_AUTH_SOCK` in the unit; the template has commented examples. For `env:` secrets, use an `EnvironmentFile` with mode `0600`. For `cmd:` secrets, the command must work non-interactively under the service. `op` needs a service account token (`OP_SERVICE_ACCOUNT_TOKEN`); `age` needs a key file readable by your user.

## Wake-on-LAN: `fl wake`

`fl wake server` does the following:
1. If `server` already answers on SSH, skip the packet.
2. Otherwise send a magic packet to `mac` and poll SSH every 5 s until boot_id is readable (`--timeout`, default 300 s).
3. Run the same bootstrap as `fl run`, recorded with trigger `wake` in `fl logs`.

`--no-run` stops after the machine is up. Exit 5 if it never came up.

A magic packet is a LAN broadcast, so it does not cross routers or Tailscale:
- **Controller on the same LAN:** the packet is broadcast to `wake_broadcast`. The default is `255.255.255.255`; set your subnet's broadcast address (e.g. `192.168.1.255`) if the controller has several interfaces.
- **Controller elsewhere:** set `wake_via: <machine>` to an always-on firstlight machine on the target's LAN. The packet is sent from there over SSH, using `python3`, `wakeonlan` or `etherwake`, whichever the relay has. The MAC and broadcast address are validated and shell-quoted; nothing is interpolated raw.

The target must have WoL enabled in firmware and on the NIC, e.g. `ethtool -s eth0 wol g`, made persistent.

## Security model

**Where secrets live**
- In the config: only *references* (`cmd:…`, `env:…`, `prompt`), never values.
- On the controller, at run time: values are resolved right before the job that needs them and held only in memory. A `Secret` wrapper prints as `***` and refuses to be pickled. Typer's traceback locals are disabled.
- On the wire: the value is written to the **stdin** of the job's SSH channel, followed by a newline and EOF. It never appears in the remote command line (visible in `ps`), in environment variables, or in temp files on the target. Checks never receive secrets.
- In output: everything captured from the target, along with error messages and notification text, passes through a redactor that replaces every secret value seen by the process with `***`. Output is redacted again before it is written to SQLite. SQLite never holds secret values; tests assert this against the raw database file.
- Failing `cmd:` providers report their exit code and last stderr line, never their stdout.

**What SSH protects:** host keys are verified strictly, with no trust-on-first-use, so a spoofed host can't harvest secrets. Auth uses your keys or agent; passwords are never used.

**Auto vs manual unlock: the threat model**
- `mode: manual` with `secret: prompt` (or `cmd:` with a password manager that needs you): the key is only released when a human runs `fl run`. Someone who steals the target's disks, or the whole target, gets ciphertext. Someone who compromises the target while it is running can read the key as it arrives. That is unavoidable once a dataset is unlocked. This is the safest setup and the reason manual mode exists.
- `mode: auto` with `cmd:` or `env:`: the controller can unlock unattended, so encrypted data comes back after a power cut without you. The trade-off is that **anyone who controls the controller can unlock the target**. That includes its user account, its secret store, and anything that can run `fl` or read the `EnvironmentFile`. The controller has become the key. A stolen target alone is still safe, but a target that boots on the same network as a working controller unlocks itself. Prefer a separate controller, keep the controller's own disk encrypted, and scope the password-manager token to just these items.
- Anyone who can edit `config.yaml` can change what runs as root on your targets, and where secrets are sent. Keep it owned by you and not world-writable. A config file created by the CLI gets mode `0600`; an existing file keeps its mode.

## Claude Code skill

[`contrib/claude-skill/firstlight-jobs/SKILL.md`](contrib/claude-skill/firstlight-jobs/SKILL.md) teaches Claude agents how to add, test and remove jobs with `fl`: idempotent checks, auto vs manual, secret references, and local vs remote machines. Install it for every project with:

```bash
mkdir -p ~/.claude/skills/firstlight-jobs
cp contrib/claude-skill/firstlight-jobs/SKILL.md ~/.claude/skills/firstlight-jobs/
```

The copy in `contrib/` uses generic names (`server`, the controller). If your agents should know your machines, users or secret locations, add them to your installed copy.

## Development

```bash
uv sync
uv run pytest                                # unit tests (SSH is faked)
FL_INTEGRATION=1 uv run pytest -m integration   # real sshd in a docker container
uv run ruff check . && uv run ruff format --check .
```

The integration tests build `tests/integration/Dockerfile`, an Alpine sshd. They cover:
- secret delivery over stdin
- redaction
- remote timeouts
- strict host-key checking
- a daemon cycle over real SSH

Use `FL_DOCKER=podman` for podman.

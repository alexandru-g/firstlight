# firstlight

`fl` tracks and runs post-boot tasks on homelab machines over SSH. When `lab` reboots, firstlight notices and runs its jobs in dependency order: unlock the encrypted ZFS dataset, mount it, start containers. Nothing is installed on the targets.

Each job is idempotent. A job's `check` command decides whether it is already satisfied, and live checks are the only source of truth.

> Work in progress. Full documentation (config reference, security model, systemd) lands with later milestones.

## Quick start

```bash
uv tool install .            # installs the `fl` command
fl machine add lab --host lab.tailnet-name.ts.net --user root --mac aa:bb:cc:dd:ee:ff
fl job add lab unlock-secure --mode manual \
  --check '[ "$(zfs get -H -o value keystatus tank/secure)" = available ]' \
  --run 'zfs load-key tank/secure' \
  --secret 'cmd:op read op://homelab/tank-secure/password'
fl job add lab mount-secure --after unlock-secure \
  --check '[ "$(zfs get -H -o value mounted tank/secure)" = yes ]' \
  --run 'zfs mount tank/secure'
fl job ls lab
fl config validate
```

The config lives at `~/.config/firstlight/config.yaml`. Override it with `--config` or `FIRSTLIGHT_CONFIG`. You can also edit the file by hand: comments are preserved when the CLI rewrites it.

## Development

```bash
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

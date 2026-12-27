# Suwayomi deployment guide

Follow the [shared operating standards](../standards.md) and
[deployment runbook](../../RUNBOOK.md). Select site values and the Suwayomi release
channel in a local profile; this guide adds media and helper-specific choices.

## Decisions and consequences

- Use a dedicated VM so media storage and download activity do not affect
  unrelated services. An optional preview channel can then follow its own
  update and recovery policy.
- Keep the application private behind the same Tailscale, DNS-only Cloudflare,
  and Caddy pattern as other web services.
- Treat large media separately from configuration and database state. Media
  that can be downloaded again may use a different backup policy from the
  metadata needed to reconstruct the service.
- Choose the stable channel by default. Select preview only as an explicit
  profile exception, with health checks and retained previous images because
  preview updates have a higher regression risk.

## Profile characteristics

- Dedicated VM sized for the library and expected download activity.
- Use the shared [VM access procedure](../../RUNBOOK.md#5-configure-vm-access).
- Docker Compose application directory standardized as `/opt/suwayomi`.
- Suwayomi and optional request-helper containers.
- A large data disk or documented external mount when the library exceeds the
  practical size of the root disk.
- Bind Suwayomi to loopback.
- Caddy provides private HTTPS through a DNS-only hostname resolving to the
  Tailscale address.

## Update policy

Use the [shared guarded updater](../../RUNBOOK.md#8-configure-automatic-application-updates).
Set the Suwayomi channel explicitly and select compatible request-helper
channels. A preview-channel choice needs the profile's corresponding acceptance
and recovery policy.

## Persistent state

Document the database, configuration, downloads, library, and cache locations
separately. Back up irreplaceable configuration and database state. Large media
may use a different retention or replication policy based on whether it can be
downloaded again.

## Download watchdog

Check the downloader separately from container health. The web interface can
still answer requests while the queue makes no progress. A failed chapter
can also leave a stopped queue with no work eligible to run. Check the
individual chapter errors before retrying a source.

Use a five-minute timer and require at least 15 minutes without progress
before attempting recovery. Keep the queue snapshot on the application data
mount. Restrict access to root because the chapter IDs reveal reading history.
Coordinate recovery with the guarded updater so the two jobs cannot restart
the application at the same time.

### Installation and checks

Use this example only for a single-user server with a trusted local GraphQL
endpoint, a Docker container named `suwayomi` and a dedicated data mount.
Install Python 3 and util-linux. Copy the following files to the guest as
root, dropping the `.example` suffix from the units.

| Repository file | Destination |
| --- | --- |
| [Watchdog](../../scripts/suwayomi-queue-watchdog.py) | `/usr/local/sbin/suwayomi-queue-watchdog` (0755) |
| [Service](../../examples/suwayomi-queue-watchdog.service.example) | `/etc/systemd/system/suwayomi-queue-watchdog.service` |
| [Timer](../../examples/suwayomi-queue-watchdog.timer.example) | `/etc/systemd/system/suwayomi-queue-watchdog.timer` |

Verify the expected data filesystem UUID against the deployment record.
Create `/etc/default/suwayomi-queue-watchdog` as root with mode 0600.
Use exactly two unquoted lines, replacing both placeholders.

```text
MOUNT=<absolute-data-mount>
UUID=<filesystem-uuid>
```

The script reads the local GraphQL endpoint on port 4567 and takes
`/run/lock/suwayomi-update.lock`. Match those settings to the installation.
Run the offline tests from the repository with a disk-backed temporary
directory using `python3 -B -m unittest discover -s scripts -p 'test_suwayomi*.py'`.
Inspect the
service journal and compare the result with the web queue before enabling
the timer.

```sh
sudo systemctl daemon-reload
sudo systemctl start suwayomi-queue-watchdog.service
sudo journalctl -u suwayomi-queue-watchdog.service -n 10 --no-pager
sudo systemctl enable --now suwayomi-queue-watchdog.timer
systemctl list-timers suwayomi-queue-watchdog.timer
```

### Stopped queues and maintenance

The same stopped state can mean a user pause or a stalled queue. Leave
intentional pauses alone. If the queue contains runnable chapters and Resume
has failed, explicitly authorize recovery for that queue on the guest.

```sh
sudo /usr/local/sbin/suwayomi-queue-watchdog --arm-stopped
```

Arming starts a fresh 15-minute observation. A change in the observed queue
or downloader status invalidates the arm. For an unchanged active or armed
queue, the watchdog snapshots runnable IDs under `watchdog/` on the data
mount, requests Resume and checks again after 30 seconds. If unchanged, it
restarts only the application container. Expect a brief web interruption.
It attempts one restart per unchanged queue and at most one per hour.

If recovery fails, check the service journal. The next check retries a
pending restore before monitoring new work. Keep `pending.json` until the
API confirms the chapters are back in the queue or downloaded. If a paused
queue prevents restoration, review the queue before resuming. A snapshot
contains chapter IDs, not archives or a database backup.

For maintenance or rollback, run
`sudo systemctl disable --now suwayomi-queue-watchdog.timer` and wait for
the service to finish. Preserve any recovery snapshot until all unfinished
chapters have been accounted for.

## Acceptance checks

Complete the [shared checks](../../RUNBOOK.md#10-validate-the-deployment), then verify:

- The web interface loads through private HTTPS.
- Existing library metadata and configuration remain after recreation.
- Download and request-helper integrations work.
- The update job pulls and recreates containers only when needed.
- A VM reboot restores the stack without exposing the application port on an
  unintended interface.

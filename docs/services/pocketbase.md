# PocketBase

Use this design for a private PocketBase instance shared by applications with
one operator and one backup boundary. Use separate instances when applications
need separate privileged administrators, data retention, or recovery controls.

PocketBase includes its own SQLite database and serves its API and admin UI
from one process. Upstream describes PocketBase as pre-1.0 and cautions that
production-critical use requires manual changelog and migration review. Pin the
binary version and checksum, and rehearse each update and restore before using
it for important data. See the [PocketBase documentation](https://pocketbase.io/docs/)
and [production guidance](https://pocketbase.io/docs/going-to-production/).

## Container and storage

- Build a local image from the pinned PocketBase binary. Upstream does not
  publish an official Docker image; avoid pulling an unverified community image.
- Run as an unprivileged UID with a read-only container root, dropped Linux
  capabilities, `no-new-privileges`, and a small writable temporary filesystem.
- Keep the Compose project under the service's operator-managed directory. Put
  `pb_data` on persistent storage and mount it read/write at `/pb/pb_data`.
  This directory includes the SQLite database, uploaded files, and settings.
- Keep JavaScript hooks and migrations on persistent storage too, mounted
  read-only at `/pb/pb_hooks` and `/pb/pb_migrations`. Deploy reviewed changes
  through the service's versioned bundle.
- Make the Docker service and Compose startup depend on the persistent mount.
  Fail startup when the expected filesystem is absent so Docker cannot create
  an empty replacement directory on the root disk.
- Check `GET /api/health` after deployment and every update. PocketBase documents
  this endpoint in its [API health reference](https://pocketbase.io/docs/api-health/).

## Network and administration

Publish the application's HTTP port on loopback only. Use
[Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve) to
provide HTTPS to authorized tailnet devices. Serve is tailnet-only; keep Funnel,
router forwarding, public ingress, and custom public DNS disabled unless a
separate profile explicitly approves them. Check tailnet access policy as well
as the listener and Serve status.

For an additional private custom hostname, use the
[delegated DNS-01 procedure](../../RUNBOOK.md#delegated-dns-01). Keep the
existing Serve URL working. If Serve owns tailnet TCP 443, plan a single
TLS entrypoint for both names before cutover. Test both names with normal
certificate verification and an existing sync client. Verify the same
workspace is readable after an unattended reboot with the validator offline.
Keep the backend on loopback and check that neither name enables Funnel.

PocketBase's admin UI is at `/_/`. Keep it on the same private route, never
expose it publicly, and reserve superuser accounts for instance operators.
PocketBase's first run creates an installer link for the first superuser, so
finish protected bootstrap before configuring the Serve route. The application
must not start when its database lacks the required superuser.

## Isolate applications on a shared instance

For applications that need user or tenant isolation, give each one its own
auth collection and API namespace, such as `<app>_users` and `/api/<app>/...`.
Require authentication from that exact collection on every application route.
Keep public registration and direct list/view/create/update/delete access to
application records disabled; let server-side hooks apply validated operations.

### Opt-in anonymous shared workspace

A personal sync service may explicitly choose anonymous extension endpoints when
all authorized clients are meant to share one workspace. This is an opt-in
exception to per-application authentication. Keep the route behind private
network access and limit access with the tailnet policy.

Treat every authorized tailnet device as a client that can read and change all
application state exposed by the extension, including any workspace ID it can
name. Anonymous access provides no per-user
identity, attribution, or data isolation. Do not use this pattern for sensitive
data or for users who need separate workspaces or privileges. Keep PocketBase
admin and raw collection APIs restricted to superusers, and keep public routes
narrow, validated, and limited to the shared-workspace operations.

For authenticated applications, derive record ownership from the authenticated
record ID. Scope every query and
write by both owner and application workspace, and use unique indexes for
client-supplied event or request IDs. Do not accept an owner ID from the client
as authority. Test that an app token cannot read another app's collections or
call an endpoint that requires a different auth collection. For an anonymous
shared service, use one server-side owner and treat all exposed workspaces as a
single shared data domain.

PocketBase API rules are collection access controls and record filters, and
`null` rules are superuser-only. Authorized superusers bypass those rules, so a
superuser token is not an app credential and cannot provide app-to-app
isolation. Keep it out of clients and automation. If applications need
independent operator access, separate instances are the stronger boundary. See
[API rules and filters](https://pocketbase.io/docs/api-rules-and-filters/) and
[authentication](https://pocketbase.io/docs/authentication/).

## Protected first-run bootstrap

Retrieve credentials only from the exact approved credential items. Verify the
item identity, collection, and intended service URL before use. Build the
initial-account JSON in memory, send it through standard input to a file on a
RAM-backed `/run` filesystem, set owner UID 10001 and mode 0600, and mount it
read-only into a one-off migration container. Do not put passwords in command
arguments, Compose environment, an image, or logs. Remove the temporary file
immediately after migration, then start the server only after account creation
succeeds.

Review the whole bootstrap path before first use: `/tmp` may be disk-backed,
and the file owner and mode must match the container's access needs. Use a
RAM-backed `/run` file owned by UID 10001 with mode 0600 and a read-only
container mount; remove it after migration. Do not put credentials in command
arguments, persistent files, container environment, or logs. Keep the app
listener on loopback and do not configure Serve until the first superuser exists
and
the selected application access model has been configured and tested.

## Backups, updates, and acceptance

Back up `pb_data` before changing PocketBase versions or applying migrations.
Use PocketBase's backup feature or stop the service before copying the database
and uploaded files; store backups on separate protected storage and test a
restore. Preserve the matching hooks, migrations, and image version needed to
restore the data. Keep application updates manual until a backup and restore
path has passed. Apply operating-system security updates separately.

Acceptance checks should verify that:

- the Compose configuration uses the expected persistent mounts, UID, loopback
  port, and read-only extensions;
- the first-run installer is no longer offered and the admin UI remains
  private;
- authenticated services accept credentials only through their own auth
  collection and deny cross-collection requests; an explicitly approved
  anonymous shared-workspace route works without credentials while raw
  collection and superuser APIs remain restricted;
- an empty disposable workspace read returns its empty state without creating
  records, and direct raw collection access remains blocked;
- the health endpoint and verified HTTPS Serve URL work from an authorized
  tailnet device, with no public listener or Funnel route; and
- a guest reboot returns the data mount, container, health check, and Serve
  route without losing the persisted database.

## References

- [PocketBase documentation](https://pocketbase.io/docs/)
- [Going to production](https://pocketbase.io/docs/going-to-production/)
- [API rules and filters](https://pocketbase.io/docs/api-rules-and-filters/)
- [Authentication](https://pocketbase.io/docs/authentication/)
- [API health](https://pocketbase.io/docs/api-health/)
- [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve)
- [Tailscale Funnel](https://tailscale.com/docs/features/tailscale-funnel)

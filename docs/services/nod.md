# Nod

Deploy Nod's headless Linux server as a dedicated VM when a single owner needs
an always-on personal assistant. Follow the [shared standards](../standards.md)
and the [VM runbook](../../RUNBOOK.md) for the guest, access, and lifecycle.

Use the [upstream server guide](https://nod.n8n.io/docs/deploy/self-host/) to
select a verified server bundle or a pinned source revision. Start sizing at
two vCPUs, 8 GiB RAM, and 50 GB disk, and allow extra build space for a source
installation. The server runs PostgreSQL and separate workspace and browser
containers. Use the upstream workspace egress policy by default. Keep its
Docker control proxy and database on internal container networks.

Bind the web service to loopback. Use the runbook's private DNS and HTTPS
procedure with a reverse proxy that preserves the original Host header and
supports WebSockets and streaming responses. Set `NOD_PUBLIC_URL` to the exact
HTTPS origin. Keep the server access token in a protected secret store. It
grants the owner access to the assistant and connected accounts.

Select the release channel and update policy explicitly. For a pinned source
deployment, build the selected revision as a unit, preserve the Compose
project and named volumes, and exercise the guarded update entrypoint. Nod runs
database migrations on startup. Follow the
[upstream server operations guide](https://nod.n8n.io/docs/deploy/server-operations/)
before upgrading. Restoring saved credentials requires the original Vault key
alongside the database and application volumes.

For a scheduled updater, keep the installed release active until the candidate
build passes. Document when a failed run is retried and which manual command
uses the same guarded build and health checks. A persistent calendar timer
catches up on missed activations. Configure immediate retries separately when
the intended policy calls for them.

Verify token authentication, model onboarding if configured, PostgreSQL and
browser readiness, the workspace firewall, and private HTTPS. Before connecting
accounts, verify a harmless workspace task and verify that protected ports
remain private. Confirm persistence through a reboot and, for LUKS profiles,
through the locked and unlocked boot states.

## Optional outbound access to Tailscale peers

One reason to enable this policy is to use the Nod agent as a homelab control
center. The agent can manage multiple devices directly from its workspace
without a new workspace firewall rule for each peer. Tailscale policy governs
which peers and ports it can reach.
If the workspace can SSH to its own Nod host and the remote account has
reboot permission, the agent can also reboot that host for maintenance.
This interrupts the agent itself. Check the host's boot and unlock procedure
beforehand so you know whether the workspace returns automatically or needs
an operator to unlock storage.

When the workspace needs to reach tailnet services, first test the same peer
IP and TCP port from the Docker host and from inside the Nod workspace. If
the host connects but the workspace times out, inspect the outbound rules in
the `workspace-network` namespace for a private-address deny. Testing by IP
first distinguishes a routing or firewall problem from a DNS problem.

To allow tailnet-wide outbound access, use a persistent Compose override for
`workspace-network`. Have its firewall setup insert an outbound allow for
Tailscale peer addresses before the matching deny. Cover the IPv4 peer range
(`100.64.0.0/10`) and, where the host and workspace bridge route tailnet IPv6,
the IPv6 peer prefix (`fd7a:115c:a1e0::/48`). Keep the other outbound rules,
inbound and forwarding policies, and the browser network policy in place.
With a masqueraded bridge, Tailscale evaluates connections using the Docker
host's tailnet identity. Its tailnet grants or ACLs still govern which
services the workspace can reach.

Save the previous configuration before applying the override. Recreate the
workspace network service and workspace with their existing volumes. Repeat
the peer test from the Nod agent's shell and check a service that tailnet
policy denies. If agents use MagicDNS, repeat the allowed test by name.
For rollback, restore the previous configuration, recreate the same two
services, and verify that the original workspace restriction is back.

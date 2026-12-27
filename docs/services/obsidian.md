# Obsidian editor and MCPVault

Use the [shared standards](../standards.md) and [VM runbook](../../RUNBOOK.md)
to provision a dedicated Debian guest. Start with two vCPUs and 4 GiB RAM for
the editor and MCP. Keep the vault on a separate persistent ext4 volume and
size it for attachments as well as Markdown. Use
[guest LUKS encryption](../../RUNBOOK.md#6-configure-optional-guest-luks-encryption)
for a vault containing personal notes. Decide the storage and recovery policies
before creating the VM and verify encryption before importing the vault.

## Editor and vault access

Install the stable [Obsidian Debian package](https://obsidian.md/help/install)
from the official download page. Run it as an unprivileged user in a graphical
session. For on-demand remote access, enable OpenSSH X11 forwarding with xauth,
keep the X11 proxy loopback-only, and connect over Tailscale from a workstation
with an X server. Obsidian does not need to run for MCP to serve vault files.

Install a pinned [MCPVault release](https://github.com/bitbonsai/mcpvault/releases)
using a supported Node.js runtime. Launch its stdio process over verified
OpenSSH on demand. Use a dedicated service identity with filesystem access only
to the shared vault and start MCPVault with `--read-only`. Keep the vault owner
separate so the editor can edit notes normally. MCPVault's exclusion options
filter search and listing results, so use a dedicated vault and file permissions
to restrict direct reads. Require the data mount before launching MCPVault.

MagicDNS supplies the private host name. Stdio and X11 forwarding both use the
existing SSH connection, so this design requires no web listener or certificate.
Keep SSH restricted to the tailnet after bootstrap. If an API client needs
off-tailnet access, use a separately configured
[Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels).

## Browser desktop

For a single-user browser desktop, run a persistent graphical session on the
editor VM and start Obsidian as the vault owner. A web VNC server such as
[KasmVNC](https://www.kasmweb.com/kasmvnc) can present that session in a
browser. Keep the editor profile and desktop credentials outside the synced
vault on encrypted storage. Require the verified data mount before starting
the session. Open the existing vault and leave the session running across
browser disconnects. When the launcher specifies an Electron user-data
directory, verify that its vault registry names the intended vault. Restart
the desktop service and open a fresh browser session. Check the vault name
and an existing folder in the editor before testing writes.

Use a dedicated desktop login and authenticate both the page and its WebSocket
connection. Bind the local desktop server to loopback. A tailnet HTTPS proxy
can publish it under the chosen private hostname. Verify upstream TLS when
proxying to a remote desktop server. Keep the raw display ports private.

Test from the browser with a uniquely named disposable note. Type into the
editor, disconnect, reconnect, and confirm the same note and edit remain.
If the vault is synced, verify the edit through another client. Remove the
test note and confirm its deletion syncs.

## Private HTTP MCP and journal capture

For Streamable HTTP clients, use [Supergateway](https://github.com/supercorp-ai/supergateway)
to expose the pinned MCPVault CLI over HTTP on loopback. Set the installed
executable paths, data UUID, and vault owner in the
[example unit](../../examples/obsidian-http-mcp.service.example). Keep the bearer
credential on encrypted storage and provide it through systemd credentials.
Tailscale Serve can terminate HTTPS on the guest's MagicDNS name. Verify the
proxy is tailnet-only and rejects anonymous MCP requests. Enter the private URL
and bearer credential through each client's protected settings.

For journal staging, run the bridge as the vault owner in the systemd sandbox
with `journals/staging` as the writable path. MCPVault can read the vault and
the sandbox enforces the write boundary. Use the unlock procedure to start the
service after the exact encrypted filesystem is mounted.

With operator authorization for vault-wide writes, override `ReadWritePaths`
in a systemd drop-in. Clear the existing setting with `ReadWritePaths=` and set
`ReadWritePaths=/srv/obsidian/vault`. Every client that authenticates to that
endpoint receives MCPVault's write, move, and delete tools for the vault.

Use MCPVault's `write_note` and `patch_note` for note content, `move_note` for
renames, and `delete_note` with the exact path confirmation for deletions.
For timestamped journal capture, have the client supply a unique filename
under `journals/staging` with a UTC `YYYYMMDD-HHMMSS` prefix when calling
`write_note`. Set `overwrite` to `false` for a rename.

For Nod, use a release that supports owner-entered private MCP addresses. Add
the endpoint through **Apps → Connect MCP**. Verify tool discovery, then save
a synthetic entry and confirm it appears in the vault and Seafile library.
[Nod private MCP setup](https://nod.n8n.io/docs/connect/mcp-api-cli/)

## Private Markdown reader

For browser access without a desktop session, put a loopback-only Caddy
instance behind a dedicated Tailscale Serve HTTPS port. Preserve existing
MCP and desktop routes. Disable the default Caddy site before installing or
starting the service. Match the exact operator login supplied by
[Serve identity headers](https://tailscale.com/kb/1312/serve#identity-headers).
Reject missing and unexpected identities. Local processes can forge headers
on loopback, so use this arrangement only on a trusted guest.

Use the [reader templates](../../examples/obsidian-reader/) with Debian's
`caddy` and `python3-markdown-it` packages. Install `renderer.py` as
`/usr/local/libexec/obsidian-reader.py` owned by root. Create the non-login
`obsidian-reader` user and check that the supplementary group in the unit
can read notes. Substitute the data filesystem UUID and operator login in
the templates. Install the service and path units without the example suffix,
reload systemd and enable the path unit with `--now`. Check the mount guard
and socket permissions. Validate the Caddyfile with `caddy validate --adapter
caddyfile --config <path>` and run Caddy as its own user under systemd.
Test identity rejection locally before forwarding any traffic. For example,
use `tailscale serve --bg --https=8445 http://127.0.0.1:8185` if both ports
are free. Undo that route with `tailscale serve --https=8445 off`.

### Sharing the desktop hostname

To keep the desktop at the site root, redirect the bare reader prefix to
its trailing-slash form and use a separate `handle_path` for the reader.
Generate relative index links so a click stays under that prefix. Keep the
existing desktop proxy in the fallback handler. Strip cookies, authorization
and supplied identity headers before sending reader requests upstream.

When a second machine proxies to Serve, Serve identifies that machine.
Authenticate the original client at the first proxy as well. For a direct
tailnet connection, overwrite the address sent to a loopback authorization
helper with the socket peer address. Look up that address with Tailscale
WhoIs, require an untagged device with the exact address and authorized user
ID, and deny access on lookup failure. Verify the backend certificate against
its Tailscale name even when dialing a fixed peer address. Test a denial with
forged forwarding headers and follow a note link from the index in a browser.

### Reader checks

Give only the renderer read access to the mounted vault. Use a separate
unprivileged identity and a read-only filesystem view. Start it after unlock
and stop it when the mount disappears. Render on each request. Apply the
same exclusions to the index and direct requests, reject symlinks at every
path component, and disable raw HTML and external resources. Keep credentials
outside the vault because arbitrary prose can contain secrets that filename
filters cannot recognize.

From the intended client, open a representative note and inspect its HTML.
Edit a disposable note and reload it without restarting anything. Check that
writes, hidden paths, credential files and escaping links fail. Verify the
listener scope and existing routes, then repeat after restart and unlock.

## Git-backed vaults

Select the exact origin and branch before importing an existing vault. Review
tracked plugin settings for secrets and device-specific sync configuration.
Keep any discarded configuration out of the active checkout and the backup
library. Use a sparse checkout if those paths must remain tracked upstream.

Keep Git metadata, its credentials, and the editor and Seafile client state
on the encrypted volume, outside the directory synchronized by Seafile.
For a GitHub-hosted vault, use a repository-scoped deploy key and verify the
[published SSH host key](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints).
Enable write access when the VM needs to push. Verify fetch and a dry-run push
before an operator makes the first commit. Keep Git operations operator-driven
when the same working folder also syncs through Seafile.

## Vault recovery with Seafile

Install the [Seafile CLI sync client](https://help.seafile.com/syncing_client/linux-cli/)
and pair the vault directory with a dedicated library on a verified HTTPS server.
Run the client as the vault owner and require the data volume to be mounted
before sync starts. For a vault with remote unlock, start sync from the unlock
procedure. Keep Seafile's client state and credentials outside the vault
directory. Use one sync client per vault directory.

Use [Seafile library history](https://help.seafile.com/file_folder_managing/library_history_and_snapshots/)
for recovery. Select a retention period that covers the expected time to detect
an accidental edit or deletion. Verify upload and recovery of a synthetic note
from a prior version into a separate directory. To recover from VM loss,
provision the guest and pair an empty vault directory with the existing library.
The library protects the vault contents. Apply OS, application, and access
settings from the deployment profile and runbook when rebuilding the guest.

## Acceptance and maintenance

- Verify strict key-only SSH over Tailscale from the intended client. Confirm
  listener and firewall scope, then open Obsidian as the vault owner.
- From that same client, initialize MCP over SSH, list tools, search and read a
  synthetic note, and confirm mutating tools are absent. Check that the service
  identity cannot modify the vault.
- If HTTP MCP is enabled, verify anonymous requests are rejected, then create,
  edit, rename, and delete a synthetic staging note from an authenticated
  tailnet client. For staging-only access, check that writes outside staging
  are rejected. For vault-wide access, test a synthetic note outside staging
  and verify that paths outside the vault remain inaccessible. Confirm the
  changes sync to Seafile.
- Reboot the guest. For an encrypted vault, verify SSH is available while the
  data disk is still locked, then unlock and verify the mount. Repeat the MCP
  checks against the same note with the editor closed.
- Enable automatic Debian security updates. For pinned native application
  releases, stage the candidate, verify its source, and repeat the relevant
  editor and MCP checks after updating. Keep a known-good release available for
  rollback and record the update policy in the service profile.

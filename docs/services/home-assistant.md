# Home Assistant Container

Use the [shared standards](../standards.md) for the Debian VM and encrypted
runtime. Start a migration on the source Core release so that database
upgrades and infrastructure changes can be tested separately.

Inventory Supervisor apps and their consumers before moving an HAOS
installation. Core configuration alone does not recreate an MQTT broker,
its authentication policy, or a VPN connection. For each app, identify its
replacement, storage and client authentication method. Record required LAN
discovery protocols and any hardware passthrough in the service profile.

When Core is the only MQTT client and uses host networking, publish the
broker on host loopback and keep the broker hostname resolvable from Core.
Verify a connection from inside Core with its existing credentials and
compare the retained message count. When other devices use MQTT directly,
preserve the listeners, names, and authentication those devices depend on.

Mount durable Core state at `/config`. Include hidden registries, custom
components, and recorder history. For SQLite, stop the writer cleanly before
the final copy and preserve accompanying database files together. Start an
isolated test instance with outbound device and cloud access blocked so
automations cannot operate equipment twice.

For local Bluetooth, run BlueZ on the guest, expose its D-Bus socket to Core,
and grant the container capabilities required by the integration. Transfer the
radio to the replacement only after the previous instance is quiesced.
Check that the guest kernel includes the USB host controller and Bluetooth
drivers for the adapter. Some cloud kernels omit them. Install the full
Debian kernel and the adapter firmware when needed, then verify the
Bluetooth controller in the guest and in Core after reboot.
[Bluetooth configuration](https://www.home-assistant.io/integrations/bluetooth/)

Verify an existing client session, recent and pre-cutover history, broker
authentication, current sensor readings, discovery, and any required apps.
Select a low-impact device or observation when testing automations.

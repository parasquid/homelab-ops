# Calibre

Provision the VM and encrypted runtime using the [shared standards](../standards.md).
Inventory all library roots, the metadata database in each, and the complete
application profile. Keep plugins, preferences, and library files together.
Check for media on external mounts before sizing the application disk.

For the LinuxServer image, persist `/config` and match the source image,
user/group ownership and library mount paths for the first start. Stop writers
for the final sync. Put the desktop behind private HTTPS. Identify any separately
used content-server or OPDS endpoints and preserve them through cutover.
[Calibre container reference](https://docs.linuxserver.io/images/docker-calibre/)

Compare source and destination library counts and format files. Open a
representative book in an existing client through its regular hostname and
verify that the desktop selects the expected library. Exercise updates with
a known-good image retained and check the library again after restart.

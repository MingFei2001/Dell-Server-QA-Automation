# Roadmap

[Back to the README](../README.md#documentation)

The one place for the plan, the open items and the ideas. The state of finished work is in [Status](status.md) and the reasons are in [Decisions](decisions.md).

There is no physical server for testing now. Features for which no server is available are written from Dell's documentation and stay marked untested until they run on a real server.

## Milestones

1. Quality of life: logs, more information, appearance.
2. Batch collection from many servers in parallel.
3. Firmware upload and upgrade.
4. One dashboard for more than one vendor, one tab per vendor.

Each milestone is its own release.

## 1. Quality of life

- Run log per server: one log file in the server's evidence folder. Every job appends timestamped lines. The file grows and is linked from the row details as `Run log`. The size is capped (proposed 1 MB, oldest lines dropped).
- Firmware inventory in the row details: component and installed version from `UpdateService/FirmwareInventory`, with a Rescan button. Read-only.
- More fields in the row: server status and a link to the iDRAC web interface.
- Progress bar with a percentage for a collection, if the iDRAC task reports it. Not verified.
- KVM console button, if Redfish allows it. Not verified.
- A warning when Post is collected before Pre.
- Appearance changes as they come up.

## 2. Batch collection

- Server list file: `.csv`, `.xlsx` or `.xml`. Column A is the iDRAC IP address. Column B is the password and is optional: an empty cell means the default login. It adds many servers in one step. Passwords stay in memory only.
- One button starts a stage (Pre, Post or General) on every server in the table. Servers run in parallel up to `MAX_PARALLEL`.
- A server whose light is red or amber is skipped, and the message lists it (the Collect lock).
- Tune `MAX_PARALLEL` and `TSR_TIMEOUT_MIN` with the real number of servers. Five 16G servers on firmware 7.20.60.50 each gave a 1.8 MB zip in about 12 to 13 minutes, four in parallel with no slowdown. Check how many servers fit in the evidence space (about 90 GB, an estimate).

## 3. Firmware upload and upgrade

Scope: one device at a time and one file per device.

1. Firmware check: installed versions against the file.
2. Upload the file to the app (not to the iDRAC).
3. Preview: the file check below, and what would change. Nothing is sent to the iDRAC.
4. Review: installed version and new version, and a confirm by the user.
5. Update: upload to the iDRAC, create the job, restart if needed, wait.
6. Firmware check again.

The Redfish calls are in [Firmware update (planned)](redfish-reference.md#firmware-update-planned).

### File check

Three layers. The third one decides.

1. Name check, in the app. Dell package names carry the component type and the version, for example `BIOS_422T0_WN64_1.4.9.EXE` and `iDRAC-with-Lifecycle-Controller_Firmware_FPTF1_WN64_5.10.10.00_A00.EXE` (examples from Dell's scripts). The app reads both and refuses a name it cannot read. A name is a convention, not a guarantee.
2. Inventory check, in the app. The server must list that component as updatable. The file version must be higher than the installed one. No downgrade in the first version.
3. iDRAC check, during the upload. Dell packages verify their own signature and hash, and compatibility with the system and the device ([Dell Update Packages User's Guide](https://dl.dell.com/topicspdf/dell-update-packages_users-guide_en-us.pdf)). The iDRAC rejects or fails the job for a package that does not fit. The app shows that result in plain words.

Not verified, check on the first real run:

- Whether the five-character package ID in the name can be mapped to server models without the iDRAC. The Dell repository `Catalog.xml` may list the supported systems.
- Whether the file contents carry a model list that the app can read.
- An optional extra: compare the SHA256 of the file with the checksum on Dell's download page.

## 4. More than one vendor

- Split the program first. `main.py` keeps the dashboard. Each vendor gets its own module for the Redfish calls. The split is tested when a physical server is available.
- HPE servers (iLO, Redfish with different endpoints) are the first second vendor, from a separate HPE project. One page with a tab per vendor. Shared parts: device rows, status light, status lines, night mode, documentation pages, file browser. Agree layout, naming and licence with the owner of that project before merging code.
- Cisco UCS (CIMC) could follow if the same logic applies. Needs testing on a UCS server.

## Open for discussion

Each of these needs testing on a real server before a decision.

- Changing BIOS and iDRAC settings from the app. Viability is not confirmed.
- Firmware downgrade.
- Legacy firmware without `DellLCService` (for example 3.21.26.22). The racadm method is documented in [Legacy firmware](redfish-reference.md#legacy-firmware), not tested, and out of scope. Collect manually for now. A firmware update (milestone 3) might bring such a server to a version that can collect. Not tested.

## Operations

- A NAS for backup. The nightly rsync (`ops/rsync-nightly.sh`, not built) stays disabled until one exists. Until then, copy `data/` by hand. VM snapshots are taken by hand or by a Proxmox schedule, and are not a requirement. Owner: Mingfei.
- A fixed address or DHCP reservation for the VM, so the dashboard link stays the same.

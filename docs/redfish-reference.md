# Redfish calls

[Back to the README](../README.md#documentation)

The base path is `/redfish/v1/Managers/iDRAC.Embedded.1/Oem/Dell/DellLCService`.

| Purpose | Call | Note |
|---|---|---|
| Serial number and model | `GET /redfish/v1/Systems/System.Embedded.1` | Fields `SKU` and `Model` |
| iDRAC version and firmware | `GET /redfish/v1/Managers/iDRAC.Embedded.1` | Fields `Model` (for example `16G Monolithic`, which gives the iDRAC version: 12G iDRAC7, 13G iDRAC8, 14G to 16G iDRAC9, 17G iDRAC10) and `FirmwareVersion`. Read-only. |
| Check the action exists | `GET <base>` | Response lists `SupportAssistCollection` |
| EULA status | `POST <base>/Actions/DellLCService.SupportAssistGetEULAStatus` | Before the first export. Accepted when the response field `Interface` is not null (Dell's script). |
| Accept the EULA | `POST <base>/Actions/DellLCService.SupportAssistAcceptEULA` | Only if not accepted |
| Start TSR | `POST <base>/Actions/DellLCService.SupportAssistCollection` | Body: `{"ShareType": "Local", "DataSelectorArrayIn": ["HWData", "TTYLogs"]}`. Returns 202 with the job address in the `Location` header. |
| Poll the job | `GET` the job address | Under `/redfish/v1/Managers/iDRAC.Embedded.1/Oem/Dell/Jobs/`. Finished when the response `Location` header contains `sacollect.zip`. `JobState` `Failed` or `CompletedWithErrors` is a failure. |
| Download the TSR | `GET` the address in that `Location` header | `sacollect.zip` |
| Start Lifecycle log export | `POST <base>/Actions/DellLCService.ExportLCLog` | Body: `{"ShareType": "Local"}`. Returns 201 or 202 with a `Location` header. |
| Download the Lifecycle log | `GET` the address in the `Location` header | `lclog.xml` |

Source: Dell's official scripts `SupportAssistCollectionLocalREDFISH.py` and `ExportLCLogREDFISH.py`. Dell's API guide page for `ExportTechSupportReport` lists only CIFS and NFS shares. The local download route comes from the script.

Firmware compatibility:

| Firmware | Result |
|---|---|
| iDRAC9 16G, 7.10.30.00 | Works. Tested from the dashboard by the owner on 2026-11-25. |
| iDRAC9 16G, 7.20.60.50 | Works. The TSR and the Lifecycle log are saved and the checksums match. |
| iDRAC9 14G, 3.21.26.22 | Not supported. `DellLCService` returns 404 at the path above and at `/redfish/v1/Dell/Managers/iDRAC.Embedded.1/DellLCService`. The app reports `Failed: action not supported`. |

The target is firmware 7.00.00 and above. Other versions are not checked ([Status and open items](status.md)).

## Firmware update (planned)

Status: not built, not tested. From Dell's scripts in the official `iDRAC-Redfish-Scripting` repository: `DeviceFirmwareMultipartUploadREDFISH.py` and `DeviceFirmwareSimpleUpdateREDFISH.py`.

Method by firmware:

| Check on `GET /redfish/v1/UpdateService` | Method |
|---|---|
| `MultipartHttpPushUri` present | MultipartUpload (preferred, iDRAC9 and iDRAC10) |
| Only `HttpPushUri` present | Upload to `HttpPushUri`, then `UpdateService.SimpleUpdate` (iDRAC9 and earlier) |

The version where MultipartUpload first appears on iDRAC9 is not confirmed. Firmware 3.17 has no `HttpPushUri` with SimpleUpdate, and 3.21 has (Dell, GitHub issue 39 of the scripts repository).

Steps with MultipartUpload:

1. `GET /redfish/v1/UpdateService/FirmwareInventory?$expand=*($levels=1)` for the installed versions.
2. `POST /redfish/v1/UpdateService/MultipartUpload` with the parts `UpdateParameters` (JSON) and `UpdateFile`.
3. The answer is `202`. The job ID is the last part of the `Location` header.
4. Poll `GET /redfish/v1/TaskService/Tasks/<job id>` about every 10 seconds. Fields: `TaskState`, `PercentComplete`, `Oem.Dell.Message`.
5. `Completed` is done. A "scheduled" message with `OnReset` waits for a restart. `UserIntervention` at 100% needs a restart or a virtual power cycle.
6. Restart with `POST /redfish/v1/Systems/System.Embedded.1/Actions/ComputerSystem.Reset`, `{"ResetType": "GracefulShutdown"}`. Dell's script forces the shutdown if the graceful one fails.
7. Read the inventory again and compare the versions.

Apply time: `OnReset` waits for the next restart. `Immediate` applies at once. An iDRAC or CPLD update drops the connection for a while, which is expected. Dell's script gives up after 30 minutes. One image is sent per call.

Example:

```bash
curl -sk -u root:calvin -D - -X POST \
  -F 'UpdateParameters={"Targets":[],"@Redfish.OperationApplyTime":"OnReset","Oem":{}};type=application/json' \
  -F 'UpdateFile=@BIOS_XXXXX_WN64_1.2.3.EXE;type=application/octet-stream' \
  https://IDRAC/redfish/v1/UpdateService/MultipartUpload
```

## Legacy firmware

Firmware without `DellLCService` (for example 3.21.26.22 on a 14G R640) fails with `action not supported`. The Redfish collection route does not work on it.

Status: the racadm method is not tested. It is out of scope. If a device with this firmware shows up in the lab, collect the logs manually.

The points below come from Dell documentation and are unverified for this firmware.

### racadm candidate

- Collection: `racadm supportassist collect` or `racadm techsupreport collect`. The command name differs by iDRAC generation and firmware, and the sources disagree.
- Export: CIFS, NFS, FTP or TFTP share, or a local file.
- Remote use: `racadm -r <ip> -u <user> -p <password>`.

### Pros

- Dell's own supported route.
- Reaches firmware with no Redfish collection action.

### Cons

- Command syntax must be confirmed on the real firmware.
- Export needs a share, and a plain download is not confirmed.
- racadm is a separate Dell install, which adds a dependency to the container.
- Breaks the plain-Redfish design and makes job status harder to poll.

### Decision

Out of scope. Manual collection for legacy firmware.

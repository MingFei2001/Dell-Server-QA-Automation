# Usage

[Back to the README](../README.md#documentation)

## Using the dashboard

Everything below is done from the dashboard in a browser.

1. Power on the server and wait for the iDRAC to come up.
2. Type the iDRAC IP address and press Add or Enter. The app adds it only if it answers ping and the Redfish login works. A message under the form says what happened: added, invalid address, already in the list, no ping, or login rejected. The row shows the serial number. Click the row to see the model and the iDRAC version with its firmware, for example `iDRAC9 7.10.30.00`.
3. Before the work on the server, click Collect under Pre.
4. Power down, do the work (for example install a part), power on.
5. Click Collect under Post.
6. Use Collect under General at any other time.
7. Click the row to open its details, then download files from the `TSR .zip` and `LC .xml` links under each stage. Hover a link to see the full file name. A stage shows the files of its latest run.
8. Remove deletes the row from the list after a confirmation. It is blocked while a job runs. Collected files stay on disk.

Documentation and files:

- The page title is `Dell Server QA Automation`. The `Documentation` and `Files` links are on the same row, at the right.
- The `Documentation` link opens `/docs` in a new tab. It shows the README and the pages in `docs/`, read from the copies inside the image. Links between the pages work offline.
- The `Files` link opens the copyparty file browser on port 3923 of the same host. It lists `data/<serial>/<stage>/`, including servers that were removed from the list.
- `Files` is read-only for everyone: browse, download and zip. Upload, delete and rename are refused. `data/` is also mounted read-only in that container.
- `state.db` and `.sesskey` are unmapped in `files.conf` and cannot be fetched. Other files in `data/` are listed, so keep backups outside `data/`.
- Both pages have no login, like the rest of the dashboard. Lab network only.

Own login for one server:

- Fill `user` and `password` next to the IP and press Add. Both are required, or both empty. Empty means the default login, which is set in `.env` ([Configuration](configuration.md)). To change it, see [Operations](operations.md).
- The login is checked with one Redfish call before it is used. A wrong login is not stored.
- The password is kept in app memory only. It is never written to the database, the logs or disk. It is sent in the form body over plain HTTP, like the rest of the dashboard.
- The database keeps only a flag that the server has its own login. The IP cell shows `own login`.
- After an app restart or container recreate the password is gone. The IP cell shows `login needed` and Collect is refused. Type the user and password again with the same IP and press Add. The app reports `Login set` and the serial must match the list.
- Remove forgets the login.
- A server that uses the default login is unaffected.

The page updates by itself. A row is redrawn only when its content changes.

Rows:

- Each server is one row: light, IP, serial number, the three Collect buttons and Remove. A short status sits under each button.
- Click a row to open its details: serial number, model, iDRAC / firmware, login, the full status of each stage with the time, and the `TSR .zip` and `LC .xml` links. Click again to close it.
- `Expand all` and `Collapse all` above the table open and close every row. Open rows are remembered in the browser, so a refresh does not close them.
- The line above the table counts the servers, for example `5 servers: 2 reachable, 3 not reachable`. Green is reachable. Red and amber are not reachable.

Collect lock:

- Collect is greyed out while the light is red or amber. Hover the button to see why.
- The app pings again when Collect is clicked. If the server does not answer, no job starts and a message says so.
- While a job runs on a server, its buttons are greyed out and the running one reads `Collecting...`.

Night mode:

- The switch at the top right turns night mode on and off, on the dashboard and on the documentation pages.
- The first visit follows the system setting. After that the browser remembers the choice.

Status light:

| Colour | Meaning |
|---|---|
| Green | Ping OK and port 443 open |
| Amber | Ping OK, port 443 closed. The iDRAC web service is still starting. |
| Red | No ping |

Status text per server and stage (Pre, Post, General): `Queued`, `Running TSR`, `Running Lifecycle log`, `Done`, or a failure. The details show the elapsed time or the finish time. A failure shows a short label under the button and a plain sentence in the details. The grey line at the bottom of the details holds the technical text. The full error is also in the app log.

| Under the button | Meaning | What to do |
|---|---|---|
| `Failed: no connection` | Cannot reach the server | Check power, cable and IP |
| `Failed: wrong login` | Wrong user or password | Type the right login in the Add box |
| `Failed: firmware too old` | The iDRAC firmware cannot collect automatically | Collect by hand ([Roadmap](roadmap.md#open-for-discussion)) |
| `Failed: timed out` | The job took too long | Try again |
| `Failed: iDRAC error` | The iDRAC reported an error while collecting | Try again |
| `Failed: iDRAC refused` | The iDRAC refused to start the collection | Try again |
| `Stopped: restarted` | The app was restarted while the job ran | Run it again |
| `Failed: unexpected error` | Anything else | Read the technical detail |

The stored text is not changed. The app translates it when it shows it, so old failed rows read the same way.

Running a collection again makes new timestamped files. Earlier files are never overwritten.

## Evidence layout

```
data/
  <serial>/
    pre-integration/    <serial>-pre-integration-<timestamp>.zip   .xml   and a .sha256 file for each
    post-integration/   <serial>-post-integration-<timestamp>.zip  .xml   and a .sha256 file for each
    general/            <serial>-<timestamp>.zip                   .xml   and a .sha256 file for each
  state.db
```

Some early files sit in `tsr/` and `lifecycle/` subfolders inside the stage folder. The database holds the full path of every file, so their download links still work.

- Timestamp format: `YYYYMMDD-HHMMSS`, local time (Asia/Singapore).
- File names start with the serial number. The part after the stage is the timestamp, so a rerun never overwrites an earlier file.
- Pre-integration: `<serial>-pre-integration-<timestamp>`. Post-integration: `<serial>-post-integration-<timestamp>`. General: `<serial>-<timestamp>`.
- The file type is given by the extension: `.zip` for the TSR, `.xml` for the Lifecycle log.
- TSR contents: `HWData` and `TTYLogs` (storage logs).
- Each file has a `.sha256` file next to it. To check a file, run `sha256sum -c <file>.sha256` in that folder.

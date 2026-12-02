import hashlib, ipaddress, os, re, socket, sqlite3, subprocess, threading, time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import markdown
import requests
import urllib3
from fasthtml.common import *

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

USER = os.getenv("IDRAC_USER", "root")
PASSWORD = os.getenv("IDRAC_PASS", "calvin")
PORT = int(os.getenv("PORT", "5001"))
FILES_PORT = int(os.getenv("FILES_PORT", "3923"))  # port of the copyparty file browser
DATA = Path(os.getenv("DATA_DIR", "/data"))
MAX_PARALLEL = int(os.getenv("MAX_PARALLEL", "4"))
TSR_TIMEOUT = int(os.getenv("TSR_TIMEOUT_MIN", "30")) * 60
POLL = int(os.getenv("POLL_SECONDS", "5"))
LIGHT_SECONDS = int(os.getenv("LIGHT_SECONDS", "10"))
STAGES = {"pre-integration": "Pre", "post-integration": "Post", "general": "General"}
LC = "/redfish/v1/Managers/iDRAC.Embedded.1/Oem/Dell/DellLCService"

if hasattr(time, "tzset"):
    time.tzset()
DATA.mkdir(parents=True, exist_ok=True)
pool = ThreadPoolExecutor(max_workers=MAX_PARALLEL)
busy, busy_lock = set(), threading.Lock()
LIGHT = {}  # ip -> green / amber / red, refreshed by light_loop
CREDS = {}  # ip -> (user, password) typed in the Add box. Memory only: never written to disk or logs.


# ---------- database ----------
@contextmanager
def db():
    con = sqlite3.connect(DATA / "state.db", timeout=30)
    con.row_factory = sqlite3.Row
    try:
        with con:
            yield con
    finally:
        con.close()


with db() as con:
    con.executescript("""
    CREATE TABLE IF NOT EXISTS devices(ip TEXT PRIMARY KEY, serial TEXT NOT NULL, added TEXT);
    CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY, serial TEXT, stage TEXT,
        kind TEXT, path TEXT, size INTEGER, sha256 TEXT, created TEXT);
    CREATE TABLE IF NOT EXISTS job_status(ip TEXT, stage TEXT, status TEXT, started TEXT, updated TEXT,
        PRIMARY KEY(ip, stage));
    """)
    cols = [r["name"] for r in con.execute("PRAGMA table_info(devices)")]
    if "model" not in cols:
        con.execute("ALTER TABLE devices ADD COLUMN model TEXT")
    if "own_login" not in cols:  # flag only: the password itself is never stored
        con.execute("ALTER TABLE devices ADD COLUMN own_login INTEGER DEFAULT 0")
    if "idrac" not in cols:
        con.execute("ALTER TABLE devices ADD COLUMN idrac TEXT")
    # carry over the last status per server from the old single-status table, once, then drop it.
    # Keeping it would bring back deleted status rows at every restart.
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='jobs'").fetchone():
        con.execute("INSERT OR IGNORE INTO job_status SELECT ip, stage, status, updated, updated FROM jobs")
        con.execute("DROP TABLE jobs")
    # a job cannot survive a restart: do not leave it showing as running
    con.execute("UPDATE job_status SET status='Failed: interrupted by app restart' "
                "WHERE status LIKE 'Running%' OR status='Queued'")


def set_status(ip, stage, status, start=False):
    now = datetime.now().isoformat(timespec="seconds")
    with db() as con:
        if start:
            con.execute("INSERT OR REPLACE INTO job_status VALUES(?,?,?,?,?)", (ip, stage, status, now, now))
        else:
            con.execute("UPDATE job_status SET status=?, updated=? WHERE ip=? AND stage=?",
                        (status, now, ip, stage))


def is_active(r):
    return bool(r) and (r["status"].startswith("Running") or r["status"] == "Queued")


# ---------- network ----------
def ping(ip):
    flags = ["-n", "1", "-w", "2000"] if os.name == "nt" else ["-c", "1", "-W", "2"]
    r = subprocess.run(["ping", *flags, ip], capture_output=True)
    return r.returncode == 0


def port_open(ip, port=443):
    try:
        with socket.create_connection((ip, port), timeout=2):
            return True
    except OSError:
        return False


def light(ip):
    if not ping(ip):
        return "red"
    return "green" if port_open(ip) else "amber"


def rf(ip, method, path, creds=None, **kw):
    kw.setdefault("timeout", 60)
    return requests.request(method, f"https://{ip}{path}",
                            auth=creds or CREDS.get(ip) or (USER, PASSWORD), verify=False, **kw)


def identity(ip, creds=None):
    """Service Tag (SKU) and server model from one Redfish call."""
    r = rf(ip, "GET", "/redfish/v1/Systems/System.Embedded.1", creds=creds)
    r.raise_for_status()
    j = r.json()
    return j["SKU"], j.get("Model") or ""


IDRAC_BY_GEN = {12: "iDRAC7", 13: "iDRAC8", 14: "iDRAC9", 15: "iDRAC9", 16: "iDRAC9", 17: "iDRAC10"}


def idrac_info(ip, creds=None):
    """iDRAC version and firmware as one text, for example 'iDRAC9 7.10.30.00'. Read-only, one Redfish call."""
    r = rf(ip, "GET", "/redfish/v1/Managers/iDRAC.Embedded.1", creds=creds)
    r.raise_for_status()
    j = r.json()
    m = re.match(r"(\d+)G", j.get("Model") or "")  # the Manager model reads like '16G Monolithic'
    name = IDRAC_BY_GEN.get(int(m.group(1)), "") if m else ""
    return f"{name} {j.get('FirmwareVersion') or ''}".strip()


model_tried = {}  # ip -> time of the last attempt, so a bad password is not retried in a loop
idrac_read = {}  # ip -> time of the last good read; the firmware is read again after IDRAC_REFRESH seconds
IDRAC_REFRESH = 1800


def fill_models():
    with db() as con:
        todo = [r["ip"] for r in con.execute("SELECT ip, own_login FROM devices")
                if not r["own_login"] or r["ip"] in CREDS]
        have = {r["ip"]: r for r in con.execute("SELECT ip, model, idrac FROM devices")}
    for ip in todo:
        r = have[ip]
        missing = not r["model"] or not r["idrac"]
        stale = time.time() - idrac_read.get(ip, 0) > IDRAC_REFRESH
        if not (missing or stale) or LIGHT.get(ip) != "green" or time.time() - model_tried.get(ip, 0) < 600:
            continue
        model_tried[ip] = time.time()
        try:
            model = r["model"] or identity(ip)[1] or "-"
            info = idrac_info(ip)
            with db() as con:
                con.execute("UPDATE devices SET model=?, idrac=? WHERE ip=?", (model, info, ip))
            idrac_read[ip] = time.time()
        except Exception as e:
            print(f"[{ip}] model lookup failed: {e!r}", flush=True)


def light_loop():
    with ThreadPoolExecutor(max_workers=16) as ex:
        while True:
            try:
                ips = device_ips()
                for ip, state in zip(ips, ex.map(light, ips)):
                    LIGHT[ip] = state
                fill_models()
            except Exception as e:
                print(f"light loop error: {e!r}", flush=True)
            time.sleep(LIGHT_SECONDS)


# ---------- collection ----------
def stream_to(ip, address, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    h = hashlib.sha256()
    with rf(ip, "GET", address, stream=True, timeout=(10, 120)) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
                h.update(chunk)
    (dest.parent / f"{dest.name}.sha256").write_text(f"{h.hexdigest()}  {dest.name}\n")
    return dest.stat().st_size, h.hexdigest()


def record(serial, stage, kind, path, size, digest):
    with db() as con:
        con.execute("INSERT INTO files(serial,stage,kind,path,size,sha256,created) VALUES(?,?,?,?,?,?,?)",
                    (serial, stage, kind, str(path), size, digest,
                     datetime.now().isoformat(timespec="seconds")))


def wait_job(ip, address, timeout):
    # Follows Dell's SupportAssistCollectionLocalREDFISH.py (iDRAC9 loop): the job is
    # finished when the response Location header points at sacollect.zip.
    end = time.time() + timeout
    while time.time() < end:
        r = rf(ip, "GET", address)
        if r.status_code in (200, 202) and "sacollect.zip" in r.headers.get("Location", "").lower():
            return r
        r.raise_for_status()
        try:
            data = r.json()
        except ValueError:
            data = {}
        if data.get("JobState") in ("CompletedWithErrors", "Failed"):
            raise RuntimeError(f"job {data['JobState']}: {str(data.get('Message', ''))[:40]}")
        time.sleep(POLL)
    raise RuntimeError("timeout")


def ensure_eula(ip):
    r = rf(ip, "POST", f"{LC}/Actions/DellLCService.SupportAssistGetEULAStatus", json={})
    r.raise_for_status()
    # Dell's script treats a non-null "Interface" in the status response as EULA accepted.
    if r.json().get("Interface") is None:
        rf(ip, "POST", f"{LC}/Actions/DellLCService.SupportAssistAcceptEULA", json={}).raise_for_status()


def stem(serial, stage, stamp):
    # <serial>-pre-integration-<stamp>, <serial>-post-integration-<stamp>, <serial>-<stamp> for general
    return f"{serial}-{stamp}" if stage == "general" else f"{serial}-{stage}-{stamp}"


def collect_tsr(ip, serial, stage, stamp):
    if "SupportAssistCollection" not in rf(ip, "GET", LC).text:
        raise RuntimeError("action not supported")
    ensure_eula(ip)
    r = rf(ip, "POST", f"{LC}/Actions/DellLCService.SupportAssistCollection",
           json={"ShareType": "Local", "DataSelectorArrayIn": ["HWData", "TTYLogs"]})
    if r.status_code != 202:
        raise RuntimeError(f"TSR start HTTP {r.status_code}")
    done = wait_job(ip, r.headers["Location"], TSR_TIMEOUT)
    dest = DATA / serial / stage / f"{stem(serial, stage, stamp)}.zip"
    record(serial, stage, "tsr", dest, *stream_to(ip, done.headers["Location"], dest))


def collect_lc(ip, serial, stage, stamp):
    r = rf(ip, "POST", f"{LC}/Actions/DellLCService.ExportLCLog", json={"ShareType": "Local"})
    if r.status_code not in (201, 202):
        raise RuntimeError(f"LC log start HTTP {r.status_code}")
    dest = DATA / serial / stage / f"{stem(serial, stage, stamp)}.xml"
    record(serial, stage, "lifecycle", dest, *stream_to(ip, r.headers["Location"], dest))


def run_job(ip, serial, stage):
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    try:
        set_status(ip, stage, "Running TSR")
        collect_tsr(ip, serial, stage, stamp)
        set_status(ip, stage, "Running Lifecycle log")
        collect_lc(ip, serial, stage, stamp)
        set_status(ip, stage, "Done")
    except Exception as e:
        print(f"[{ip}] {stage} failed: {e!r}", flush=True)
        if isinstance(e, requests.HTTPError) and e.response is not None and e.response.status_code == 401:
            set_status(ip, stage, "Failed: login rejected (401)")
        else:
            set_status(ip, stage, f"Failed: {str(e)[:60]}")
    finally:
        with busy_lock:
            busy.discard(ip)


# ---------- web ----------
TITLE = "Dell Server QA Automation"
CSS = r"""
:root{--bg:#f4f6f8;--card:#fff;--line:#e3e7ec;--text:#1f2933;--muted:#6b7785;--accent:#0b6bcb;--ok:#1a7f37;--bad:#c62828;
--head:#f9fafb;--hover:#f5f7f9;--field:#fff;--field-line:#c5ccd4;--code:#f4f4f4;--swbg:#c5ccd4;--btn-hover:#eef2f6;color-scheme:light}
:root[data-theme=dark]{--bg:#0d1117;--card:#161b22;--line:#30363d;--text:#e6edf3;--muted:#8b949e;--accent:#58a6ff;--ok:#3fb950;--bad:#f85149;
--head:#1c2128;--hover:#1b2129;--field:#0d1117;--field-line:#3d444d;--code:#1c2128;--swbg:#1f6feb;--btn-hover:#222a33;color-scheme:dark}
*{box-sizing:border-box}
body{font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--text);margin:0;padding:1.5rem}
.wrap{max-width:1150px;margin:0 auto}
header{display:flex;align-items:center;justify-content:space-between;gap:1rem;margin-bottom:1rem;flex-wrap:wrap}
h1{font-size:1.35rem;font-weight:650;margin:0}
nav{display:flex;align-items:center;gap:1rem}
nav a{color:var(--accent);text-decoration:none;font-size:.9rem}
nav a:hover,td a:hover,.bar a:hover{text-decoration:underline}
.divider{width:1px;height:1.1rem;background:var(--line)}
button.sw,button.sw:hover{border:0;background:none;padding:0;display:inline-flex;cursor:pointer}
.trk{position:relative;display:inline-block;width:2.5rem;height:1.4rem;border-radius:1.4rem;background:var(--swbg);transition:background .2s}
.knob{position:absolute;top:.15rem;left:.15rem;width:1.1rem;height:1.1rem;border-radius:50%;background:#fff;color:#334;transition:transform .2s;display:flex;align-items:center;justify-content:center;font-size:.75rem;line-height:1;font-family:"Segoe UI Symbol",sans-serif}
.knob::before{content:"\2600\FE0E"}
:root[data-theme=dark] .knob{transform:translateX(1.1rem)}
:root[data-theme=dark] .knob::before{content:"\263E\FE0E"}
button.sw:focus-visible{outline:2px solid var(--accent);outline-offset:3px;border-radius:1.4rem}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px}
.add{padding:.8rem 1rem;margin-bottom:1rem}
.add form{display:flex;gap:.5rem;flex-wrap:wrap}
input{font:inherit;font-size:.9rem;padding:.4rem .6rem;border:1px solid var(--field-line);border-radius:6px;background:var(--field);color:var(--text)}
input:focus{outline:2px solid var(--accent);outline-offset:0;border-color:var(--accent)}
button{font:inherit;font-size:.85rem;padding:.3rem .8rem;border:1px solid var(--field-line);border-radius:6px;background:var(--card);color:var(--text);cursor:pointer}
button:hover{background:var(--btn-hover)}
button.primary{background:#0b6bcb;border-color:#0b6bcb;color:#fff}
button.primary:hover{background:#0958a8}
td button{border:0;background:#1f7a3a;color:#fff;font-weight:500;padding:.3rem .75rem}
td button:hover{background:#17632e}
td button.danger{background:#c62828}
td button.danger:hover{background:#a51f1f}
td button:disabled,td button:disabled:hover{background:#6f7882;color:#fff;cursor:not-allowed;opacity:1}
.hint{font-size:.8rem;color:var(--muted);margin:.5rem 0 0}
#msg{min-height:1.2rem;margin:.6rem 0 0;font-size:.9rem}
#msg.ok{color:var(--ok)}#msg.err{color:var(--bad)}
.bar{display:flex;align-items:center;justify-content:space-between;gap:1rem;margin:0 0 .5rem;font-size:.85rem;color:var(--muted)}
.bar b{color:var(--text);font-weight:600}
.bar a{color:var(--accent);text-decoration:none;margin-left:.9rem}
.tablecard{overflow-x:auto}
table{border-collapse:collapse;width:100%}
th{font-size:.72rem;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);text-align:left;font-weight:600;background:var(--head);padding:.6rem .8rem;border-bottom:1px solid var(--line)}
td{padding:.65rem .8rem;border-bottom:1px solid var(--line);vertical-align:top;font-size:.9rem}
tbody:last-of-type tr:last-child td,tbody:last-of-type:not(.open) .head td{border-bottom:0}
tbody.open .head td{border-bottom:0}
.head{cursor:pointer}
.head:hover{background:var(--hover)}
.detail,.tech{display:none;background:var(--hover)}
tbody.open .detail,tbody.open .tech{display:table-row}
.detail td{padding-top:.2rem}
.tech td{padding-top:0;color:var(--muted);font-size:.78rem}
.info div{font-size:.85rem;margin:.15rem 0}
.k{display:inline-block;min-width:8rem;font-weight:600}
th:nth-child(1){width:2rem}th:nth-child(2){width:9.5rem}th:nth-child(3){width:8rem}
.end{display:flex;align-items:center;gap:.8rem;justify-content:flex-end}
.chev{color:var(--muted);transition:transform .15s}
tbody.open .chev{transform:rotate(180deg)}
.dot{display:inline-block;width:.75rem;height:.75rem;border-radius:50%;margin-top:.25rem}
.green{background:#2fa84f}.red{background:#d83a3a}.amber{background:#e8a317}.grey{background:#aab2bb}
.st{font-size:.8rem;color:var(--muted);margin:.25rem 0}
.st.ok{color:var(--ok)}.st.fail{color:var(--bad)}
td a{display:inline-block;font-size:.8rem;color:var(--accent);text-decoration:none;margin-right:.6rem}
.ip{font-weight:600}
.docs{padding:1rem 1.5rem;max-width:60rem;line-height:1.5}
.docs table{margin:1rem 0}
.docs pre{background:var(--code);padding:.7rem;overflow-x:auto}
.docs code{background:var(--code);padding:0 .2rem}
.docs pre code{padding:0}
.docs a{color:var(--accent)}
.docs img{display:block;max-width:100%;height:auto;margin:.8rem 0}
"""
# Runs in the head, before the page is drawn: saved choice, else the system setting.
THEME_INIT = """
(function(){try{var t=localStorage.getItem("theme");
if(t!=="dark"&&t!=="light")t=matchMedia("(prefers-color-scheme: dark)").matches?"dark":"light";
document.documentElement.dataset.theme=t}catch(e){}})();
"""
# Open rows and the night mode choice are remembered in the browser (localStorage).
# Open rows are re-applied after every htmx swap, so the 3 s refresh does not close them.
JS = """
(function(){
  var KEY="openRows";
  function load(){try{return JSON.parse(localStorage.getItem(KEY)||"[]")}catch(e){return []}}
  function save(a){try{localStorage.setItem(KEY,JSON.stringify(a))}catch(e){}}
  function apply(){var o=load();document.querySelectorAll("tbody[data-ip]").forEach(function(t){
    t.classList.toggle("open",o.indexOf(t.dataset.ip)>=0)})}
  function theme(){return document.documentElement.dataset.theme==="dark"?"dark":"light"}
  function sync(){var b=document.getElementById("theme");if(b)b.setAttribute("aria-checked",theme()==="dark")}
  document.addEventListener("click",function(e){
    var a=e.target.closest("[data-act]");
    if(a){e.preventDefault();
      save(a.dataset.act==="expand"?Array.prototype.map.call(document.querySelectorAll("tbody[data-ip]"),function(t){return t.dataset.ip}):[]);
      apply();return}
    if(e.target.closest("button.sw")){
      var t=theme()==="dark"?"light":"dark";document.documentElement.dataset.theme=t;
      try{localStorage.setItem("theme",t)}catch(x){}
      sync();return}
    var h=e.target.closest("tr.head");if(!h||e.target.closest("button,a"))return;
    var t2=h.parentElement,o=load(),i=o.indexOf(t2.dataset.ip);
    if(i>=0)o.splice(i,1);else o.push(t2.dataset.ip);
    save(o);t2.classList.toggle("open")});
  document.addEventListener("htmx:load",apply);  // fires on swapped-in content and bubbles
  document.addEventListener("DOMContentLoaded",function(){apply();sync()});
})();
"""
app, rt = fast_app(
    pico=False, default_hdrs=False, live=False, key_fname=str(DATA / ".sesskey"),
    hdrs=(Script(THEME_INIT), Script(src="/static/htmx.min.js"),
          Style(CSS), Script(JS)),
)


def device_ips():
    with db() as con:
        ips = [r["ip"] for r in con.execute("SELECT ip FROM devices")]
    return sorted(ips, key=ipaddress.ip_address)


def ips_ver(ips):
    return hashlib.md5(",".join(ips).encode()).hexdigest()[:10]


def rid(ip):
    return "row-" + ip.replace(".", "-")


def snapshot(ip):
    with db() as con:
        d = con.execute("SELECT * FROM devices WHERE ip=?", (ip,)).fetchone()
        if not d:
            return None
        st = {r["stage"]: r for r in con.execute("SELECT * FROM job_status WHERE ip=?", (ip,))}
        files = con.execute("SELECT * FROM files WHERE serial=? ORDER BY id DESC", (d["serial"],)).fetchall()
    latest = {}
    for f in files:
        latest.setdefault((f["stage"], f["kind"]), f)  # newest first
    return d, st, latest


# Plain-language text for failed jobs. The stored status is not changed: it is translated when shown.
FAILS = [  # (pattern on the stored text, short label, full sentence)
    (r"login rejected|401", "wrong login", "wrong user or password."),
    (r"action not supported", "firmware too old",
     "this iDRAC firmware is too old for automatic collection. Collect by hand."),
    (r"^timeout$", "timed out", "took too long. Try again."),
    (r"^job ", "iDRAC error", "the iDRAC reported an error while collecting. Try again."),
    (r"start HTTP", "iDRAC refused", "the iDRAC refused to start the collection. Try again."),
    (r"interrupted by app restart", "restarted", "the app was restarted. Run it again."),
    (r"ConnectionPool|Connection|Max retr|timed out|Errno|refused|reset by peer|Name or service",
     "no connection", "cannot reach the server. Check power, cable and IP."),
]
STAGE_LABEL = {"pre-integration": "Pre", "post-integration": "Post", "general": "General"}


def friendly(status):
    """(short label, full sentence, technical text) for a Failed status, else None."""
    if not status.startswith("Failed"):
        return None
    raw = status[len("Failed:"):].strip()
    for pat, short, full in FAILS:
        if re.search(pat, raw):
            word = "Stopped" if short == "restarted" else "Failed"
            return f"{word}: {short}", f"{word}: {full}", raw
    return "Failed: unexpected error", "Failed: unexpected error. See the technical detail.", raw


def status_text(r, text=None):
    if not r:
        return "-"
    text = text or r["status"]
    if is_active(r):
        try:
            secs = int((datetime.now() - datetime.fromisoformat(r["started"])).total_seconds())
        except (TypeError, ValueError):
            secs = 0
        return f"{text} ({secs // 60}m{secs % 60:02d}s)"
    return f"{text} ({(r['updated'] or '')[11:16]})"


def short_status(r):
    """Collapsed row: the status word only, with a short label for failures."""
    if not r:
        return "-"
    f = friendly(r["status"])
    return f[0] if f else r["status"]


def full_status(r):
    """Details: the full status with time, with a plain sentence for failures."""
    if not r:
        return "-"
    f = friendly(r["status"])
    return status_text(r, f[1] if f else None)


def stage_status(st, latest, stage):
    """Job status for a stage. With files but no status record (data from before status tracking), show Done."""
    r = st.get(stage)
    if r is None:
        f = latest.get((stage, "tsr")) or latest.get((stage, "lifecycle"))
        if f:
            return {"status": "Done", "started": None, "updated": f["created"]}
    return r


def login_state(d):
    """None: uses .env. 'own login': password held in memory. 'login needed': own login lost after a restart."""
    if not d["own_login"]:
        return None
    return "own login" if d["ip"] in CREDS else "login needed"


def row_ver(ip, snap):
    d, st, latest = snap
    key = (d["serial"], d["model"], d["idrac"], LIGHT.get(ip), login_state(d), [status_text(stage_status(st, latest, s)) for s in STAGES],
           sorted((k, f["id"]) for k, f in latest.items()))
    return hashlib.md5(repr(key).encode()).hexdigest()[:10]


LOCK_WHY = {"red": "No ping reply. Check power, cable and IP.",
            "amber": "The server answers ping, but its iDRAC web page does not. Wait a minute or check the iDRAC."}
DOT_TIP = {"green": "Reachable: the server answers ping and its iDRAC web page.",
           "red": "Not reachable: no ping reply. Check power, cable and IP.",
           "amber": "Not reachable: answers ping, but the iDRAC web page does not.",
           "grey": "Not checked yet."}
RUNNING_TIP = "A collection is running on this server. Wait for it to finish."


def row(ip):
    snap = snapshot(ip)
    if not snap:
        return ""
    d, st, latest = snap
    state = LIGHT.get(ip, "grey")
    busy_row = any(is_active(r) for r in st.values())
    why = LOCK_WHY.get(state)  # red or amber: Collect is locked
    off = {"disabled": True} if busy_row or why else {}
    top, more, tech = [], [], []
    for stage in STAGES:
        r = stage_status(st, latest, stage)
        links = [Div(A(label, href=f"/download/{f['id']}", title=Path(f["path"]).name))
                 for kind, label in (("tsr", "TSR .zip"), ("lifecycle", "LC .xml"))
                 if (f := latest.get((stage, kind)))]
        fr = friendly(r["status"]) if r else None
        cls = "st fail" if fr else "st ok" if r and r["status"] == "Done" else "st"
        active = is_active(r)
        tip = why or (RUNNING_TIP if busy_row and not active else None)
        btn = Button("Collecting..." if active else "Collect", title=tip or f"Collect {stage}",
                     hx_post=f"/collect/{ip}/{stage}", hx_target=f"#{rid(ip)}", hx_swap="outerHTML", **off)
        # Collapsed row: button and a short status, so a failure is never hidden.
        top.append(Td(Span(btn, title=tip) if tip else btn, Div(short_status(r), cls=cls, title=full_status(r))))
        # Details: full status with time, and the file links.
        more.append(Td(Div(full_status(r), cls=cls), *links))
        if fr:
            tech.append(f"{STAGE_LABEL.get(stage, stage)}: {fr[2]}")
    ls = login_state(d)
    ip_cell = Td(Span(ip, cls="ip"), Div(ls, cls="st fail" if ls == "login needed" else "st",
                         title="Login typed in the Add box, kept in memory only" if ls == "own login"
                         else "Enter user and password for this IP in the Add box") if ls else "")
    info = [("Serial number", d["serial"]), ("Model", d["model"]), ("iDRAC / firmware", d["idrac"]),
            ("Login", {"own login": "own login (memory only)", "login needed": "login needed"}.get(ls, "default login"))]
    details = Td(*[Div(Span(f"{k}:", cls="k"), Span(v or "-")) for k, v in info], colspan="3", cls="info")
    rm = {"disabled": True} if busy_row else {}
    head = Tr(Td(Span(cls=f"dot {state}", title=DOT_TIP.get(state, ""))), ip_cell, Td(d["serial"]),
              *top,
              Td(Div(Button("Remove", cls="danger", title=f"Remove {ip} from the list", hx_post=f"/remove/{ip}",
                            hx_target="#devices", hx_swap="outerHTML",
                            hx_confirm=f"Remove {ip} from the list? Collected files stay on disk.", **rm),
                     Span("\u25be", cls="chev"), cls="end")),
              cls="head", title="Click to show or hide the details")
    rows = [head, Tr(details, *more, Td(), cls="detail")]
    if tech:
        rows.append(Tr(Td("Technical detail. " + "; ".join(tech), colspan="7"), cls="tech"))
    return Tbody(*rows, id=rid(ip), data_ip=ip, hx_get=f"/row/{ip}?v={row_ver(ip, snap)}",
                 hx_trigger="every 3s", hx_swap="outerHTML")


def table_ver(ips):
    """Changes when the list of servers or any server's light changes."""
    return hashlib.md5(",".join(f"{ip}:{LIGHT.get(ip, 'grey')}" for ip in ips).encode()).hexdigest()[:10]


def summary(ips):
    if not ips:
        return "No servers yet. Add an iDRAC IP above."
    states = [LIGHT.get(ip, "grey") for ip in ips]
    ok = states.count("green")
    bad = sum(x in ("red", "amber") for x in states)
    unknown = len(ips) - ok - bad
    text = f"{ok} reachable, {bad} not reachable" + (f", {unknown} not checked yet" if unknown else "")
    return B(f"{len(ips)} server{'s' if len(ips) != 1 else ''}:"), " " + text


def table():
    ips = device_ips()
    head = Tr(Th(""), Th("iDRAC IP"), Th("Serial number"),
              Th("Pre", title="Pre-integration"), Th("Post", title="Post-integration"),
              Th("General"), Th(""))
    s = summary(ips)
    bar = Div(Span(*s) if isinstance(s, tuple) else Span(s),
              Span(A("Expand all", href="#", data_act="expand"), A("Collapse all", href="#", data_act="collapse")),
              cls="bar")
    return Div(bar, Div(Table(Thead(head), *[row(ip) for ip in ips]), cls="card tablecard"),
               id="devices", hx_get=f"/table?v={table_ver(ips)}", hx_trigger="every 10s", hx_swap="outerHTML")


def msg(text, ok=True):
    return Div(text, id="msg", cls="ok" if ok else "err", hx_swap_oob="true")


APP_DIR = Path(__file__).parent
DOC_NAME = re.compile(r"[a-z][a-z-]*")


def doc_path(name):
    """Map a page name to its Markdown file in the image. Only plain lowercase names are served."""
    if not name:
        return APP_DIR / "README.md"
    if name == "changelog":
        return APP_DIR / "CHANGELOG.md"
    if DOC_NAME.fullmatch(name):
        return APP_DIR / "docs" / f"{name}.md"
    return None


def doc_link(m):
    """Point a relative link to a Markdown file at its page under /docs."""
    stem = m.group(1).rsplit("/", 1)[-1]
    page = {"README": "/docs", "CHANGELOG": "/docs/changelog"}.get(stem, f"/docs/{stem}")
    return f'href="{page}{m.group(2) or ""}"'


def doc_html(text):
    html = markdown.markdown(text, extensions=["tables", "fenced_code", "toc"])
    html = re.sub(r'<p>\s*<img [^>]*src="docs/[^"]*"[^>]*>\s*</p>', "", html)  # screenshots are not in the image
    return re.sub(r'href="([^"#:]+)\.md(#[^"]*)?"', doc_link, html)


def theme_switch():
    """Divider and the night mode switch for the header. The script in JS flips it."""
    return (Span(cls="divider"),
            Button(Span(Span(cls="knob"), cls="trk"), cls="sw", id="theme", type="button", role="switch",
                   aria_checked="false", aria_label="Night mode", title="Night mode on or off"))


def docs_page(name):
    path = doc_path(name)
    try:
        text = path.read_text(encoding="utf-8") if path else None
    except OSError:
        text = None
    if text is None:
        return Response("Not found", status_code=404)
    return (Title("Documentation"),
            Div(Header(H1(TITLE), Nav(A("Documentation home", href="/docs"), A("Back to dashboard", href="/"),
                                      *theme_switch())),
                Div(NotStr(doc_html(text)), cls="card docs"), cls="wrap"))


@rt("/docs")
def get():
    """The README, rendered from the copy inside the image."""
    return docs_page("")


@rt("/docs/{name}")
def get(name: str):
    """One documentation page: docs/<name>.md, or CHANGELOG.md for `changelog`."""
    return docs_page(name)


@rt("/")
def get(request: Request):
    # The file browser runs in its own container on FILES_PORT, on the same host as this page.
    files_url = f"http://{request.url.hostname}:{FILES_PORT}/"
    return (Title(TITLE),
            Div(Header(H1(TITLE),
                       Nav(A("Documentation", href="/docs", target="_blank", rel="noopener"),
                           A("Files", href=files_url, target="_blank", rel="noopener"),
                           *theme_switch())),
                Div(Form(Input(name="ip", placeholder="iDRAC IP", required=True, autocomplete="off", size="16"),
                         Input(name="user", placeholder="user (optional)", autocomplete="off", size="14"),
                         Input(name="password", type="password", placeholder="password (optional)",
                               autocomplete="new-password", size="18"),
                         Button("Add", cls="primary"), hx_post="/add", hx_target="#devices", hx_swap="outerHTML",
                         **{"hx-on:clear-add": "this.reset()"}),
                    P("Leave user and password empty to use the default login. To use another login for one server, "
                      "type it here. It is kept in memory only and forgotten when the app restarts.", cls="hint"),
                    Div(id="msg"), cls="card add"),
                table(), cls="wrap"))


@rt("/table")
def get(v: str = ""):
    if table_ver(device_ips()) == v:
        return Response(status_code=204)
    return table()


@rt("/row/{ip}")
def get(ip: str, v: str = ""):
    snap = snapshot(ip)
    if not snap:
        return ""  # removed: swaps the row out
    if row_ver(ip, snap) == v:
        return Response(status_code=204)  # unchanged: no swap
    return row(ip)


@rt("/add")
def post(ip: str, user: str = "", password: str = ""):
    raw = ip.strip()
    try:
        ip = str(ipaddress.IPv4Address(raw))
    except ValueError:
        return table(), msg(f"Not a valid IPv4 address: {raw[:40]}", False)
    user = user.strip()
    if bool(user) != bool(password):
        return table(), msg("Enter both user and password, or leave both empty to use the default login.", False)
    creds = (user, password) if user else None
    listed = ip in device_ips()
    if listed and not creds:
        return table(), msg(f"{ip} is already in the list. To set a login for it, fill user and password.", False)
    if not ping(ip):
        return table(), msg(f"{ip}: no ping reply. Not {'changed' if listed else 'added'}.", False)
    try:
        serial, model = identity(ip, creds)
    except requests.HTTPError as e:
        code = e.response.status_code
        if code == 401:
            why = "login rejected (401), check the user and password typed" if creds \
                else "login rejected (401), the default login does not work here. Type a user and password for this server"
        else:
            why = f"Redfish returned HTTP {code}"
        return table(), msg(f"{ip}: {why}. Not {'changed' if listed else 'added'}.", False)
    except Exception as e:
        print(f"[{ip}] add failed: {e!r}", flush=True)
        return table(), msg(f"{ip}: cannot read the iDRAC ({type(e).__name__}). "
                            f"Not {'changed' if listed else 'added'}.", False)
    try:
        info = idrac_info(ip, creds)
    except Exception:
        info = ""  # shown later by the background read
    if listed:
        with db() as con:
            d = con.execute("SELECT serial FROM devices WHERE ip=?", (ip,)).fetchone()
            if d and d["serial"] != serial:
                return table(), msg(f"{ip}: serial is {serial}, the list has {d['serial']}. Login not set.", False)
            con.execute("UPDATE devices SET own_login=1, model=COALESCE(NULLIF(model,''), ?), "
                        "idrac=COALESCE(NULLIF(?,''), idrac) WHERE ip=?", (model, info, ip))
        CREDS[ip] = creds
        return table(), msg(f"Login set for {ip}. Kept in memory until the app restarts."), \
            HtmxResponseHeaders(trigger="clear-add")
    with db() as con:
        con.execute("INSERT INTO devices(ip, serial, added, model, own_login, idrac) VALUES(?,?,?,?,?,?)",
                    (ip, serial, datetime.now().isoformat(timespec="seconds"), model, 1 if creds else 0, info))
    if creds:
        CREDS[ip] = creds
    LIGHT[ip] = "green"
    return table(), msg(f"Added {ip}: {serial} {model}".strip() + (" (own login)" if creds else "")), \
        HtmxResponseHeaders(trigger="clear-add")


@rt("/collect/{ip}/{stage}")
def post(ip: str, stage: str):
    if stage not in STAGES:
        return row(ip)
    state = light(ip)  # live check, so an out-of-date light cannot start a job that will fail
    LIGHT[ip] = state
    if state == "red":
        return row(ip), msg(f"{ip} does not answer ping. Check power, cable and IP.", False)
    if state == "amber":
        return row(ip), msg(f"{ip} answers ping, but its iDRAC web page does not. Wait a minute or check the iDRAC.", False)
    with busy_lock:
        with db() as con:
            d = con.execute("SELECT * FROM devices WHERE ip=?", (ip,)).fetchone()
        if not d:
            return row(ip)
        if d["own_login"] and ip not in CREDS:
            return row(ip), msg(f"{ip} needs its login again: type user and password in the Add box "
                                f"with this IP.", False)
        if ip in busy:
            return row(ip), msg(f"{ip} already has a job running", False)
        busy.add(ip)
    set_status(ip, stage, "Queued", start=True)
    pool.submit(run_job, ip, d["serial"], stage)
    return row(ip)


@rt("/remove/{ip}")
def post(ip: str):
    with busy_lock:
        if ip in busy:
            return table(), msg(f"{ip} has a job running. Remove it after the job ends.", False)
        with db() as con:
            n = con.execute("DELETE FROM devices WHERE ip=?", (ip,)).rowcount
            con.execute("DELETE FROM job_status WHERE ip=?", (ip,))
    LIGHT.pop(ip, None)
    CREDS.pop(ip, None)
    if n:
        return table(), msg(f"Removed {ip}. Collected files stay on disk.")
    return table(), msg(f"{ip} was not in the list", False)


@rt("/download/{file_id}")
def get(file_id: int):
    with db() as con:
        f = con.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
    if not f or not Path(f["path"]).is_file():
        return Response("Not found", status_code=404)
    return FileResponse(f["path"], filename=Path(f["path"]).name)


threading.Thread(target=light_loop, daemon=True).start()
serve(port=PORT, reload=False)

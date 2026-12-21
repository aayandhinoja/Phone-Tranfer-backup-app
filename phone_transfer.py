"""Phone Transfer - a File Explorer-style window for this PC and an Android phone over USB-C.

Run:  python phone_transfer.py
Needs: adb.exe in ./platform-tools (or on PATH), USB debugging on the phone, Microsoft Edge,
       pip install Pillow
The UI (ui.html) runs in an Edge app window; this file is the local backend that talks to
the phone through ADB and to Windows (Recycle Bin, clipboard, Explorer windows)."""
import ctypes, hashlib, heapq, json, mimetypes, mmap, msvcrt, os, re, secrets, shutil, socket, subprocess, sys, tempfile, threading, time
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import history

from PIL import Image, ImageOps

try:  # physical pixels, so screen coordinates from the page line up with WindowFromPoint
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
ADB = next((p for p in [os.path.join(HERE, "platform-tools", "adb.exe"),
                        os.path.join(HERE, "adb.exe"), shutil.which("adb")]
            if p and os.path.exists(p)), None)
NOWIN = 0x08000000
PHONE_ROOT = "/sdcard"
HOME = os.path.expanduser("~")
CACHE = os.path.join(tempfile.gettempdir(), "phone_transfer_cache")
TOKEN = secrets.token_urlsafe(16)
AGENT_TOKEN = secrets.token_urlsafe(16)   # what agent_cli.py gets: only the endpoints in AGENT_GET / AGENT_POST
# where agent_cli.py finds the running app (the env var keeps tests away from the real one)
STATE_FILE = os.environ.get("PHONE_TRANSFER_STATE") or os.path.join(
    os.environ.get("LOCALAPPDATA") or tempfile.gettempdir(), "PhoneTransfer", "agent.json")
IMAGE_EXT = {"jpg", "jpeg", "png", "gif", "webp", "bmp", "tif", "tiff", "ico"}
HIST_DIR = os.path.join(os.path.dirname(STATE_FILE), "history")   # the receipts: see history.py
os.makedirs(CACHE, exist_ok=True)


# ============================================================ ADB / phone
def adb(*args, timeout=None):
    r = subprocess.run([ADB, *args], capture_output=True, text=True, encoding="utf-8",
                       errors="replace", creationflags=NOWIN, timeout=timeout)
    return r.returncode, (r.stdout + r.stderr).strip()


def sh(cmd, timeout=None):
    return adb("shell", cmd, timeout=timeout)


def q(s):
    """Quote for the phone's shell."""
    return "'" + s.replace("'", "'\\''") + "'"


def dslash(path):
    """/sdcard is a symlink: tools like find and du only descend into it with a trailing slash."""
    return path.rstrip("/") + "/"


_status = {"t": 0, "v": None}
_status_lock = threading.Lock()


def phone_status():
    with _status_lock:
        if time.time() - _status["t"] < 2 and _status["v"]:
            return _status["v"]
        code, out = adb("devices", timeout=10)
        devs = [l for l in out.splitlines()[1:] if l.strip() and not l.startswith("*")]
        if not devs:
            v = {"state": "none"}
        elif "unauthorized" in devs[0]:
            v = {"state": "unauthorized"}
        elif "offline" in devs[0]:
            v = {"state": "none"}
        else:
            _, info = sh("getprop ro.product.manufacturer; getprop ro.product.model; df -k " + PHONE_ROOT + "/", timeout=10)
            lines = info.splitlines()
            name = " ".join(x.strip() for x in lines[:2] if x.strip()).title().replace("Nothing A142", "Nothing Phone (2a)")
            total = free = 0
            try:
                parts = lines[-1].split(); total, free = int(parts[1]) * 1024, int(parts[3]) * 1024
            except (IndexError, ValueError):
                pass
            v = {"state": "ok", "name": name or "Phone", "total": total, "free": free}
        _status.update(t=time.time(), v=v)
        return v


# ============================================================ listing
def list_dir(loc, path):
    out = []
    if loc == "pc":
        with os.scandir(path) as it:
            for e in it:
                try:
                    st = e.stat()
                    if st.st_file_attributes & 0x6:   # hidden/system: Explorer hides these by default
                        continue
                    out.append({"name": e.name, "dir": e.is_dir(), "size": 0 if e.is_dir() else st.st_size,
                                "mtime": int(st.st_mtime)})
                except OSError:
                    pass
        return out
    code, text = sh(f'find {q(dslash(path))} -mindepth 1 -maxdepth 1 -exec stat -c "%F|%s|%Y|%n" {{}} + 2>/dev/null')
    if code and "|" not in text:
        raise OSError(f"Can't open {path} on the phone")
    for line in text.splitlines():
        p = line.split("|", 3)
        if len(p) == 4 and p[1].isdigit():
            name = p[3].rstrip("/").rsplit("/", 1)[-1]
            if name.startswith("."):
                continue
            out.append({"name": name, "dir": p[0] == "directory", "size": 0 if p[0] == "directory" else int(p[1]),
                        "mtime": int(p[2])})
    return out


def pjoin(loc, path, name):
    return os.path.join(path, name) if loc == "pc" else path.rstrip("/") + "/" + name


def pbase(loc, path):
    return os.path.basename(path.rstrip("\\/")) if loc == "pc" else path.rstrip("/").rsplit("/", 1)[-1]


def exists(loc, path):
    if loc == "pc":
        return os.path.exists(path)
    code, out = sh(f"[ -e {q(path)} ] && echo y")
    return out.strip() == "y"


def is_dir(loc, path):
    if loc == "pc":
        return os.path.isdir(path)
    code, out = sh(f"[ -d {q(path)} ] && echo y")
    return out.strip() == "y"


def drive_label(d):
    buf = ctypes.create_unicode_buffer(261)
    ok = ctypes.windll.kernel32.GetVolumeInformationW(d, buf, 261, None, None, None, None, 0)
    return f"{(buf.value if ok and buf.value else 'Local Disk')} ({d[:2]})"


def drives():
    out = []
    mask = ctypes.windll.kernel32.GetLogicalDrives()
    for i in range(26):
        if mask >> i & 1:
            d = f"{chr(65 + i)}:\\"
            try:
                u = shutil.disk_usage(d)
                out.append({"path": d, "label": drive_label(d), "total": u.total, "free": u.free,
                            "system": d.upper().startswith(os.environ.get("SystemDrive", "C:").upper())})
            except OSError:
                pass
    return out


def known_folders():
    names = ["Desktop", "Downloads", "Documents", "Pictures", "Music", "Videos"]
    ids = {"Desktop": 0x10, "Documents": 0x05, "Pictures": 0x27, "Music": 0x0D, "Videos": 0x0E}
    out = []
    for n in names:
        p = os.path.join(HOME, n)
        if n in ids:   # honours OneDrive / moved folders
            buf = ctypes.create_unicode_buffer(260)
            if ctypes.windll.shell32.SHGetFolderPathW(0, ids[n], 0, 0, buf) == 0:
                p = buf.value
        if os.path.isdir(p):
            out.append({"name": n, "path": p})
    return out


# ============================================================ measuring (Properties + progress)
def count_tree(loc, path, st):
    """Adds files/dirs/bytes under path into dict st, live. Stops early if st['stop']."""
    if loc == "pc":
        if os.path.isfile(path):
            st["files"] += 1; st["bytes"] += os.path.getsize(path); return
        for root, dirs, files in os.walk(path):
            if st.get("stop"): return
            st["dirs"] += len(dirs)
            for f in files:
                try:
                    st["bytes"] += os.path.getsize(os.path.join(root, f)); st["files"] += 1
                except OSError:
                    pass
        return
    if not is_dir("phone", path):
        code, out = sh(f"stat -c %s {q(path)}")
        if out.strip().isdigit():
            st["files"] += 1; st["bytes"] += int(out.strip())
        return
    # stream one size per line so the numbers count up while big folders are scanned
    cmd = f"find {q(dslash(path))} -type f -print0 2>/dev/null | xargs -0 stat -c %s 2>/dev/null"
    p = subprocess.Popen([ADB, "shell", cmd], stdout=subprocess.PIPE, text=True, creationflags=NOWIN)
    for line in p.stdout:
        if st.get("stop"):
            p.kill(); return
        line = line.strip()
        if line.isdigit():
            st["files"] += 1; st["bytes"] += int(line)
    p.wait()
    _, out = sh(f"find {q(dslash(path))} -mindepth 1 -type d 2>/dev/null | wc -l")
    if out.strip().isdigit():
        st["dirs"] += int(out.strip())


def bytes_at(loc, path):
    """Bytes currently present at path (file or folder). Used to watch a copy grow."""
    if loc == "pc":
        if os.path.isfile(path): return os.path.getsize(path)
        tot = 0
        for root, _, files in os.walk(path):
            for f in files:
                try: tot += os.path.getsize(os.path.join(root, f))
                except OSError: pass
        return tot
    _, out = sh(f"du -s -k {q(dslash(path))} 2>/dev/null || du -s -k {q(path)} 2>/dev/null")
    try: return int(out.split()[0]) * 1024
    except (IndexError, ValueError): return 0


# ------------------------------------------------------------ storage breakdown (what's using a drive)
BREAKDOWNS = {}
KEEP_FREE = 1024 ** 3   # never fill a backup drive to the last byte
REPARSE = 0x400   # junctions/symlinks: skipped, or Users\...\Application Data style links get counted twice


def breakdown(path, st):
    """Size of every folder directly inside path (PC only), filled into st live, biggest first at the end.
    Folders Windows won't let us read are counted in st['denied'] rather than silently left out."""
    loose = {"name": "Files in this folder", "path": path, "bytes": 0, "files": 0, "dir": False}
    kids = []
    try:
        with os.scandir(path) as it:
            for e in it:
                try:
                    s = e.stat(follow_symlinks=False)
                    if s.st_file_attributes & REPARSE: continue
                    if e.is_dir(follow_symlinks=False):
                        kids.append({"name": e.name, "path": e.path, "bytes": 0, "files": 0, "dir": True})
                    else:
                        loose["bytes"] += s.st_size; loose["files"] += 1
                except OSError:
                    st["denied"] += 1
    except OSError as e:
        st["error"] = str(e); st["done"] = True; return
    st["kids"] = kids + [loose]
    for k in kids:
        stack = [k["path"]]
        while stack:
            if st["stop"]: return
            d = stack.pop()
            try:
                with os.scandir(d) as it:
                    for e in it:
                        try:
                            s = e.stat(follow_symlinks=False)
                            if s.st_file_attributes & REPARSE: continue
                            if e.is_dir(follow_symlinks=False): stack.append(e.path)
                            else: k["bytes"] += s.st_size; k["files"] += 1
                        except OSError:
                            st["denied"] += 1
            except OSError:
                st["denied"] += 1
        st["scanned"] += 1
    st["kids"] = sorted(st["kids"], key=lambda x: -x["bytes"])
    st["done"] = True


def split_by_space(sizes, room):
    """Split {rel: size} into (first, rest): files in path order go to the first drive until it has no room."""
    first, used = set(), 0
    for r in sorted(sizes):
        if used + sizes[r] > room: break
        first.add(r); used += sizes[r]
    return first, set(sizes) - first


# ============================================================ copy / move / delete
def unique_name(loc, folder, name):
    """'name (2).ext' like Explorer's Keep both."""
    stem, ext = (name, "") if "." not in name[1:] else (name.rsplit(".", 1)[0], "." + name.rsplit(".", 1)[1])
    n = 2
    while exists(loc, pjoin(loc, folder, f"{stem} ({n}){ext}")):
        n += 1
    return f"{stem} ({n}){ext}"


def remove(loc, path, recycle=True):
    if loc == "pc":
        if recycle:
            return recycle_bin([path])
        shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)
    else:
        code, out = sh(f"rm -rf {q(path)}")
        if code:
            raise OSError(out or "delete failed")


class SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [("hwnd", wintypes.HWND), ("wFunc", ctypes.c_uint), ("pFrom", wintypes.LPCWSTR),
                ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wintypes.BOOL),
                ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]


def recycle_bin(paths):
    """Send PC files to the Recycle Bin (undoable), like Explorer's Delete."""
    op = SHFILEOPSTRUCTW(wFunc=3, pFrom="\0".join(paths) + "\0\0", fFlags=0x0040 | 0x0010 | 0x0400 | 0x0004)
    r = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if r:
        raise OSError(f"Couldn't move to the Recycle Bin (code {r})")


def same_or_inside(loc, src, dst_dir):
    if loc == "pc":
        a, b = os.path.normcase(os.path.abspath(src)), os.path.normcase(os.path.abspath(dst_dir))
        return b == a or b.startswith(a.rstrip("\\") + "\\")
    a, b = src.rstrip("/"), dst_dir.rstrip("/")
    return b == a or b.startswith(a + "/")


JOBS, JOBS_LOCK = {}, threading.Lock()


def new_job(**kw):
    prune_jobs()
    jid = secrets.token_hex(6)
    job = dict(id=jid, state="measuring", i=0, n=0, total=0, done=0, cur=0, errors=[], cancel=False,
               proc=None, t0=time.time(), name="", finished_at=None, **kw)
    with JOBS_LOCK:
        JOBS[jid] = job
    return job


def prune_jobs():
    now = time.time()
    with JOBS_LOCK:
        for k in [k for k, j in JOBS.items() if j["finished_at"] and now - j["finished_at"] > 600]:
            del JOBS[k]


def public_job(j):
    return {k: (sorted(v) if isinstance(v, set) else v) for k, v in j.items()
            if k not in ("proc", "procs", "items", "uploads", "paths", "only", "hist")}


def job_summary(j):
    """One line of progress for the agent panel and agent_cli.py, whoever started the job."""
    hashing = j["state"] == "checking contents"
    done = j.get("hashed", 0) if hashing else j["done"] + j["cur"]
    total = j.get("hash_total", 0) if hashing else j["total"]
    since = j.get("t_hash") if hashing else j["t0"]
    moving = j["state"] in ("copying", "verifying chunk", "checking contents")
    res = j.get("results", [])
    return dict(id=j["id"], by=j.get("by", "you"), state=j["state"], name=j["name"], dst=j.get("dst", ""),
                done=done, total=total, speed=done / max(0.5, time.time() - since) if moving and since else 0,
                files_done=j.get("files_done", 0), files_total=j.get("files_total", 0),
                errors=(j["errors"] + j.get("log", []))[-3:], kept=j.get("kept", 0),
                bad=sum(r["missing_n"] + r["wrong_n"] + r["corrupt_n"] for r in res),
                renamed=sum(r.get("renamed_n", 0) for r in res), chunks=j.get("chunk_sizes", []), chunk_i=j.get("chunk_i", 0),
                sides=[dict(side=x, done=j["hashed_" + x], total=j.get("hash_total_" + x, j["hash_total"] / 2),
                            speed=j["hashed_" + x] / j["busy_" + x] if j["busy_" + x] else 0) for x in ("src", "dst") if j.get("hash_total_" + x, j["hash_total"] / 2)] if hashing else [],
                finished=bool(j["finished_at"]))


# ------------------------------------------------------------ agent mode (agent_cli.py drives the window)
AGENT_GET = {"/api/history/runs", "/api/history/run", "/api/history/find", "/api/job", "/api/status", "/api/list", "/api/breakdown", "/api/agent/state", "/api/agent/inbox", "/api/agent/du"}
AGENT_POST = {"/api/history/verify", "/api/history/record_deletion", "/api/history/import", "/api/agent/do", "/api/breakdown", "/api/breakdown_stop"}   # nothing that deletes, moves, renames or opens
AG = threading.Condition()
LOG = []   # activity feed: {seq, t, who: assistant|you|app, kind, text}
AGENT = dict(seq=0, read=0, view=None, window_t=0.0, paused=False, cmds={})


def note(who, kind, text):
    with AG:
        AGENT["seq"] += 1
        LOG.append(dict(seq=AGENT["seq"], t=time.time(), who=who, kind=kind, text=text))
        del LOG[:-500]
        AG.notify_all()


def window_open():
    return time.time() - AGENT["window_t"] < 3


def agent_sync(b):
    """The window's long poll: it reports what it shows, and gets new activity, jobs and things to act out."""
    view, after = b.get("view"), b.get("after", 0)
    pending = lambda: [c for c in AGENT["cmds"].values() if not c["taken"]]
    with AG:
        AGENT["window_t"] = time.time()
        AGENT["paused"] = bool(b.get("paused"))
        changed = view and AGENT["view"] is not None and view != AGENT["view"] and not b.get("by_agent")
        AGENT["view"] = view or AGENT["view"]
        if changed:   # only the latest unread view matters, so replace rather than pile up
            LOG[:] = [e for e in LOG if not (e["kind"] == "view" and e["seq"] > AGENT["read"])]
            sel = view.get("sel") or []
            note("you", "view", f"Looking at {view.get('title')}" + (f", selected: {', '.join(sel[:20])}" + (" …" if len(sel) > 20 else "") if sel else ""))
        AG.wait_for(lambda: pending() or (LOG and LOG[-1]["seq"] > after), timeout=1)
        AGENT["window_t"] = time.time()
        cmds = pending()
        for c in cmds: c["taken"] = True
        events = [e for e in LOG if e["seq"] > after]
    return {"events": events, "cmds": [c["cmd"] for c in cmds], "jobs": [job_summary(j) for j in list(JOBS.values())]}


def describe(a):
    where = lambda loc, path: "This PC" if loc == "home" else ("phone:" + path if loc == "phone" else path)
    names = lambda: ", ".join(a["names"][:5]) + (" …" if len(a["names"]) > 5 else "")
    if a["action"] == "open": return f"Open {where(a['loc'], a['path'])}"
    if a["action"] == "select": return f"Select {names()} in {where(a['loc'], a['path'])}"
    if a["action"] == "copy": return f"Copy {names()} from {where(a['loc'], a['path'])} to {where(a['dst_loc'], a['dst'])}"
    return f"Cancel copy to {JOBS[a['id']].get('dst', '')}"


def agent_do(a):
    """Act out a command in the window; with no window, do it here. Never runs the same command twice."""
    if a["action"] == "say":
        note("assistant", "say", str(a["text"])[:2000])
        return {"ok": True, "shown": window_open()}
    if a["action"] not in ("open", "select", "copy", "cancel"):
        return {"ok": False, "why": "unknown action"}
    if AGENT["paused"] and window_open():
        return {"ok": False, "why": "the user paused or stopped the assistant in the window"}
    if a["action"] == "copy":
        if ctypes.windll.shell32.IsUserAnAdmin():
            return {"ok": False, "why": "the app is running as administrator; copy from the window instead"}
        missing = [n for n in a["names"] if not exists(a["loc"], pjoin(a["loc"], a["path"], n))]
        if missing or not a["names"]:
            return {"ok": False, "why": "not found: " + ", ".join(missing)}
        if exists(a["dst_loc"], a["dst"]) and not is_dir(a["dst_loc"], a["dst"]):
            return {"ok": False, "why": "the destination is a file, not a folder"}
    if a["action"] == "cancel" and a["id"] not in JOBS:
        return {"ok": False, "why": "no such job"}
    if a["action"] == "copy":
        a["dst_exists"] = existing_part(a["dst_loc"], a["dst"])   # so the window never "creates" a hidden folder
    what = describe(a)
    note("assistant", "do", what)
    result = None
    if window_open():
        cid = secrets.token_hex(6)
        c = {"cmd": dict(a, cid=cid), "taken": False, "result": None}
        with AG:
            AGENT["cmds"][cid] = c; AG.notify_all()
            AG.wait_for(lambda: c["taken"], timeout=5)
            if c["taken"]:
                AG.wait_for(lambda: c["result"], timeout=120)
                result = c["result"] or {"ok": False, "why": "the window hasn't finished it yet (paused?); check status before retrying"}
            del AGENT["cmds"][cid]   # not taken: withdrawn, so it's safe to do it here
    if result is None:
        result = do_direct(a)
    if not result["ok"]:
        note("app", "fail", f"{what}: not done, {result.get('why')}")
    return result


def existing_part(loc, path):
    """The deepest folder of path that is already there."""
    while not exists(loc, path):
        up = os.path.dirname(path) if loc == "pc" else path.rpartition("/")[0]
        if not up or up == path: break
        path = up
    return path


def do_direct(a):
    if a["action"] == "cancel":
        cancel_job(a["id"]); return {"ok": True, "shown": False}
    if a["action"] == "copy":
        if a["dst_loc"] == "pc": os.makedirs(a["dst"], exist_ok=True)
        job = new_job(kind="backup", src_loc=a["loc"], paths=[pjoin(a["loc"], a["path"], n) for n in a["names"]],
                      dst_loc=a["dst_loc"], dst=a["dst"], chunk_gb=a.get("chunk_gb", 0), chunk_count=a.get("chunk_count", 0), dst_title=a["dst"],
                      check=a.get("check", True), by="assistant", keep=True)
        threading.Thread(target=run_backup, args=(job,), daemon=True).start()
        return {"ok": True, "shown": False, "job": job["id"]}
    return {"ok": False, "why": "no window is open, so there is nothing to show it in"}


def cancel_job(jid):
    job = JOBS.get(jid)
    if job:
        job["cancel"] = True
        for p in list(job.get("procs") or ()):
            try: p.kill()
            except OSError: pass


def write_state(port):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE + ".tmp", "w", encoding="utf-8") as f:
        json.dump({"port": port, "token": AGENT_TOKEN, "pid": os.getpid()}, f)
    os.replace(STATE_FILE + ".tmp", STATE_FILE)


def clear_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            if json.load(f)["token"] != AGENT_TOKEN: return   # a newer instance owns it
        os.remove(STATE_FILE)
    except (OSError, ValueError, KeyError):
        pass


# ------------------------------------------------------------ "Copy to..." with verify + chunks
def file_map(loc, root, mtimes=None):
    """{relative/path: size} for every file under root (or {name: size} if root is a file).
    If a dict is passed as mtimes it is filled with {relative/path: modification time}."""
    out = {}
    if loc == "pc":
        if os.path.isfile(root):
            st = os.stat(root)
            if mtimes is not None: mtimes[os.path.basename(root)] = int(st.st_mtime)
            return {os.path.basename(root): st.st_size}
        if not os.path.isdir(root):
            return out
        for d, _, files in os.walk(root):
            for f in files:
                p = os.path.join(d, f)
                try:
                    st = os.stat(p); rel = os.path.relpath(p, root).replace("\\", "/")
                    out[rel] = st.st_size
                    if mtimes is not None: mtimes[rel] = int(st.st_mtime)
                except OSError: pass
        return out
    if not exists("phone", root):
        return out
    if not is_dir("phone", root):
        code, o = sh(f"stat -c '%s|%Y' {q(root)}")
        size, _, mt = o.strip().partition("|")
        if mtimes is not None and mt.isdigit(): mtimes[pbase("phone", root)] = int(mt)
        return {pbase("phone", root): int(size)} if size.isdigit() else {}
    base = dslash(root)
    p = subprocess.Popen([ADB, "shell", f"find {q(base)} -type f -print0 2>/dev/null | xargs -0 stat -c '%s|%Y|%n' 2>/dev/null"],
                         stdout=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", creationflags=NOWIN)
    for line in p.stdout:
        size, _, rest = line.rstrip("\n").partition("|")
        mt, _, name = rest.partition("|")
        if size.isdigit() and name.startswith(base):
            out[name[len(base):]] = int(size)
            if mtimes is not None and mt.isdigit(): mtimes[name[len(base):]] = int(mt)
    p.wait()
    return out


def run_procs(job, args):
    p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                         encoding="utf-8", errors="replace", creationflags=NOWIN)
    job["procs"].add(p)
    out, _ = p.communicate()
    job["procs"].discard(p)
    if job.get("cancel"):
        raise InterruptedError("Cancelled")
    return p.returncode, out


def win_names(rels):
    """{rel: the rel Windows will really hold}. Windows drops trailing dots and spaces and refuses some names;
    change only those, and never let two different names end up as one file or folder."""
    kids = {}   # original folder -> names directly inside it
    for r in rels:
        parts = r.split("/")
        for i, n in enumerate(parts):
            kids.setdefault("/".join(parts[:i]), set()).add(n)

    def legal(n):
        t = re.sub(r'[<>:"\\|?*\x00-\x1f]', "_", n).rstrip(". ") or "_"
        return "_" + t if re.fullmatch(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?", t) else t

    new = {}
    for folder, names in kids.items():
        taken = set()
        for n in sorted(names, key=lambda n: (legal(n) != n, n)):   # names that need no change keep theirs
            t, k = legal(n), 2
            stem, dot, ext = t.rpartition(".")
            while t.casefold() in taken:
                t = f"{stem} ({k}).{ext}" if dot and stem else f"{legal(n)} ({k})"; k += 1
            taken.add(t.casefold())
            new[folder, n] = t
    out = {}
    for r in rels:
        parts = r.split("/")
        out[r] = "/".join(new["/".join(parts[:i]), n] for i, n in enumerate(parts))
    return out


def dst_path(job, it, r):
    """Where source file r of plan item it is (to be) at the destination."""
    if it["single"]:
        return pjoin(job["dst_loc"], job["dst"], it["dname"])
    d = it["names"][r]
    return pjoin(job["dst_loc"], it["dst_root"], d.replace("/", "\\") if job["dst_loc"] == "pc" else d)


def copy_files(job, it, rels):
    """Copy the given relative files, grouped per folder so each adb call moves many files."""
    from concurrent.futures import ThreadPoolExecutor
    src_loc, dst_loc = job["src_loc"], job["dst_loc"]
    src_root, dst_root, src_is_file = it["path"], it["dst_root"], it["single"]
    groups, renamed = {}, []
    for r in rels:
        written = it["dname"] if src_is_file else it["names"][r].rsplit("/", 1)[-1]
        if written != (it["name"] if src_is_file else r.rsplit("/", 1)[-1]):
            renamed.append(r)
        else:
            groups.setdefault(r.rsplit("/", 1)[0] if "/" in r else "", []).append(r)
    batches = []
    for d, files in groups.items():
        cur, length = [], 0
        for r in files:
            if cur and (length > 20000 or len(cur) >= 200):
                batches.append((d, cur, None)); cur, length = [], 0
            cur.append(r); length += len(r) + len(src_root) + 4
        if cur: batches.append((d, cur, None))
    batches += [(None, [r], dst_path(job, it, r)) for r in renamed]

    def src_of(r):
        return src_root if src_is_file else pjoin(src_loc, src_root, r.replace("/", "\\") if src_loc == "pc" else r)

    def dst_dir(r):
        if src_is_file: return dst_root
        p = dst_path(job, it, r)
        return os.path.dirname(p) if dst_loc == "pc" else p.rsplit("/", 1)[0]

    def do(batch):
        d, files, exact = batch   # exact: the full destination name, for a file Windows would rename
        if job["cancel"]: raise InterruptedError("Cancelled")
        target = dst_dir(files[0])
        srcs = [src_of(r) for r in files]
        if dst_loc == "pc": os.makedirs(target, exist_ok=True)
        else: sh(f"mkdir -p {q(target)}")
        if src_loc == "phone" and dst_loc == "pc":
            code, out = run_procs(job, [ADB, "pull", "-a", *srcs, exact or target])
        elif src_loc == "pc" and dst_loc == "phone":
            code, out = run_procs(job, [ADB, "push", *srcs, target + "/"])
        elif src_loc == dst_loc == "phone":
            code, out = run_procs(job, [ADB, "shell", "cp -p " + " ".join(q(x) for x in srcs) + " " + q(target + "/")])
        else:
            code, out = 0, ""
            for x in srcs:
                if job["cancel"]: raise InterruptedError("Cancelled")
                shutil.copy2(x, exact or os.path.join(target, os.path.basename(x)))
        if code:
            job["log"].append(out.strip().splitlines()[-1] if out.strip() else "copy failed")
        job["files_done"] += len(files)

    with ThreadPoolExecutor(max_workers=2) as ex:
        list(ex.map(do, batches))


_hash_lock = threading.Lock()


def phone_hash_algo():
    """sha256 if the phone has sha256sum, else md5; the PC side then hashes with the same algorithm."""
    for algo in ("sha256", "md5"):
        code, out = sh(f"command -v {algo}sum")
        if out.strip().startswith("/"):
            return algo
    raise OSError("The phone has neither sha256sum nor md5sum, so file contents can't be checked.")


def open_uncached(path):
    """Open a PC file so reads come from the drive, not Windows' memory cache: a just-written file would
    otherwise be "checked" against the copy still in RAM. None if this filesystem can't do that."""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    # read, share everything, existing file, NO_BUFFERING | SEQUENTIAL_SCAN
    h = k32.CreateFileW(path, 0x80000000, 7, None, 3, 0x20000000 | 0x08000000, None)
    if h == wintypes.HANDLE(-1).value:
        err = ctypes.get_last_error()
        if err in (1, 50, 87): return None   # not supported here
        raise OSError(err, ctypes.FormatError(err), path)
    return os.fdopen(msvcrt.open_osfhandle(h, os.O_RDONLY | os.O_BINARY), "rb", buffering=0)


def hash_files(job, loc, items, algo, side):
    """{path: hex digest, or None if it couldn't be read} for [(path, size)].
    side is "src" or "dst": bytes go into job['hashed_'+side] and reading time into job['busy_'+side]."""
    def count(n, since):
        with _hash_lock:
            job["hashed"] += n; job["hashed_" + side] += n; job["busy_" + side] += time.time() - since
    out = {}
    if loc == "pc":
        buf = mmap.mmap(-1, 1 << 20)   # page-aligned, as unbuffered reads require
        view = memoryview(buf)
        for p, _ in items:
            h = hashlib.new(algo)
            try:
                t = time.time()
                f = open_uncached(p)
                if f is None:
                    job["cached_reads"] += 1; f = open(p, "rb", buffering=0)
                with f:
                    while True:
                        if job["cancel"]: raise InterruptedError("Cancelled")
                        n = f.readinto(buf)
                        h.update(view[:n]); count(n, t); t = time.time()
                        if n < len(buf): break   # end of file (another unaligned read would fail)
                out[p] = h.hexdigest()
            except OSError:
                out[p] = None
        return out
    hexlen = hashlib.new(algo).digest_size * 2
    i = 0
    while i < len(items):
        batch, length = [], 0
        while i < len(items) and len(batch) < 100 and length < 12000:
            batch.append(items[i]); length += len(items[i][0]) + 3; i += 1
        if job["cancel"]: raise InterruptedError("Cancelled")
        t = time.time()
        code, o = run_procs(job, [ADB, "shell", f"{algo}sum " + " ".join(q(p) for p, _ in batch)])
        want = {p for p, _ in batch}
        for line in o.splitlines():
            h, _, name = line.rstrip("\r").partition("  ")
            if len(h) == hexlen and name in want: out[name] = h
        count(sum(sz for _, sz in batch), t)
    return out


def content_mismatches(job, it, rels, algo):
    """The files in rels whose content at the destination differs from the source (unreadable counts as differing)."""
    src_loc, dst_loc = job["src_loc"], job["dst_loc"]
    def at(loc, root, r):
        return pjoin(loc, root, r.replace("/", "\\") if loc == "pc" else r)
    src_p = {r: it["path"] if it["single"] else at(src_loc, it["path"], r) for r in rels}
    dst_p = {r: dst_path(job, it, r) for r in rels}
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as ex:   # read both sides at once
        fs = ex.submit(hash_files, job, src_loc, [(src_p[r], it["src_map"][r]) for r in rels], algo, "src")
        fd = ex.submit(hash_files, job, dst_loc, [(dst_p[r], it["src_map"][r]) for r in rels], algo, "dst")
        hs, hd = fs.result(), fd.result()
    for r in rels: it["hashes"][r] = (hs.get(src_p[r]), hd.get(dst_p[r]))   # kept for the receipt: no file is read twice
    return [r for r in rels if hs.get(src_p[r]) is None or hs.get(src_p[r]) != hd.get(dst_p[r])]


def scan_plan(job):
    """What each selected file/folder holds, the names it gets at the destination, and what is still to copy."""
    src_loc, dst_loc, dst = job["src_loc"], job["dst_loc"], job["dst"]
    plan = []
    if src_loc == dst_loc:
        inside = [pbase(src_loc, p) for p in job["paths"] if same_or_inside(src_loc, p, dst)]
        if inside:
            raise ValueError(f"Can't copy “{inside[0]}” into itself. Pick a folder outside it.")
    fold = str.casefold if dst_loc == "pc" else str
    tops = [pbase(src_loc, p) for p in job["paths"]]
    top_names = win_names(tops) if dst_loc == "pc" else {n: n for n in tops}
    for p in job["paths"]:
        if job["cancel"]: raise InterruptedError("Cancelled")
        name = pbase(src_loc, p)
        dname = top_names[name]
        job["name"] = name
        mtimes = {}
        src_map = file_map(src_loc, p, mtimes)
        if job.get("only") is not None:   # one half of a folder split across two drives
            src_map = {r: sz for r, sz in src_map.items() if r in job["only"]}
        single = len(src_map) == 1 and not is_dir(src_loc, p)
        if job.get("keep") and single and is_dir(dst_loc, pjoin(dst_loc, dst, dname)):
            raise ValueError(f"There's already a folder called “{dname}” at the destination.")
        dst_root = dst if single else pjoin(dst_loc, dst, dname)
        names = win_names(src_map) if dst_loc == "pc" and not single else {r: r for r in src_map}
        found = file_map(dst_loc, pjoin(dst_loc, dst, dname))   # exact sizes, for files and folders
        if single and found: found = {name: next(iter(found.values()))}
        have = {fold(r): sz for r, sz in found.items()}
        at = lambda r: fold(r if single else names[r])
        todo = [r for r, sz in src_map.items() if have.get(at(r)) != sz]     # same size already there = done (resume)
        kept_set = set()
        if job.get("keep"):   # started by the assistant: never write over a file that is already there
            kept_set = {r for r in todo if at(r) in have}
            job["kept"] += len(kept_set)
            todo = [r for r in todo if at(r) not in have]
            if any(x["name"].casefold() == name.casefold() for x in plan):
                raise ValueError(f"Two selected items are both called “{name}”; copy them one at a time.")
        if single:
            renamed = [[name, dname]] if name != dname else []
        else:
            renamed = [[f"{name}/{r}", f"{dname}/{d}"] for r, d in sorted(names.items()) if r != d or name != dname]
        plan.append(dict(path=p, name=name, dname=dname, names=names, renamed=renamed, single=single,
                         dst_root=dst_root, src_map=src_map, todo=todo, skipped=len(src_map) - len(todo),
                         mtimes=mtimes, kept_set=kept_set, copied=set(), recopied=set(), hashes={}, bad=set(), chunk_of={}))
        job["total"] += sum(src_map[r] for r in todo); job["files_total"] += len(todo)
    return plan


def make_chunks(plan, chunk_gb=0, count=0):
    """[[(item, rels), ...], ...], one inner list per chunk; chunks run across items. Files are never split.
    chunk_gb: fill each chunk up to that size, the last takes the remainder. count: that many, as even as possible."""
    files = [(it["src_map"][r], i, r) for i, it in enumerate(plan) for r in sorted(it["todo"])]
    bins = []   # [bytes, order, [(i, rel)]]
    if count:
        bins = [[0, k, []] for k in range(min(count, len(files)))]
        heap = list(bins)
        for sz, i, r in sorted(files, key=lambda f: -f[0]):   # biggest first, each into the lightest chunk
            b = heapq.heappop(heap); b[0] += sz; b[2].append((i, r)); heapq.heappush(heap, b)
    else:
        cap = chunk_gb * 1024 ** 3
        for sz, i, r in files:
            # shortcut: only the last 8 chunks are offered a file, so 100k files stay quick
            b = next((b for b in bins[-8:] if b[0] + sz <= cap), None)
            if not b:
                b = [0, len(bins), []]; bins.append(b)
            b[0] += sz; b[2].append((i, r))
    out = []
    for _, _, members in bins:
        parts = {}
        for i, r in sorted(members): parts.setdefault(i, []).append(r)
        if parts: out.append([(plan[i], rels) for i, rels in parts.items()])
    return out


def ev(job, kind, text):
    job["events"].append(dict(t=time.time(), kind=kind, text=text))


def gb(n):
    return f"{n / 1024 ** 3:.2f} GB" if n >= 1024 ** 3 else f"{n / 1024 ** 2:.1f} MB"


def hist_label(loc, path):
    return (phone_status().get("name") or "Phone") if loc == "phone" else path


def hist_start(job, plan):
    first = job["paths"][0]
    meta = dict(id=history.new_id(), kind="backup", started=time.time(), finished=None, state="running", by=job.get("by", "you"),
                src_loc=job["src_loc"], src_label=hist_label(job["src_loc"], os.path.dirname(first) if job["src_loc"] == "pc" else first),
                dst_loc=job["dst_loc"], dst=job["dst"], dst_label=job["dst"] if job["dst_loc"] == "pc" else hist_label("phone", "") + ":" + job["dst"],
                files=sum(len(it["src_map"]) for it in plan), bytes=sum(sum(it["src_map"].values()) for it in plan),
                chunk_gb=float(job.get("chunk_gb") or 0), chunk_count=int(job.get("chunk_count") or 0), chunks=[],
                check=bool(job.get("check", True)), algo=job["hash_algo"], counts={}, result=None, last_verify=None, warnings=[],
                items=[dict(name=it["name"], path=it["path"], dname=it["dname"], single=it["single"]) for it in plan],
                events=job["events"])
    job["hist"] = history.Run(meta, HIST_DIR, os.path.join(job["dst"], history.DIR_NAME) if job["dst_loc"] == "pc" else None)


def hist_lines(job, plan):
    counts, out = {}, []
    for i, it in enumerate(plan):
        for r in sorted(it["src_map"]):
            if r in it["bad"]: st = "failed"
            elif r in it["kept_set"]: st = "kept"
            elif r in it["recopied"]: st = "recopied"
            elif r in it["copied"]: st = "copied"
            elif r in it["todo"]: st = "planned"
            else: st = "skipped"
            counts[st] = counts.get(st, 0) + 1
            ln = dict(i=i, r=r, s=it["src_map"][r], m=it["mtimes"].get(r), st=st)
            if not it["single"] and it["names"][r] != r: ln["d"] = it["names"][r]
            hs, hd = it["hashes"].get(r, (None, None))
            if hs: ln.update(h=hs, v=int(hs == hd))
            out.append(ln)
        if it["renamed"]: counts["renamed"] = counts.get("renamed", 0) + len(it["renamed"])
    return out, counts


def hist_save(job, plan, final=False):
    """Write the receipt (a failure here must never stop or fail the copy)."""
    run = job.get("hist")
    if not run: return
    try:
        lines, counts = hist_lines(job, plan)
        m = run.meta
        res = job["results"]
        m.update(counts=counts, state="running" if not final else job["state"])
        if final:
            m.update(finished=time.time(), result=dict(
                ok=job["state"] == "done" and all(r["ok"] for r in res), checked=bool(res) and all(r["checked"] for r in res),
                missing=sum(r["missing_n"] for r in res), wrong=sum(r["wrong_n"] for r in res), corrupt=sum(r["corrupt_n"] for r in res),
                fixed=sum(r["fixed_n"] for r in res), kept=job["kept"], renamed=counts.get("renamed", 0), cached_reads=job["cached_reads"]),
                duration=time.time() - m["started"])
        run.save(lines)
        job["history_warnings"] = m["warnings"]
    except Exception as e:
        job["history_error"] = str(e)


_drive_dirs = {"t": 0, "v": []}


def hist_dirs():
    """The app's own receipts, plus any found on connected drives (in <drive>\\.. or <drive>\\<folder>\\..)."""
    if time.time() - _drive_dirs["t"] > 5:
        found = []
        for d in drives():
            try:
                cands = [d["path"]] + [e.path for e in os.scandir(d["path"]) if e.is_dir(follow_symlinks=False)]
            except OSError:
                continue
            found += [os.path.join(c, history.DIR_NAME) for c in cands if os.path.isdir(os.path.join(c, history.DIR_NAME))]
        _drive_dirs.update(t=time.time(), v=found)
    return [HIST_DIR] + _drive_dirs["v"]


def run_verify(job, meta):
    """Check every file a receipt lists against what is on the backup now: it exists, its size, and its content
    (read from the disk). With the phone connected, also list what is on the phone but in no receipt."""
    job.update(procs=set(), log=[], hashed=0, hashed_src=0, hashed_dst=0, busy_src=0, busy_dst=0, cached_reads=0,
               hash_total=0, hash_total_src=0, hash_total_dst=0, t_hash=0, state="scanning", verify={})
    loc, algo = meta.get("dst_loc") or "pc", meta.get("algo") or "sha256"
    try:
        rows = list(history.lines(dict(meta)))
        want, other = [], 0
        for ln in rows:
            sp, dp = history.paths(meta, ln)
            if ln.get("st") in history.COPIED and dp: want.append((ln, sp, dp))
            else: other += 1
        if want and loc == "pc":
            root = os.path.splitdrive(want[0][2])[0] + "\\"
            if not os.path.isdir(meta["dst"] or root):
                raise OSError(f"The backup isn't connected: {meta['dst'] or root} can't be found.")
        elif want and phone_status()["state"] != "ok":
            raise OSError("The phone holding the backup isn't connected.")
        missing, size_diff, todo = [], [], []
        for ln, sp, dp in want:
            if job["cancel"]: raise InterruptedError("Cancelled")
            try:
                size = os.path.getsize(dp) if loc == "pc" else ln["s"]   # a phone backup is checked by content alone
            except OSError:
                missing.append(dp); continue
            if size != ln["s"]: size_diff.append(f"{dp}  (is {size}, was {ln['s']})")
            else: todo.append((ln, dp))
        total = sum(ln["s"] for ln, _ in todo)
        job.update(hash_total=total, hash_total_dst=total, state="checking contents", t_hash=time.time())
        have = [(ln, dp) for ln, dp in todo if ln.get("h")]
        hd = hash_files(job, loc, [(dp, ln["s"]) for ln, dp in have], algo, "dst")
        differs = [dp for ln, dp in have if hd.get(dp) and hd[dp] != ln["h"]]
        unreadable = [dp for ln, dp in have if hd.get(dp) is None and (loc == "phone" or os.path.exists(dp))]
        if loc == "phone": missing += [dp for ln, dp in have if hd.get(dp) is None]; unreadable = []
        v = dict(checked=len(todo), size_only=len(todo) - len(have), not_expected=other, dst=meta["dst"],
                 missing=missing[:500], missing_n=len(missing), size_differs=size_diff[:500], size_differs_n=len(size_diff),
                 content_differs=differs[:500], content_differs_n=len(differs), unreadable=unreadable[:500], unreadable_n=len(unreadable),
                 cached_reads=job["cached_reads"], phone=None)
        if meta.get("src_loc") == "phone" and not job.get("no_phone") and phone_status()["state"] == "ok":
            job["state"] = "listing the phone"
            cat, listed, new, weak = history.catalogue(history.runs(hist_dirs())), 0, [], 0
            for it in meta["items"]:
                for r in file_map("phone", it["path"]):
                    p = it["path"] if it["single"] else it["path"].rstrip("/") + "/" + r
                    listed += 1; e = cat.get(history._key("phone", p))
                    if not e: new.append(p)
                    elif not e["v"]: weak += 1
            v["phone"] = dict(listed=listed, not_backed_up=new[:500], not_backed_up_n=len(new), unverified_n=weak)
        v["ok"] = not (missing or size_diff or differs or unreadable)
        job["verify"] = v
        job["state"] = "done"
        text = (f"Verified {v['checked']} file(s) against the receipt: " +
                ("all there and matching" if v["ok"] else f"{len(missing)} missing, {len(size_diff)} wrong size, {len(differs)} different content, {len(unreadable)} unreadable"))
        meta = {k: x for k, x in meta.items() if not k.startswith("_")}
        meta["last_verify"] = dict(t=time.time(), ok=v["ok"], checked=v["checked"], missing=len(missing), size_differs=len(size_diff),
                                   content_differs=len(differs), unreadable=len(unreadable))
        meta["events"] = meta.get("events", []) + [dict(t=time.time(), kind="verify", text=text)]
        drive = os.path.join(meta["dst"], history.DIR_NAME) if loc == "pc" and meta.get("dst") and os.path.isdir(meta["dst"]) else None
        history.Run(meta, HIST_DIR, drive).save(rows)
        note("app", "job", text)
    except InterruptedError:
        job["state"] = "cancelled"
    except Exception as e:
        job["errors"].append(str(e)); job["state"] = "failed"
    job["finished_at"] = time.time()


def start_verify(key, by="you", no_phone=False):
    """Verify the run with this id, or every run that backed up into/out of this folder. Returns the job ids."""
    all_runs = history.runs(hist_dirs())
    m = history.pick(all_runs, key)
    metas = [m] if m else []
    if not m:
        want = os.path.normcase(os.path.abspath(key)).rstrip("\\") if not key.startswith("/") else key
        metas = [x for x in all_runs if x.get("kind") != "deletion" and x.get("dst") and
                 os.path.normcase(os.path.abspath(x["dst"])).rstrip("\\").startswith(want)]
    if not metas: raise ValueError("No history run or backup folder matches that.")
    jobs = []
    for x in metas:
        j = new_job(kind="verify", dst=x["dst_label"], by=by, no_phone=no_phone)
        j["name"] = "Verify"
        j["state"] = "scanning"
        jobs.append((j, x))
    threading.Thread(target=lambda: [run_verify(j, x) for j, x in jobs], daemon=True).start()
    return [j["id"] for j, _ in jobs]


def public_run(m):
    return {k: v for k, v in m.items() if not k.startswith("_")}


def chunk_bytes(chunk):
    return sum(it["src_map"][r] for it, rels in chunk for r in rels)


PLAN_CACHE = {}


def preview_chunks(b):
    """The chunk sizes a copy with these settings would have, for the Copy to... window."""
    key = json.dumps([b[k] for k in ("src_loc", "paths", "dst_loc", "dst")] + [bool(b.get("keep"))])
    hit = PLAN_CACHE.get(key)
    if not hit or time.time() - hit[0] > 60:   # dragging the slider must not rescan the phone
        job = dict(b, cancel=False, total=0, files_total=0, kept=0, name="", only=None)
        plan = scan_plan(job)
        PLAN_CACHE.clear()
        hit = PLAN_CACHE[key] = (time.time(), plan)
    plan = hit[1]
    gb, count = float(b.get("chunk_gb") or 0), int(b.get("chunk_count") or 0)
    chunks = make_chunks(plan, gb, count) if gb > 0 or count > 0 else []
    return {"chunks": [chunk_bytes(c) for c in chunks], "files": sum(len(it["todo"]) for it in plan),
            "total": sum(it["src_map"][r] for it in plan for r in it["todo"])}


def run_backup(job):
    """Scan -> copy (whole or in chunks) -> verify sizes -> check contents, for each selected file/folder."""
    src_loc, dst_loc, dst = job["src_loc"], job["dst_loc"], job["dst"]
    chunk_gb, count = float(job.get("chunk_gb") or 0), int(job.get("chunk_count") or 0)
    chunking = chunk_gb > 0 or count > 0
    check = job.get("check", True)
    job.update(events=[], procs=set(), log=[], files_done=0, results=[], chunk_i=0, chunk_n=0, chunk_sizes=[], files_total=0,
               hashed=0, hash_total=0, hash_algo="", note="", t_hash=0, kept=0, cached_reads=0,
               hashed_src=0, hashed_dst=0, busy_src=0, busy_dst=0)
    plan, chunks = [], []
    try:
        algo = "sha256"
        if check and "phone" in (src_loc, dst_loc):
            algo = phone_hash_algo()
        job["hash_algo"] = algo
        job["state"] = "scanning"
        plan = scan_plan(job)
        chunks = make_chunks(plan, chunk_gb, count) if chunking else [[(it, sorted(it["todo"]))] for it in plan if it["todo"]]
        sizes = [chunk_bytes(c) for c in chunks] if chunking else []
        job.update(state="copying", chunk_sizes=sizes, chunk_n=len(sizes), t0=time.time())
        hist_start(job, plan)
        job["hist"].meta["chunks"] = [dict(bytes=b, files=sum(len(rels) for _, rels in c), retried=0, failed=0) for b, c in zip(sizes, chunks)]
        for ci, c in enumerate(chunks):
            for it, rels in c:
                for r in rels: it["chunk_of"][r] = ci
        ev(job, "scan", f"Scanned {sum(len(it['src_map']) for it in plan)} file(s): {job['files_total']} to copy, "
           f"{sum(it['skipped'] for it in plan)} already there" + (f", {job['kept']} different ones left alone" if job["kept"] else ""))
        if chunking: ev(job, "plan", f"{len(sizes)} chunk(s): " + ", ".join(gb(b) for b in sizes))
        hist_save(job, plan)
        for ci, chunk in enumerate(chunks):
            if job["cancel"]: raise InterruptedError("Cancelled")
            job.update(chunk_i=ci)
            size = chunk_bytes(chunk)
            stop = threading.Event()
            roots = [pjoin(dst_loc, dst, it["dname"]) for it, _ in chunk]
            targets = [dst_path(job, it, r) for it, rels in chunk for r in rels] if dst_loc == "pc" else []
            base0 = 0 if dst_loc == "pc" else sum(bytes_at(dst_loc, x) for x in roots if exists(dst_loc, x))

            def watch(base0=base0, cap=size, roots=roots, targets=targets, stop=stop):
                while not stop.wait(1.5):
                    try:
                        if dst_loc == "pc":   # stat only the files this chunk is writing
                            got = sum(os.path.getsize(t) for t in targets if os.path.exists(t))
                        else:                 # du on the phone
                            got = sum(bytes_at(dst_loc, x) for x in roots) - base0
                        job["cur"] = max(0, min(got, cap))
                    except OSError: pass
            threading.Thread(target=watch, daemon=True).start()
            try:
                for it, rels in chunk:
                    job["name"] = it["name"]
                    whole = (not chunking and job.get("only") is None and len(rels) == len(it["src_map"]) and not it["single"]
                             and not it["renamed"] and not exists(dst_loc, it["dst_root"]))
                    if whole:   # nothing there yet: one adb call for the whole folder is fastest
                        code, out = run_procs(job, [ADB, "pull", "-a", it["path"], it["dst_root"]] if src_loc == "phone" and dst_loc == "pc"
                                              else [ADB, "push", it["path"], it["dst_root"]] if src_loc == "pc" and dst_loc == "phone"
                                              else [ADB, "shell", f"cp -rp {q(it['path'])} {q(it['dst_root'])}"] if src_loc == dst_loc == "phone"
                                              else ["cmd", "/c", "exit", "0"])
                        if src_loc == dst_loc == "pc":
                            shutil.copytree(it["path"], it["dst_root"], dirs_exist_ok=True)
                        if code: job["log"].append(out.strip().splitlines()[-1] if out.strip() else "copy failed")
                        job["files_done"] += len(rels)
                    else:
                        copy_files(job, it, rels)
            finally:
                stop.set()
            job["done"] += size; job["cur"] = 0
            for it, rels in chunk: it["copied"].update(rels)
            if chunking:   # check this chunk landed before moving on; retry anything missing once
                job["state"] = "verifying chunk"
                retried = 0
                for it, rels in chunk:
                    got = sizes_at_dst(job, it)
                    bad = [r for r in rels if got.get(r) != it["src_map"][r]]
                    if bad:
                        copy_files(job, it, bad)
                        it["recopied"].update(bad); retried += len(bad)
                job["state"] = "copying"
                job["hist"].meta["chunks"][ci]["retried"] = retried
                ev(job, "chunk", f"Chunk {ci + 1} of {len(chunks)} copied ({gb(size)}, {job['hist'].meta['chunks'][ci]['files']} files)"
                   + (f"; {retried} file(s) were missing or the wrong size and were copied again" if retried else ""))
                hist_save(job, plan)
        # final verification: every source file must be at the destination with the same size
        job["state"] = "verifying"
        hist_save(job, plan)
        checks = []
        for it in plan:
            target = pjoin(dst_loc, dst, it["dname"])
            got = sizes_at_dst(job, it)
            missing = [r for r in it["src_map"] if r not in got]
            wrong = [r for r in it["src_map"] if r in got and got[r] != it["src_map"][r]]
            res = dict(name=it["name"], target=target, files=len(it["src_map"]),
                       bytes=sum(it["src_map"].values()), skipped=it["skipped"],
                       missing=missing[:500], missing_n=len(missing),
                       wrong=wrong[:500], wrong_n=len(wrong), checked=False,
                       renamed=it["renamed"][:500], renamed_n=len(it["renamed"]),
                       corrupt=[], corrupt_n=0, fixed_n=0, ok=not missing and not wrong)
            job["results"].append(res)
            it["bad"].update(missing, wrong)
            if check:   # only files that are there at the right size can be compared by content
                checks.append((it, res, [r for r in it["src_map"] if got.get(r) == it["src_map"][r]]))
        if check:
            job["hash_total"] = sum(2 * it["src_map"][r] for it, _, rels in checks for r in rels)
            ev(job, "check", f"Checking the contents of {sum(len(rels) for _, _, rels in checks)} file(s) on both sides")
            job.update(state="checking contents", t_hash=time.time())
            for it, res, rels in checks:
                bad = content_mismatches(job, it, rels, algo)
                fixed = 0
                redo = [r for r in bad if not job.get("keep") or r in it["todo"]]
                job["kept"] += len(bad) - len(redo)
                if redo:   # changed in transit (or an old same-size file that differs): copy again once, then re-check
                    job["note"] = f"Copying {len(redo):,} changed file{'s' if len(redo) != 1 else ''} again…"
                    files_done = job["files_done"]
                    copy_files(job, it, redo)
                    job["files_done"] = files_done
                    it["recopied"].update(redo)
                    ev(job, "recopied", f"{len(redo)} file(s) changed on the way and were copied again")
                    job["note"] = ""
                    job["hash_total"] += sum(2 * it["src_map"][r] for r in redo)
                    still = content_mismatches(job, it, redo, algo)
                    fixed = len(redo) - len(still)
                    bad = [r for r in bad if r not in redo] + still
                it["bad"].update(bad)
                res.update(checked=True, corrupt=bad[:500], corrupt_n=len(bad), fixed_n=fixed,
                           ok=res["ok"] and not bad)
        job["state"] = "done"
    except InterruptedError:
        for p in list(job["procs"]):
            try: p.kill()
            except OSError: pass
        job["state"] = "cancelled"
        ev(job, "cancelled", "Stopped before it finished")
    except Exception as e:
        job["errors"].append(str(e)); job["state"] = "failed"
        ev(job, "failed", str(e))
    job["finished_at"] = time.time()
    n_renamed = sum(len(it["renamed"]) for it in plan)
    if n_renamed: ev(job, "renamed", f"{n_renamed} name(s) were changed because Windows can't keep them (the old and new names are in the file list)")
    if job["state"] == "done":
        n_bad = sum(len(it["bad"]) for it in plan)
        ev(job, "done", f"Finished: {n_bad} file(s) are missing or different" if n_bad
           else "Finished: everything arrived" + (" and matched byte for byte" if check else ""))
    for ci, c in enumerate(chunks):
        if chunking and job.get("hist"): job["hist"].meta["chunks"][ci]["failed"] = sum(1 for it, rels in c for r in rels if r in it["bad"])
    hist_save(job, plan, final=True)
    ok = job["state"] == "done" and all(r["ok"] for r in job["results"])
    note("app", "job", f"Copy to {dst}: " + ("copied and checked" if ok else "finished with problems" if job["state"] == "done" else job["state"])
         + (f"; {job['kept']} different file(s) already there were left alone" if job["kept"] else ""))
    renamed = [x for r in job["results"] for x in r["renamed"]]
    if renamed:
        n = sum(r["renamed_n"] for r in job["results"])
        note("app", "job", f"Windows can't keep {n} name(s), so they were saved as: "
             + "; ".join(f"{a} → {b}" for a, b in renamed[:20]) + (f"; and {n - 20} more" if n > 20 else ""))
    if job["state"] != "done":   # don't leave adb running after a cancel or failure
        for p in list(job["procs"]):
            try: p.kill()
            except OSError: pass


def sizes_at_dst(job, it):
    """{source rel: size found at the destination}, looking under the names the files were written as."""
    dst_loc = job["dst_loc"]
    got = file_map(dst_loc, pjoin(dst_loc, job["dst"], it["dname"]))
    if it["single"]:
        return {it["name"]: next(iter(got.values()))} if got else {}
    fold = str.casefold if dst_loc == "pc" else str
    have = {fold(r): sz for r, sz in got.items()}
    return {r: have[fold(d)] for r, d in it["names"].items() if fold(d) in have}


# ============================================================ cache: thumbnails / raw phone files
_pull_sem = threading.Semaphore(3)
_pull_locks, _pull_locks_lock = {}, threading.Lock()


def local_copy(loc, path, mtime=""):
    if loc == "pc":
        return path
    key = hashlib.md5(f"{path}|{mtime}".encode()).hexdigest()[:16]
    d = os.path.join(CACHE, "files", key); local = os.path.join(d, pbase("phone", path))
    with _pull_locks_lock:
        lock = _pull_locks.setdefault(local, threading.Lock())
    with lock:   # two requests for the same file (preview + thumbnail) must not pull into one .part
        if os.path.exists(local):
            return local
        os.makedirs(d, exist_ok=True)
        with _pull_sem:
            code, out = adb("pull", "-a", path, local + ".part")
            if code:
                raise OSError(out)
            os.replace(local + ".part", local)
    return local


def thumbnail(loc, path, mtime, size):
    key = hashlib.md5(f"{loc}|{path}|{mtime}|{size}".encode()).hexdigest()
    out = os.path.join(CACHE, "thumbs", key + ".jpg")
    if not os.path.exists(out):
        os.makedirs(os.path.dirname(out), exist_ok=True)
        im = Image.open(local_copy(loc, path, mtime))
        im = ImageOps.exif_transpose(im); w, h = im.size
        im.thumbnail((size, size))
        if im.mode not in ("RGB", "L"):
            bg = Image.new("RGB", im.size, (32, 32, 32)); bg.paste(im, mask=im.convert("RGBA").split()[-1]); im = bg
        im.save(out, "JPEG", quality=85)
        with open(out + ".dim", "w") as f: f.write(f"{w}x{h}")
    return out


# ============================================================ HTTP API
PROPS = {}
LAST_PING = {"t": time.time(), "seen": False}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body=b"", ctype="application/json", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items(): self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD": self.wfile.write(body)

    def js(self, obj, code=200):
        self.send(code, json.dumps(obj).encode())

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def authed(self, qs, path):
        sent = self.headers.get("X-Token") or qs.get("t", [""])[0]
        return sent == TOKEN or (sent == AGENT_TOKEN and path in (AGENT_GET if self.command == "GET" else AGENT_POST))

    def do_GET(self):
        u = urlparse(self.path); qs = parse_qs(u.query); g = lambda k, d="": qs.get(k, [d])[0]
        if u.path == "/" and g("t") == TOKEN:   # the page carries the window's token, so it needs it too
            with open(os.path.join(HERE, "ui.html"), "rb") as f:
                return self.send(200, f.read().replace(b"__TOKEN__", TOKEN.encode()), "text/html; charset=utf-8")
        if u.path == "/icon.png":   # the window's taskbar icon; no token needed, it's a public image
            with open(os.path.join(HERE, "icon.png"), "rb") as f:
                return self.send(200, f.read(), "image/png")
        if not self.authed(qs, u.path):
            return self.js({"error": "forbidden"}, 403)
        try:
            if u.path == "/api/history/runs":
                return self.js({"runs": [public_run(m) for m in history.runs(hist_dirs())]})
            if u.path == "/api/history/run":
                m = history.pick(history.runs(hist_dirs()), g("id"))
                if not m: return self.js({"error": "gone", "message": "No such run."}, 404)
                rows, n = history.page(m, g("q"), g("status"), int(g("offset", "0")), int(g("limit", "200")))
                return self.js({"run": public_run(m), "rows": rows, "total": n})
            if u.path == "/api/history/find":
                return self.js({"hits": history.find(history.runs(hist_dirs()), g("q"), g("date"))})
            if u.path == "/api/agent/state":
                return self.js({"view": AGENT["view"] if window_open() else None, "window": window_open(), "paused": AGENT["paused"],
                                "jobs": [job_summary(j) for j in list(JOBS.values())],
                                "unread": sum(e["who"] == "you" and e["seq"] > AGENT["read"] for e in list(LOG))})
            if u.path == "/api/agent/inbox":
                with AG:
                    after = 0 if g("all") else AGENT["read"]
                    out = [e for e in LOG if e["seq"] > after and (g("all") or e["who"] == "you")]
                    AGENT["read"] = AGENT["seq"]
                return self.js({"messages": out})
            if u.path == "/api/agent/du":   # size of everything directly inside a phone folder, one adb call
                _, out = sh(f"du -s -k {q(dslash(g('path')))}* 2>/dev/null")
                rows = [{"name": pbase("phone", p), "bytes": int(k) * 1024}
                        for k, _, p in (l.partition("\t") for l in out.splitlines()) if k.isdigit() and p]
                note("assistant", "look", f"Measured phone:{g('path')}")
                return self.js({"rows": sorted(rows, key=lambda r: -r["bytes"])})
            if u.path == "/api/ping":
                LAST_PING.update(t=time.time(), seen=True); return self.js({"ok": True})
            if u.path == "/api/status":
                return self.js({"phone": phone_status(), "drives": drives(), "folders": known_folders(),
                                "admin": bool(ctypes.windll.shell32.IsUserAnAdmin())})
            if u.path == "/api/list":
                loc, path = g("loc"), g("path")
                if loc == "phone" and phone_status()["state"] != "ok":
                    return self.js({"error": "phone", "message": "Your phone isn't connected."}, 409)
                if self.headers.get("X-Token") == AGENT_TOKEN:
                    note("assistant", "look", f"Looked in {'phone:' if loc == 'phone' else ''}{path}")
                return self.js({"rows": list_dir(loc, path)})
            if u.path == "/api/job":
                j = JOBS.get(g("id"))
                return self.js(public_job(j) if j else {"error": "gone"})
            if u.path == "/api/props":
                st = PROPS.get(g("id"))
                return self.js({k: v for k, v in st.items() if k != "stop"} if st else {"error": "gone"})
            if u.path == "/api/breakdown":
                st = BREAKDOWNS.get(g("id"))
                if not st: return self.js({"error": "gone"})
                return self.js({k: v for k, v in st.items() if k != "stop"} | {"kids": sorted(st["kids"], key=lambda x: -x["bytes"])})
            if u.path == "/api/thumb":
                p = thumbnail(g("loc"), g("path"), g("m"), int(g("s", "256")))
                dim = open(p + ".dim").read() if os.path.exists(p + ".dim") else ""
                with open(p, "rb") as f:
                    return self.send(200, f.read(), "image/jpeg", {"X-Dimensions": dim})
            if u.path == "/api/raw":
                loc, path = g("loc"), g("path")
                local = local_copy(loc, path, g("m"))
                limit = int(g("limit", "0") or 0)
                ctype = mimetypes.guess_type(local)[0] or "application/octet-stream"
                size = os.path.getsize(local)
                with open(local, "rb") as f:
                    if limit:
                        return self.send(200, f.read(limit), ctype)
                    self.send_response(200)
                    self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(size))
                    self.send_header("Content-Disposition", f"inline; filename*=UTF-8''{os.path.basename(local)}")
                    self.end_headers()
                    shutil.copyfileobj(f, self.wfile, 1 << 20)
                return
            return self.js({"error": "not found"}, 404)
        except Exception as e:
            return self.js({"error": "failed", "message": str(e)}, 500)

    def do_POST(self):
        u = urlparse(self.path); qs = parse_qs(u.query)
        if not self.authed(qs, u.path):
            return self.js({"error": "forbidden"}, 403)
        try:
            b = self.body()
            if u.path == "/api/agent/sync":
                return self.js(agent_sync(b))
            if u.path == "/api/agent/do":
                return self.js(agent_do(b))
            if u.path == "/api/agent/ack":
                with AG:
                    c = AGENT["cmds"].get(b.get("cid"))
                    if c: c["result"] = dict(b["result"], shown=True); AG.notify_all()
                return self.js({"ok": True})
            if u.path == "/api/agent/note":
                note("you", "note", str(b["text"])[:2000]); return self.js({"ok": True})
            if u.path == "/api/backup":
                job = new_job(kind="backup", src_loc=b["src_loc"], paths=b["paths"], dst_loc=b["dst_loc"],
                              dst=b["dst"], chunk_gb=b.get("chunk_gb", 0), chunk_count=b.get("chunk_count", 0), dst_title=b.get("dst_title", ""),
                              check=b.get("check", True))
                if b.get("agent"):   # the window pressing "Copy here" for the assistant
                    job.update(by="assistant", keep=True, check=b["agent"].get("check", True))
                else:
                    note("you", "do", f"Started a copy to {b['dst']}")
                threading.Thread(target=run_backup, args=(job,), daemon=True).start()
                return self.js({"id": job["id"]})
            if u.path == "/api/rerun":   # "Copy missing files" for a split half: same files, same drive
                old = JOBS.get(b["id"])
                if not old:
                    return self.js({"error": "gone", "message": "That copy is too old to repeat. Start it again from Breakdown storage."}, 410)
                job = new_job(**{k: old.get(k) for k in ("kind", "src_loc", "paths", "dst_loc", "dst", "chunk_gb", "chunk_count", "dst_title", "only", "check")})
                threading.Thread(target=run_backup, args=(job,), daemon=True).start()
                return self.js({"id": job["id"]})
            if u.path == "/api/history/verify":
                who = "assistant" if self.headers.get("X-Token") == AGENT_TOKEN else "you"
                try: ids = start_verify(b["id"], who, bool(b.get("no_phone")))
                except ValueError as e: return self.js({"error": "none", "message": str(e)}, 404)
                note(who, "do", f"Started verifying {b['id']} against its history")
                return self.js({"jobs": ids})
            if u.path == "/api/history/record_deletion":
                loc, base = b["src_loc"], b.get("path") or ""
                files = [f if f.startswith("/") or (len(f) > 1 and f[1] == ":") else pjoin(loc, base, f) for f in b["files"]]
                out = history.record_deletion(history.runs(hist_dirs()), HIST_DIR, loc, hist_label(loc, base), base, files, bool(b.get("force")))
                note("assistant" if self.headers.get("X-Token") == AGENT_TOKEN else "you", "do",
                     f"Recorded {out['files']} deleted file(s)" if out["recorded"] else f"Refused to record a deletion: {out['unverified_n']} file(s) have no content-verified copy")
                return self.js(out)
            if u.path == "/api/history/import":
                try: out = history.import_fingerprints(b["path"], HIST_DIR)
                except (OSError, ValueError) as e: return self.js({"error": "import", "message": str(e)}, 400)
                note("assistant" if self.headers.get("X-Token") == AGENT_TOKEN else "you", "do", f"Imported {out['files']} files from {os.path.basename(b['path'])} into the history")
                return self.js(out)
            if u.path == "/api/plan":
                try: return self.js(preview_chunks(b))
                except ValueError as e: return self.js({"error": "plan", "message": str(e)}, 400)
            if u.path == "/api/split_backup":
                # Back up one PC folder across two drives: fill the first, put the rest on the second.
                src, dsts = b["path"], b["dsts"]
                sizes = file_map("pc", src)
                room = shutil.disk_usage(dsts[0]).free - KEEP_FREE
                first, rest = split_by_space(sizes, room)
                if sum(sizes[r] for r in rest) > shutil.disk_usage(dsts[1]).free - KEEP_FREE:
                    return self.js({"error": "space", "message": "Those two drives don't have room for it together any more."}, 409)
                ids = []
                for d, part in ((dsts[0], first), (dsts[1], rest)):
                    if not part: continue
                    dst = os.path.join(d, "Backup"); os.makedirs(dst, exist_ok=True)
                    job = new_job(kind="backup", src_loc="pc", paths=[src], dst_loc="pc", dst=dst, chunk_gb=0,
                                  dst_title=drive_label(d), only=part, check=True)
                    ids.append({"id": job["id"], "dst": dst, "title": drive_label(d), "files": len(part),
                                "bytes": sum(sizes[r] for r in part)})
                # one after the other, so the source drive isn't read twice at once
                threading.Thread(target=lambda: [run_backup(JOBS[i["id"]]) for i in ids], daemon=True).start()
                return self.js({"parts": ids})
            if u.path == "/api/breakdown":
                bid = secrets.token_hex(6)
                st = BREAKDOWNS[bid] = dict(path=b["path"], kids=[], scanned=0, denied=0, done=False, stop=False)
                threading.Thread(target=breakdown, args=(b["path"], st), daemon=True).start()
                return self.js({"id": bid})
            if u.path == "/api/elevate":   # relaunch this app with admin rights so Breakdown can read protected folders
                if any(not j["finished_at"] for j in list(JOBS.values())):
                    return self.js({"error": "busy", "message": "A copy is still running. Wait for it to finish, then try again."}, 409)
                shell32 = ctypes.windll.shell32
                shell32.ShellExecuteW.restype = ctypes.c_void_p   # an HINSTANCE; <= 32 means failure
                r = shell32.ShellExecuteW(None, "runas", sys.executable, subprocess.list2cmdline([os.path.abspath(sys.argv[0])] + sys.argv[1:]), HERE, 1) or 0
                if r <= 32:
                    return self.js({"error": "elevate", "message": f"Phone Transfer wasn't restarted (Windows said no, or it failed; code {r})."}, 500)
                # the elevated copy is starting with its own window; step aside once this reply is out
                threading.Timer(1.5, lambda: (clear_state(), os._exit(0))).start()
                return self.js({"ok": True})
            if u.path == "/api/breakdown_stop":
                if b.get("id") in BREAKDOWNS: BREAKDOWNS.pop(b["id"])["stop"] = True
                return self.js({"ok": True})
            if u.path == "/api/cancel":
                if b["id"] in JOBS and b.get("by") != "assistant":
                    note("you", "do", f"Cancelled a copy to {JOBS[b['id']].get('dst', '')}")
                cancel_job(b["id"])
                return self.js({"ok": True})
            if u.path == "/api/mkdir":
                loc, path, name = b["loc"], b["path"], b.get("name") or "New folder"
                if exists(loc, pjoin(loc, path, name)):
                    name = unique_name(loc, path, name)
                if loc == "pc":
                    os.makedirs(pjoin(loc, path, name))
                else:
                    code, out = sh(f"mkdir -p {q(pjoin(loc, path, name))}")
                    if code: raise OSError(out)
                return self.js({"name": name})
            if u.path == "/api/rename":
                loc, path, old, new = b["loc"], b["path"], b["old"], b["new"].strip()
                if not new or any(c in new for c in '\\/:*?"<>|'):
                    return self.js({"error": "bad", "message": 'A name can\'t contain \\ / : * ? " < > |'}, 400)
                if new != old and exists(loc, pjoin(loc, path, new)) and new.lower() != old.lower():
                    return self.js({"error": "exists", "message": f"There's already an item named \"{new}\" here."}, 409)
                if loc == "pc":
                    os.rename(pjoin(loc, path, old), pjoin(loc, path, new))
                else:
                    code, out = sh(f"mv {q(pjoin(loc, path, old))} {q(pjoin(loc, path, new))}")
                    if code: raise OSError(out)
                return self.js({"ok": True})
            if u.path == "/api/delete":
                loc, paths = b["loc"], b["paths"]
                errs = []
                if loc == "pc":
                    try: recycle_bin(paths)
                    except OSError as e: errs.append(str(e))
                else:
                    for p in paths:
                        try: remove("phone", p)
                        except OSError as e: errs.append(f"{pbase('phone', p)}: {e}")
                return self.js({"errors": errs})
            if u.path == "/api/open":
                loc, path = b["loc"], b["path"]
                os.startfile(local_copy(loc, path, b.get("m", "")))
                return self.js({"ok": True})
            if u.path == "/api/reveal":
                subprocess.Popen(["explorer", b["path"]], creationflags=NOWIN)
                return self.js({"ok": True})
            if u.path == "/api/props":
                pid = secrets.token_hex(6)
                st = PROPS[pid] = dict(files=0, dirs=0, bytes=0, done=False, stop=False, t=time.time())

                def work():
                    for p in b["paths"]:
                        if st["stop"]: break
                        try:
                            if b["loc"] == "phone" or os.path.isdir(p):
                                count_tree(b["loc"], p, st)
                            else:
                                st["files"] += 1; st["bytes"] += os.path.getsize(p)
                        except Exception as e:
                            st["error"] = str(e)
                    st["done"] = True
                threading.Thread(target=work, daemon=True).start()
                return self.js({"id": pid})
            if u.path == "/api/props_stop":
                if b.get("id") in PROPS: PROPS.pop(b["id"])["stop"] = True
                return self.js({"ok": True})
            return self.js({"error": "not found"}, 404)
        except Exception as e:
            return self.js({"error": "failed", "message": str(e)}, 500)


# ============================================================ launch
def find_edge():
    for base in (os.environ.get("ProgramFiles(x86)", ""), os.environ.get("ProgramFiles", ""),
                 os.environ.get("LOCALAPPDATA", "")):
        p = os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe")
        if os.path.exists(p):
            return p
    return None


def main():
    if not ADB:
        ctypes.windll.user32.MessageBoxW(0, "Put Android 'platform-tools' next to phone_transfer.py.",
                                         "Phone Transfer", 0x10)
        return
    adb("start-server")
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    url = f"http://127.0.0.1:{port}/?t={TOKEN}"
    write_state(port)
    edge = find_edge()
    if "--no-window" not in sys.argv:
        if edge:
            subprocess.Popen([edge, f"--app={url}", "--window-size=1380,860",
                              f"--user-data-dir={os.path.join(CACHE, 'edge-profile')}", "--no-first-run",
                              "--disable-features=Translate"], creationflags=NOWIN)
        else:
            import webbrowser; webbrowser.open(url)

        def watchdog():   # quit when the window has been closed for a while
            while True:
                time.sleep(3)
                busy = any(not j["finished_at"] for j in list(JOBS.values()))
                # Edge slows timers in minimized windows to about once a minute, so allow a long gap
                if LAST_PING["seen"] and not busy and time.time() - LAST_PING["t"] > 150:
                    clear_state(); os._exit(0)
        threading.Thread(target=watchdog, daemon=True).start()
    if sys.stdout:   # None under pythonw (Start Menu / hub launch): printing there would crash
        print(f"Phone Transfer running at {url}" if "--no-window" in sys.argv else f"Phone Transfer running on port {port}", flush=True)
    try:
        server.serve_forever()
    finally:
        clear_state()


if __name__ == "__main__":
    main()

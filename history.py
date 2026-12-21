"""Receipts for every copy: what was seen on the source, where it went, and whether its content was checked.

A run is two files: <id>.run.json (who/what/when, chunks, events, result) and <id>.files.jsonl (one compact JSON
line per file), kept in the app's data folder and in <destination>\\.phone-transfer-history so they travel with
the drive. Nothing here reads the phone or the drives' files: callers hand in what they already know.

A file line: i (which selected item), r (path inside it), d (name written, only if Windows changed it),
s size, m mtime, h SHA-256 of the source, v 1 if the copy's hash matched it, st copied|skipped|recopied|kept|failed|planned.
Imported runs and deletion records carry sp / dp (full source / copy path) instead of i / r."""
import datetime, json, os, re, secrets, time

DIR_NAME = ".phone-transfer-history"
COPIED = ("copied", "skipped", "recopied")   # states in which the destination is expected to hold the file


def atomic(path, text):
    """Write so a reader (or an unplugged drive) never sees half a file."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(path + ".tmp", path)


def new_id():
    return time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)


def dumps(o):
    return json.dumps(o, separators=(",", ":"), ensure_ascii=False)


def summary(m):
    keys = ("id", "kind", "started", "finished", "state", "by", "src_loc", "src_label", "dst_loc", "dst", "dst_label",
            "files", "bytes", "chunk_gb", "chunk_count", "chunks", "check", "algo", "result", "counts", "last_verify")
    return {k: m.get(k) for k in keys}


class Run:
    """One run's record. save() is safe to call again and again; a drive that went away is noted, not fatal."""

    def __init__(self, meta, app_dir, drive_dir=None):
        self.meta, self.app_dir, self.drive_dir = meta, app_dir, drive_dir

    def save(self, lines):
        m, text = self.meta, "".join(dumps(l) + "\n" for l in lines)
        m["warnings"] = []
        if self.drive_dir:
            try:
                self._write(self.drive_dir, text)
                m["drive_copy"] = True
            except OSError as e:
                m["drive_copy"] = False
                m["warnings"].append(f"Couldn't write the copy on the drive ({e.strerror or e}); the app's own copy is complete.")
        self._write(self.app_dir, text)   # last, so it records how the drive write went

    def _write(self, d, text):
        os.makedirs(d, exist_ok=True)
        if d != self.app_dir:
            try:
                import ctypes
                ctypes.windll.kernel32.SetFileAttributesW(d, 0x2)   # hidden
            except Exception:
                pass
        atomic(os.path.join(d, self.meta["id"] + ".files.jsonl"), text)
        atomic(os.path.join(d, self.meta["id"] + ".run.json"), json.dumps(self.meta, ensure_ascii=False))
        ip = os.path.join(d, "index.json")
        try:
            with open(ip, encoding="utf-8") as f: idx = json.load(f)
        except (OSError, ValueError):
            idx = []
        atomic(ip, json.dumps([x for x in idx if x.get("id") != self.meta["id"]] + [summary(self.meta)], ensure_ascii=False))


# ------------------------------------------------------------ reading
def runs(dirs):
    """Every run found in dirs (the first has priority), newest first. Each gets _dirs: where its files are."""
    out = {}
    for d in dirs:
        try: names = os.listdir(d)
        except OSError: continue
        for n in names:
            if not n.endswith(".run.json"): continue
            try:
                with open(os.path.join(d, n), encoding="utf-8") as f: m = json.load(f)
            except (OSError, ValueError):
                continue
            out.setdefault(m["id"], dict(m, _dirs=[]))["_dirs"].append(d)
    return sorted(out.values(), key=lambda m: m["started"], reverse=True)


def pick(all_runs, key):
    """The run whose id equals or starts with key (None if none or ambiguous)."""
    hits = [m for m in all_runs if m["id"] == key] or [m for m in all_runs if m["id"].startswith(key)]
    return hits[0] if len(hits) == 1 else None


def lines(meta):
    """The run's file lines, read one at a time so big runs stay cheap."""
    for d in meta["_dirs"]:
        p = os.path.join(d, meta["id"] + ".files.jsonl")
        try:
            with open(p, encoding="utf-8") as f:
                for raw in f:
                    if raw.strip(): yield json.loads(raw)
            return
        except (OSError, ValueError):
            continue


def _join(loc, *parts):
    return "/".join(p.strip("/") if i else p.rstrip("/") for i, p in enumerate(parts)) if loc == "phone" else os.path.join(parts[0], *[x.replace("/", "\\") for x in parts[1:]])


def paths(meta, ln):
    """(source path, copy path) of a file line."""
    if "sp" in ln: return ln["sp"], ln.get("dp")
    it = meta["items"][ln["i"]]
    sp = it["path"] if it["single"] else _join(meta["src_loc"], it["path"], ln["r"])
    dp = _join(meta["dst_loc"], meta["dst"], it["dname"]) if it["single"] else _join(meta["dst_loc"], meta["dst"], it["dname"], ln.get("d") or ln["r"])
    return sp, dp


def page(meta, q="", status="", offset=0, limit=200):
    """(rows, how many match) for the run's file list; q is part of a name or hash."""
    q, rows, n = q.casefold(), [], 0
    for ln in lines(meta):
        if status and ln.get("st") != status: continue
        sp, dp = paths(meta, ln)
        if q and q not in sp.casefold() and q not in (dp or "").casefold() and not (ln.get("h") or "").startswith(q): continue
        if offset <= n < offset + limit: rows.append(dict(ln, sp=sp, dp=dp))
        n += 1
    return rows, n


def _key(loc, p):
    return (loc, p.casefold() if loc == "pc" else p)


def _day(ts):
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d") if ts else ""


def deletions(all_runs):
    """{source key: (when, run id)} from the deletion records."""
    out = {}
    for m in all_runs:
        if m.get("kind") == "deletion":
            for ln in lines(m): out[_key(m["src_loc"], ln["sp"])] = (m["started"], m["id"])
    return out


def find(all_runs, q, date="", limit=200):
    """Where is this file? One answer per source path: every run that saw it, the copy, verified or not, deleted or not."""
    q, hexq = q.casefold().strip(), bool(re.fullmatch(r"[0-9a-f]{8,64}", q.casefold().strip()))
    gone, hits = deletions(all_runs), {}
    for m in all_runs:
        if m.get("kind") == "deletion": continue
        for ln in lines(m):
            sp, dp = paths(meta=m, ln=ln)
            if not (q in sp.casefold() or q in (dp or "").casefold() or (hexq and (ln.get("h") or "").startswith(q))): continue
            if date and date not in (_day(m["started"]), _day(ln.get("m"))): continue
            k = _key(m["src_loc"], sp)
            h = hits.setdefault(k, dict(source=sp, size=ln.get("s"), mtime=ln.get("m"), sha256=ln.get("h"), where=m["src_label"], copies=[], deleted=None))
            h["copies"].append(dict(run=m["id"], when=m["started"], to=m["dst_label"], path=dp, state=ln.get("st"), verified=bool(ln.get("v"))))
            if k in gone: h["deleted"] = dict(when=gone[k][0], run=gone[k][1])
            if len(hits) >= limit: return list(hits.values())
    return list(hits.values())


def catalogue(all_runs):
    """{source key: the best entry} over every run, preferring a content-verified copy."""
    best = {}
    for m in all_runs:
        if m.get("kind") == "deletion": continue
        for ln in lines(m):
            sp, dp = paths(m, ln)
            k = _key(m["src_loc"], sp)
            old = best.get(k)
            if not old or (ln.get("v") and not old["v"]):
                best[k] = dict(v=int(bool(ln.get("v"))), run=m["id"], st=ln.get("st"), dp=dp, h=ln.get("h"))
    return best


def record_deletion(all_runs, app_dir, src_loc, src_label, source, files, force=False):
    """Write the note that the user deleted these source files elsewhere. Every file must have a content-verified
    copy in some catalogue; otherwise nothing is written (unless force, which flags them in the record)."""
    cat = catalogue(all_runs)
    rows, flagged = [], []
    for p in files:
        e = cat.get(_key(src_loc, p))
        ok = bool(e and e["v"] and e["st"] in COPIED)
        rows.append(dict(sp=p, ref=e["run"] if e else None, v=int(ok)))
        if not ok: flagged.append(p)
    out = dict(recorded=False, files=len(files), verified=len(files) - len(flagged), unverified=flagged[:500], unverified_n=len(flagged))
    if flagged and not force:
        return out
    meta = dict(id=new_id(), kind="deletion", started=time.time(), finished=time.time(), state="done", by="user", src_loc=src_loc,
                src_label=src_label, dst_loc="", dst="", dst_label="deleted from the source", files=len(rows), bytes=0,
                source=source, counts=dict(deleted=len(rows), unverified=len(flagged)), events=[
                    dict(t=time.time(), kind="deleted", text=f"{len(rows)} file(s) deleted from {source}" + (f"; {len(flagged)} had no content-verified copy" if flagged else ""))])
    drives = {os.path.join(m["dst"], DIR_NAME) for m in all_runs if m["id"] in {r["ref"] for r in rows} and m.get("dst_loc") == "pc" and m.get("dst")}
    for d in drives:   # the record travels with each backup it refers to
        if os.path.isdir(os.path.dirname(d)): Run(meta, app_dir, d).save(rows)
    Run(meta, app_dir).save(rows)
    return dict(out, recorded=True, id=meta["id"])


def import_fingerprints(path, app_dir):
    """Turn a manifest of {group, original, copy, size, sha256, copy_sha256, match} into a run."""
    with open(path, encoding="utf-8") as f: data = json.load(f)
    if isinstance(data, dict):
        data = next((v for v in data.values() if isinstance(v, list) and v and isinstance(v[0], dict) and "sha256" in v[0]), [])
    rows = [x for x in data if isinstance(x, dict) and x.get("original") and x.get("copy")]
    if not rows: raise ValueError("No file entries (original/copy/sha256) found in that file.")
    out, size, bad = [], 0, 0
    for x in rows:
        ok = bool(x.get("match")) and x.get("sha256") == x.get("copy_sha256") and bool(x.get("sha256"))
        bad += not ok
        size += x.get("size") or 0
        out.append(dict(sp=x["original"], dp=x["copy"], s=x.get("size"), h=x.get("sha256"), v=int(ok), st="copied" if ok else "failed", g=x.get("group")))
    when = os.path.getmtime(path)
    meta = dict(id=new_id(), kind="import", started=when, finished=when, state="done", by="import", src_loc="pc", src_label="Laptop (imported)",
                dst_loc="pc", dst="", dst_label=os.path.dirname(rows[0]["copy"]), files=len(out), bytes=size, check=True, algo="sha256",
                items=[], counts=dict(copied=len(out) - bad, failed=bad), result=dict(ok=not bad, failed=bad), warnings=[],
                events=[dict(t=when, kind="import", text=f"Imported {len(out)} file(s) from {os.path.basename(path)}; {bad} did not match")])
    Run(meta, app_dir).save(out)
    return summary(meta)

"""Drive the Phone Transfer window from a shell. What you do here is acted out on screen.

  python agent_cli.py status
  python agent_cli.py ls phone:DCIM
  python agent_cli.py breakdown "D:\\Photos"
  python agent_cli.py open phone:DCIM/Camera
  python agent_cli.py select phone:DCIM Camera Screenshots
  python agent_cli.py copy phone:DCIM/Camera "E:\\Phone Backup" --chunk-gb 10 --wait   (or --chunks 3)
  python agent_cli.py job JOB              (chunks, check progress, flagged and renamed files)
  python agent_cli.py history [RUN] [--files] [--q TEXT] [--status failed]
  python agent_cli.py find IMG_0042 [--date 2026-12-01]    (a name, part of a path, or a SHA-256 prefix)
  python agent_cli.py verify RUN-or-"E:\\Phone Backup" [--no-phone]
  python agent_cli.py record-deletion --source phone:DCIM/Camera --list deleted.txt [--force]   (only writes a note)
  python agent_cli.py import-fingerprints "E:\\Laptop Backup\\step2-fingerprints.json"
  python agent_cli.py watch [JOB]          (alias: wait)
  python agent_cli.py cancel JOB
  python agent_cli.py say "Camera is copied"
  python agent_cli.py inbox [--all]

Phone paths are written phone:DCIM/Camera (phone: alone is the phone's storage); "home" is This PC.
Add --json for machine-readable output. copy never writes over a file that is already at the destination.
There is deliberately no delete, move or rename."""
import argparse, json, os, subprocess, sys, tempfile, time, urllib.error, urllib.parse, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.environ.get("PHONE_TRANSFER_STATE") or os.path.join(
    os.environ.get("LOCALAPPDATA") or tempfile.gettempdir(), "PhoneTransfer", "agent.json")
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # localhost, never through a proxy


class Fail(Exception):
    pass


def call(state, route, body=None, timeout=180, **query):
    url = f"http://127.0.0.1:{state['port']}{route}"
    if query: url += "?" + urllib.parse.urlencode(query)
    req = urllib.request.Request(url, None if body is None else json.dumps(body).encode(),
                                 {"X-Token": state["token"], "Content-Type": "application/json"})
    try:
        with _opener.open(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try: msg = json.load(e)
        except ValueError: msg = {}
        raise Fail(msg.get("message") or msg.get("error") or str(e))


def running():
    """The live app's {port, token}, or None (a leftover file from a killed app doesn't answer)."""
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
        call(state, "/api/agent/state", timeout=5)
        return state
    except (OSError, ValueError, KeyError, Fail):
        return None


def connect(start=True):
    state = running()
    if state: return state
    if not start: raise Fail("Phone Transfer isn't running.")
    exe = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    subprocess.Popen([exe if os.path.exists(exe) else sys.executable, os.path.join(HERE, "phone_transfer.py")],
                     cwd=HERE, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=0x00000008 | 0x00000200)   # detached: outlives this shell
    for _ in range(60):   # wait for the window too, so the first action is visible
        time.sleep(0.5)
        state = running()
        if state and call(state, "/api/agent/state")["window"]: return state
    if state: return state
    raise Fail("Started Phone Transfer but it didn't come up.")


def parse(p):
    """'phone:DCIM' -> ('phone', '/sdcard/DCIM'); a PC path -> ('pc', absolute); 'home' -> This PC."""
    if p.lower() == "home": return "home", ""
    if p.lower().startswith("phone:"):
        rest = p[6:].replace("\\", "/").strip("/")
        if rest == "sdcard" or rest.startswith("sdcard/"): rest = rest[7:]
        if ".." in rest.split("/"): raise Fail("'..' isn't allowed in phone paths.")
        return "phone", "/sdcard" + ("/" + rest if rest else "")
    if len(p) == 2 and p[1] == ":": p += "\\"
    p = os.path.abspath(p)
    return "pc", os.path.realpath(p) if "~" in p else p   # the window shows long names, not AAYU2_~1


def split(loc, path):
    """(parent, name) of a copy source."""
    if loc == "phone":
        parent, _, name = path.rpartition("/")
        if path == "/sdcard": name = ""
    else:
        parent, name = os.path.split(path.rstrip("\\"))
    if loc == "home" or not name: raise Fail("Name a folder or file, not a whole drive or phone.")
    return parent, name


def human(n):
    for u in ("bytes", "KB", "MB", "GB"):
        if n < 1024: return f"{n:.0f} {u}" if u == "bytes" else f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.2f} TB"


def job_line(j):
    pct = 100 * j["done"] / j["total"] if j["total"] else (100 if j["state"] == "done" else 0)
    s = f"{j['id']}  {j['state']:<17} {pct:3.0f}%  {human(j['done'])} of {human(j['total'])}"
    if j["speed"]: s += f"  {human(j['speed'])}/s"
    s += f"  {j['name']} -> {j['dst']}  (by {j['by']})"
    if j["kept"]: s += f"  [{j['kept']} existing files left alone]"
    if j["bad"]: s += f"  [{j['bad']} files not right]"
    if j.get("renamed"): s += f"  [{j['renamed']} renamed for Windows]"   # .get: an app started before an update
    if j.get("chunks"): s += "  chunks: " + ", ".join(map(human, j["chunks"]))
    for x in j.get("sides") or []:
        who = "source" if x.get("side") == "src" else "copy"
        s += f"  | {who} read {human(x['done'])} of {human(x['total'])} at {human(x['speed'])}/s"
    if j["errors"]: s += "  errors: " + " | ".join(j["errors"])
    return s


def watch(state, jid, every=2.0):
    """Print progress until the job (or every job active now) has finished. Returns the last summaries."""
    wanted, last = {jid} if jid else None, ""
    while True:
        jobs = call(state, "/api/agent/state")["jobs"]
        if wanted is None: wanted = {j["id"] for j in jobs if not j["finished"]}
        mine = [j for j in jobs if j["id"] in wanted]
        if jid and not mine: raise Fail("No such job (finished jobs are forgotten after 10 minutes).")
        lines = "\n".join(map(job_line, mine))
        if lines and lines != last: print(lines, file=sys.stderr, flush=True); last = lines
        if all(j["finished"] for j in mine): return mine
        time.sleep(every)


def when(t):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t))


def run_line(m):
    r = m.get("result") or {}
    state = m["state"] if m.get("kind") == "backup" else m.get("kind", "")
    check = "" if m.get("kind") != "backup" else ("  checked" if r.get("checked") else "  not content-checked")
    chunks = f"  {len(m['chunks'])} chunks" if len(m.get("chunks") or []) > 1 else ""
    return (f"{m['id']}  {when(m['started'])}  {m['src_label']} -> {m['dst_label']}  {m['files']} files {human(m['bytes'] or 0)}  {state}"
            + ("  OK" if r.get("ok") else "  PROBLEMS" if r else "") + check + chunks + ("  verified " + when(m["last_verify"]["t"]) if m.get("last_verify") else ""))


def succeeded(j):
    return j["state"] == "done" and not j["bad"] and not j["kept"]


def run(a):
    state = connect(not a.no_start)
    if a.cmd == "status":
        s = call(state, "/api/agent/state")
        s["phone"] = call(state, "/api/status")["phone"]
        v = s["view"]
        text = [f"window: {'open' if s['window'] else 'closed'}{' (assistant paused by user)' if s['paused'] else ''}",
                f"phone: {s['phone']['state']} {s['phone'].get('name', '')}".rstrip(),
                "view: " + (f"{v['loc']} {v['path']}  selected: {', '.join(v['sel']) or 'nothing'}" if v else "-"),
                f"unread from user: {s['unread']}"] + ([job_line(j) for j in s["jobs"]] or ["no jobs"])
        return s, "\n".join(text), 0
    if a.cmd == "job":
        j = call(state, "/api/job", id=a.job)
        if j.get("error") == "gone": raise Fail("No such job (finished jobs are forgotten after 10 minutes).")
        text = [f"{j['id']}  {j['state']}  {j.get('dst', '')}"]
        if j.get("chunk_sizes"): text.append("chunks: " + ", ".join(map(human, j["chunk_sizes"])))
        if j.get("hash_total"):
            for who, k in (("source", "src"), ("copy", "dst")):
                text.append(f"{who} checked: {human(j.get('hashed_' + k, 0))} of {human(j['hash_total'] / 2)}")
        text += j.get("errors", []) + j.get("log", [])
        for r in j.get("results", []):
            text.append(f"{r['name']}: {r['files']} files, {'ok' if r['ok'] else 'NOT ok'}")
            for label, key in (("missing", "missing"), ("wrong size", "wrong"), ("content differs", "corrupt")):
                text += [f"  {label}: {x}" for x in r[key]]
                if r[key + "_n"] > len(r[key]): text.append(f"  ... {r[key + '_n'] - len(r[key])} more {label}")
            text += [f"  renamed: {was} -> {now}" for was, now in r.get("renamed", [])]
        return j, "\n".join(text), 0
    if a.cmd == "history":
        if not a.run:
            runs = call(state, "/api/history/runs")["runs"]
            return {"runs": runs}, "\n".join(run_line(m) for m in runs) or "(no history yet)", 0
        j = call(state, "/api/history/run", id=a.run, q=a.q, status=a.status, limit=a.limit if a.files or a.q or a.status else 0)
        m = j["run"]
        text = [run_line(m), f"source: {m['src_label']}   copy: {m['dst_label']}   algorithm: {m.get('algo')}   drive copy of this record: {m.get('drive_copy')}"]
        if m.get("chunks"): text.append("chunks: " + ", ".join(f"{human(c['bytes'])} ({c['files']} files" + (f", {c['retried']} re-copied" if c["retried"] else "") + (f", {c['failed']} failed" if c["failed"] else "") + ")" for c in m["chunks"]))
        text += [f"  {time.strftime('%H:%M:%S', time.localtime(e['t']))} {e['kind']}: {e['text']}" for e in m.get("events", [])]
        text += m.get("warnings", [])
        if m.get("last_verify"): text.append("last verify: " + json.dumps(m["last_verify"]))
        if a.files or a.q or a.status:
            text.append(f"files ({j['total']} match):")
            text += [f"  {r['st']:<9} {'ok ' if r.get('v') else '   '} {human(r.get('s') or 0):>10}  {r['sp']}" + (f"  ->  {r['dp']}" if r.get("dp") else "") for r in j["rows"]]
        return j, "\n".join(text), 0
    if a.cmd == "find":
        hits = call(state, "/api/history/find", q=a.query, date=a.date or "")["hits"]
        text = []
        for h in hits:
            text.append(f"{h['source']}  ({human(h['size'] or 0)}, on {h['where']})" + (f"  DELETED from the source {when(h['deleted']['when'])}" if h["deleted"] else ""))
            text += [f"    run {c['run']} {when(c['when'])}: {c['state']} -> {c['path']}  content verified: {'yes' if c['verified'] else 'NO'}" for c in h["copies"]]
        return {"hits": hits}, "\n".join(text) or "Not in any history run.", 0 if hits else 1
    if a.cmd == "verify":
        key = parse(a.target)[1] if os.path.exists(a.target) else a.target   # long names, like the receipts hold
        ids = call(state, "/api/history/verify", {"id": key, "no_phone": a.no_phone})["jobs"]
        outs, code = [], 0
        for jid in ids:
            watch(state, jid)
            j = call(state, "/api/job", id=jid)
            v = j.get("verify") or {}
            if j["state"] != "done": outs.append(f"{jid}: {j['state']} {' '.join(j.get('errors', []))}"); code = 1; continue
            outs.append(f"{j.get('dst')}: " + ("all matched" if v["ok"] else "PROBLEMS") + f" ({v['checked']} files checked, {v['size_only']} by size only)")
            for label, k in (("missing", "missing"), ("wrong size", "size_differs"), ("content differs", "content_differs"), ("unreadable", "unreadable")):
                outs += [f"  {label}: {x}" for x in v[k]]
                if v[k + "_n"] > len(v[k]): outs.append(f"  ... {v[k + '_n'] - len(v[k])} more {label}")
            p = v.get("phone")
            if p:
                outs.append(f"  phone: {p['listed']} files now; {p['not_backed_up_n']} in no history, {p['unverified_n']} only without a content check")
                outs += [f"    not backed up: {x}" for x in p["not_backed_up"]]
            code = code or (0 if v["ok"] else 1)
        return {"jobs": ids}, "\n".join(outs), code
    if a.cmd == "record-deletion":
        loc, path = parse(a.source)
        files = [l.strip() for l in (open(a.list, encoding="utf-8") if a.list != "-" else sys.stdin) if l.strip()]
        if loc == "pc": files = [os.path.realpath(f) if "~" in f else f for f in files]   # long names, like the receipts hold
        out = call(state, "/api/history/record_deletion", {"src_loc": loc, "path": path, "files": files, "force": a.force})
        text = (f"recorded {out['files']} deleted file(s) as {out['id']}" if out["recorded"] else "NOT recorded") + \
            (f"; {out['unverified_n']} had no content-verified copy" if out["unverified_n"] else "")
        return out, "\n".join([text] + [f"  unverified: {x}" for x in out["unverified"]]), 0 if out["recorded"] and not out["unverified_n"] else 1
    if a.cmd == "import-fingerprints":
        out = call(state, "/api/history/import", {"path": os.path.abspath(a.path)})
        return out, f"imported {out['files']} files as run {out['id']} ({out['counts'].get('failed', 0)} did not match)", 0
    if a.cmd in ("ls", "breakdown"):
        loc, path = parse(a.path)
        if loc == "home": raise Fail("Give a phone: or PC folder.")
        if a.cmd == "ls":
            rows = sorted(call(state, "/api/list", loc=loc, path=path)["rows"], key=lambda r: (not r["dir"], r["name"].lower()))
            return {"rows": rows}, "\n".join(f"{'<dir>' if r['dir'] else human(r['size']):>10}  {r['name']}" for r in rows) or "(empty)", 0
        if loc == "phone":
            out = call(state, "/api/agent/du", path=path, timeout=900)
        else:
            if not os.path.isdir(path): raise Fail("Not a folder: " + path)
            bid = call(state, "/api/breakdown", {"path": path})["id"]
            while True:
                out = call(state, "/api/breakdown", id=bid)
                if out.get("done") or out.get("error"): break
                time.sleep(0.5)
            call(state, "/api/breakdown_stop", {"id": bid})
            if out.get("error"): raise Fail(out["error"])
            out = {"rows": [{"name": k["name"], "bytes": k["bytes"]} for k in out["kids"]], "unreadable": out["denied"]}
        return out, "\n".join(f"{human(r['bytes']):>10}  {r['name']}" for r in out["rows"]) or "(empty)", 0
    if a.cmd == "inbox":
        out = call(state, "/api/agent/inbox", **({"all": 1} if a.all else {}))
        return out, "\n".join(f"{time.strftime('%H:%M:%S', time.localtime(m['t']))} {m['who']}: {m['text']}"
                              for m in out["messages"]) or "(nothing new)", 0
    if a.cmd in ("watch", "wait"):
        jobs = watch(state, a.job)
        return {"jobs": jobs}, "\n".join(map(job_line, jobs)) or "no active jobs", 0 if all(map(succeeded, jobs)) else 1

    if a.cmd == "say":
        body = {"action": "say", "text": " ".join(a.text)}
    elif a.cmd == "cancel":
        body = {"action": "cancel", "id": a.job}
    elif a.cmd in ("open", "select"):
        loc, path = parse(a.path)
        body = {"action": a.cmd, "loc": loc, "path": path}
        if a.cmd == "select": body["names"] = a.names
    else:
        *sources, dest = a.paths
        if not sources: raise Fail("copy needs at least one source and a destination.")
        parts = []
        for s in sources:
            loc, path = parse(s)
            parts.append((loc, *split(loc, path)))
        if len({(l, p) for l, p, _ in parts}) != 1:
            raise Fail("All sources must be in the same folder (like a selection in the window). Run one copy per folder.")
        dst_loc, dst = parse(dest)
        if dst_loc == "home": raise Fail("Pick a destination folder.")
        body = {"action": "copy", "loc": parts[0][0], "path": parts[0][1], "names": [n for _, _, n in parts],
                "dst_loc": dst_loc, "dst": dst, "chunk_gb": a.chunk_gb, "chunk_count": a.chunks, "check": not a.no_check}
    out = call(state, "/api/agent/do", body)
    if not out["ok"]:
        return out, "not done: " + out.get("why", ""), 1
    text = "ok" + ("" if out.get("shown") else " (no window open, nothing shown)")
    if out.get("job"):
        text += f"  job {out['job']}"
        if a.wait:
            out["jobs"] = watch(state, out["job"])
            return out, text + "\n" + "\n".join(map(job_line, out["jobs"])), 0 if all(map(succeeded, out["jobs"])) else 1
    return out, text, 0


def main(argv=None):
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    common.add_argument("--no-start", action="store_true", default=argparse.SUPPRESS)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, parents=[common])
    sub = ap.add_subparsers(dest="cmd", required=True)
    add = lambda name: sub.add_parser(name, parents=[common])
    add("status")
    for n in ("ls", "breakdown", "open"): add(n).add_argument("path")
    s = add("select"); s.add_argument("path", help="folder"); s.add_argument("names", nargs="+")
    c = add("copy"); c.add_argument("paths", nargs="+", help="SOURCE... DESTINATION_FOLDER")
    how = c.add_mutually_exclusive_group()
    how.add_argument("--chunk-gb", type=float, default=0, help="chunks of this many GB; the last takes the remainder")
    how.add_argument("--chunks", type=int, default=0, help="this many chunks, as even as whole files allow")
    c.add_argument("--no-check", action="store_true", help="skip comparing file contents afterwards")
    c.add_argument("--wait", action="store_true")
    for n in ("watch", "wait"): add(n).add_argument("job", nargs="?")
    h = add("history"); h.add_argument("run", nargs="?"); h.add_argument("--files", action="store_true")
    h.add_argument("--q", default=""); h.add_argument("--status", default=""); h.add_argument("--limit", type=int, default=200)
    f = add("find"); f.add_argument("query"); f.add_argument("--date")
    v = add("verify"); v.add_argument("target", help="a run id, or a backup folder"); v.add_argument("--no-phone", action="store_true")
    d = add("record-deletion"); d.add_argument("--source", required=True); d.add_argument("--list", required=True, help="file with one path per line, or - for stdin")
    d.add_argument("--force", action="store_true", help="record it even if some files have no verified copy (they are flagged)")
    add("import-fingerprints").add_argument("path")
    add("cancel").add_argument("job")
    add("job").add_argument("job")
    add("say").add_argument("text", nargs="+")
    add("inbox").add_argument("--all", action="store_true")
    a = ap.parse_args(argv)
    a.json, a.no_start = getattr(a, "json", False), getattr(a, "no_start", False)
    for stream in (sys.stdout, sys.stderr): stream.reconfigure(errors="replace")   # phone names can be any Unicode
    try:
        out, text, code = run(a)
    except (Fail, OSError) as e:
        out, text, code = {"ok": False, "why": str(e)}, "error: " + str(e), 1
    print(json.dumps(out) if a.json else text)
    return code


if __name__ == "__main__":
    sys.exit(main())

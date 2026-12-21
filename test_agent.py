"""Self-check for agent mode on a throwaway server: temp folders only, no phone, its own state file.

  python test_agent.py            run the checks
  python test_agent.py --serve    keep a throwaway server up to try the window and agent_cli.py by hand
"""
import json, os, shutil, subprocess, sys, tempfile, threading, time, urllib.error, urllib.request

TMP = tempfile.mkdtemp(prefix="pt_agent_test_")
os.environ.setdefault("PHONE_TRANSFER_STATE", os.path.join(TMP, "agent.json"))   # never the real app's file
import history
import phone_transfer as pt

pt.phone_status = lambda: {"state": "none"}   # keeps adb and the phone out of it
pt.drives = lambda: []                         # and the real drives' history folders out of the lookups
HERE = os.path.dirname(os.path.abspath(__file__))


def start():
    server = pt.ThreadingHTTPServer(("127.0.0.1", 0), pt.Handler)
    server.daemon_threads = True
    pt.write_state(server.server_address[1])
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def http(url, token, body=None):
    req = urllib.request.Request(url, None if body is None else json.dumps(body).encode(), {"X-Token": token})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def cli(*args):
    r = subprocess.run([sys.executable, os.path.join(HERE, "agent_cli.py"), *args, "--no-start", "--json"],
                       capture_output=True, text=True, encoding="utf-8", timeout=120)
    print(f"$ agent_cli.py {' '.join(args)}\n  [{r.returncode}] {r.stdout.strip()[:300]}")
    if not r.stdout: print(r.stderr)
    return r.returncode, json.loads(r.stdout)


def put(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f: f.write(text)


def read(path):
    with open(path) as f: return f.read()


def chunks_disk_and_names():
    gb = 1024 ** 3
    item = lambda *sizes: {"src_map": {f"{i:03}": int(x * gb) for i, x in enumerate(sizes)}, "todo": [f"{i:03}" for i in range(len(sizes))]}
    sizes = lambda plan, **kw: [round(pt.chunk_bytes(c) / gb, 2) for c in pt.make_chunks(plan, **kw)]
    small = [item(*[0.5] * 10), item(*[0.5] * 40)]   # 25 GB in two selected folders
    assert sizes(small, chunk_gb=10) == [10, 10, 5]
    assert sizes(small, count=2) == [12.5, 12.5]
    assert sizes([item(1, 14, 2)], chunk_gb=10) == [3, 14]     # a big file is not split; true sizes
    assert sizes([item(1, 2)], count=9) == [2, 1]              # never more chunks than files
    print("chunking: ok")

    path = os.path.join(TMP, "raw.bin")
    with open(path, "wb") as f: f.write(os.urandom(3 * 1024 * 1024 + 123))
    with pt.open_uncached(path) as f:
        try: f.read(100); raise AssertionError("read was buffered")
        except OSError: pass   # only an unbuffered handle refuses an unaligned read
    job = dict(cancel=False, hashed=0, hashed_dst=0, busy_dst=0, cached_reads=0)
    with open(path, "rb") as f: want = pt.hashlib.sha256(f.read()).hexdigest()
    assert pt.hash_files(job, "pc", [(path, 0)], "sha256", "dst")[path] == want
    assert job["hashed_dst"] == os.path.getsize(path) and job["cached_reads"] == 0
    print("disk read: ok")

    # a pretend phone (only the adb-facing functions are replaced) holding names Windows can't keep
    phone = {"a.": b"one", "a": b"four", "dir./x": b"xx", "dir/x": b"yyy", "Q?.txt": b"q", "ok.txt": b"fine"}
    names = pt.win_names(phone)
    assert names["a"] == "a" and names["a."] != "a" and len({n.casefold() for n in names.values()}) == len(phone), names
    real = {k: getattr(pt, k) for k in ("file_map", "is_dir", "exists", "run_procs", "phone_hash_algo")}
    root = "/sdcard/Docs"

    def fake_run(job, args):
        if args[1] == "pull":
            *srcs, target = args[3:]
            for s in srcs:
                out = os.path.join(target, s.rsplit("/", 1)[-1]) if os.path.isdir(target) else target
                with open(out, "wb") as f: f.write(phone[s[len(root) + 1:]])
            return 0, ""
        return 0, "\n".join(f"{pt.hashlib.sha256(d).hexdigest()}  {root}/{r}" for r, d in phone.items() if pt.q(f"{root}/{r}") in args[2])
    try:
        def fake_map(loc, p, mtimes=None):
            if loc != "phone": return real["file_map"](loc, p, mtimes)
            if mtimes is not None: mtimes.update({r: 1700000000 for r in phone})
            return {r: len(d) for r, d in phone.items()}
        pt.file_map = fake_map
        pt.is_dir = lambda loc, p: p == root if loc == "phone" else real["is_dir"](loc, p)
        pt.exists = lambda loc, p: True if loc == "phone" else real["exists"](loc, p)
        pt.run_procs, pt.phone_hash_algo = fake_run, lambda: "sha256"
        for attempt in (1, 2):   # the second run finds everything under the written names
            job = pt.new_job(kind="backup", src_loc="phone", paths=[root], dst_loc="pc", dst=os.path.join(TMP, "from_phone"), check=True)
            os.makedirs(job["dst"], exist_ok=True)
            pt.run_backup(job)
            assert job["state"] == "done", job
            res = job["results"][0]
            assert res["ok"] and res["checked"] and res["renamed_n"] == 3, job
            assert res["skipped"] == (0 if attempt == 1 else len(phone)), res
        for r, d in phone.items():
            with open(os.path.join(TMP, "from_phone", "Docs", *names[r].split("/")), "rb") as f: assert f.read() == d, r
        # the receipt of the first run records every name, its hash, and the rename
        m = history.runs([pt.HIST_DIR])[-1]
        rows = {ln["r"]: ln for ln in history.lines(m)}
        assert len(rows) == len(phone) and rows["a."]["d"] == names["a."] and rows["a."]["h"] == pt.hashlib.sha256(b"one").hexdigest()
        assert all(ln["v"] == 1 and ln["st"] == "copied" and ln["m"] == 1700000000 for ln in rows.values()), rows
        assert m["counts"]["renamed"] == 3 and m["src_label"] == "/sdcard/Docs" or m["src_label"] == "Phone"
    finally:
        for k, v in real.items(): setattr(pt, k, v)
    pt.JOBS.clear(); pt.LOG.clear(); pt.AGENT.update(seq=0, read=0)
    print("Windows names: ok")


def history_checks(base):
    root = os.path.join(TMP, "h")
    src, dst = os.path.join(root, "Phone", "Camera"), os.path.join(root, "Backup")
    for n, text in (("IMG_0001.jpg", "one"), ("IMG_0002.jpg", "two2"), ("sub/IMG_0003.jpg", "three33")): put(os.path.join(src, n), text * 400)
    os.makedirs(dst)
    code, out = cli("copy", src, dst, "--chunks", "2", "--wait")
    assert code == 0, out
    run = cli("history")[1]["runs"][0]
    rid = run["id"]
    assert run["files"] == 3 and run["result"]["ok"] and run["result"]["checked"] and len(run["chunks"]) == 2 and run["counts"] == {"copied": 3}, run

    # the receipt is in the app's folder and travels with the backup; every file has its hash and was checked
    for d in (pt.HIST_DIR, os.path.join(dst, history.DIR_NAME)):
        assert os.path.exists(os.path.join(d, rid + ".run.json")) and os.path.exists(os.path.join(d, "index.json")), d
        m = history.runs([d])[0]
        rows = list(history.lines(m))
        assert len(rows) == 3 and all(len(ln["h"]) == 64 and ln["v"] == 1 for ln in rows)
        assert not [f for f in os.listdir(d) if f.endswith(".tmp")]
    text = cli("history", rid, "--files")[1]
    assert len(text["rows"]) == 3 and text["run"]["events"] and text["total"] == 3
    assert len(cli("history", rid, "--q", "0002", "--files")[1]["rows"]) == 1

    # where is it?
    hit = cli("find", "IMG_0002")[1]["hits"]
    assert len(hit) == 1 and hit[0]["copies"][0]["verified"] and hit[0]["deleted"] is None and hit[0]["copies"][0]["path"].endswith("IMG_0002.jpg")
    sha = hit[0]["sha256"][:12]
    assert cli("find", sha)[1]["hits"][0]["source"] == hit[0]["source"]
    today = time.strftime("%Y-%m-%d")
    assert cli("find", "IMG_0003", "--date", today)[1]["hits"] and not cli("find", "IMG_0003", "--date", "1999-01-01")[1]["hits"]
    assert cli("find", "no_such_photo")[0] == 1

    # verify: clean, then one file deleted and one changed (same size) on the backup
    code, out = cli("verify", rid)
    assert code == 0 and pt.JOBS[out["jobs"][0]]["verify"]["ok"], out
    assert history.runs([pt.HIST_DIR])[0]["last_verify"]["ok"]
    gone, changed = (os.path.realpath(os.path.join(dst, "Camera", n)) for n in ("IMG_0001.jpg", "IMG_0002.jpg"))   # long names, as recorded
    os.remove(gone)
    with open(changed, "w") as f: f.write("X" * 1600)
    code, out = cli("verify", dst)   # by folder this time
    v = pt.JOBS[out["jobs"][0]]["verify"]
    assert code == 1 and not v["ok"] and v["missing"] == [gone] and v["content_differs"] == [changed], v
    assert history.runs([pt.HIST_DIR])[0]["last_verify"]["ok"] is False
    with open(gone, "w") as f: f.write("one" * 400)
    with open(changed, "w") as f: f.write("two2" * 400)

    # deletion log: refuses a file with no verified copy, records the verified ones, never deletes
    listing = os.path.join(root, "deleted.txt")
    verified = [os.path.join(src, "IMG_0001.jpg"), os.path.join(src, "sub", "IMG_0003.jpg")]
    put(listing, "\n".join(verified + [os.path.join(src, "IMG_9999.jpg")]))
    code, out = cli("record-deletion", "--source", src, "--list", listing)
    assert code == 1 and not out["recorded"] and out["unverified"] == [os.path.realpath(os.path.join(src, "IMG_9999.jpg"))], out
    assert not [m for m in history.runs([pt.HIST_DIR]) if m["kind"] == "deletion"]
    put(listing, "\n".join(verified))
    code, out = cli("record-deletion", "--source", src, "--list", listing)
    assert code == 0 and out["recorded"] and all(os.path.exists(p) for p in verified), out
    assert os.path.exists(os.path.join(dst, history.DIR_NAME, out["id"] + ".run.json"))   # travels with the backup too
    h = cli("find", "IMG_0001")[1]["hits"][0]
    assert h["deleted"] and h["deleted"]["run"] == out["id"] and not cli("find", "IMG_0002")[1]["hits"][0]["deleted"]
    assert http(base + "/api/history/verify", "wrong", {"id": rid})[0] == 403
    print("history: ok")

    # a drive that can't take the receipt (unplugged mid-copy) doesn't fail the copy; the app's copy is complete
    bad_dst = os.path.join(root, "Unplugged")
    os.makedirs(bad_dst)
    put(os.path.join(bad_dst, history.DIR_NAME), "this blocks the folder, like a missing drive would")
    code, out = cli("copy", src, bad_dst, "--wait")
    assert code == 0, out
    m = history.runs([pt.HIST_DIR])[0]
    assert m["drive_copy"] is False and m["warnings"] and sum(1 for _ in history.lines(m)) == 3 and m["result"]["ok"], m
    print("drive unplugged: ok")

    # the laptop manifest becomes a run (this is a temp copy of its shape, not the real file)
    laptop = os.path.join(root, "Laptop")
    manifest = []
    for i, (name, ok) in enumerate((("a.txt", True), ("b.txt", True), ("c.txt", False))):
        put(os.path.join(laptop, "orig", name), f"file {i}"); put(os.path.join(laptop, "copy", name), f"file {i}")
        h = pt.hashlib.sha256(f"file {i}".encode()).hexdigest()
        manifest.append(dict(group="Docs", original=os.path.join(laptop, "orig", name), copy=os.path.join(laptop, "copy", name),
                             size=6, sha256=h, copy_sha256=h if ok else "0" * 64, match=ok))
    mf = os.path.join(root, "fingerprints.json")
    with open(mf, "w") as f: json.dump(manifest, f)
    code, out = cli("import-fingerprints", mf)
    assert code == 0 and out["files"] == 3 and out["counts"] == {"copied": 2, "failed": 1}, out
    assert cli("find", "b.txt")[1]["hits"][0]["copies"][0]["verified"] is True
    assert cli("find", "c.txt")[1]["hits"][0]["copies"][0]["verified"] is False
    assert cli("verify", out["id"])[0] == 0
    assert any(r["id"] == out["id"] for r in cli("history")[1]["runs"])
    print("import: ok")


def main():
    chunks_disk_and_names()
    server, base = start()
    src, dst = os.path.join(TMP, "src", "Holiday"), os.path.join(TMP, "dst")
    put(os.path.join(src, "a.txt"), "alpha"); put(os.path.join(src, "sub", "b.txt"), "bravo")

    # tokens
    assert http(base + "/api/agent/state", "wrong")[0] == 403
    assert http(base + "/", "")[0] != 200 and http(base + "/", pt.AGENT_TOKEN)[0] != 200
    assert pt.TOKEN.encode() in http(f"{base}/?t={pt.TOKEN}", "")[1]
    for path in ("delete", "rename", "mkdir", "open", "reveal", "elevate", "rerun", "split_backup", "backup", "cancel", "props", "agent/sync", "agent/ack"):
        assert http(f"{base}/api/{path}", pt.AGENT_TOKEN, {})[0] == 403, path
    assert os.path.exists(os.path.join(src, "a.txt"))
    print("token checks: ok")

    # copy with no window open
    code, out = cli("copy", src, dst, "--wait")
    assert code == 0 and out["jobs"][0]["state"] == "done" and out["jobs"][0]["by"] == "assistant", out
    assert read(os.path.join(dst, "Holiday", "sub", "b.txt")) == "bravo"

    # a different file already at the destination is never written over (nor same size, different content)
    put(os.path.join(dst, "Holiday", "a.txt"), "my newer, longer version")
    put(os.path.join(dst, "Holiday", "sub", "b.txt"), "BRAVO")
    put(os.path.join(src, "c.txt"), "charlie")
    code, out = cli("copy", src, dst, "--wait")
    assert code == 1 and out["jobs"][0]["kept"] == 2, out
    assert read(os.path.join(dst, "Holiday", "a.txt")) == "my newer, longer version"
    assert read(os.path.join(dst, "Holiday", "sub", "b.txt")) == "BRAVO"
    assert read(os.path.join(dst, "Holiday", "c.txt")) == "charlie"
    print("no-overwrite: ok")

    # messages both ways
    assert cli("say", "hello from the assistant")[0] == 0
    _, raw = http(base + "/api/agent/sync", pt.TOKEN, {"after": 0})
    assert any(e["text"] == "hello from the assistant" for e in json.loads(raw)["events"])
    assert http(base + "/api/agent/note", pt.TOKEN, {"text": "only Camera please"})[0] == 200
    pt.AGENT["window_t"] = 0
    code, out = cli("inbox")
    assert [m["text"] for m in out["messages"]] == ["only Camera please"], out
    assert cli("inbox")[1]["messages"] == []

    # chunk options and the flagged-file list reach the assistant
    big = os.path.join(TMP, "chunky")
    for i in range(6): put(os.path.join(big, f"{i}.txt"), "x" * 1000)
    code, out = cli("copy", big, dst, "--chunks", "3", "--wait")
    assert code == 0 and out["jobs"][0]["chunks"] == [2000, 2000, 2000], out
    code, out = cli("copy", big, os.path.join(TMP, "dst2"), "--chunk-gb", str(2500 / 1024 ** 3), "--wait")
    assert code == 0 and out["jobs"][0]["chunks"] == [2000, 2000, 2000], out
    code, job = cli("job", out["job"])
    assert code == 0 and job["results"][0]["ok"] and job["hashed_src"] == job["hashed_dst"] == 6000, job
    status, raw = http(base + "/api/plan", pt.TOKEN, {"src_loc": "pc", "paths": [big], "dst_loc": "pc", "dst": os.path.join(TMP, "dst3"), "chunk_gb": 4000 / 1024 ** 3})
    assert status == 200 and json.loads(raw)["chunks"] == [4000, 2000], raw
    assert http(base + "/api/plan", pt.AGENT_TOKEN, {})[0] == 403

    history_checks(base)

    assert cli("ls", src)[1]["rows"] and cli("breakdown", src)[1]["rows"]
    assert cli("status")[1]["window"] is False
    assert cli("open", src)[0] == 1            # nothing to show it in

    # a paused window refuses, and nothing gets copied behind the user's back
    http(base + "/api/agent/sync", pt.TOKEN, {"after": 10**9, "paused": True})
    code, out = cli("copy", src, os.path.join(TMP, "paused"))
    assert code == 1 and "paused" in out["why"] and not os.path.exists(os.path.join(TMP, "paused")), out

    # a killed app leaves its file behind: it must count as not running
    server.shutdown(); server.server_close()
    assert cli("status")[0] == 1
    pt.clear_state()
    assert not os.path.exists(pt.STATE_FILE)
    print("ALL CHECKS PASSED")


if __name__ == "__main__":
    if "--serve" in sys.argv:
        _, base = start()
        print(f"{base}/?t={pt.TOKEN}\nPHONE_TRANSFER_STATE={pt.STATE_FILE}\nTMP={TMP}", flush=True)
        while True: time.sleep(60)
    try:
        main()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)

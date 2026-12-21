"""Self-check for agent mode on a throwaway server: temp folders only, no phone, its own state file.

  python test_agent.py            run the checks
  python test_agent.py --serve    keep a throwaway server up to try the window and agent_cli.py by hand
"""
import json, os, shutil, subprocess, sys, tempfile, threading, time, urllib.error, urllib.request

TMP = tempfile.mkdtemp(prefix="pt_agent_test_")
os.environ.setdefault("PHONE_TRANSFER_STATE", os.path.join(TMP, "agent.json"))   # never the real app's file
import phone_transfer as pt

pt.phone_status = lambda: {"state": "none"}   # keeps adb and the phone out of it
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


def main():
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

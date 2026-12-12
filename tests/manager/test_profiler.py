"""
manager/profiler.py and its /host/profile routes: py-spy run in a container through
the runtime's exec API. The fake runtime answers exec calls; FastAPI routes are
reported as skipped without FastAPI (see AGENTS.md).
"""

from __future__ import annotations

import importlib
import json
import os
import tempfile
import time

from harness import Checker, FakeRuntime, container

RAW = ("py-spy> Sampling process 100 times a second. Press Control-C to exit.\n"
       "<module> (main.py:10);run (asyncio/runners.py:44);poll (modules/zb.py:12) 30\n"
       "<module> (main.py:10);run (asyncio/runners.py:44);poll (modules/zb.py:14) 10\n"
       "<module> (main.py:10);run (asyncio/runners.py:44);render <b> (modules/ui.py:3) 60\n"
       "py-spy> Wrote raw trace to /dev/stdout\n")
PROCS = [{"pid": 7, "cmdline": "/usr/local/bin/python -u /app/main.py"},
         {"pid": 9, "cmdline": "/usr/local/bin/python3.12 /usr/local/bin/matter-server"}]


def _pure(c: Checker, profiler) -> None:
    c.section("stream splitting, parsing, ranking, drawing")
    framed = bytes([1, 0, 0, 0, 0, 0, 0, 3]) + b"abc" + bytes([2, 0, 0, 0, 0, 0, 0, 2]) + b"ER" \
        + bytes([1, 0, 0, 0, 0, 0, 0, 1]) + b"d"
    c.check("a multiplexed stream splits into stdout and stderr",
            profiler.split_streams(framed) == (b"abcd", b"ER"))
    c.check("an unframed stream is all stdout", profiler.split_streams(b"hello") == (b"hello", b""))
    stacks = profiler.parse_raw(RAW)
    c.check("raw output parses to three stacks, py-spy's notes skipped", len(stacks) == 3, stacks)
    top = profiler.top_functions(stacks)
    first = top["by_self"][0]
    c.check("100 samples counted", top["samples"] == 100, top["samples"])
    c.check("the busiest leaf ranks first by own time",
            first["function"] == "render <b> (modules/ui.py)" and first["self_pct"] == 60.0, first)
    poll = next(r for r in top["by_self"] if r["function"] == "poll (modules/zb.py)")
    c.check("two lines of one function count as one function", poll["self"] == 40, poll)
    c.check("the root frame is in every sample",
            top["by_total"][0]["function"] == "<module> (main.py)" and top["by_total"][0]["total_pct"] == 100.0)
    svg = profiler.flamegraph_svg(stacks, "t <x>")
    c.check("the flame graph is SVG with frame names escaped",
            svg.startswith("<svg") and "render &lt;b&gt;" in svg and "<b>" not in svg and "t &lt;x&gt;" in svg)
    c.check("a record samples without pausing the process, in raw format",
            profiler.py_spy_cmd("record", 7, 30) == ["py-spy", "record", "--pid", "7", "--duration", "30",
                                                     "--rate", "100", "--nonblocking", "--format", "raw",
                                                     "--output", "/dev/stdout"])
    c.check("a dump does not pause the process either",
            profiler.py_spy_cmd("dump", 7, 30) == ["py-spy", "dump", "--pid", "7", "--nonblocking"])


def _prune(c: Checker, profiler) -> None:
    c.section("only the last 10 profiles are kept")
    for i in range(12):
        d = profiler.PROFILES_DIR / f"20260101-0000{i:02d}-zigbee-matter-manager-7"
        d.mkdir(parents=True, exist_ok=True)
        (d / "meta.json").write_text(json.dumps({"id": d.name, "status": "done"}))
    profiler.prune()
    left = sorted(p.name for p in profiler.PROFILES_DIR.iterdir())
    c.check("12 runs pruned to the newest 10", len(left) == 10 and left[0].endswith("000002-zigbee-matter-manager-7"), left)
    for p in profiler.PROFILES_DIR.iterdir():
        for f in p.iterdir():
            f.unlink()
        p.rmdir()


def run() -> Checker:
    c = Checker("profiler")
    with tempfile.TemporaryDirectory() as data:
        rt = FakeRuntime()
        os.environ["ZMM_CONTAINER_SOCK"] = rt.sock
        os.environ["ZMM_DATA_DIR"] = data
        os.environ["ZMM_WATCHDOG_DISABLED"] = "1"
        import manager.containers, manager.upgrade
        for m in (manager.containers, manager.upgrade):
            importlib.reload(m)
        import manager.profiler as profiler
        profiler = importlib.reload(profiler)
        _pure(c, profiler)
        _prune(c, profiler)

        try:
            from fastapi.testclient import TestClient
        except ImportError:
            print("  SKIPPED routes: needs FastAPI (see AGENTS.md, The dev box)")
            rt.close()
            return c
        import manager.app as app_mod
        app_mod = importlib.reload(app_mod)
        upgrade = manager.upgrade
        rt.containers = [container("zigbee-matter-manager", "b1"),
                         container("zigbee-matter-manager-manager", "b1"),
                         container("zigbee-matter-manager-vision", "b2"),
                         container("zigbee-matter-manager-previous", "b1", state="exited"),
                         container("postgres", "b1")]

        def on_exec(name, cmd):
            if cmd[:2] == ["python3", "-c"]:
                return 0, json.dumps(PROCS).encode(), b""
            if cmd[:2] == ["py-spy", "record"]:
                time.sleep(0.6)
                return 0, RAW.encode(), b"progress"
            if cmd[:2] == ["py-spy", "dump"]:
                return 0, b"Thread 7 (idle): MainThread\n    poll (modules/zb.py:12)\n", b""
            return 127, b"", b"not found"
        rt.on_exec = on_exec

        with TestClient(app_mod.app) as api:
            auth = {"Authorization": f"Bearer {upgrade.get_token()}"}

            c.section("the token guards everything but the run list")
            c.check("targets without the token: 401", api.get("/host/profile/targets").status_code == 401)
            r = api.post("/host/profile/run", json={"container": "zigbee-matter-manager", "pid": 7})
            c.check("a run without the token: 401, nothing executed", r.status_code == 401 and not rt.execs, r.text)
            c.check("a download without the token: 401",
                    api.get("/host/profile/runs/x/top.json").status_code == 401)
            c.check("the run list is open", api.get("/host/profile/runs").status_code == 200)

            c.section("targets: running containers from the app image")
            t = api.get("/host/profile/targets", headers=auth).json()
            names = [x["name"] for x in t["containers"]]
            c.check("the app and the manager, not other images, stopped ones or other deployments",
                    names == ["zigbee-matter-manager", "zigbee-matter-manager-manager"], names)
            c.check("each lists its Python processes", t["containers"][0]["processes"] == PROCS, t)

            c.section("requests are checked")
            def run_(**body):
                return api.post("/host/profile/run", json=body, headers=auth)
            c.check("a container from another image: 404",
                    run_(container="zigbee-matter-manager-vision", pid=7).status_code == 404)
            c.check("a container outside the deployment: 404", run_(container="postgres", pid=7).status_code == 404)
            c.check("a pid that is not a Python process there: 404",
                    run_(container="zigbee-matter-manager", pid=1).status_code == 404)
            c.check("0 seconds: 400", run_(container="zigbee-matter-manager", pid=7, seconds=0).status_code == 400)
            c.check("121 seconds: 400", run_(container="zigbee-matter-manager", pid=7, seconds=121).status_code == 400)
            c.check("an unknown mode: 400",
                    run_(container="zigbee-matter-manager", pid=7, mode="trace").status_code == 400)
            c.check("a pid that is not a number: 400",
                    run_(container="zigbee-matter-manager", pid="7; rm").status_code == 400)
            c.check("none of these ran py-spy",
                    not any((e["cmd"] or [""])[0] == "py-spy" for e in rt.execs.values()))

            c.section("a record runs py-spy in the chosen container, one at a time")
            r = run_(container="zigbee-matter-manager", pid=7, seconds=5)
            c.check("started: 202 with an id", r.status_code == 202 and r.json().get("id"), r.text)
            run_id = r.json().get("id", "")
            busy = run_(container="zigbee-matter-manager-manager", pid=9)
            c.check("a second run while one is going: 409", busy.status_code == 409, busy.text)
            c.check("the run list shows it running", (api.get("/host/profile/runs").json()["running"] or {}).get("id") == run_id)
            for _ in range(50):
                runs = api.get("/host/profile/runs").json()
                if not runs["running"]:
                    break
                time.sleep(0.1)
            spy = [e for e in rt.execs.values() if (e["cmd"] or [""])[0] == "py-spy"]
            c.check("py-spy ran once, in the app container, on pid 7 for 5 s",
                    len(spy) == 1 and spy[0]["container"] == "zigbee-matter-manager"
                    and spy[0]["cmd"] == profiler.py_spy_cmd("record", 7, 5), spy)
            meta = next((m for m in runs["runs"] if m["id"] == run_id), {})
            c.check("the run finished with its samples and three files",
                    meta.get("status") == "done" and meta.get("samples") == 100
                    and meta.get("artifacts") == ["flamegraph.svg", "top.json", "raw.txt"], meta)
            top = api.get(f"/host/profile/runs/{run_id}/top.json", headers=auth)
            c.check("top.json downloads with the token",
                    top.status_code == 200 and top.json()["by_self"][0]["function"] == "render <b> (modules/ui.py)", top.text[:200])
            svg = api.get(f"/host/profile/runs/{run_id}/flamegraph.svg", headers=auth)
            c.check("the flame graph downloads as SVG",
                    svg.status_code == 200 and svg.headers["content-type"].startswith("image/svg+xml"))
            c.check("a file name outside the list: 404",
                    api.get(f"/host/profile/runs/{run_id}/meta.json", headers=auth).status_code == 404)
            c.check("a run id with a path in it: 404",
                    api.get("/host/profile/runs/..%2F..%2Fstate/top.json", headers=auth).status_code == 404)

            c.section("a dump")
            r = run_(container="zigbee-matter-manager-manager", pid=9, mode="dump")
            c.check("started", r.status_code == 202, r.text)
            for _ in range(50):
                if not api.get("/host/profile/runs").json()["running"]:
                    break
                time.sleep(0.1)
            d = api.get(f"/host/profile/runs/{r.json()['id']}/dump.txt", headers=auth)
            c.check("dump.txt holds the stacks", d.status_code == 200 and "MainThread" in d.text, d.text[:200])

            c.section("a failing py-spy is reported, and frees the lock")
            rt.on_exec = lambda n, cmd: (0, json.dumps(PROCS).encode(), b"") if cmd[0] == "python3" \
                else (1, b"", b"Permission denied")
            r = run_(container="zigbee-matter-manager", pid=7, seconds=1)
            for _ in range(50):
                runs = api.get("/host/profile/runs").json()
                if not runs["running"]:
                    break
                time.sleep(0.1)
            meta = next((m for m in runs["runs"] if m["id"] == r.json().get("id")), {})
            c.check("the run is marked failed with py-spy's error",
                    meta.get("status") == "failed" and "Permission denied" in (meta.get("error") or ""), meta)
            r2 = run_(container="zigbee-matter-manager", pid=7, seconds=1)
            c.check("and the next run can start", r2.status_code == 202, r2.text)
            c.check("with its own id, not the failed run's", r2.json().get("id") != r.json().get("id"))
            for _ in range(50):
                if not api.get("/host/profile/runs").json()["running"]:
                    break
                time.sleep(0.1)
        rt.close()
    return c


if __name__ == "__main__":
    ch = run()
    print(f"\n{ch.passed} passed, {len(ch.failures)} failed")
    raise SystemExit(1 if ch.failures else 0)

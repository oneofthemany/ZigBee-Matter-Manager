"""CPU profiling of the ZMM Python processes with py-spy, through the runtime socket.

Every ZMM container runs as root, so a profiler can't attach from a login on the
host without sudo. The manager already drives the containers over the podman
socket; here it creates an exec in the chosen container and runs py-spy there.
Root profiling a root process in its own container needs no extra capability.

Only running containers built from the app image are offered (the app container,
the manager itself and any other sibling started from the same image): py-spy is
installed in that image (requirements.txt). One run at a time; a record lasts
DEFAULT_SECONDS unless asked, never more than MAX_SECONDS. Each finished run is
kept under data/state/profiles/<id>/ and only the last KEEP runs are kept.

A record is taken in py-spy's raw (collapsed stacks) format; from it this module
writes the top-functions table (top.json) and the flame graph (flamegraph.svg),
so one sampling pass gives both.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import shutil
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from manager import upgrade
from manager.containers import APP_CONTAINER, detect_socket, visible_container
from manager.uds import uds_transport

logger = logging.getLogger("manager.profiler")

PROFILES_DIR = upgrade.STATE_DIR / "profiles"
DEFAULT_SECONDS = 30
MAX_SECONDS = 120
MIN_SECONDS = 1
KEEP = 10
RATE = 100                      # samples per second
MODES = ("record", "dump")
ARTIFACTS = {                   # name -> media type
    "flamegraph.svg": "image/svg+xml",
    "top.json": "application/json",
    "raw.txt": "text/plain; charset=utf-8",
    "dump.txt": "text/plain; charset=utf-8",
}

# Lists the Python processes in a container: pid and command line, as JSON.
# The app image has python but not necessarily ps.
_LIST_PROCS = (
    "import json,os\n"
    "out=[]\n"
    "for p in os.listdir('/proc'):\n"
    "    if not p.isdigit(): continue\n"
    "    try:\n"
    "        a=open('/proc/%s/cmdline'%p,'rb').read().split(b'\\0')\n"
    "    except OSError: continue\n"
    "    a=[x.decode('utf-8','replace') for x in a if x]\n"
    "    if a and 'python' in os.path.basename(a[0]) and int(p)!=os.getpid():\n"
    "        out.append({'pid':int(p),'cmdline':' '.join(a)[:300]})\n"
    "print(json.dumps(out))\n"
)

_RUN_ID = re.compile(r"^\d{8}-\d{6,9}-[a-z0-9-]{1,80}-\d{1,9}$")
_lock = asyncio.Lock()
_current: Optional[Dict[str, Any]] = None


# Runtime socket: exec in a container

def _client(timeout: float):
    import httpx
    sock = detect_socket()
    if not sock:
        raise RuntimeError("no container socket mounted")
    return httpx.AsyncClient(transport=uds_transport(sock),
                             base_url="http://d", timeout=timeout)


def split_streams(buf: bytes) -> Tuple[bytes, bytes]:
    """Split a Docker-multiplexed exec stream into (stdout, stderr). A stream
    without frame headers (a TTY exec) is returned whole as stdout."""
    if len(buf) < 8 or buf[0] not in (0, 1, 2) or buf[1:4] != b"\0\0\0":
        return buf, b""
    out, err, i = bytearray(), bytearray(), 0
    while i + 8 <= len(buf):
        kind, size = buf[i], int.from_bytes(buf[i + 4:i + 8], "big")
        chunk = buf[i + 8:i + 8 + size]
        (err if kind == 2 else out).extend(chunk)
        i += 8 + size
    return bytes(out), bytes(err)


async def exec_in(container: str, cmd: List[str], timeout: float) -> Tuple[int, bytes, bytes]:
    """Run cmd in a container and wait for it: (exit code, stdout, stderr)."""
    async with _client(timeout) as cx:
        r = await cx.post(f"/containers/{container}/exec",
                          json={"AttachStdout": True, "AttachStderr": True,
                                "Tty": False, "Cmd": cmd})
        if r.status_code not in (200, 201):
            raise RuntimeError(f"exec create returned {r.status_code}: {r.text[:200]}")
        exec_id = r.json().get("Id")
        if not exec_id:
            raise RuntimeError("exec create gave no id")
        r = await cx.post(f"/exec/{exec_id}/start", json={"Detach": False, "Tty": False})
        if r.status_code != 200:
            raise RuntimeError(f"exec start returned {r.status_code}: {r.text[:200]}")
        out, err = split_streams(r.content)
        code = -1
        ins = await cx.get(f"/exec/{exec_id}/json")
        if ins.status_code == 200:
            ec = ins.json().get("ExitCode")
            code = ec if isinstance(ec, int) else -1
        return code, out, err


# Targets: running containers from the app image, and their Python processes

async def app_image_containers() -> List[str]:
    """Running visible containers whose image is the app container's image."""
    async with _client(10.0) as cx:
        r = await cx.get("/containers/json")
        if r.status_code != 200:
            raise RuntimeError(f"containers/json returned {r.status_code}")
        rows = r.json()
    by_name = {}
    for c in rows:
        for n in c.get("Names") or []:
            by_name[n.lstrip("/")] = c
    app = by_name.get(APP_CONTAINER)
    if not app or not app.get("ImageID"):
        return []
    return sorted(n for n, c in by_name.items()
                  if visible_container(n) and c.get("State") == "running"
                  and c.get("ImageID") == app["ImageID"])


async def list_processes(container: str) -> List[Dict[str, Any]]:
    code, out, err = await exec_in(container, ["python3", "-c", _LIST_PROCS], 20.0)
    if code != 0:
        raise RuntimeError(f"listing processes failed ({code}): {err.decode('utf-8', 'replace')[:200]}")
    return sorted(json.loads(out.decode("utf-8") or "[]"), key=lambda p: p["pid"])


async def targets() -> Dict[str, Any]:
    """{containers: [{name, processes: [{pid, cmdline}], error}]}. Never raises."""
    try:
        names = await app_image_containers()
    except Exception as e:
        return {"available": False, "error": str(e), "containers": []}
    out = []
    for n in names:
        try:
            out.append({"name": n, "processes": await list_processes(n), "error": None})
        except Exception as e:
            out.append({"name": n, "processes": [], "error": str(e)})
    return {"available": True, "error": None, "containers": out,
            "default_seconds": DEFAULT_SECONDS, "max_seconds": MAX_SECONDS}


# Collapsed stacks -> top table and flame graph

def parse_raw(text: str) -> List[Tuple[List[str], int]]:
    """py-spy raw output: one 'frame;frame;...;leaf count' line per stack."""
    stacks = []
    for line in text.splitlines():
        line = line.rstrip()
        if not line or " " not in line:
            continue
        path, _, count = line.rpartition(" ")
        if not count.isdigit() or not path:
            continue
        stacks.append((path.split(";"), int(count)))
    return stacks


def _function(frame: str) -> str:
    """'handle (modules/x.py:42)' -> 'handle (modules/x.py)': rank by function, not line."""
    return re.sub(r":\d+\)$", ")", frame.strip())


def top_functions(stacks: List[Tuple[List[str], int]], limit: int = 40) -> Dict[str, Any]:
    """Self and total samples per function, ranked by self time."""
    total = sum(c for _, c in stacks)
    own: Dict[str, int] = {}
    incl: Dict[str, int] = {}
    for frames, count in stacks:
        funcs = [_function(f) for f in frames]
        if funcs:
            own[funcs[-1]] = own.get(funcs[-1], 0) + count
        for f in set(funcs):
            incl[f] = incl.get(f, 0) + count
    pct = (lambda n: round(100.0 * n / total, 2)) if total else (lambda n: 0.0)
    rows = [{"function": f, "self": own.get(f, 0), "total": incl[f],
             "self_pct": pct(own.get(f, 0)), "total_pct": pct(incl[f])}
            for f in incl]
    by_self = sorted(rows, key=lambda r: (-r["self"], -r["total"], r["function"]))[:limit]
    by_total = sorted(rows, key=lambda r: (-r["total"], -r["self"], r["function"]))[:limit]
    return {"samples": total, "by_self": by_self, "by_total": by_total}


def flamegraph_svg(stacks: List[Tuple[List[str], int]], title: str, width: int = 1200) -> str:
    """A static icicle-style flame graph (root at the top), one rect per frame."""
    tree: Dict[str, Any] = {"n": 0, "c": {}}
    for frames, count in stacks:
        node = tree
        node["n"] += count
        for f in frames:
            node = node["c"].setdefault(f, {"n": 0, "c": {}})
            node["n"] += count
    total = tree["n"] or 1
    row_h, top = 17, 40
    rects: List[str] = []
    depth_max = [0]

    def colour(name: str) -> str:
        h = sum(name.encode()) % 60
        return f"hsl({h + 5},75%,{55 + (len(name) % 15)}%)"

    def walk(node: Dict[str, Any], x: float, depth: int) -> None:
        for name, child in sorted(node["c"].items()):
            w = width * child["n"] / total
            if w >= 0.5:
                depth_max[0] = max(depth_max[0], depth)
                y = top + depth * row_h
                label = html.escape(name)
                pct = 100.0 * child["n"] / total
                text = html.escape(name if w > 60 else "")
                chars = int(w / 7)
                if text and len(name) > chars:
                    text = html.escape(name[:max(chars - 2, 0)] + "..") if chars > 3 else ""
                rects.append(
                    f'<g><title>{label} ({child["n"]} samples, {pct:.2f}%)</title>'
                    f'<rect x="{x:.1f}" y="{y}" width="{max(w - 0.5, 0.1):.1f}" height="{row_h - 1}" '
                    f'fill="{colour(name)}" rx="2"/>'
                    f'<text x="{x + 3:.1f}" y="{y + 12}">{text}</text></g>')
                walk(child, x, depth + 1)
            x += w

    walk(tree, 0.0, 0)
    height = top + (depth_max[0] + 1) * row_h + 10
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
            f'viewBox="0 0 {width} {height}" font-family="monospace" font-size="11">'
            f'<rect width="100%" height="100%" fill="#fafafa"/>'
            f'<text x="6" y="18" font-size="14">{html.escape(title)}</text>'
            f'<text x="6" y="33" fill="#666">{tree["n"]} samples; hover a frame for its share</text>'
            + "".join(rects) + "</svg>")


# Runs

def _run_dir(run_id: str) -> Optional[Path]:
    if not _RUN_ID.match(run_id or ""):
        return None
    d = PROFILES_DIR / run_id
    return d if d.is_dir() else None


def _meta(d: Path) -> Optional[Dict[str, Any]]:
    try:
        return json.loads((d / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def list_runs() -> Dict[str, Any]:
    runs = []
    if PROFILES_DIR.is_dir():
        for d in sorted(PROFILES_DIR.iterdir(), reverse=True):
            m = _meta(d) if d.is_dir() else None
            if m:
                runs.append(m)
    return {"running": dict(_current) if _current else None, "runs": runs,
            "keep": KEEP}


def artifact(run_id: str, name: str) -> Optional[Tuple[Path, str]]:
    if name not in ARTIFACTS:
        return None
    d = _run_dir(run_id)
    if not d or not (d / name).is_file():
        return None
    return d / name, ARTIFACTS[name]


def prune(keep: int = KEEP) -> None:
    if not PROFILES_DIR.is_dir():
        return
    dirs = sorted((d for d in PROFILES_DIR.iterdir() if d.is_dir() and _RUN_ID.match(d.name)),
                  reverse=True)
    for d in dirs[keep:]:
        shutil.rmtree(d, ignore_errors=True)


def py_spy_cmd(mode: str, pid: int, seconds: int) -> List[str]:
    if mode == "dump":
        return ["py-spy", "dump", "--pid", str(pid), "--nonblocking"]
    return ["py-spy", "record", "--pid", str(pid), "--duration", str(seconds),
            "--rate", str(RATE), "--nonblocking", "--format", "raw",
            "--output", "/dev/stdout"]


async def start(container: str, pid: Any, mode: str = "record",
                seconds: Any = None) -> Tuple[int, Dict[str, Any]]:
    """Validate a request and start it in the background: (HTTP status, body)."""
    global _current
    if mode not in MODES:
        return 400, {"success": False, "error": f"mode must be one of {', '.join(MODES)}"}
    try:
        pid = int(pid)
        seconds = DEFAULT_SECONDS if seconds in (None, "") else int(seconds)
    except (TypeError, ValueError):
        return 400, {"success": False, "error": "pid and seconds must be whole numbers"}
    if not MIN_SECONDS <= seconds <= MAX_SECONDS:
        return 400, {"success": False,
                     "error": f"seconds must be {MIN_SECONDS} to {MAX_SECONDS}"}
    if _lock.locked():
        return 409, {"success": False, "error": "a profile is already running",
                     "running": dict(_current) if _current else None}
    try:
        allowed = await app_image_containers()
    except Exception as e:
        return 503, {"success": False, "error": str(e)}
    if container not in allowed:
        return 404, {"success": False,
                     "error": "not a running container from the app image"}
    try:
        procs = await list_processes(container)
    except Exception as e:
        return 502, {"success": False, "error": str(e)}
    proc = next((p for p in procs if p["pid"] == pid), None)
    if not proc:
        return 404, {"success": False, "error": f"no Python process {pid} in {container}"}
    await _lock.acquire()
    now = time.time()   # milliseconds in the id: two runs in one second stay apart
    run_id = time.strftime("%Y%m%d-%H%M%S", time.localtime(now)) \
        + f"{int(now * 1000) % 1000:03d}-{container}-{pid}"
    _current = {"id": run_id, "container": container, "pid": pid,
                "cmdline": proc["cmdline"], "mode": mode,
                "seconds": seconds if mode == "record" else 0,
                "started": time.time(), "status": "running"}
    asyncio.create_task(_run(dict(_current)))
    return 202, {"success": True, "id": run_id, "running": dict(_current)}


async def _run(meta: Dict[str, Any]) -> None:
    global _current
    d = PROFILES_DIR / meta["id"]
    try:
        d.mkdir(parents=True, exist_ok=True)
        code, out, err = await exec_in(meta["container"],
                                       py_spy_cmd(meta["mode"], meta["pid"], meta["seconds"]),
                                       timeout=meta["seconds"] + 60.0)
        text = out.decode("utf-8", "replace")
        meta["stderr"] = err.decode("utf-8", "replace")[-2000:]
        meta["exit_code"] = code
        if code != 0:
            raise RuntimeError(f"py-spy exited {code}: {meta['stderr'][-300:]}")
        if meta["mode"] == "dump":
            (d / "dump.txt").write_text(text, encoding="utf-8")
            meta["artifacts"] = ["dump.txt"]
        else:
            stacks = parse_raw(text)
            top = top_functions(stacks)
            title = f"{meta['container']} pid {meta['pid']}: {meta['cmdline'][:80]} ({meta['seconds']} s)"
            (d / "raw.txt").write_text(text, encoding="utf-8")
            (d / "top.json").write_text(json.dumps(top, indent=1), encoding="utf-8")
            (d / "flamegraph.svg").write_text(flamegraph_svg(stacks, title), encoding="utf-8")
            meta["samples"] = top["samples"]
            meta["artifacts"] = ["flamegraph.svg", "top.json", "raw.txt"]
        meta["status"] = "done"
    except Exception as e:
        logger.warning("profile %s failed: %s", meta["id"], e)
        meta["status"] = "failed"
        meta["error"] = str(e)
        meta.setdefault("artifacts", [])
    finally:
        meta["finished"] = time.time()
        try:
            d.mkdir(parents=True, exist_ok=True)
            (d / "meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
            prune()
        except OSError as e:
            logger.error("could not save profile %s: %s", meta["id"], e)
        _current = None
        _lock.release()

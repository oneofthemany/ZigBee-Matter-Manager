"""build.sh run_container passes the hot-plug args for later-plugged speakers (docs/esp-serial.md).

Runs run_container from build.sh under bash with the runtime and host commands
replaced by shell functions that only record their arguments; nothing touches
the host. Run: python3 tests/build/test_serial_hotplug.py
"""
import pathlib, subprocess, sys, tempfile

REPO = pathlib.Path(__file__).resolve().parents[2]


def _run_container_src():
    src = (REPO / "build.sh").read_text().splitlines(keepends=True)
    start = next(i for i, l in enumerate(src) if l.startswith("run_container() {"))
    end = next(i for i in range(start, len(src)) if src[i].rstrip() == "}")
    return "".join(src[start:end + 1])


STUBS = r'''
set -u
LOG="$1"; RUNTIME="$2"
CONTAINER_NAME=zmm; IMAGE_NAME=zmm; POD_NAME=zmm; DATA_DIR=/srv/zmm
INTERNAL_PORT=8000; MATTER_INTERNAL_PORT=5540; USB_DEVICE=""
_rec() { if [[ "$1" == run ]]; then shift; printf '%s\0' "$@" >> "$LOG"; printf '\n' >> "$LOG"; fi; return 1; }
podman() { _rec "$@"; }
docker() { _rec "$@"; }
sudo() { cat >/dev/null 2>&1; return 0; }
sysctl() { return 0; }
systemctl() { return 0; }
ensure_pod() { :; }
sleep() { :; }
ok() { echo "OK $*"; }
warn() { echo "WARN $*"; }
info() { echo "INFO $*"; }
'''


def _run(runtime):
    with tempfile.TemporaryDirectory() as td:
        log = pathlib.Path(td) / "log"
        log.write_bytes(b"")
        script = STUBS + _run_container_src() + "\nrun_container 8000 5540\nrun_container 8000 5540\n"
        out = subprocess.run(["bash", "-c", script, "x", str(log), runtime],
                             capture_output=True, text=True, timeout=60)
        runs = [r for r in log.read_bytes().split(b"\n") if r]
    return out.stdout.splitlines(), [[a.decode() for a in r.split(b"\0") if a] for r in runs]


def main():
    fails = []

    def check(cond, msg):
        print(("ok   " if cond else "FAIL ") + msg)
        if not cond:
            fails.append(msg)

    for rt in ("podman", "docker"):
        lines, runs = _run(rt)
        check(len(runs) == 2, f"{rt}: run called once per run_container")
        if len(runs) != 2:
            continue
        a = runs[0]
        rules = [a[i + 1] for i, x in enumerate(a) if x == "--device-cgroup-rule"]
        check(rules == ["c 166:* rmw"], f"{rt}: one cgroup rule, ttyACM major 166 only")
        binds = [a[i + 1] for i, x in enumerate(a) if x in ("--volume", "-v")]
        check(binds.count("/dev:/dev") == 1, f"{rt}: host /dev bound once")
        check(not any("188" in r for r in rules), f"{rt}: no ttyUSB (188) rule")
        for kept in ("--detach", "--cap-add=NET_ADMIN", "/dev/net/tun:/dev/net/tun", "/dev/shm:/dev/shm"):
            check(kept in a, f"{rt}: existing arg kept: {kept}")
        check(runs[0] == runs[1], f"{rt}: recreating gives the same args")
        hp = [i for i, l in enumerate(lines) if l.startswith("OK Hot-plug")]
        st = [i for i, l in enumerate(lines) if l.startswith("INFO Starting container")]
        check(len(hp) == 2 and st and hp[0] < st[0], f"{rt}: hot-plug line shown before run")

    print("PASSED" if not fails else f"FAILED: {len(fails)}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())

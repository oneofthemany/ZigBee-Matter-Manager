"""Import every module in core/, modules/, handlers/ and device/ and report failures.

Run with the venv under test, e.g. `.venv312/bin/python tests/check_imports.py`.
Exits non-zero if any module fails to import.
"""
import importlib
import logging
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACKAGES = ("core", "modules", "handlers", "device")


def module_names():
    for pkg in PACKAGES:
        base = os.path.join(ROOT, pkg)
        if not os.path.isdir(base):
            continue
        for r, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if not d.startswith((".", "__")))
            for f in sorted(files):
                if not f.endswith(".py"):
                    continue
                name = os.path.relpath(os.path.join(r, f), ROOT)[:-3].replace(os.sep, ".")
                yield name[:-9] if name.endswith(".__init__") else name


def main():
    logging.disable(logging.CRITICAL)
    os.chdir(ROOT)
    sys.path.insert(0, ROOT)
    names = list(module_names())
    failed = []
    for name in names:
        try:
            importlib.import_module(name)
        except BaseException as e:
            failed.append((name, f"{type(e).__name__}: {str(e)[:300]}"))
    print(f"modules {len(names)} failed {len(failed)}")
    for name, err in failed:
        print(f"  {name} | {err}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

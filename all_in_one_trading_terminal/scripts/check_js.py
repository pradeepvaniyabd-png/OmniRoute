"""Syntax-check every browser ES module (and the e2e script) with ``node --check``.

Browser modules use ``import``/``export``, so each is checked as an ``.mjs`` copy.
Exit code 0 = all files parse (or Node.js is not installed), 1 = a syntax error.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    node = shutil.which("node")
    if node is None:
        print("Node.js not found — JavaScript syntax check skipped")
        return 0
    modules = sorted((ROOT / "web" / "assets" / "js").rglob("*.js"))
    scripts = sorted((ROOT / "tests" / "e2e").glob("*.cjs"))
    failed = 0
    with tempfile.TemporaryDirectory() as tmp:
        for index, path in enumerate(modules + scripts):
            target = path
            if path.suffix == ".js":
                target = Path(tmp) / f"{index}_{path.stem}.mjs"
                shutil.copyfile(path, target)
            result = subprocess.run([node, "--check", str(target)], capture_output=True, text=True)
            if result.returncode != 0:
                failed += 1
                print(f"FAIL {path.relative_to(ROOT)}\n{result.stderr.strip()}\n")
    total = len(modules) + len(scripts)
    print(f"{total - failed}/{total} JavaScript files parse cleanly")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import os
import subprocess
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def main():
    dist_dir = os.path.join("dist", "Facet")
    exe_path = os.path.join(dist_dir, "Facet.exe")
    standalone_path = os.path.join("installer", "Facet.exe")
    setup_path = os.path.join("installer", "Facet-setup.exe")

    for req in (exe_path, standalone_path, setup_path):
        if not os.path.isfile(req):
            print(f"FAIL: Требуемый файл {req} отсутствует! Запустите сборку.")
            sys.exit(1)

    checks = [
        [sys.executable, "tools/scrub_metadata.py", "--verify", "--verify-times", dist_dir],
        [sys.executable, "tools/scrub_metadata.py", "--verify", "--verify-times", "--file", standalone_path],
        [sys.executable, "tools/scrub_metadata.py", "--verify", "--verify-times", "--file", setup_path],
        [sys.executable, "tools/deep_scan_binary.py", dist_dir],
        [sys.executable, "tools/deep_scan_binary.py", standalone_path],
        [sys.executable, "tools/deep_scan_binary.py", setup_path],
    ]
    all_errors = []
    for cmd in checks:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode != 0:
            all_errors.append(f"{' '.join(cmd[1:])} -> rc={r.returncode}: {(r.stdout + r.stderr).strip()}")

    if all_errors:
        print("FAIL: Ошибки проверки бинарников:")
        for e in all_errors:
            print(f"  {e}")
        sys.exit(1)

    print("CLEAN_BINARIES_OK")
    sys.exit(0)


if __name__ == "__main__":
    main()

"""Build an executable zipapp from the sources and a wheel installation directory."""
from __future__ import annotations

import argparse
import stat
import zipfile
from pathlib import Path

root = Path(__file__).resolve().parent


def write(zipper, path, data):
    info = zipfile.ZipInfo(path, (2026, 1, 1, 0, 0, 0))
    info.external_attr = (stat.S_IFREG | 0o644) << 16
    zipper.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--vendor", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    options = parser.parse_args()
    packages = ("prompt_toolkit", "wcwidth")
    if not all((options.vendor / x / "__init__.py").is_file() for x in packages):
        parser.error("Install the dependencies into --vendor first.")
    options.output.parent.mkdir(parents=True, exist_ok=True)
    with options.output.open("wb") as f:
        f.write(b"#!/usr/bin/env python3\n")
        with zipfile.ZipFile(f, mode="w") as archive:
            write(archive, "__main__.py", b"from leopard_code.cli import main\nraise SystemExit(main())\n")
            for path in sorted((root / "leopard_code").glob("*.py")):
                write(archive, path.relative_to(root).as_posix(), path.read_bytes())
            for name in ("README.md", "LICENSE", "third_party/LICENSE-Codex", "NOTICE"):
                write(archive, name, (root / name).read_bytes())
            for path in sorted(options.vendor.rglob("*")):
                relative = path.relative_to(options.vendor)
                top = relative.parts[0]
                if (top not in packages
                    and not (top.endswith(".dist-info") and top.startswith(("prompt_toolkit-", "wcwidth-")))):
                    continue
                if path.is_file() and "__pycache__" not in relative.parts and path.suffix != ".pyc":
                    write(archive, relative.as_posix(), path.read_bytes())
    options.output.chmod(0o755)


if __name__ == "__main__":
    main()

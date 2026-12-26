from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import time
from pathlib import Path


SHELL_TOOL = {
    "name": "shell",
    "description": "Run a Bash command as the current user and return combined stdout/stderr. "
                   "Each call starts a fresh shell. Group dependent commands or set cwd.",
    "parameters": {
        "type": "object",
        "properties": {
            "cmd": {"type": "string", "description": "Bash command or script"},
            "cwd": {"type": "string", "description": "Optional directory, relative to the agent workspace or absolute"},
            "timeout": {"type": "integer", "description": "Optional timeout in seconds; 0 disables the timeout"},
            "images": {"type": "array", "items": {"type": "string"},
                       "description": "Image paths to inspect visually after the command, relative to cwd. "
                                      "Use cmd ':' to view existing files."},
        },
        "required": ["cmd"],
        "additionalProperties": False,
    },
}


class Capture:
    def __init__(self, limit: int = 24_576):
        self.half = limit // 2
        self.head = bytearray()
        self.tail = bytearray()
        self.total = 0

    def add(self, data: bytes) -> None:
        self.total += len(data)
        n = max(self.half - len(self.head), 0)
        self.head.extend(data[:n])
        self.tail.extend(data[n:])
        if len(self.tail) > self.half:
            del self.tail[:-self.half]

    def text(self) -> str:
        missing = self.total - len(self.head) - len(self.tail)
        if missing > 0:
            return (self.head.decode("utf-8", "replace") + f"\n… {missing} bytes omitted …\n"
                    + self.tail.decode("utf-8", "replace"))
        return (self.head + self.tail).decode("utf-8", "replace")


def parse_args(arguments: str, workspace: Path, default_timeout: int) -> tuple[str, Path, int, list[str]]:
    args = json.loads(arguments)
    if not isinstance(args, dict):
        raise ValueError("shell arguments must be an object")
    if extra := set(args) - {"cmd", "cwd", "timeout", "images"}:
        raise ValueError(f"unknown shell arguments: {', '.join(sorted(extra))}")
    images = args.get("images", [])
    if not isinstance(images, list) or any(not isinstance(p, str) or not p or "\0" in p for p in images):
        raise ValueError("images must be an array of local image paths")
    cmd = args.get("cmd", ":" if images else None)
    if not isinstance(cmd, str) or not cmd.strip() or "\0" in cmd:
        raise ValueError("cmd must be a non-empty Bash script")
    cwd = args.get("cwd")
    if cwd is not None and (not isinstance(cwd, str) or not cwd.strip() or "\0" in cwd):
        raise ValueError("cwd must be a valid directory")
    path = (workspace / Path(cwd).expanduser()).resolve() if cwd else workspace
    timeout = args.get("timeout", default_timeout)
    if type(timeout) is not int or timeout < 0:
        raise ValueError("timeout must be a non-negative integer")
    return cmd, path, timeout, images


def stop(proc: subprocess.Popen) -> None:
    def send(sig: int) -> None:
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass

    send(signal.SIGTERM)
    try:
        proc.wait(timeout=0.4)
    except subprocess.TimeoutExpired:
        pass
    send(signal.SIGKILL)
    proc.wait()


def run(cmd: str, cwd: Path, timeout: int) -> dict:
    start = time.monotonic()
    result = Capture()
    timed_out = False
    with subprocess.Popen(
        ["bash", "-c", cmd], cwd=cwd, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
    ) as proc:
        assert proc.stdout is not None
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                exited_at = None
                while True:
                    now = time.monotonic()
                    if proc.poll() is not None and exited_at is None:
                        exited_at = now
                    if timeout and now - start >= timeout and exited_at is None:
                        timed_out = True
                        stop(proc)
                        exited_at = now
                    # A detached child can keep stdout open after Bash exits.
                    if exited_at is not None and now - exited_at > 0.3:
                        break
                    if selector.select(0.05):
                        data = os.read(proc.stdout.fileno(), 65536)
                        if not data:
                            selector.unregister(proc.stdout)
                            if exited_at is not None:
                                break
                        else:
                            result.add(data)
                    elif exited_at is not None:
                        break
                if proc.poll() is None:
                    proc.wait()
        except BaseException:
            stop(proc)
            raise
    return {
        "exit_code": proc.returncode, "timed_out": timed_out,
        "duration_s": round(time.monotonic() - start, 2), "output": result.text(),
    }

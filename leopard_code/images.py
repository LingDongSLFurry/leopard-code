"""Snapshot local image inputs. No decoder or display server needed for file input."""
from __future__ import annotations

import base64
import os
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path

from .terminal_text import single
from .types import Image, Turn

MAX_BYTES = 20 * 1024 * 1024
SUFFIX = r"\.(?:png|jpe?g|webp|gif)"
REFERENCE = re.compile(
    r'(?<![a-zA-Z0-9_.@])@(?!@)(?:"([^"\n]+' + SUFFIX + r')"|'
    r"'([^'\n]+" + SUFFIX + r")'|"
    r'([^\s"\'<>]+?' + SUFFIX + r')(?=$|[\s,.;:!?，。；：！？、)\]]))'
    r'|\[粘贴图片 (\d+)\]', re.IGNORECASE)


class ImageError(ValueError):
    pass


def snapshot(raw: bytes, name: str) -> Image:
    if len(raw) > MAX_BYTES:
        raise ImageError("单次图片总大小不能超过 20 MiB。")
    pixels = 0
    if raw.startswith(b"\x89PNG\r\n\x1a\n") and raw[12:16] == b"IHDR" and len(raw) >= 45:
        mime = "image/png"
        w, h = struct.unpack_from(">II", raw, 16)
        pixels = w * h
    elif raw.startswith(b"\xff\xd8\xff") and b"\xff\xd9" in raw:
        mime = "image/jpeg"
    elif raw.startswith(b"RIFF") and raw[8:16] in (b"WEBPVP8 ", b"WEBPVP8L", b"WEBPVP8X"):
        mime = "image/webp"
    elif raw.startswith((b"GIF87a", b"GIF89a")) and len(raw) >= 16:
        mime = "image/gif"
        w, h = struct.unpack_from("<HH", raw, 6)
        pixels = w * h
    else:
        raise ImageError(f"无法识别图片 {name}，请使用 PNG、JPEG、WebP 或 GIF。")
    # Billable tokens depend on the model and resizing. Never charge base64 as prose.
    cost = max(128, min(4096, pixels // 750)) if pixels else 1024
    return Image(single(name), mime, base64.b64encode(raw).decode("ascii"), cost)


def check_size(images: list[Image]):
    if sum(len(im.data) * 3 // 4 - im.data.count("=", -2) for im in images) > MAX_BYTES:
        raise ImageError("单次图片总大小不能超过 20 MiB。")


def read_image(path: str, cwd: Path) -> Image:
    try:
        file = cwd / Path(path).expanduser()
        if not file.is_file():
            raise ImageError(f"找不到图片：{file}")
        with file.open("rb") as stream:
            return snapshot(stream.read(MAX_BYTES + 1), file.name)
    except (OSError, RuntimeError) as exc:
        raise ImageError(f"无法读取图片 {path}：{exc}") from exc


def prompt_turn(text: str, cwd: Path, *, paths=(), pasted=None) -> Turn:
    images = []

    def attach(image):
        images.append(image)
        check_size(images)
        return f"[图片 {len(images)} · {image.name}]"

    def reference(match):
        first, second, plain, clip = match.groups()
        if clip:
            if not pasted or clip not in pasted:
                raise ImageError("剪贴板图片已过期，请重新粘贴。")
            return attach(pasted[clip])
        return attach(read_image(first or second or plain, cwd))

    labels = [attach(read_image(path, cwd)) for path in paths]
    body = REFERENCE.sub(reference, text)
    if labels:
        body = " ".join([*labels, body]).rstrip()
    return Turn("user", body, images=images)


def clipboard_image() -> Image:
    """Read only on an explicit paste action. Keep bytes off the command line."""
    commands = []
    for mime in ("image/png", "image/jpeg", "image/webp", "image/gif"):
        if os.getenv("WAYLAND_DISPLAY") and shutil.which("wl-paste"):
            commands.append(["wl-paste", "--no-newline", "--type", mime])
        if os.getenv("DISPLAY") and shutil.which("xclip"):
            commands.append(["xclip", "-selection", "clipboard", "-t", mime, "-o"])
    if sys.platform == "darwin":
        commands.append(["osascript", "-l", "JavaScript", "-e",
                         "ObjC.import('AppKit'); const p=$.NSPasteboard.generalPasteboard;"
                         "const t=p.dataForType($.NSPasteboardTypeTIFF);"
                         "const b=$.NSBitmapImageRep.imageRepWithData(t);"
                         "$.NSFileHandle.fileHandleWithStandardOutput.writeData("
                         "b.representationUsingTypeProperties($.NSBitmapImageFileTypePNG,$()));"])
    elif os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY"):
        # GTK is an optional fallback on desktop Linux. Run it outside the TUI.
        commands.append([sys.executable, "-c", """
import gi, sys
gi.require_version('Gtk', '3.0')
from gi.repository import Gdk, Gtk
img = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).wait_for_image()
if img:
    sys.stdout.buffer.write(img.save_to_bufferv('png', [], [])[1])
"""])
    for cmd in commands:
        try:
            result = subprocess.run(cmd, capture_output=True, timeout=3, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if not result.returncode and result.stdout:
            return snapshot(result.stdout, "剪贴板")
    raise ImageError("未读到图片。可用 @路径，或检查 wl-paste、xclip 和桌面剪贴板。")

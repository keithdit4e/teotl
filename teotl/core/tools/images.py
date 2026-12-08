"""view_image: let the model look at an image file, or a frame of a video.

The agent's tools return text, so a chart it drew, a screenshot, a scanned page or a
frame of a video was out of reach. This tool reads the file and hands it to the model
as an image (the provider layer converts it for each API).

Harness rules (deterministic):

- Reading only. The path is judged by the guardrails like `read_file`, and the safe
  zone applies.
- Types and sizes the model APIs take: PNG, JPEG, GIF and WebP up to about 3.7 MB and
  8000 pixels a side. Anything else is converted (with ffmpeg or ImageMagick, where the
  environment has one) or refused with the reason. Nothing is installed.
- Only the newest few images stay in the conversation (the agent drops older ones),
  since each is sent again with every request.

It reads files on this machine by default, or wherever the agent's commands run when
given a runner, like edit_file.

    agent = Agent(provider, view_image=True)
"""

from __future__ import annotations

import base64
import shlex
import struct
import uuid
from typing import TYPE_CHECKING, Any

from teotl.core.types import Image, ToolErrorOutput, ToolOutput

if TYPE_CHECKING:
    from teotl.core.tools.jobs import Runner

MAX_BYTES = 3_750_000  # base64 stays under the APIs' 5 MB per image
MAX_SIDE = 8000  # pixels, the APIs' limit
SHRINK_TO = 1568  # long side when converting; larger images are scaled down anyway
_TYPES = {"png": "image/png", "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}

DESCRIPTION = (
    "Look at an image file (PNG, JPEG, GIF, WebP; other formats are converted when "
    "possible): a chart you made, a screenshot, a scanned page, a diagram. For a video, "
    "give `frame_at` (seconds) to see one frame (needs ffmpeg; or save a frame to an "
    "image file some other way and view that). You see the image itself, not a "
    "description."
)

PARAMETERS = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "description": "Path of the image or video file"},
        "frame_at": {
            "type": "number",
            "description": "For a video: the time in seconds of the frame to show",
        },
    },
    "required": ["path"],
}


class ImageError(Exception):
    pass


class ViewImage:
    """The view_image tool.

    Args:
        run: Runs a shell command where the agent's commands run; returns (exit code,
            output). Without one, files are read on this machine.
        cwd: Folder relative paths are resolved against.
        store: Folder for converted images and video frames, outside the workspace.
    """

    def __init__(
        self, run: Runner | None = None, cwd: str | None = None, store: str | None = None
    ) -> None:
        if run is None:
            from teotl.primitives.snapshots import run_here

            run = run_here
        self.run = run
        self.cwd = cwd
        self.store = store or f"/tmp/teotl-images-{uuid.uuid4().hex[:8]}"
        self.viewed: list[dict] = []

    async def view_image(self, path: str, frame_at: float | None = None) -> Any:
        try:
            path = self._absolute(path)
            if frame_at is not None:
                image = await self._frame(path, float(frame_at))
            else:
                image = await self._image(path)
        except ImageError as e:
            return ToolErrorOutput(f"Error: {e}")
        self.viewed.append({"path": path, "frame_at": frame_at, "label": image.label})
        return ToolOutput(text=f"Showing {image.label}.", images=[image])

    def attach(self, agent: Any) -> None:
        agent.register_tool("view_image", DESCRIPTION, self.view_image, PARAMETERS, risk="low")

    # -- reading ------------------------------------------------------------------------

    async def _image(self, path: str) -> Image:
        q = shlex.quote(path)
        _, out = await self.run(
            f"if [ -f {q} ]; then echo __SIZE__$(wc -c < {q}); head -c 64 {q} | base64; "
            f"elif [ -e {q} ]; then echo __NOTFILE__; else echo __MISSING__; fi"
        )
        if "__MISSING__" in out:
            raise ImageError(f"{path} does not exist.")
        if "__NOTFILE__" in out or "__SIZE__" not in out:
            raise ImageError(f"{path} is not a file.")
        head_text, _, rest = out.partition("__SIZE__")
        size_text, _, header_b64 = rest.partition("\n")
        size = int(size_text.strip() or 0)
        header = base64.b64decode("".join(header_b64.split()) or b"")
        kind = _kind(header)
        if kind is None or size > MAX_BYTES:
            why = "too large" if kind else "not a PNG, JPEG, GIF or WebP"
            return await self._convert(path, f"{_name(path)} ({_size(size)}, {why})")
        data = await self._read(path)
        width, height = _dimensions(data, kind)
        if max(width, height) > MAX_SIDE:
            return await self._convert(path, f"{_name(path)} ({width}x{height}, too large)")
        label = f"{_name(path)} ({width}x{height})" if width else _name(path)
        return Image(_TYPES[kind], base64.b64encode(data).decode(), label)

    async def _frame(self, path: str, seconds: float) -> Image:
        q = shlex.quote(path)
        _, out = await self.run(f"[ -f {q} ] && echo __OK__")
        if "__OK__" not in out:
            raise ImageError(f"{path} does not exist.")
        if not await self._has("ffmpeg"):
            raise ImageError(
                "showing a video frame needs ffmpeg where commands run, and it isn't "
                "there. Installing it is an ordinary command the guardrails check, so it "
                "may need approval."
            )
        target = f"{self.store}/frame-{uuid.uuid4().hex[:8]}.png"
        code, out = await self.run(
            f"mkdir -p {shlex.quote(self.store)} && ffmpeg -nostdin -loglevel error -y "
            f"-ss {max(0.0, seconds)} -i {q} -frames:v 1 -vf {_scale()} "
            f"{shlex.quote(target)} 2>&1 && [ -s {shlex.quote(target)} ] && echo __DONE__"
        )
        if "__DONE__" not in out:
            await self.run(f"rm -f {shlex.quote(target)}")
            raise ImageError(f"couldn't take a frame at {seconds}s from {path}: {out[-300:]}")
        return await self._read_converted(target, f"{_name(path)} at {seconds:g}s")

    async def _convert(self, path: str, what: str) -> Image:
        q = shlex.quote(path)
        target = f"{self.store}/view-{uuid.uuid4().hex[:8]}.png"
        t = shlex.quote(target)
        if await self._has("ffmpeg"):
            command = f"ffmpeg -nostdin -loglevel error -y -i {q} -frames:v 1 -vf {_scale()} {t}"
        elif await self._has("magick"):
            command = f"magick {q}[0] -resize {SHRINK_TO}x{SHRINK_TO}\\> {t}"
        elif await self._has("convert"):
            command = f"convert {q}[0] -resize {SHRINK_TO}x{SHRINK_TO}\\> {t}"
        else:
            raise ImageError(
                f"{what}, and there's no ffmpeg or ImageMagick where commands run to "
                "convert it. Installing one is an ordinary command the guardrails check, "
                "so it may need approval."
            )
        _, out = await self.run(
            f"mkdir -p {shlex.quote(self.store)} && {command} 2>&1 && [ -s {t} ] && echo __DONE__"
        )
        if "__DONE__" not in out:
            await self.run(f"rm -f {t}")
            raise ImageError(f"{what}, and converting it failed: {out[-300:]}")
        return await self._read_converted(target, f"{_name(path)}, converted to PNG")

    async def _read_converted(self, target: str, label: str) -> Image:
        try:
            data = await self._read(target)
        finally:
            await self.run(f"rm -f {shlex.quote(target)}")
        if len(data) > MAX_BYTES:
            raise ImageError(f"{label}, but still {_size(len(data))} after converting.")
        width, height = _dimensions(data, "png")
        return Image("image/png", base64.b64encode(data).decode(), f"{label} ({width}x{height})")

    async def _read(self, path: str) -> bytes:
        code, out = await self.run(f"base64 < {shlex.quote(path)}")
        if code != 0:
            raise ImageError(f"couldn't read {path}: {out[-300:]}")
        try:
            return base64.b64decode("".join(out.split()), validate=True)
        except ValueError as e:
            raise ImageError(f"couldn't read {path}: {e}") from e

    async def _has(self, program: str) -> bool:
        _, out = await self.run(f"command -v {program} >/dev/null 2>&1 && echo __YES__")
        return "__YES__" in out

    def _absolute(self, path: str) -> str:
        if not path.strip():
            raise ImageError("give the path of an image.")
        if path.startswith("/") or not self.cwd:
            return path
        return f"{self.cwd.rstrip('/')}/{path}"


# -- formats ----------------------------------------------------------------------------


def _kind(header: bytes) -> str | None:
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if header.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if header[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "webp"
    return None


def _dimensions(data: bytes, kind: str) -> tuple[int, int]:
    """Width and height from the file's header; (0, 0) when it can't be read."""
    try:
        if kind == "png" and data[12:16] == b"IHDR":
            return struct.unpack(">II", data[16:24])
        if kind == "gif":
            return struct.unpack("<HH", data[6:10])
        if kind == "webp":
            chunk = data[12:16]
            if chunk == b"VP8X":
                w = int.from_bytes(data[24:27], "little") + 1
                return w, int.from_bytes(data[27:30], "little") + 1
            if chunk == b"VP8 ":
                w, h = struct.unpack("<HH", data[26:30])
                return w & 0x3FFF, h & 0x3FFF
            if chunk == b"VP8L":
                bits = int.from_bytes(data[21:25], "little")
                return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        if kind == "jpeg":
            i = 2
            while i + 9 < len(data):
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                    i += 2
                    continue
                length = struct.unpack(">H", data[i + 2 : i + 4])[0]
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    h, w = struct.unpack(">HH", data[i + 5 : i + 9])
                    return w, h
                i += 2 + length
    except struct.error:
        pass
    return 0, 0


def _scale() -> str:
    """ffmpeg filter: shrink so the long side is at most SHRINK_TO (never enlarge)."""
    n = SHRINK_TO
    return shlex.quote(f"scale='if(gte(iw,ih),min({n},iw),-2)':'if(gte(iw,ih),-2,min({n},ih))'")


def _name(path: str) -> str:
    return path.rsplit("/", 1)[-1] or path


def _size(n: int) -> str:
    if n >= 100_000:
        return f"{n / 1_000_000:.1f} MB"
    return f"{n / 1000:.0f} KB" if n >= 1000 else f"{n} bytes"

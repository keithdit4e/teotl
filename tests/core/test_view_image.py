"""view_image: images reach the model, in every provider's format, and old ones are dropped."""

import base64
import struct
import zlib

import pytest

from teotl.core.agent import IMAGE_DROPPED_NOTE, MAX_IMAGES_KEPT, Agent
from teotl.core.provider import _to_gemini_contents, _to_ollama_messages, _to_openai_messages
from teotl.core.tools.images import MAX_BYTES, ViewImage, _dimensions, _kind
from teotl.core.types import ActionType, CompletionResult, ToolCall, ToolOutput
from teotl.primitives.guardrails.classifier import classify


def png(width=3, height=2) -> bytes:
    """A real (tiny) PNG, without an image library."""

    def chunk(kind, data):
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    rows = b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


@pytest.mark.asyncio
async def test_a_png_is_handed_over_as_an_image(tmp_path):
    (tmp_path / "plot.png").write_bytes(png(3, 2))
    out = await ViewImage(cwd=str(tmp_path)).view_image("plot.png")
    assert isinstance(out, ToolOutput) and out.text == "Showing plot.png (3x2)."
    (image,) = out.images
    assert image.media_type == "image/png" and base64.b64decode(image.data) == png(3, 2)


@pytest.mark.asyncio
async def test_missing_folders_and_other_formats(tmp_path):
    tool = ViewImage(cwd=str(tmp_path))

    async def nothing(program):
        return False

    tool._has = nothing  # an environment without ffmpeg or ImageMagick
    assert "does not exist" in await tool.view_image("nope.png")
    assert "is not a file" in await tool.view_image(str(tmp_path))
    (tmp_path / "notes.txt").write_text("hello")
    out = await tool.view_image("notes.txt")
    assert out.startswith("Error: notes.txt") and "not a PNG, JPEG, GIF or WebP" in out
    assert "no ffmpeg or ImageMagick" in out and "may need approval" in out
    big = png() + b"\x00" * (MAX_BYTES + 1)
    (tmp_path / "big.png").write_bytes(big)
    assert "too large" in await tool.view_image("big.png")
    (tmp_path / "v.mp4").write_bytes(b"\x00" * 10)
    assert "needs ffmpeg" in await tool.view_image("v.mp4", frame_at=2)


@pytest.mark.asyncio
async def test_other_formats_are_converted_where_a_converter_exists(tmp_path):
    """The ffmpeg command runs where commands run; here a stand-in writes the PNG."""
    ran = []

    async def run(command):
        from teotl.primitives.snapshots import run_here

        ran.append(command)
        if command.startswith("command -v ffmpeg"):
            return 0, "__YES__\n"
        if "ffmpeg -nostdin" in command:
            target = command.split(" 2>&1")[0].split()[-1].strip("'")
            (tmp_path / "out").mkdir(exist_ok=True)
            with open(target, "wb") as f:
                f.write(png(5, 4))
            return 0, "__DONE__\n"
        return await run_here(command)

    (tmp_path / "scan.bmp").write_bytes(b"BM" + b"\x00" * 60)
    tool = ViewImage(run=run, cwd=str(tmp_path), store=str(tmp_path / "out"))
    out = await tool.view_image("scan.bmp")
    assert isinstance(out, ToolOutput), out
    assert out.text == "Showing scan.bmp, converted to PNG (5x4)."
    assert out.images[0].media_type == "image/png"
    assert any("scale=" in c for c in ran)
    assert list((tmp_path / "out").iterdir()) == []  # converted copy removed

    out = await tool.view_image("scan.bmp", frame_at=1.5)
    assert any("-ss 1.5 " in c for c in ran) and out.text == "Showing scan.bmp at 1.5s (5x4)."


def test_formats_and_sizes():
    assert _kind(png()) == "png" and _dimensions(png(7, 9), "png") == (7, 9)
    gif = b"GIF89a" + struct.pack("<HH", 640, 480) + b"\x00" * 10
    assert _kind(gif) == "gif" and _dimensions(gif, "gif") == (640, 480)
    jpeg = (
        b"\xff\xd8\xff\xe0"
        + struct.pack(">H", 16)
        + b"JFIF\x00"
        + b"\x00" * 9
        + b"\xff\xc0"
        + struct.pack(">HBHH", 17, 8, 300, 400)
        + b"\x00" * 12
    )
    assert _kind(jpeg) == "jpeg" and _dimensions(jpeg, "jpeg") == (400, 300)
    webp = b"RIFF\x00\x00\x00\x00WEBPVP8X" + b"\x00" * 8 + (99).to_bytes(3, "little")
    webp += (49).to_bytes(3, "little")
    assert _kind(webp) == "webp" and _dimensions(webp, "webp") == (100, 50)
    assert _kind(b"hello") is None


def test_view_image_is_judged_as_a_read():
    action = classify(ToolCall(id="1", name="view_image", args={"path": "/app/a.png"}))
    assert action.type == ActionType.READ and action.target == "/app/a.png"


# -- in an agent and the providers ---------------------------------------------------


class Scripted:
    model = model_name = "scripted"
    context_window = 200_000

    def __init__(self, *steps):
        self.steps = list(steps)
        self.messages = []

    async def complete(self, messages=None, **kwargs):
        self.messages.append(list(messages or []))
        step = self.steps.pop(0) if self.steps else "final"
        if isinstance(step, tuple):
            name, args = step
            call = ToolCall(id=f"t{len(self.messages)}", name=name, args=args)
            return CompletionResult(tool_calls=[call], done=False)
        return CompletionResult(content=step)


def _images_in(messages):
    found = []
    for m in messages:
        for b in m["content"] if isinstance(m["content"], list) else []:
            for i in b.get("content") if isinstance(b.get("content"), list) else []:
                found.append(i["type"] if i["type"] == "image" else i.get("text"))
    return found


@pytest.mark.asyncio
async def test_the_model_sees_the_image_and_only_the_newest_few_stay(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for n in range(MAX_IMAGES_KEPT + 1):
        (tmp_path / f"p{n}.png").write_bytes(png(n + 1, 1))
    views = [("view_image", {"path": f"p{n}.png"}) for n in range(MAX_IMAGES_KEPT + 1)]
    provider = Scripted(*views, "done")
    agent = Agent(provider=provider, skills=[], sandbox="off", view_image=True)
    response = await agent.run("look")
    assert response.text == "done"

    first = provider.messages[1][-1]["content"][0]  # the request after the first view
    assert first["type"] == "tool_result"
    text, label, image = first["content"]
    assert text["text"] == "Showing p0.png (1x1)." and label["text"] == "Image: p0.png (1x1)"
    assert image["type"] == "image" and image["source"]["media_type"] == "image/png"

    last = _images_in(provider.messages[-1])
    assert last.count("image") == MAX_IMAGES_KEPT and last.count(IMAGE_DROPPED_NOTE) == 1
    assert last.index(IMAGE_DROPPED_NOTE) < last.index("image")  # the oldest went
    assert agent.images.viewed[0]["path"] == "p0.png"


def _history():
    data = base64.b64encode(png()).decode()
    return [
        {"role": "user", "content": "look"},
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "t1", "name": "view_image", "input": {}}],
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "t1",
                    "content": [
                        {"type": "text", "text": "Showing a.png (3x2)."},
                        {
                            "type": "image",
                            "source": {"type": "base64", "media_type": "image/png", "data": data},
                        },
                    ],
                }
            ],
        },
    ], data


def test_openai_gets_the_image_in_a_user_message_after_the_tool_message():
    history, data = _history()
    out = _to_openai_messages(history)
    tool, user = out[-2], out[-1]
    assert tool == {"role": "tool", "tool_call_id": "t1", "content": "Showing a.png (3x2)."}
    assert user["role"] == "user"
    assert user["content"][1]["image_url"]["url"] == f"data:image/png;base64,{data}"


def test_ollama_and_gemini_get_the_image():
    history, data = _history()
    assert _to_ollama_messages(history)[-1]["images"] == [data]
    parts = _to_gemini_contents(history)[-1]["parts"]
    assert parts[0]["function_response"]["response"]["result"] == "Showing a.png (3x2)."
    assert parts[1]["inline_data"] == {"mime_type": "image/png", "data": png()}

"""The MCP tools: paste a reel URL -> metadata, caption, hashtags, comments, transcript, key frames,
a full-video storyboard and the MP4 file. Registered on either the local stdio server or the hosted
HTTP server (see server.py)."""

from __future__ import annotations

import base64
import functools
import shutil
import sys
import traceback
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import (
    BlobResourceContents,
    EmbeddedResource,
    ResourceLink,
    ToolAnnotations,
)
from pydantic import Field

from . import core

INSTRUCTIONS = """\
Tools for understanding Instagram reels. When the user pastes an instagram.com/reel/... (or /p/, /reels/)
link, call `analyze_reel` first: it downloads the reel and returns metadata, caption, hashtags, top
comments, the spoken transcript, key frames as images, and the MP4 file. Then go deeper as needed:
- `watch_reel`: the whole video as time-stamped storyboard sheets (about 1 frame/sec) with matching transcript.
- `get_reel_frames` with `timestamps=[...]`: zoom in on exact moments in high resolution (e.g. read on-screen text/code).
- `get_reel_comments`: more comments, sorted by likes or recency.
- `get_reel_video`: the MP4 file (path + resource), optionally embedded.
All files are cached locally per reel, so repeat calls are fast.
"""

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)

Url = Annotated[str, Field(description="Instagram reel/post URL (query strings are fine) or bare shortcode.")]


def _tool(fn):
    """Turn every failure into a ToolError so Claude sees a readable message."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any):
        try:
            return fn(*args, **kwargs)
        except ToolError:
            raise
        except core.ReelError as e:
            raise ToolError(str(e)) from e
        except Exception as e:  # noqa: BLE001
            traceback.print_exc(file=sys.stderr)
            raise ToolError(f"{type(e).__name__}: {e}") from e

    TOOLS.append(wrapper)
    return wrapper


TOOLS: list = []

# In hosted (HTTP) mode files are served at {FILE_BASE_URL}/files/<shortcode>/<name> instead of local paths.
FILE_BASE_URL: str | None = None


def register(server: MCPServer) -> None:
    for fn in TOOLS:
        server.add_tool(fn, annotations=READ_ONLY, structured_output=False)


def ref(path: Path) -> str:
    """How to refer to a cached file: a local path (stdio mode) or an authenticated URL (hosted mode)."""
    path = Path(path).resolve()
    if FILE_BASE_URL:
        try:
            rel = path.relative_to(core.DATA_DIR)
            return f"{FILE_BASE_URL}/files/{rel.as_posix()}"
        except ValueError:
            pass
    return str(path)


# --------------------------------------------------------------------------- helpers


def _video_link(video: Path) -> ResourceLink:
    uri = ref(video)
    return ResourceLink(
        name=video.name,
        title=f"Reel video ({video.parent.name})",
        uri=uri if FILE_BASE_URL else video.resolve().as_uri(),
        mime_type="video/mp4",
        size=video.stat().st_size,
        description=f"Downloaded reel MP4: {uri}",
    )


def _video_embedded(video: Path) -> EmbeddedResource:
    return EmbeddedResource(
        resource=BlobResourceContents(
            uri=video.resolve().as_uri(),
            mime_type="video/mp4",
            blob=base64.b64encode(video.read_bytes()).decode(),
        )
    )


def _files_section(paths: dict[str, Path], code: str) -> str:
    d = core.reel_dir(code)
    if FILE_BASE_URL:
        lines = ["## Files (download with the same Bearer token)"]
    else:
        lines = ["## Local files", f"- folder: {d}"]
    for k, p in paths.items():
        lines.append(f"- {k}: {ref(p)}")
    lines.append(f"- context (JSON: metadata + comments): {ref(d / 'context.json')}")
    return "\n".join(lines)


def _transcript_or_note(video: Path, enabled: bool) -> tuple[str, dict | None]:
    if not enabled:
        return "", None
    if not core.whisper_available():
        return "## Transcript\n(unavailable: install with `uv sync --extra transcribe`)", None
    try:
        tr = core.transcribe(video)
        return core.format_transcript(tr), tr
    except Exception as e:  # noqa: BLE001
        core.log(f"transcription failed: {e}")
        return f"## Transcript\n(failed: {e})", None


# --------------------------------------------------------------------------- tools


@_tool
def analyze_reel(
    url: Url,
    frames: Annotated[int, Field(ge=0, le=24, description="Key frames to return as images (scene-aware).")] = 8,
    frame_width: Annotated[int, Field(ge=160, le=1080, description="Width in px of each key frame.")] = 480,
    max_comments: Annotated[int, Field(ge=0, le=500, description="Top comments to include (by likes).")] = 40,
    transcript: Annotated[bool, Field(description="Transcribe the audio with local Whisper.")] = True,
    include_cover: Annotated[bool, Field(description="Include the reel's cover/thumbnail image.")] = True,
    include_video: Annotated[bool, Field(description="Attach the downloaded MP4 as a resource link.")] = True,
    refresh: Annotated[bool, Field(description="Ignore the cache and re-fetch from Instagram.")] = False,
) -> list:
    """One-shot full context for an Instagram reel: downloads it, then returns metadata (creator, date,
    likes, comment count, duration, audio), caption, hashtags/mentions, top comments, the spoken
    transcript, key frames as images, the cover image, and the MP4 file. Start here for any reel link."""
    ctx = core.get_context(url, refresh=refresh, max_comments=max(max_comments, 50))
    code = ctx["shortcode"]
    files = core.download_video(code, refresh=refresh)
    video = files["video"]
    if not ctx.get("duration"):
        ctx["duration"] = core.probe_duration(video)

    tr_text, _ = _transcript_or_note(video, transcript)
    key_frames = core.extract_frames(video, count=frames, width=frame_width, mode="smart") if frames else []

    text_parts = [core.format_overview(ctx)]
    if tr_text:
        text_parts.append(tr_text)
    if max_comments:
        text_parts.append(core.format_comments(ctx, max_comments, "top"))
    text_parts.append(_files_section(files, code))
    if key_frames:
        text_parts.append(
            "## Key frames (images follow in this order)\n"
            + "\n".join(f"{i + 1}. @ {core.fmt_ts(t)} — {ref(p)}" for i, (t, p) in enumerate(key_frames))
            + "\nTip: call watch_reel to see the whole video, or get_reel_frames(timestamps=[...]) to zoom in."
        )

    out: list = ["\n\n".join(text_parts)]
    if include_video:
        out.append(_video_link(video))
    if include_cover and "cover" in files:
        out += ["Cover image:", Image(path=files["cover"])]
    for i, (t, p) in enumerate(key_frames):
        out += [f"Frame {i + 1} @ {core.fmt_ts(t)}", Image(path=p)]
    return out


@_tool
def watch_reel(
    url: Url,
    fps: Annotated[float, Field(gt=0, le=4, description="Frames sampled per second of video (auto-lowered for long videos).")] = 1.0,
    frame_width: Annotated[int, Field(ge=160, le=540, description="Width of each tile in px.")] = 320,
    sheet_columns: Annotated[int, Field(ge=1, le=8)] = 4,
    sheet_rows: Annotated[int, Field(ge=1, le=6)] = 3,
    max_frames: Annotated[int, Field(ge=4, le=200, description="Upper bound on total sampled frames.")] = 72,
    transcript: Annotated[bool, Field(description="Interleave transcript lines for each sheet's time span.")] = True,
) -> list:
    """'Watch' the entire reel: samples the whole video at ~1 fps and returns storyboard sheets (grids of
    frames in reading order, left->right, top->bottom), each labeled with its time span and the transcript
    spoken during it. Use this to understand the full visual flow, edits, on-screen text and demos."""
    code = core.parse_shortcode(url)
    files = core.download_video(code)
    video = files["video"]
    sheets = core.storyboard(video, fps=fps, width=frame_width, columns=sheet_columns, rows=sheet_rows,
                             max_frames=max_frames)
    _, tr = _transcript_or_note(video, transcript)
    duration = core.probe_duration(video)
    step = sheets[0]["step"]
    out: list = [
        f"# Storyboard of reel {code} — duration {duration}s, one frame every {step}s, "
        f"{len(sheets)} sheet(s). Tiles read left→right, top→bottom; tile n of a sheet is at "
        f"start + (n-1)×{step}s.\nVideo file: {ref(video)}"
    ]
    for i, s in enumerate(sheets):
        label = f"## Sheet {i + 1}/{len(sheets)}: {core.fmt_ts(s['start'])} → {core.fmt_ts(s['end'])} ({s['count']} frames)"
        if tr:
            lines = [f"[{core.fmt_ts(seg['start'])}] {seg['text']}" for seg in tr["segments"]
                     if s["start"] - s["step"] / 2 <= seg["start"] < s["end"]]
            label += "\nSpoken during this span:\n" + ("\n".join(lines) if lines else "(nothing)")
        out += [label, Image(path=s["path"])]
    return out


@_tool
def get_reel_info(
    url: Url,
    max_comments: Annotated[int, Field(ge=0, le=500)] = 30,
    refresh: bool = False,
) -> str:
    """Fast metadata only (no video download): creator, date, likes, comment count, caption, hashtags,
    mentions, audio/location/tags when logged in, plus top comments."""
    ctx = core.get_context(url, refresh=refresh, max_comments=max(max_comments, 50))
    parts = [core.format_overview(ctx)]
    if max_comments:
        parts.append(core.format_comments(ctx, max_comments, "top"))
    return "\n\n".join(parts)


@_tool
def get_reel_comments(
    url: Url,
    limit: Annotated[int, Field(ge=1, le=2000, description="Max comments to return.")] = 100,
    sort: Annotated[Literal["top", "recent", "default"], Field(description="top = most liked first.")] = "top",
    refresh: bool = False,
) -> str:
    """Comments on the reel with author, likes, reply count and date. Without a logged-in cookie session
    Instagram only exposes a small preview (~10-15 comments); with one, comments are paginated up to `limit`."""
    ctx = core.get_context(url, refresh=refresh, max_comments=limit)
    return core.format_comments(ctx, limit, sort)


@_tool
def get_reel_frames(
    url: Url,
    count: Annotated[int, Field(ge=1, le=40, description="Number of frames (ignored if timestamps given).")] = 12,
    mode: Annotated[Literal["smart", "scene", "uniform"], Field(
        description="smart = shot changes + even fill; scene = shot changes only; uniform = evenly spaced.")] = "smart",
    width: Annotated[int, Field(ge=160, le=1080, description="Frame width in px; use 1080 to read small text.")] = 480,
    start: Annotated[float | None, Field(ge=0, description="Only sample from this second.")] = None,
    end: Annotated[float | None, Field(gt=0, description="Only sample up to this second.")] = None,
    timestamps: Annotated[list[float] | None, Field(description="Exact seconds to grab, e.g. [3.5, 12].")] = None,
    grid: Annotated[bool, Field(description="Return one contact-sheet image instead of separate images.")] = False,
) -> list:
    """Extract frames from the reel as images. Use `timestamps` + a large `width` to zoom into specific
    moments (e.g. to read code or text on screen), or start/end to focus on a section."""
    code = core.parse_shortcode(url)
    video = core.download_video(code)["video"]
    frames = core.extract_frames(video, count=count, width=width, mode=mode, start=start, end=end,
                                 timestamps=timestamps)
    if not frames:
        raise ToolError("No frames could be extracted.")
    header = f"{len(frames)} frame(s) from reel {code} (duration {core.probe_duration(video)}s):\n" + \
        "\n".join(f"{i + 1}. @ {core.fmt_ts(t)} — {ref(p)}" for i, (t, p) in enumerate(frames))
    if grid:
        sheet = core.make_grid(frames, video.parent / f"grid_{len(frames)}_{frames[0][0]:.0f}_{width}.jpg")
        return [header + "\nOne contact sheet follows (left→right, top→bottom in the order above).", Image(path=sheet)]
    out: list = [header]
    for i, (t, p) in enumerate(frames):
        out += [f"Frame {i + 1} @ {core.fmt_ts(t)}", Image(path=p)]
    return out


@_tool
def get_reel_video(
    url: Url,
    embed: Annotated[bool, Field(description="Also embed the MP4 bytes (base64) for clients that accept video.")] = False,
    max_embed_mb: Annotated[float, Field(gt=0, le=100)] = 20,
    refresh: bool = False,
) -> list:
    """Download the reel and return the MP4 file: its local path, a file resource link (video/mp4), the cover
    image path, and optionally the embedded video bytes. Note Claude itself reads video via frames, so use
    watch_reel / get_reel_frames to actually look at it."""
    code = core.parse_shortcode(url)
    files = core.download_video(code, refresh=refresh)
    video = files["video"]
    size_mb = video.stat().st_size / 1_048_576
    out: list = [
        f"Reel {code} downloaded.\nVideo: {ref(video)} ({size_mb:.1f} MB, {core.probe_duration(video)}s)"
        + (f"\nCover: {ref(files['cover'])}" if "cover" in files else ""),
        _video_link(video),
    ]
    if embed:
        if size_mb <= max_embed_mb:
            out.append(_video_embedded(video))
        else:
            out.append(f"(Not embedded: {size_mb:.1f} MB exceeds max_embed_mb={max_embed_mb}.)")
    return out


@_tool
def transcribe_reel(
    url: Url,
    model: Annotated[str | None, Field(
        description="Whisper model: tiny, base, small, medium, large-v3 (bigger = better, slower). "
                    "Default from IG_WHISPER_MODEL (base). Larger models are much slower on CPU.")] = None,
    language: Annotated[str | None, Field(
        description="Force a language code (e.g. 'en', 'hi'). Default: auto-detect "
                    "(Hindi/Urdu speech is transcribed as readable Hinglish).")] = None,
) -> str:
    """Speech-to-text of the reel's audio with timestamps and detected language (local faster-whisper)."""
    code = core.parse_shortcode(url)
    video = core.download_video(code)["video"]
    return core.format_transcript(core.transcribe(video, model, language))


@_tool
def check_setup() -> str:
    """Report the agent's configuration: ffmpeg, Whisper, login cookies, data folder."""
    cookie = core.describe_cookie_source()
    stats = core.cache_stats()
    return "\n".join([
        f"mode: {'hosted (HTTP)' if FILE_BASE_URL else 'local (stdio)'}",
        f"data dir: {core.DATA_DIR} ({stats['reels']} cached reels, {stats['bytes'] / 1_048_576:.1f} MB)",
        f"ffmpeg: {shutil.which(core.FFMPEG) or core.FFMPEG}",
        f"ffprobe: {shutil.which(core.FFPROBE) or core.FFPROBE}",
        f"whisper: {'installed' if core.whisper_available() else 'not installed (uv sync --extra transcribe)'}"
        f" · model={core.WHISPER_MODEL} device={core.WHISPER_DEVICE} language={core.WHISPER_LANGUAGE or 'auto'}",
        f"login: {cookie}",
    ])


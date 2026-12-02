"""Core logic: resolve Instagram reel URLs, pull metadata + comments, download the
video, extract frames, and transcribe the audio. Everything is cached on disk per
reel under DATA_DIR/<shortcode>/.

IMPORTANT: this module runs inside a stdio MCP server, so nothing may be printed
to stdout. All diagnostics go to stderr.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yt_dlp
from yt_dlp.extractor.instagram import _id_to_pk
from yt_dlp.networking import Request

# --------------------------------------------------------------------------- config

PROJECT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("IG_AGENT_DATA_DIR") or PROJECT_DIR / "downloads").resolve()
# Server state (auth database, uploaded Instagram cookies). Never committed.
STATE_DIR = Path(os.environ.get("IG_STATE_DIR") or PROJECT_DIR / "data").resolve()
COOKIES_FILE = os.environ.get("IG_COOKIES_FILE") or None
COOKIES_FROM_BROWSER = os.environ.get("IG_COOKIES_FROM_BROWSER") or None
# cookies.txt uploaded by an admin from the web dashboard (used when no env var is set)
UPLOADED_COOKIES_FILE = STATE_DIR / "instagram_cookies.txt"
FFMPEG = os.environ.get("IG_FFMPEG") or shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = os.environ.get("IG_FFPROBE") or shutil.which("ffprobe") or "ffprobe"
WHISPER_MODEL = os.environ.get("IG_WHISPER_MODEL", "base")
WHISPER_DEVICE = os.environ.get("IG_WHISPER_DEVICE", "auto")
WHISPER_COMPUTE = os.environ.get("IG_WHISPER_COMPUTE", "int8")
WHISPER_LANGUAGE = os.environ.get("IG_WHISPER_LANGUAGE") or None  # e.g. "hi", "en"; default auto-detect
INFO_TTL_SECONDS = int(os.environ.get("IG_INFO_TTL_SECONDS", "3600"))

IG_WEB_APP_ID = "936619743392459"
IG_API_HEADERS = {
    "X-IG-App-ID": IG_WEB_APP_ID,
    "X-ASBD-ID": "359341",
    "X-IG-WWW-Claim": "0",
    "Origin": "https://www.instagram.com",
    "Referer": "https://www.instagram.com/",
    "Accept": "*/*",
}


_ZW_RE = re.compile("[\u200b\u200c\u200d\ufeff]")  # zero-width chars Instagram sprinkles in text


class ReelError(Exception):
    """An anticipated failure whose message is safe and useful to show the model."""


def log(msg: str) -> None:
    print(f"[instagram-agent] {msg}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- URL handling

_URL_RE = re.compile(
    r"instagram\.com/(?:[A-Za-z0-9_.]+/)?(?P<kind>reels?|p|tv)/(?P<code>[A-Za-z0-9_-]+)",
    re.IGNORECASE,
)
_CODE_RE = re.compile(r"[A-Za-z0-9_-]{5,64}")


def parse_shortcode(url_or_code: str) -> str:
    """Accepts a reel/post URL (any tracking query string) or a bare shortcode."""
    s = (url_or_code or "").strip().strip("<>\"'")
    m = _URL_RE.search(s)
    if m:
        return m.group("code")
    if _CODE_RE.fullmatch(s):
        return s
    raise ReelError(
        f"Could not find an Instagram reel/post shortcode in {url_or_code!r}. "
        "Expected something like https://www.instagram.com/reel/DgX7xuCx4P6/"
    )


def canonical_url(code: str) -> str:
    return f"https://www.instagram.com/reel/{code}/"


def reel_dir(code: str) -> Path:
    d = DATA_DIR / code
    d.mkdir(parents=True, exist_ok=True)
    return d


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def reel_lock(code: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(code, threading.Lock())


def _dir_size(d: Path) -> int:
    return sum(f.stat().st_size for f in d.rglob("*") if f.is_file())


def cache_stats() -> dict[str, Any]:
    if not DATA_DIR.exists():
        return {"reels": 0, "bytes": 0}
    dirs = [d for d in DATA_DIR.iterdir() if d.is_dir()]
    return {"reels": len(dirs), "bytes": sum(_dir_size(d) for d in dirs)}


def cleanup_cache(max_age_hours: float) -> tuple[int, int]:
    """Delete cached reels not touched for `max_age_hours` (0 = everything). Returns (reels, bytes) freed."""
    if not DATA_DIR.exists():
        return 0, 0
    cutoff = time.time() - max_age_hours * 3600
    removed = freed = 0
    for d in DATA_DIR.iterdir():
        if not d.is_dir():
            continue
        lock = reel_lock(d.name)
        if not lock.acquire(blocking=False):
            continue  # in use right now
        try:
            newest = max((f.stat().st_mtime for f in d.rglob("*")), default=d.stat().st_mtime)
            if max_age_hours <= 0 or newest < cutoff:
                size = _dir_size(d)
                shutil.rmtree(d, ignore_errors=True)
                removed += 1
                freed += size
        finally:
            lock.release()
    return removed, freed


# --------------------------------------------------------------------------- yt-dlp plumbing


class _StderrLogger:
    def debug(self, msg: str) -> None:  # yt-dlp routes info/progress here too
        pass

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        log(f"yt-dlp warning: {msg}")

    def error(self, msg: str) -> None:
        log(f"yt-dlp error: {msg}")


def _ydl_opts(**extra: Any) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "noprogress": True,
        "no_color": True,
        "logger": _StderrLogger(),
        "socket_timeout": 30,
        "retries": 3,
    }
    if os.environ.get("IG_FFMPEG"):
        opts["ffmpeg_location"] = os.environ["IG_FFMPEG"]
    kind, value = cookie_source()
    if kind == "browser":
        browser, _, profile = value.partition(":")
        opts["cookiesfrombrowser"] = (browser.strip(), profile.strip() or None, None, None)
    elif kind in ("file", "uploaded"):
        opts["cookiefile"] = value
    opts.update(extra)
    return opts


def cookie_source() -> tuple[str, str | None]:
    """Which Instagram login is in use: ('file'|'browser'|'uploaded'|'none', value)."""
    if COOKIES_FILE:
        return "file", COOKIES_FILE
    if COOKIES_FROM_BROWSER:
        return "browser", COOKIES_FROM_BROWSER
    if UPLOADED_COOKIES_FILE.exists():
        return "uploaded", str(UPLOADED_COOKIES_FILE)
    return "none", None


def describe_cookie_source() -> str:
    kind, value = cookie_source()
    return {
        "file": f"cookies file {value} (exists={bool(value) and os.path.exists(value)})",
        "browser": f"cookies from browser '{value}'",
        "uploaded": "cookies.txt uploaded via the web dashboard",
        "none": "none (anonymous: preview comments only, no plays/audio/tags, public reels only)",
    }[kind]


def _is_logged_in(ydl: yt_dlp.YoutubeDL) -> bool:
    return any(c.name == "sessionid" and "instagram.com" in c.domain for c in ydl.cookiejar)


def _friendly_ytdlp_error(e: Exception, code: str) -> ReelError:
    msg = str(e)
    hint = ""
    low = msg.lower()
    if any(k in low for k in ("login", "private", "rate", "not available", "requested content is not available", "401", "403")):
        hint = (
            "\nHint: Instagram may require a logged-in session for this reel (private account, "
            "age-restricted, or rate-limited; servers on cloud IPs are blocked more often). Provide a "
            "logged-in session: upload a cookies.txt on the web dashboard (hosted mode), or set "
            "IG_COOKIES_FILE / IG_COOKIES_FROM_BROWSER=firefox (local mode)."
        )
    return ReelError(f"Failed to fetch reel {code}: {msg}{hint}")


def _api_get_json(ydl: yt_dlp.YoutubeDL, url: str) -> dict[str, Any] | None:
    """GET an Instagram web-API URL using yt-dlp's networking + cookie jar."""
    headers = dict(IG_API_HEADERS)
    csrf = next(
        (c.value for c in ydl.cookiejar if c.name == "csrftoken" and "instagram.com" in c.domain), None
    )
    if csrf:
        headers["X-CSRFToken"] = csrf
    try:
        with ydl.urlopen(Request(url, headers=headers)) as resp:
            body = resp.read()
        return json.loads(body)
    except Exception as e:  # noqa: BLE001 - best effort, caller falls back
        log(f"API request failed ({url.split('?')[0]}): {e}")
        return None


# --------------------------------------------------------------------------- logged-in extras


def _fetch_private_media_info(ydl: yt_dlp.YoutubeDL, pk: int) -> dict[str, Any]:
    """Extra fields only available with a logged-in session: plays, audio, location, tags."""
    data = _api_get_json(ydl, f"https://www.instagram.com/api/v1/media/{pk}/info/")
    item = ((data or {}).get("items") or [None])[0]
    if not isinstance(item, dict):
        return {}
    out: dict[str, Any] = {}
    for key in ("play_count", "ig_play_count", "view_count", "video_duration", "product_type",
                "is_paid_partnership", "accessibility_caption", "has_audio"):
        if item.get(key) is not None:
            out[key] = item[key]
    user = item.get("user") or {}
    if user:
        out["user"] = {k: user.get(k) for k in ("username", "full_name", "is_verified", "is_private") if k in user}
    if (loc := item.get("location")) and isinstance(loc, dict):
        out["location"] = loc.get("name")
    tagged = [((u.get("user") or {}).get("username")) for u in ((item.get("usertags") or {}).get("in") or [])]
    if tagged := [t for t in tagged if t]:
        out["tagged_users"] = tagged
    coauthors = [c.get("username") for c in (item.get("coauthor_producers") or []) if c.get("username")]
    if coauthors:
        out["coauthors"] = coauthors
    sponsors = [((s.get("sponsor") or s).get("username")) for s in (item.get("sponsor_tags") or [])]
    if sponsors := [s for s in sponsors if s]:
        out["sponsors"] = sponsors
    clips = item.get("clips_metadata") or {}
    music = (clips.get("music_info") or {}).get("music_asset_info") or {}
    original = clips.get("original_sound_info") or {}
    if music:
        out["audio"] = {"type": "licensed_music", "title": music.get("title"), "artist": music.get("display_artist")}
    elif original:
        out["audio"] = {
            "type": "original_audio",
            "title": original.get("original_audio_title"),
            "artist": (original.get("ig_artist") or {}).get("username"),
        }
    return out


def _normalize_api_comment(c: dict[str, Any]) -> dict[str, Any]:
    user = c.get("user") or {}
    return {
        "id": str(c.get("pk") or c.get("id") or ""),
        "author": user.get("username"),
        "author_verified": user.get("is_verified"),
        "text": c.get("text"),
        "like_count": c.get("comment_like_count"),
        "reply_count": c.get("child_comment_count"),
        "timestamp": c.get("created_at"),
    }


def _fetch_all_comments(ydl: yt_dlp.YoutubeDL, pk: int, limit: int) -> list[dict[str, Any]] | None:
    """Paginate the comments API (needs login). Returns None if the API refused."""
    base = f"https://www.instagram.com/api/v1/media/{pk}/comments/?can_support_threading=true&permalink_enabled=false"
    comments: list[dict[str, Any]] = []
    seen: set[str] = set()
    min_id: str | None = None
    for _page in range(60):  # hard cap on pages
        url = base + (f"&min_id={urllib.parse.quote(min_id)}" if min_id else "")
        data = _api_get_json(ydl, url)
        if data is None:
            return comments or None
        for c in data.get("comments") or []:
            nc = _normalize_api_comment(c)
            if nc["id"] and nc["id"] not in seen:
                seen.add(nc["id"])
                comments.append(nc)
        min_id = data.get("next_min_id")
        if not min_id or len(comments) >= limit:
            break
        time.sleep(0.6)  # be gentle; Instagram rate-limits aggressively
    return comments[:limit]


# --------------------------------------------------------------------------- info


def _first_video_entry(info: dict[str, Any]) -> dict[str, Any]:
    if info.get("_type") == "playlist":
        for e in info.get("entries") or []:
            if e and e.get("formats"):
                return e
    return info


def _hashtags(text: str) -> list[str]:
    return sorted(set(re.findall(r"#(\w+)", text or "", flags=re.UNICODE)), key=str.lower)


def _mentions(text: str) -> list[str]:
    return sorted(set(re.findall(r"(?<![\w.])@([A-Za-z0-9_.]{1,30})", text or "")), key=str.lower)


def _build_context(raw: dict[str, Any], code: str, logged_in: bool, extra: dict[str, Any],
                   api_comments: list[dict[str, Any]] | None) -> dict[str, Any]:
    v = _first_video_entry(raw)
    caption = _ZW_RE.sub("", raw.get("description") or v.get("description") or "")
    ts = raw.get("timestamp") or v.get("timestamp")
    if api_comments is not None:
        comments, comment_source = api_comments, "instagram_api_paginated"
    else:
        comments = [
            {
                "id": c.get("id"),
                "author": c.get("author"),
                "text": c.get("text"),
                "like_count": c.get("like_count"),
                "reply_count": None,
                "timestamp": c.get("timestamp"),
            }
            for c in (raw.get("comments") or v.get("comments") or [])
        ]
        comment_source = "preview_only" if not logged_in else "yt_dlp_first_page"
    return {
        "shortcode": code,
        "url": canonical_url(code),
        "is_carousel": raw.get("_type") == "playlist",
        "username": raw.get("channel") or v.get("channel") or (extra.get("user") or {}).get("username"),
        "display_name": _ZW_RE.sub("", raw.get("uploader") or v.get("uploader") or "") or None,
        "uploader_id": raw.get("uploader_id") or v.get("uploader_id"),
        "verified": (extra.get("user") or {}).get("is_verified"),
        "posted_at": datetime.fromtimestamp(ts, tz=timezone.utc).isoformat() if ts else None,
        "timestamp": ts,
        "caption": caption,
        "hashtags": _hashtags(caption),
        "mentions": _mentions(caption),
        "like_count": raw.get("like_count") if raw.get("like_count") is not None else v.get("like_count"),
        "comment_count": raw.get("comment_count") if raw.get("comment_count") is not None else v.get("comment_count"),
        "view_count": v.get("view_count") or extra.get("view_count"),
        "play_count": extra.get("play_count") or extra.get("ig_play_count"),
        "duration": v.get("duration") or extra.get("video_duration"),
        "width": v.get("width"),
        "height": v.get("height"),
        "thumbnail": v.get("thumbnail") or raw.get("thumbnail"),
        "audio": extra.get("audio"),
        "location": extra.get("location"),
        "tagged_users": extra.get("tagged_users"),
        "coauthors": extra.get("coauthors"),
        "sponsors": extra.get("sponsors"),
        "is_paid_partnership": extra.get("is_paid_partnership"),
        "accessibility_caption": extra.get("accessibility_caption"),
        "logged_in": logged_in,
        "comment_source": comment_source,
        "comments": comments,
        "fetched_at": datetime.now(tz=timezone.utc).isoformat(),
    }


def get_context(url_or_code: str, *, refresh: bool = False, max_comments: int = 200) -> dict[str, Any]:
    """Metadata + caption + comments, without downloading the video. Cached on disk."""
    code = parse_shortcode(url_or_code)
    d = reel_dir(code)
    ctx_path = d / "context.json"
    with reel_lock(code):
        if not refresh and ctx_path.exists() and time.time() - ctx_path.stat().st_mtime < INFO_TTL_SECONDS:
            ctx = json.loads(ctx_path.read_text(encoding="utf-8"))
            if ctx.get("comment_source") != "instagram_api_paginated" or len(ctx.get("comments") or []) >= max_comments \
                    or len(ctx.get("comments") or []) >= (ctx.get("comment_count") or 0):
                return ctx

        with yt_dlp.YoutubeDL(_ydl_opts(skip_download=True, getcomments=True)) as ydl:
            try:
                raw = ydl.sanitize_info(ydl.extract_info(canonical_url(code), download=False))
            except yt_dlp.utils.DownloadError as e:
                raise _friendly_ytdlp_error(e, code) from e
            logged_in = _is_logged_in(ydl)
            extra: dict[str, Any] = {}
            api_comments = None
            if logged_in:
                pk = _id_to_pk(code)
                extra = _fetch_private_media_info(ydl, pk)
                api_comments = _fetch_all_comments(ydl, pk, max_comments)

        ctx = _build_context(raw, code, logged_in, extra, api_comments)
        # keep a few useful bits of the raw yt-dlp info alongside the context
        (d / "ytdlp_info.json").write_text(
            json.dumps({k: v for k, v in raw.items() if k not in ("formats", "thumbnails", "http_headers")},
                       ensure_ascii=False, indent=1, default=str),
            encoding="utf-8",
        )
        # duration may already be known from an earlier download
        video = d / "video.mp4"
        if not ctx.get("duration") and video.exists():
            ctx["duration"] = probe_duration(video)
        ctx_path.write_text(json.dumps(ctx, ensure_ascii=False, indent=1), encoding="utf-8")
        return ctx


# --------------------------------------------------------------------------- download


def download_video(url_or_code: str, *, refresh: bool = False) -> dict[str, Path]:
    """Downloads the reel as MP4 (<=1080p, merged audio) plus its cover image."""
    code = parse_shortcode(url_or_code)
    d = reel_dir(code)
    video = d / "video.mp4"
    cover = d / "cover.jpg"
    with reel_lock(code):
        if refresh or not video.exists():
            tmp_tmpl = str(d / "dl_video.%(ext)s")
            opts = _ydl_opts(
                outtmpl={"default": tmp_tmpl},
                format="bv*[height<=1080]+ba/b[height<=1080]/bv*+ba/b",
                merge_output_format="mp4",
                overwrites=True,
                playlist_items="1",  # carousels: first video item
            )
            with yt_dlp.YoutubeDL(opts) as ydl:
                try:
                    info = ydl.extract_info(canonical_url(code), download=True)
                except yt_dlp.utils.DownloadError as e:
                    raise _friendly_ytdlp_error(e, code) from e
                entry = _first_video_entry(info)
                paths = [rd.get("filepath") for rd in (entry.get("requested_downloads") or []) if rd.get("filepath")]
                produced = Path(paths[0]) if paths else next(iter(sorted(d.glob("dl_video.*"))), None)
                if not produced or not produced.exists():
                    raise ReelError(f"yt-dlp reported success but no video file was produced for {code}.")
                if produced.suffix.lower() != ".mp4":
                    _run([FFMPEG, "-y", "-v", "error", "-i", str(produced), "-c", "copy", str(video)])
                    produced.unlink(missing_ok=True)
                else:
                    produced.replace(video)
                thumb_url = entry.get("thumbnail") or info.get("thumbnail")
                if thumb_url:
                    try:
                        with ydl.urlopen(thumb_url) as r:
                            cover.write_bytes(r.read())
                    except Exception as e:  # noqa: BLE001
                        log(f"cover download failed: {e}")
        out = {"video": video}
        if cover.exists():
            out["cover"] = cover
        return out


# --------------------------------------------------------------------------- ffmpeg helpers


def _run(cmd: list[str], timeout: int = 300) -> subprocess.CompletedProcess:
    try:
        p = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
    except FileNotFoundError as e:
        raise ReelError(f"{cmd[0]} not found. Install ffmpeg and make sure it is on PATH (or set IG_FFMPEG / IG_FFPROBE).") from e
    if p.returncode != 0:
        raise ReelError(f"{Path(cmd[0]).name} failed: {p.stderr.strip()[-800:]}")
    return p


def probe_duration(video: Path) -> float | None:
    try:
        p = _run([FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "json", str(video)], timeout=60)
        return round(float(json.loads(p.stdout)["format"]["duration"]), 2)
    except Exception as e:  # noqa: BLE001
        log(f"ffprobe failed: {e}")
        return None


def _scene_changes(video: Path, threshold: float = 0.3) -> list[float]:
    p = subprocess.run(
        [FFMPEG, "-hide_banner", "-nostats", "-i", str(video), "-an",
         "-vf", f"scale=320:-2,select='gt(scene,{threshold})',showinfo", "-f", "null", "-"],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
    )
    return [float(t) for t in re.findall(r"pts_time:([0-9.]+)", p.stderr)]


def _pick_timestamps(duration: float, count: int, mode: str, video: Path,
                     start: float | None, end: float | None) -> list[float]:
    lo = max(0.0, start or 0.0)
    hi = min(duration, end) if end else duration
    if hi - lo < 0.05:
        hi = min(duration, lo + 0.05)
    span = hi - lo
    uniform = [lo + span * (i + 0.5) / count for i in range(count)]
    if mode == "uniform":
        return uniform
    cuts = [t + 0.15 for t in _scene_changes(video) if lo <= t + 0.15 < hi]
    picks = [lo + min(0.3, span / 2)] + cuts  # opening frame + first frame of every shot
    if mode == "scene" and not cuts:
        mode = "smart"
    if len(picks) > count:  # too many cuts: keep an even spread of them
        step = len(picks) / count
        picks = [picks[int(i * step)] for i in range(count)]
    elif mode == "smart":  # fill gaps with uniform samples far from existing picks
        min_gap = span / (count * 2)
        for t in sorted(uniform, key=lambda u: -min(abs(u - p) for p in picks)):
            if len(picks) >= count:
                break
            if min(abs(t - p) for p in picks) >= min_gap:
                picks.append(t)
    return sorted(round(t, 2) for t in picks)


def extract_frames(video: Path, *, count: int = 8, width: int = 480, mode: str = "smart",
                   start: float | None = None, end: float | None = None,
                   timestamps: list[float] | None = None) -> list[tuple[float, Path]]:
    duration = probe_duration(video) or 0.0
    if timestamps:
        ts = sorted({round(min(max(0.0, t), max(0.0, duration - 0.05)), 2) for t in timestamps})
    else:
        if duration <= 0:
            raise ReelError("Could not determine the video duration (ffprobe failed).")
        ts = _pick_timestamps(duration, max(1, count), mode, video, start, end)
    frames_dir = video.parent / "frames"
    frames_dir.mkdir(exist_ok=True)
    out: list[tuple[float, Path]] = []
    for t in ts:
        f = frames_dir / f"t{int(t * 1000):07d}ms_w{width}.jpg"
        if not f.exists():
            _run([FFMPEG, "-y", "-v", "error", "-ss", f"{t:.3f}", "-i", str(video), "-frames:v", "1",
                  "-vf", f"scale={width}:-2", "-q:v", "3", str(f)], timeout=60)
        if f.exists():
            out.append((t, f))
    return out


def make_grid(frames: list[tuple[float, Path]], out: Path, columns: int = 4) -> Path:
    """Tiles same-sized frames into one contact-sheet image (row-major order)."""
    if not frames:
        raise ReelError("No frames to tile.")
    tmp = out.parent / f"_grid_{os.getpid()}_{threading.get_ident()}"
    tmp.mkdir(exist_ok=True)
    try:
        for i, (_, f) in enumerate(frames):
            shutil.copyfile(f, tmp / f"{i:03d}.jpg")
        cols = min(columns, len(frames))
        rows = (len(frames) + cols - 1) // cols
        _run([FFMPEG, "-y", "-v", "error", "-framerate", "1", "-start_number", "0", "-i", str(tmp / "%03d.jpg"),
              "-vf", f"tile={cols}x{rows}:padding=6:margin=6:color=white", "-frames:v", "1", "-q:v", "3", str(out)])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return out


def storyboard(video: Path, *, fps: float = 1.0, width: int = 320, columns: int = 4, rows: int = 3,
               max_frames: int = 72) -> list[dict[str, Any]]:
    """Samples the WHOLE video at `fps` (auto-lowered so it never exceeds max_frames) and tiles the
    frames into contact sheets. Returns [{start, end, step, path, count}] in time order."""
    duration = probe_duration(video) or 0.0
    if duration <= 0:
        raise ReelError("Could not determine the video duration (ffprobe failed).")
    fps = max(0.05, min(fps, max_frames / duration))
    step = 1.0 / fps
    tag = f"fps{fps:.3f}_w{width}_{columns}x{rows}"
    sb_dir = video.parent / "storyboard" / tag
    sheets_meta = sb_dir / "sheets.json"
    if sheets_meta.exists():
        sheets = json.loads(sheets_meta.read_text(encoding="utf-8"))
        if all(Path(s["path"]).exists() for s in sheets):
            return sheets
    raw_dir = sb_dir / "raw"
    shutil.rmtree(raw_dir, ignore_errors=True)
    raw_dir.mkdir(parents=True)
    # sample at the middle of each step window so the first frame isn't a black fade-in
    _run([FFMPEG, "-y", "-v", "error", "-ss", f"{step / 2:.3f}", "-i", str(video), "-an",
          "-vf", f"fps={fps:.5f},scale={width}:-2", "-q:v", "4", str(raw_dir / "%04d.jpg")], timeout=600)
    raw = sorted(raw_dir.glob("*.jpg"))
    if not raw:
        raise ReelError("ffmpeg produced no storyboard frames.")
    per_sheet = columns * rows
    sheets: list[dict[str, Any]] = []
    for k in range(0, len(raw), per_sheet):
        chunk = raw[k:k + per_sheet]
        frames = [(step / 2 + (k + i) * step, f) for i, f in enumerate(chunk)]
        out = sb_dir / f"sheet_{k // per_sheet + 1:02d}.jpg"
        make_grid(frames, out, columns=columns)
        sheets.append({
            "start": round(frames[0][0], 2),
            "end": round(min(duration, frames[-1][0] + step / 2), 2),
            "step": round(step, 3),
            "count": len(chunk),
            "columns": min(columns, len(chunk)),
            "path": str(out),
        })
    shutil.rmtree(raw_dir, ignore_errors=True)
    sheets_meta.write_text(json.dumps(sheets, indent=1), encoding="utf-8")
    return sheets


# --------------------------------------------------------------------------- transcription

_whisper_models: dict[str, Any] = {}
_whisper_lock = threading.Lock()


def whisper_available() -> bool:
    try:
        import faster_whisper  # noqa: F401
        return True
    except ImportError:
        return False


def _load_audio_16k(video: Path):
    """Decode audio with ffmpeg to 16 kHz mono float32 (avoids PyAV version incompatibilities)."""
    import numpy as np

    try:
        p = subprocess.run([FFMPEG, "-v", "error", "-i", str(video), "-vn", "-ac", "1", "-ar", "16000",
                            "-f", "f32le", "-"], stdin=subprocess.DEVNULL, capture_output=True, timeout=600)
    except FileNotFoundError as e:
        raise ReelError("ffmpeg not found; it is needed to decode audio for transcription.") from e
    if p.returncode != 0:
        err = p.stderr.decode("utf-8", "replace").strip()
        if "does not contain any stream" in err or "matches no streams" in err:
            return np.zeros(16000, dtype=np.float32)  # silent video
        raise ReelError(f"ffmpeg audio decode failed: {err[-500:]}")
    return np.frombuffer(p.stdout, dtype=np.float32)


# Whisper often writes Hindi/Hinglish speech in Urdu script; forcing "hi" yields readable
# romanized Hinglish / Devanagari, which Claude handles far better.
_FORCE_LANGUAGE = {"ur": "hi", "hi": "hi", "pa": "hi"}


def transcribe(video: Path, model_size: str | None = None, language: str | None = None) -> dict[str, Any]:
    model_size = model_size or WHISPER_MODEL
    language = language or WHISPER_LANGUAGE
    key = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{model_size}_{language or 'auto'}")
    cache = video.parent / f"transcript_{key}.json"
    if cache.exists():
        return json.loads(cache.read_text(encoding="utf-8"))
    try:
        from faster_whisper import WhisperModel
    except ImportError as e:
        raise ReelError(
            "Transcription needs the optional 'transcribe' extra: run `uv sync --extra transcribe` "
            "in the instagram-agent-lite folder."
        ) from e
    with _whisper_lock:
        model = _whisper_models.get(model_size)
        if model is None:
            log(f"loading whisper model '{model_size}' (first run downloads it)...")
            model = WhisperModel(model_size, device=WHISPER_DEVICE, compute_type=WHISPER_COMPUTE)
            _whisper_models[model_size] = model
        audio = _load_audio_16k(video)
        detected, prob = language, 1.0
        if not language:
            detected, prob, _ = model.detect_language(audio, vad_filter=True, language_detection_segments=3)
        segments, _info = model.transcribe(audio, vad_filter=True, beam_size=5,
                                           language=_FORCE_LANGUAGE.get(detected, detected))
        segs = [{"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text.strip()} for s in segments]
    result = {
        "model": model_size,
        "language": detected,
        "language_probability": round(float(prob), 3),
        "segments": segs,
        "text": " ".join(s["text"] for s in segs).strip(),
    }
    cache.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    return result


# --------------------------------------------------------------------------- formatting


def fmt_ts(seconds: float | None) -> str:
    if seconds is None:
        return "?"
    m, s = divmod(float(seconds), 60)
    return f"{int(m):02d}:{s:04.1f}"


def _n(v: Any) -> str:
    return f"{v:,}" if isinstance(v, int) else ("n/a" if v is None else str(v))


def sort_comments(comments: list[dict[str, Any]], sort: str) -> list[dict[str, Any]]:
    if sort == "top":
        return sorted(comments, key=lambda c: (c.get("like_count") or 0, c.get("reply_count") or 0), reverse=True)
    if sort == "recent":
        return sorted(comments, key=lambda c: c.get("timestamp") or 0, reverse=True)
    return comments


def format_comments(ctx: dict[str, Any], limit: int, sort: str = "top") -> str:
    comments = sort_comments(ctx.get("comments") or [], sort)[:limit]
    total = ctx.get("comment_count")
    src = ctx.get("comment_source")
    head = f"## Comments ({len(comments)} shown of {_n(total)} total; sorted by {sort})"
    lines = [head]
    if src == "preview_only":
        lines.append("_Not logged in: Instagram only exposes a small preview of comments. "
                     "Configure IG_COOKIES_FILE / IG_COOKIES_FROM_BROWSER to fetch more._")
    if not comments:
        lines.append("(no comments available)")
    for c in comments:
        text = re.sub(r"\s+", " ", c.get("text") or "").strip()
        meta = [f"♥ {_n(c.get('like_count') or 0)}"]
        if c.get("reply_count"):
            meta.append(f"{c['reply_count']} replies")
        if c.get("timestamp"):
            meta.append(datetime.fromtimestamp(c["timestamp"], tz=timezone.utc).strftime("%Y-%m-%d"))
        verified = " ✔" if c.get("author_verified") else ""
        lines.append(f"- @{c.get('author')}{verified} ({', '.join(meta)}): {text}")
    return "\n".join(lines)


def format_overview(ctx: dict[str, Any]) -> str:
    L = [f"# Instagram reel {ctx['shortcode']}", f"URL: {ctx['url']}"]
    who = f"@{ctx.get('username')}"
    if ctx.get("display_name") and ctx.get("display_name") != ctx.get("username"):
        who += f" ({ctx['display_name']})"
    if ctx.get("verified"):
        who += " ✔ verified"
    L.append(f"Creator: {who}")
    if ctx.get("timestamp"):
        posted = datetime.fromtimestamp(ctx["timestamp"], tz=timezone.utc)
        age_days = (datetime.now(tz=timezone.utc) - posted).days
        L.append(f"Posted: {posted:%Y-%m-%d %H:%M} UTC ({age_days} day(s) ago)")
    stats = [f"Likes: {_n(ctx.get('like_count'))}", f"Comments: {_n(ctx.get('comment_count'))}"]
    if ctx.get("play_count") or ctx.get("view_count"):
        stats.append(f"Plays/views: {_n(ctx.get('play_count') or ctx.get('view_count'))}")
    L.append(" · ".join(stats))
    fmt = []
    if ctx.get("duration"):
        fmt.append(f"Duration: {ctx['duration']}s")
    if ctx.get("width") and ctx.get("height"):
        fmt.append(f"{ctx['width']}x{ctx['height']}")
    if fmt:
        L.append(" · ".join(fmt))
    if a := ctx.get("audio"):
        L.append(f"Audio: {a.get('title') or '?'} — {a.get('artist') or '?'} ({a.get('type')})")
    for key, label in (("location", "Location"), ("tagged_users", "Tagged"), ("coauthors", "Collab with"),
                       ("sponsors", "Paid partnership with")):
        if v := ctx.get(key):
            L.append(f"{label}: {', '.join('@' + x for x in v) if isinstance(v, list) else v}")
    if ctx.get("hashtags"):
        L.append("Hashtags: " + " ".join("#" + h for h in ctx["hashtags"]))
    if ctx.get("mentions"):
        L.append("Mentions: " + " ".join("@" + m for m in ctx["mentions"]))
    if ctx.get("is_carousel"):
        L.append("Note: this post is a carousel; video tools use its first video item.")
    if not ctx.get("logged_in"):
        L.append("Session: anonymous (plays, audio track, tags and full comments need a logged-in cookie session).")
    L += ["", "## Caption", ctx.get("caption") or "(no caption)"]
    if ctx.get("accessibility_caption"):
        L += ["", f"Instagram alt text: {ctx['accessibility_caption']}"]
    return "\n".join(L)


def format_transcript(tr: dict[str, Any]) -> str:
    head = f"## Transcript (whisper {tr['model']}, language={tr['language']} p={tr['language_probability']})"
    if not tr["segments"]:
        return head + "\n(no speech detected — likely music-only or text-on-screen reel)"
    body = "\n".join(f"[{fmt_ts(s['start'])}] {s['text']}" for s in tr["segments"])
    note = ("_Automatic speech recognition: technical terms may be misheard phonetically (e.g. 'cash' for "
            "'cache'); cross-check with the caption and on-screen text. Background music may appear as lyrics._")
    return f"{head}\n{note}\n{body}"

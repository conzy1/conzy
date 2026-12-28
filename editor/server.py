#!/usr/bin/env python3
"""Local editor for CONZY trip pages.

Run:   python3 editor/server.py
Open:  http://127.0.0.1:8123/editor/

Each trip is stored as posts/<slug>.json (the source of truth). Saving writes that file,
regenerates posts/<slug>.html, and refreshes the travels list in index.html.
Photos are saved under posts/<slug>/. Only listens on this computer (127.0.0.1).
Standard library only.
"""
import html
import json
import os
import re
import secrets
import struct
import subprocess
import sys
import tempfile
import time
from datetime import date
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
POSTS = ROOT / "posts"
INDEX = ROOT / "index.html"
PORT = int(os.environ.get("PORT", "8123"))
SLUG = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
DAY_ID = re.compile(r"^day-[0-9]+$")
PHOTO = re.compile(r"^[a-z0-9-]+/[0-9a-z-]+\.jpg$")
VIDEO = re.compile(r"^[a-z0-9-]+/[0-9a-z-]+\.mp4$")
MAX_UPLOAD = 25 * 1024 * 1024
MAX_VIDEO_IN = 1024 * 1024 * 1024      # what the editor accepts from the phone
MAX_VIDEO_OUT = 90 * 1024 * 1024       # GitHub refuses files over 100 MB
FONTS = ("https://fonts.googleapis.com/css2?family=Unbounded:wght@700"
         "&family=EB+Garamond:ital,wght@0,400;0,500;1,400&display=swap")

esc = html.escape


# ---------- photos ----------------------------------------------------------------------

def strip_metadata(data):
    """Drop every APPn segment except JFIF (APP0), plus comments. Pixels untouched.
    The browser already re-encodes photos; this removes the small blocks some browsers add."""
    out, i = bytearray(data[:2]), 2
    while i + 4 <= len(data) and data[i] == 0xFF:
        marker = data[i + 1]
        size = int.from_bytes(data[i + 2:i + 4], "big")
        if marker == 0xDA:
            return bytes(out + data[i:])
        if not (0xE1 <= marker <= 0xEF or marker == 0xFE):
            out += data[i:i + 2 + size]
        i += 2 + size
    return bytes(out + data[i:])


FFMPEG = Path.home() / ".local/bin/ffmpeg"


def jpeg_orientation(data):
    """EXIF orientation (1-8) from JPEG bytes, or 1 if absent."""
    i = 2
    while i + 4 <= len(data) and data[i] == 0xFF:
        marker, size = data[i + 1], struct.unpack(">H", data[i + 2:i + 4])[0]
        if marker == 0xDA:
            break
        seg = data[i + 4:i + 2 + size]
        if marker == 0xE1 and seg[:6] == b"Exif\0\0":
            t = seg[6:]
            end = "<" if t[:2] == b"II" else ">"
            ifd = struct.unpack(end + "I", t[4:8])[0]
            for k in range(struct.unpack(end + "H", t[ifd:ifd + 2])[0]):
                e = ifd + 2 + 12 * k
                if struct.unpack(end + "H", t[e:e + 2])[0] == 0x0112:
                    return struct.unpack(end + "H", t[e + 8:e + 10])[0]
        i += 2 + size
    return 1


def photo_to_jpeg(data):
    """Convert a photo Chrome can't read (iPhone HEIC, etc.) with macOS's built-in sips:
    JPEG, longest edge 2000px, rotated upright. Metadata is stripped by the caller."""
    with tempfile.TemporaryDirectory() as d:
        src, dst = Path(d) / "in", Path(d) / "out.jpg"
        src.write_bytes(data)
        run = lambda *a: subprocess.run(["sips", *a], check=True, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, timeout=120)
        run("-s", "format", "jpeg", "-s", "formatOptions", "85", "-Z", "2000", str(src), "--out", str(dst))
        rot = {3: 180, 6: 90, 8: 270}.get(jpeg_orientation(dst.read_bytes()))
        if rot:
            run("-r", str(rot), str(dst))
        out = dst.read_bytes()
    if not out.startswith(b"\xff\xd8"):
        raise OSError("not converted")
    return out


def file_version(f):
    """Changes whenever the file is rewritten; used to catch saves from an out-of-date tab."""
    st = f.stat()
    return f"{st.st_mtime_ns}-{st.st_size}"


def convert_video(src_path, dst_path):
    """Shrink to web MP4. First macOS's built-in avconvert (phone videos); if it can't read the
    file (older camera formats like MPEG-1 .MPG or .AVI), fall back to ffmpeg. Both strip
    location: avconvert by its default metadata filter, ffmpeg with -map_metadata -1."""
    try:
        subprocess.run(["avconvert", "--preset", "Preset1280x720", "--source", str(src_path),
                        "--output", str(dst_path), "--replace"],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=900)
        return
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        if not FFMPEG.exists():
            raise
    subprocess.run([str(FFMPEG), "-hide_banner", "-loglevel", "error", "-y", "-i", str(src_path),
                    "-map", "0:v:0", "-map", "0:a:0?", "-map_metadata", "-1", "-map_chapters", "-1",
                    "-vf", "scale='min(1280,iw)':-2", "-c:v", "libx264", "-preset", "medium", "-crf", "23",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
                    str(dst_path)],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=900)


# ---------- rendering -------------------------------------------------------------------

ITALIC = re.compile(r"\*(?=\S)([^*\n]*?\S)\*")   # *words* -> italics (same line, no edge spaces)


def inline(text):
    return ITALIC.sub(r"<em>\1</em>", esc(text)).replace("\n", "<br>")


def paragraphs(text):
    parts = [p.strip() for p in re.split(r"\n\s*\n", text or "") if p.strip()]
    return "\n".join(f"      <p>{inline(p)}</p>" for p in parts)


def long_date(iso):
    try:
        d = date.fromisoformat(iso)
    except (TypeError, ValueError):
        return ""
    return f"{d.strftime('%A')}, {d.strftime('%B')} {d.day}, {d.year}"


def media_item(it):
    src = it.get("src", "")
    cap = (it.get("caption") or "").strip()
    figcap = f"<figcaption>{esc(cap)}</figcaption>" if cap else ""
    if it.get("type") == "photo" and PHOTO.match(src):
        return (f'          <figure class="media-item"><a href="{esc(src)}"><img src="{esc(src)}" alt="{esc(cap)}" '
                f'loading="lazy"></a>{figcap}</figure>')
    if it.get("type") == "video" and VIDEO.match(src):
        return (f'          <figure class="media-item"><video src="{esc(src)}#t=0.1" controls playsinline '
                f'preload="metadata"></video>{figcap}</figure>')
    return ""


def day_sort_key(day):
    return (day.get("date") or "", int(day["id"].split("-")[1]))


def jpeg_size(path):
    """(width, height) of a JPEG, so the page can reserve space before a photo loads."""
    data, i = path.read_bytes(), 2
    while i + 9 <= len(data) and data[i] == 0xFF:
        if data[i + 1] in (0xC0, 0xC1, 0xC2):
            h, w = struct.unpack(">HH", data[i + 5:i + 9])
            return w, h
        i += 2 + int.from_bytes(data[i + 2:i + 4], "big")
    return None


def render_gallery(trip):
    """Every photo in the trip, in the same order as the blog."""
    out, seen = [], set()
    for day in sorted(trip.get("days", []), key=day_sort_key, reverse=True):
        for b in day.get("blocks", []):
            for it in b.get("items", []) if b.get("type") == "media" else []:
                src = it.get("src", "")
                if it.get("type") != "photo" or not PHOTO.match(src) or src in seen or not (POSTS / src).exists():
                    continue
                seen.add(src)
                size = jpeg_size(POSTS / src)
                dims = f' width="{size[0]}" height="{size[1]}"' if size else ""
                out.append(f'      <a href="{esc(src)}"><img src="{esc(src)}" alt="{esc((it.get("caption") or "").strip())}"'
                           f'{dims} loading="lazy"></a>')
    return "\n".join(out)


def render_faq(trip):
    out = []
    for f in trip.get("faq", []):
        q, a, by = f["q"].strip(), f["a"].strip(), f.get("by", "").strip()
        if q:
            out.append(f'      <h2 class="entry-title">{esc(q)}</h2>')
        if by:
            out.append(f'      <p class="asked-by">asked by {esc(by)}</p>')
        if a:
            out.append(paragraphs(a))
    return "\n".join(out) or '      <p><span class="placeholder">[PLACEHOLDER: FAQ questions and answers]</span></p>'


def render_trip(trip):
    slug, title = trip["slug"], trip.get("title", "")
    out = []
    for day in sorted(trip.get("days", []), key=day_sort_key, reverse=True):
        blocks = []
        for b in day.get("blocks", []):
            if b.get("type") == "text" and ((b.get("text") or "").strip() or (b.get("title") or "").strip()):
                entry_title = "" if b.get("continued") else (b.get("title") or "").strip()
                if entry_title:
                    blocks.append(f'      <h2 class="entry-title">{esc(entry_title)}</h2>')
                if (b.get("text") or "").strip():
                    blocks.append(paragraphs(b["text"]))
            elif b.get("type") == "media":
                html_items = [media_item(it) for it in b.get("items", [])]
                html_items = [h for h in html_items if h]
                if html_items:
                    blocks.append('      <div class="media">\n        <div class="media-track">\n'
                                  + "\n".join(html_items) + "\n        </div>\n      </div>")
        d = day.get("date", "")
        out.append(
            f'    <article class="day" id="{day["id"]}">\n'
            f'      <time datetime="{esc(d)}">{esc(long_date(d))}</time>\n'
            + ("\n".join(blocks) + "\n" if blocks else "")
            + f'      <div class="engage" data-day="{slug}/{day["id"]}"></div>\n'
            f"    </article>"
        )
    body = "\n\n".join(out)
    gallery, faq = render_gallery(trip), render_faq(trip)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{esc(title)} · CONZY</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link rel="stylesheet" href="{FONTS}">
  <link rel="stylesheet" href="../style.css">
</head>
<body>
  <!-- Generated by editor/server.py from {slug}.json. Edit in the editor, not here. -->
  <header>
    <a class="wordmark" href="../index.html">CONZY</a>
    <nav class="tabs">
      <a href="../index.html" class="selected">travel</a>
    </nav>
  </header>
  <main>
    <h1>{esc(title)}</h1>
    <nav class="trip-tabs">
      <a href="#blog">Blog</a>
      <a href="#gallery">Gallery</a>
      <a href="#faq">FAQ</a>
    </nav>

    <section class="panel" id="blog">
{body}
    </section>

    <section class="panel" id="gallery">
{gallery}
    </section>

    <section class="panel" id="faq">
{faq}
    </section>
  </main>
  <script src="../assets/likes.js" defer></script>
</body>
</html>
"""


def load_trips():
    trips = []
    for f in sorted(POSTS.glob("*.json")):
        try:
            trips.append(json.loads(f.read_text()))
        except ValueError:
            pass
    return trips


def update_index():
    """Rewrite the travels list between the markers in index.html."""
    def latest(t):
        return max([d.get("date") or "" for d in t.get("days", [])] or [t.get("created", "")])
    trips = sorted(load_trips(), key=latest, reverse=True)
    items = "\n".join(
        f'        <li><a href="posts/{t["slug"]}.html">{esc(t.get("title", ""))}</a></li>' for t in trips)
    src = INDEX.read_text()
    new = re.sub(r"(<!-- trips:start -->\n).*?(\n\s*<!-- trips:end -->)",
                 lambda m: m.group(1) + items + m.group(2), src, flags=re.S)
    if new != src:
        INDEX.write_text(new)


def clean_unused_photos(trip):
    folder = POSTS / trip["slug"]
    if not folder.is_dir():
        return
    used = {it["src"] for d in trip.get("days", []) for b in d.get("blocks", [])
            if b.get("type") == "media" for it in b.get("items", [])}
    used |= {p["src"] for p in (trip.get("gallery") or {}).get("photos", [])}
    trash = ROOT / ".trash" / trip["slug"]          # never delete: move aside (gitignored)
    for f in [*folder.glob("*.jpg"), *folder.glob("*.mp4")]:
        if f"{trip['slug']}/{f.name}" not in used:
            trash.mkdir(parents=True, exist_ok=True)
            f.rename(trash / f.name)


def validate(trip, slug):
    if trip.get("slug") != slug:
        raise ValueError("slug mismatch")
    if not isinstance(trip.get("title"), str):
        raise ValueError("title")
    faq = trip.get("faq", [])
    if not isinstance(faq, list) or not all(
            isinstance(f, dict) and isinstance(f.get("q"), str) and isinstance(f.get("a"), str)
            and isinstance(f.get("by", ""), str) for f in faq):
        raise ValueError("faq")
    seen = set()
    for d in trip.get("days", []):
        if not DAY_ID.match(d.get("id", "")) or d["id"] in seen:
            raise ValueError("bad or duplicate day id")
        seen.add(d["id"])
        for b in d.get("blocks", []):
            if b.get("type") not in ("text", "media"):
                raise ValueError("block type")
            for it in b.get("items", []) if b["type"] == "media" else []:
                if it.get("type") not in ("photo", "video"):
                    raise ValueError("media item type")


# ---------- server ----------------------------------------------------------------------

class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(ROOT), **kw)

    def log_message(self, fmt, *args):
        sys.stderr.write("editor: " + (fmt % args) + "\n")

    def send_json(self, obj, status=200, version=None):
        data = json.dumps(obj).encode()
        self.send_response(status)
        if version:
            self.send_header("X-Version", version)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def body(self, limit=5 * 1024 * 1024):
        n = int(self.headers.get("Content-Length", "0"))
        if n > limit:
            raise ValueError("too large")
        return self.rfile.read(n)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/api/trips":
            return self.send_json([{"slug": t["slug"], "title": t.get("title", "")} for t in load_trips()])
        m = re.match(r"^/api/trip/([a-z0-9-]+)$", path)
        if m:
            f = POSTS / f"{m.group(1)}.json"
            if not SLUG.match(m.group(1)) or not f.exists():
                return self.send_json({"error": "not found"}, 404)
            return self.send_json(json.loads(f.read_text()), version=file_version(f))
        return super().do_GET()

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            m = re.match(r"^/api/trip/([a-z0-9-]+)$", path)
            if m and SLUG.match(m.group(1)):
                slug = m.group(1)
                f = POSTS / f"{slug}.json"
                base = self.headers.get("X-Base-Version")
                if f.exists() and base != file_version(f):
                    # The file changed since this editor tab loaded it (another tab, or Claude).
                    # Refuse rather than silently put old content back.
                    return self.send_json({"error": "stale"}, 409)
                trip = json.loads(self.body())
                validate(trip, slug)
                f.write_text(json.dumps(trip, indent=2, ensure_ascii=False) + "\n")
                (POSTS / f"{slug}.html").write_text(render_trip(trip))
                clean_unused_photos(trip)
                update_index()
                return self.send_json({"ok": True}, version=file_version(f))
            if path == "/api/new-trip":
                req = json.loads(self.body())
                slug, title = req.get("slug", ""), req.get("title", "")
                if not SLUG.match(slug) or (POSTS / f"{slug}.json").exists() or slug.startswith("_"):
                    return self.send_json({"error": "That short name is taken or invalid."}, 400)
                trip = {"slug": slug, "title": title, "created": date.today().isoformat(),
                        "days": [], "faq": []}
                (POSTS / f"{slug}.json").write_text(json.dumps(trip, indent=2, ensure_ascii=False) + "\n")
                (POSTS / f"{slug}.html").write_text(render_trip(trip))
                update_index()
                return self.send_json(trip)
            m = re.match(r"^/api/upload/([a-z0-9-]+)$", path)
            if m and SLUG.match(m.group(1)) and (POSTS / f"{m.group(1)}.json").exists():
                data = self.body(MAX_UPLOAD)
                if not data.startswith(b"\xff\xd8"):
                    try:
                        data = photo_to_jpeg(data)   # HEIC etc. that the browser couldn't read
                    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
                        return self.send_json({"error": "Couldn't read that photo."}, 400)
                folder = POSTS / m.group(1)
                folder.mkdir(exist_ok=True)
                name = f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}.jpg"
                (folder / name).write_bytes(strip_metadata(data))
                return self.send_json({"src": f"{m.group(1)}/{name}"})
            m = re.match(r"^/api/upload-video/([a-z0-9-]+)$", path)
            if m and SLUG.match(m.group(1)) and (POSTS / f"{m.group(1)}.json").exists():
                return self.upload_video(m.group(1))
            return self.send_json({"error": "not found"}, 404)
        except (ValueError, KeyError) as e:
            return self.send_json({"error": str(e)}, 400)


    def upload_video(self, slug):
        n = int(self.headers.get("Content-Length", "0"))
        if n > MAX_VIDEO_IN:
            return self.send_json({"error": "That video is too big. Try a shorter clip."}, 400)
        folder = POSTS / slug
        folder.mkdir(exist_ok=True)
        name = f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}.mp4"
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp) / "upload.mov"
            with raw.open("wb") as f:                     # stream to disk, don't hold it in memory
                left = n
                while left > 0:
                    chunk = self.rfile.read(min(1 << 20, left))
                    if not chunk:
                        break
                    f.write(chunk)
                    left -= len(chunk)
            out = Path(tmp) / name
            try:
                convert_video(raw, out)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                keep = ROOT / ".trash" / "failed-videos"     # keep it so Claude can look at the format
                keep.mkdir(parents=True, exist_ok=True)
                raw.rename(keep / f"{time.strftime('%Y%m%d-%H%M%S')}-{self.headers.get('X-Filename', 'video')}")
                return self.send_json({"error": "Couldn't convert that video. A copy was kept so Claude can look at it."}, 400)
            size = out.stat().st_size if out.exists() else 0
            if size == 0:
                return self.send_json({"error": "The converted video came out empty. Nothing was saved."}, 400)
            if size > MAX_VIDEO_OUT:
                return self.send_json({"error": f"Even shrunk, that video is {size // (1024 * 1024)} MB, over the 90 MB limit. Try a shorter clip."}, 400)
            data = out.read_bytes()
            if b"ISO6709" in data or b"com.apple.quicktime.location" in data:
                return self.send_json({"error": "That video still had location data after converting, so it wasn't saved."}, 400)
            (folder / name).write_bytes(data)
        return self.send_json({"src": f"{slug}/{name}", "mb": round(size / 1048576, 1)})


if __name__ == "__main__":
    print(f"CONZY editor: http://127.0.0.1:{PORT}/editor/   (Ctrl+C to stop)")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()

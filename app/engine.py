"""One download, in its own process.

app.py starts this file for each link, sends the job as one line of JSON and reads progress back as JSON lines.
A separate process means Cancel can stop anything at once, and nothing keeps running after the app is closed.
"""
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from itertools import islice
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import yt_dlp
from yt_dlp.networking import Request
from yt_dlp.utils import DownloadError, LazyList, PagedList

from core import IMAGE_EXTS, IS_WIN, NO_VIDEO, clean_error, clock, find_ffmpeg, is_photo_first, photo_collection, plain

FFMPEG_DIR = find_ffmpeg()
FFMPEG = str(Path(FFMPEG_DIR) / ("ffmpeg.exe" if IS_WIN else "ffmpeg")) if FFMPEG_DIR else "ffmpeg"
NO_WINDOW = {"creationflags": 0x08000000} if IS_WIN else {}
OUT = sys.stdout
RETRY = re.compile(r"not a bot|HTTP Error 403|HTTP Error 429|page needs to be reloaded", re.I)
CLIENTS = [None, None, ["default", "web_safari"], ["tv", "web_embedded"]]   # the last one often has nothing above 1080p
AUDIO_LABEL = {"flac": "FLAC", "mp3": "MP3 320", "best": "Original M4A"}


def send(**kw):
    OUT.write(json.dumps(kw) + "\n")
    OUT.flush()


class IsList(Exception):
    """The link is a playlist, channel, board or profile, and the person asked for one video."""
    def __init__(self, count, kind="list"):
        super().__init__(kind)
        self.count, self.kind = count, kind


class TailLogger:
    """Keeps yt-dlp's debug output in memory; printed to the log only when a download fails."""
    def __init__(self):
        self.lines, self.errors = [], []

    def debug(self, m):
        self.lines.append(str(m)[:600])
        del self.lines[:-120]

    info = debug

    def warning(self, m):
        self.debug("WARNING: " + str(m))

    def error(self, m):
        self.debug("ERROR: " + str(m))
        if "Traceback" not in str(m) and "ERROR:" in str(m):
            self.errors.append(str(m))

    def dump(self, url):
        print(f"----- yt-dlp debug for {url} -----", *self.lines, "----- end -----", sep="\n", file=sys.stderr, flush=True)


# ---- ffmpeg ----
def probe(path):
    """Codecs and length of a file, read from ffmpeg itself (ffprobe isn't part of the app)."""
    text = subprocess.run([FFMPEG, "-hide_banner", "-i", str(path)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", **NO_WINDOW).stderr
    out = {"video": None, "audio": None, "pix": "", "duration": 0.0}
    for line in text.splitlines():
        if "attached pic" in line:
            continue
        m = re.search(r"Stream #\S+: Video: (\w+)(.*)", line)
        if m and not out["video"]:
            out["video"] = m[1]
            out["pix"] = (re.search(r"\b(yuvj?\d{3}p\w*|gbrp\w*|rgb\w*|nv12|p010\w*)", m[2]) or [""])[0]
        m = re.search(r"Stream #\S+: Audio: (\w+)", line)
        if m and not out["audio"]:
            out["audio"] = m[1]
        m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", line)
        if m:
            out["duration"] = int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])
    return out


def edit_ready(p):
    return p["video"] == "h264" and p["pix"] in ("yuv420p", "yuvj420p") and p["audio"] in (None, "aac")


def run_ffmpeg(args, duration, status, share=(0, 100)):
    """Run ffmpeg and turn its own clock into percent."""
    proc = subprocess.Popen([FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *map(str, args[:-1]),
                             "-progress", "pipe:1", str(args[-1])],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", **NO_WINDOW)
    errs = []
    reader = threading.Thread(target=lambda: errs.extend(proc.stderr), daemon=True)
    reader.start()
    last = 0
    for line in proc.stdout:
        m = re.match(r"out_time_us=(\d+)", line)
        if m and duration and time.time() - last > .2:
            last = time.time()
            done = min(1, int(m[1]) / 1e6 / duration)
            send(status=status, percent=round(share[0] + done * (share[1] - share[0]), 1), speed=None, eta=None)
    proc.wait()
    reader.join(2)
    if proc.returncode or not Path(args[-1]).exists():
        print("ffmpeg:", *errs[-8:], file=sys.stderr)
        raise DownloadError("Conversion failed")


H264 = ["-c:v", "libx264", "-preset", "fast", "-crf", "16", "-pix_fmt", "yuv420p", "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2"]
AAC = ["-c:a", "aac", "-b:a", "320k"]


def convert(src, dest, p):
    """Write an H.264 and AAC MP4. Whichever of picture and sound already fits is copied untouched."""
    video_ok = p["video"] == "h264" and p["pix"] in ("yuv420p", "yuvj420p")
    send(status="converting", percent=0, speed=None, eta=None)
    run_ffmpeg(["-i", src, "-map", "0:v:0", "-map", "0:a:0?", *(["-c:v", "copy"] if video_ok else H264),
                *(["-c:a", "copy"] if p["audio"] == "aac" else AAC), "-movflags", "+faststart", dest], p["duration"], "converting")


class Relay:
    """Hands ffmpeg just the bytes it asks for, fetched by yt-dlp with the right headers and login.

    ffmpeg can then jump straight to the wanted part of a long video, without needing its own https support.
    """
    CHUNK = 10 * 1024 * 1024   # sites slow down bigger requests

    def __init__(self, ydl, info):
        relay = self
        self.ydl, self.info = ydl, info

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                with contextlib.suppress(ConnectionError, TimeoutError):
                    relay.answer(self)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/{os.urandom(8).hex()}"

    def fetch(self, first, last):
        headers = {**(self.info.get("http_headers") or {}), "Range": f"bytes={first}-{last}", "Accept-Encoding": "identity"}
        return self.ydl.urlopen(Request(self.info["url"], headers=headers))

    def answer(self, h):
        if h.path != urlsplit(self.url).path:
            return h.send_error(404)
        m = re.match(r"bytes=(\d+)-(\d*)", h.headers.get("Range") or "bytes=0-")
        pos, end = int(m[1]), int(m[2]) if m[2] else None
        try:
            r = self.fetch(pos, min(pos + self.CHUNK - 1, end) if end is not None else pos + self.CHUNK - 1)
            total = int(re.search(r"/(\d+)$", r.headers.get("Content-Range") or "")[1])
        except Exception as e:  # noqa: BLE001
            print("relay:", str(e)[:200], file=sys.stderr)
            return h.send_error(416)
        end = total - 1 if end is None else min(end, total - 1)
        h.send_response(206)
        for k, v in (("Accept-Ranges", "bytes"), ("Content-Range", f"bytes {pos}-{end}/{total}"), ("Content-Length", end - pos + 1),
                     ("Content-Type", "application/octet-stream")):
            h.send_header(k, str(v))
        h.end_headers()
        while True:
            while data := r.read(65536):
                h.wfile.write(data)
                pos += len(data)
            if pos > end:
                return None
            r = self.fetch(pos, min(pos + self.CHUNK - 1, end))

    def close(self):
        self.server.shutdown()
        self.server.server_close()


# ---- yt-dlp ----
class Engine(yt_dlp.YoutubeDL):
    """yt-dlp that asks before saving a whole playlist, names files by size, and skips what is already saved."""
    job = None

    def process_ie_result(self, ie_result, download=True, extra_info=None):
        if not self.job.whole and ie_result.get("_type") in ("playlist", "compat_list"):
            entries = ie_result.get("entries") or []
            if not isinstance(entries, (list, PagedList, LazyList)):
                entries = ie_result["entries"] = LazyList(entries)
            first = entries.getslice(0, 2) if isinstance(entries, PagedList) else list(islice(entries, 2))
            # a post with several clips arrives complete; a playlist or channel arrives as links to follow
            if len(first) > 1 and all((e or {}).get("_type", "video") in ("url", "url_transparent") for e in first):
                count = ie_result.get("playlist_count")
                if not count and isinstance(entries, list):
                    count = len(entries)
                raise IsList(count)
        return super().process_ie_result(ie_result, download, extra_info)

    def dl(self, name, info, subtitle=False, test=False):
        """When only a part is wanted, save exactly that part of each stream."""
        job = self.job
        if subtitle or test or not job.trim:
            return super().dl(name, info, subtitle, test)
        whole = info.get("duration") or 0
        a, b = job.trim
        b = min(b, whole) if b and whole else b or whole or None
        video, audio = (info.get(k) != "none" for k in ("vcodec", "acodec"))
        if job.mode != "audio":
            codec = [*(H264 if video else []), *(AAC if audio else []), "-f", "mp4"]
        elif job.quality in ("mp3", "flac"):
            codec = ["-c:a", "flac", "-f", "flac"]
        else:   # Original: the site's own sound, only shorter
            codec = ["-c:a", "copy", "-f", {"m4a": "mp4", "mp3": "mp3"}.get(info.get("ext"), "matroska")]
        maps = ["-map", "0:v:0?"] if job.mode != "audio" else []
        parts = len(job.sizes)
        share = (0, 90) if parts > 1 and video else (90, 100) if parts > 1 else (0, 100)

        def cut(source):
            run_ffmpeg(["-ss", a, "-i", source, *(["-t", round(b - a, 3)] if b else []), *maps, "-map", "0:a:0?", *codec, name],
                       b - a if b else 0, "downloading", share)
            return True, True

        send(status="downloading", title=info.get("title"), percent=share[0], speed=None, eta=None, item="Only this part")
        if info.get("protocol") in ("http", "https"):
            relay = Relay(self, info)
            try:
                return cut(relay.url)
            except DownloadError:
                print("could not read only a part, saving the whole stream first", file=sys.stderr)
            finally:
                relay.close()
        full = f"{name}.full"
        result = super().dl(full, info)
        if result[0]:
            cut(full)
            Path(full).unlink(missing_ok=True)
        return result

    def process_info(self, info):
        job = self.job
        if job.trim and info.get("duration") and job.trim[0] >= info["duration"]:
            raise DownloadError(f"TRIM {info['duration']}")
        sides = [s for s in (info.get("width"), info.get("height")) if s]
        # "1080p" is the short side, so vertical clips are named the way editors talk about them
        # and a 1920x818 film still counts as 1080p
        info["vd_size"] = f" {max(min(sides), round(max(sides) * 9 / 16))}p" if sides and job.mode != "audio" else ""
        job.sizes = {f.get("format_id"): f.get("filesize") or f.get("filesize_approx") or 0
                     for f in info.get("requested_formats") or [info]}
        job.done_bytes, job.last_format = 0, None
        print(f"saving {self.job.url} as {info.get('format_id')} {info.get('resolution')} {info.get('vcodec')} {info.get('protocol')}",
              file=sys.stderr, flush=True)
        stem = Path(self.prepare_filename(info)).name
        stem = stem[:-len(info["ext"]) - 1] if stem.endswith("." + (info.get("ext") or "")) else stem
        subs = info.get("requested_subtitles")
        want_subs = job.opts.get("subtitles") and job.mode != "audio"
        extras_missing = (job.opts.get("thumbnail") and not (job.out / f"{stem}.jpg").exists()) or \
            (want_subs and subs and not all((job.out / f"{stem}.{lang}.srt").exists() for lang in subs))
        for ext in [] if extras_missing else job.exts:
            saved = job.out / f"{stem}.{ext}"
            if saved.exists():
                info["filepath"] = str(saved)
                job.files.append(str(saved))
                job.already += 1
                send(title=info.get("title"))
                return None
        if want_subs and not subs:
            job.no_subs += 1
        return super().process_info(info)


class Job:
    def __init__(self, spec):
        self.url, self.opts = spec["url"], spec["opts"]
        self.out, self.tmp = Path(spec["out"]), Path(spec["tmp"])
        self.site = spec["platform"]
        self.mode = self.opts.get("mode", "edit")
        self.quality = self.opts.get("quality", "best")
        self.whole = bool(self.opts.get("playlist"))
        self.trim = self.opts.get("trim")   # [start, end or None]
        self.exts = {"edit": ["mp4"], "max": ["mp4", "mkv"]}.get(self.mode) or \
            {"mp3": ["mp3"], "flac": ["flac"]}.get(self.quality, ["m4a", "opus", "ogg", "aac"])
        self.files, self.already, self.no_subs = [], 0, 0
        self.sizes, self.done_bytes, self.last_format, self.last_sent = {}, 0, None, 0

    # progress
    def hook(self, d):
        info = d.get("info_dict") or {}
        idx, total = info.get("playlist_index"), info.get("n_entries") or info.get("playlist_count")
        item = f"{idx} of {total}" if idx and total else ""
        fmt = info.get("format_id")
        if fmt != self.last_format:
            # video and sound arrive as two files; one bar covers both
            self.done_bytes += self.sizes.get(self.last_format, 0)
            self.last_format = fmt
        if d["status"] == "finished":
            return send(status="processing", item=item)
        if d["status"] != "downloading" or time.time() - self.last_sent < .2:
            return None
        self.last_sent = time.time()
        done = d.get("downloaded_bytes") or 0
        here = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
        whole = sum(self.sizes.values())
        if len(self.sizes) > 1 and all(self.sizes.values()):
            percent = (self.done_bytes + done) * 100 / whole
        else:
            percent = done * 100 / here if here else None
        eta = d.get("eta")
        return send(status="downloading", title=info.get("title"), item=item, speed=d.get("speed"),
                    percent=None if percent is None else round(min(percent, 100), 1), eta=None if eta is None else int(eta))

    def finish(self, path):
        """Make the file match what was asked for, then move it to its folder."""
        path = Path(path)
        if self.mode != "audio":
            p = probe(path)
            if p["video"] and self.mode == "edit" and not edit_ready(p):
                fixed = path.with_name("_" + path.stem + ".mp4")
                convert(path, fixed, p)
                path.unlink()
                path = path.with_suffix(".mp4")
                fixed.replace(path)
        self.out.mkdir(parents=True, exist_ok=True)
        for f in sorted(self.tmp.iterdir()):   # the file itself, plus its thumbnail and subtitles
            if f.is_file() and f.name.startswith(path.stem + ".") and not f.name.endswith((".part", ".ytdl", ".temp")):
                shutil.move(str(f), str(self.out / f.name))
        self.files.append(str(self.out / path.name))

    def params(self):
        q = self.quality
        cap = [f"res:{int(q)}"] if self.mode != "audio" and str(q).isdigit() else []
        name = "%(title).110B [%(id)s]%(vd_size|)s" + (" max" if self.mode == "max" and not self.trim else "")
        if self.trim:
            a, b = self.trim
            name += f" {clock(a)}-{clock(b) if b else 'end'}"
        part = "[protocol~='^https?$']" if self.trim else ""   # these can be read from the middle
        if self.mode == "audio":
            fmt = f"ba[ext=m4a]{part}/ba[acodec^=mp4a]/ba[ext=mp3]/ba/b" if q == "best" else f"ba{part}/ba/b"
        elif self.mode == "max":
            fmt = (f"bv{part}+ba{part}/" if part else "") + "bv*+ba[acodec^=mp4a]/bv*+ba/b"   # AAC sound, because Premiere can't read Opus
        else:   # H.264 and AAC that opens cleanly in Premiere Pro, After Effects and CapCut
            avc = "[vcodec~='^(avc|h264)']"
            fmt = (f"bv{avc}{part}+ba[acodec^=mp4a]{part}/" if part else "") + f"bv*{avc}+ba[acodec^=mp4a]/bv*{avc}+ba/b{avc}/bv*+ba/b"
        o = {
            "format": fmt, "format_sort": cap + (["hdr:SDR"] if self.mode == "edit" or self.trim else []),
            "outtmpl": name + ".%(ext)s", "paths": {"home": str(self.tmp)},
            "noplaylist": not self.whole, "ignoreerrors": self.whole,
            "progress_hooks": [self.hook], "post_hooks": [self.finish],
            "postprocessor_hooks": [lambda d: send(status="processing") if d["status"] == "started" else None],
            "verbose": True, "noprogress": True, "windowsfilenames": True, "retries": 10, "fragment_retries": 10,
            "concurrent_fragment_downloads": 4, "updatetime": False, "postprocessors": [],
        }
        if self.whole:
            o["sleep_interval_requests"] = .5
        if FFMPEG_DIR:
            o["ffmpeg_location"] = FFMPEG_DIR
        pps = o["postprocessors"]
        thumb = bool(self.opts.get("thumbnail"))
        to_jpg = {"key": "FFmpegThumbnailsConvertor", "format": "jpg", "when": "before_dl"}
        if self.mode == "audio":
            codec = q if q in ("flac", "mp3") else "best"
            pps.append({"key": "FFmpegExtractAudio", "preferredcodec": codec, **({"preferredquality": "320"} if codec == "mp3" else {})})
            o["writethumbnail"] = True
            pps += [{"key": "FFmpegMetadata", "add_metadata": True}, to_jpg,
                    {"key": "EmbedThumbnail", "already_have_thumbnail": thumb}]
        else:
            o["merge_output_format"] = "mp4" if self.mode == "edit" or self.trim else "mp4/mkv"
            if self.mode == "edit":
                pps.append({"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"})
            if thumb:
                o["writethumbnail"] = True
                pps.append(to_jpg)
            if self.opts.get("subtitles"):
                o.update(writesubtitles=True, subtitleslangs=["en.*", "bn.*"], subtitlesformat="srt/best")
                pps.append({"key": "FFmpegSubtitlesConvertor", "format": "srt"})
        browser = self.opts.get("cookies")
        if browser and browser != "none":
            o["cookiesfrombrowser"] = (browser,)
        return o

    def run_ytdlp(self):
        params, youtube = self.params(), self.site == "YouTube"
        notes, subs_failed = [], False
        attempt = 0
        while True:
            log = TailLogger()
            o = dict(params, logger=log)
            if youtube and CLIENTS[attempt]:
                o["extractor_args"] = {"youtube": {"player_client": CLIENTS[attempt]}}
            self.tmp.mkdir(parents=True, exist_ok=True)
            try:
                with Engine(o) as ydl:
                    ydl.job = self
                    info = ydl.extract_info(self.url, download=False, process=False)
                    if info is None:
                        raise DownloadError(log.errors[-1] if log.errors else "No video was found")
                    if info.get("_type", "video") == "video" and only_images(info):
                        raise DownloadError("There is no video in this link, it is a photo.")
                    info = ydl.process_ie_result(info, download=True)
                break
            except IsList:
                raise
            except Exception as e:  # noqa: BLE001
                if "TRIM" in str(e):
                    raise
                log.dump(self.url)
                if o.get("writesubtitles") and "subtitles" in str(e).lower():
                    params.update(writesubtitles=False)
                    subs_failed = True
                    continue
                if RETRY.search(str(e).replace("\u2019", "'")) and attempt + 1 < len(CLIENTS):
                    attempt += 1
                    send(status="starting", percent=0, speed=None, eta=None, item="Trying again")
                    time.sleep(3 * attempt)
                    continue
                raise
        send(title=(info or {}).get("title"))
        if self.whole and log.errors:
            log.dump(self.url)
            if not self.files:
                raise DownloadError(log.errors[0])
            n = len(log.errors)
            notes.append(f"{n} {'video' if n == 1 else 'videos'} in this list couldn't be saved. The first one: "
                         + clean_error(log.errors[0]))
        if subs_failed:
            notes.append("The subtitles couldn't be downloaded, so only the video was saved.")
        elif self.no_subs and len(self.files) == 1:
            notes.append("This video has no English or Bangla subtitles of its own.")
        if attempt == len(CLIENTS) - 1 and self.mode == "max" and self.quality not in ("1080", "720", "480"):
            notes.append("YouTube was limiting downloads, so this may not be the sharpest version. Try it again later.")
        if self.already and self.already == len(self.files):
            notes.append("You already had this one, so nothing was downloaded again.")
        if not self.files:
            raise DownloadError("No video was found")
        return self.files, " ".join(notes)

    def run_gallery(self):
        """Photos and photo posts via gallery-dl."""
        kind = photo_collection(self.url)
        if kind and not self.whole:
            raise IsList(None, kind)
        send(status="starting", mode="photo", label="Photos")
        self.tmp.mkdir(parents=True, exist_ok=True)
        cmd = [sys.executable, "-m", "gallery_dl", "-D", str(self.out), "-o", "output.mode=pipe",
               "-o", "output.progress=false", "-o", f"downloader.part-directory={self.tmp}"]
        browser = self.opts.get("cookies")
        if browser and browser != "none":
            cmd += ["--cookies-from-browser", browser]
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        if FFMPEG_DIR:
            env["PATH"] = FFMPEG_DIR + os.pathsep + env["PATH"]
        proc = subprocess.Popen(cmd + [self.url], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace", env=env, **NO_WINDOW)
        errs = []
        t = threading.Thread(target=lambda: errs.extend(x.strip() for x in proc.stderr if x.strip()), daemon=True)
        t.start()
        files = []
        for line in proc.stdout:
            path = line.strip().removeprefix("# ")
            if path and (os.path.sep in path or "/" in path):
                files.append(path)
                n = len(files)
                send(status="downloading", percent=None, title=f"{n} file{'s' if n != 1 else ''} from {self.site}")
        proc.wait()
        t.join(2)
        bad = [re.sub(r"^\[[^\]]*\]\[[^\]]*\]\s*", "", e) for e in errs if "[error]" in e.lower()]
        if not files:
            print("gallery-dl:", *errs[-12:], sep="\n", file=sys.stderr)
            raise RuntimeError(bad[-1] if bad else "No photos or videos were found at that link.")
        if len(files) == 1:
            what = "Photo" if Path(files[0]).suffix.lower().lstrip(".") in IMAGE_EXTS else "Video"
            send(title=f"{what} from {self.site}")
        note = f"{len(bad)} file{'s' if len(bad) != 1 else ''} couldn't be saved. {clean_error(bad[0])}" if bad else ""
        return files, note

    def run(self):
        if self.mode == "audio":
            send(label=AUDIO_LABEL.get(self.quality, "Audio"))
            order = [self.run_ytdlp]
        elif is_photo_first(self.url):
            order = [self.run_gallery, self.run_ytdlp]
        else:
            order = [self.run_ytdlp, self.run_gallery]
        first = None
        for i, step in enumerate(order):
            try:
                if i:
                    send(status="starting", percent=0, speed=None, eta=None, item="", mode=self.mode, label=None)
                files, note = step()
                return send(status="done", files=files, note=note, percent=100, speed=None, eta=None, item="")
            except IsList as e:
                return send(status="ask", count=e.count, kind=e.kind, speed=None, eta=None, item="")
            except Exception as e:  # noqa: BLE001
                text, low = str(e), str(e).lower()
                if "TRIM" in text:
                    length = float(text.split("TRIM", 1)[1].split()[0])
                    return self.fail(f"This video is only {clock(length).replace('.', ':')} long. Choose an earlier start and try again.")
                nothing = any(k in low for k in NO_VIDEO)
                first = first or clean_error(e)
                # move on to the other engine only when this one says there is nothing for it here
                if i + 1 < len(order) and (step == self.run_gallery or nothing):
                    continue
                return self.fail(first if i and nothing else clean_error(e))
        return None

    @staticmethod
    def fail(message):
        send(status="error", error=message, speed=None, eta=None, item="")


def only_images(info):
    """True when everything yt-dlp found is a still image (so it would wrongly become an .mp4)."""
    for f in info.get("formats") or [info]:
        ext = (f.get("ext") or "").lower()
        if not ext and f.get("url"):
            ext = f["url"].split("?")[0].rsplit(".", 1)[-1].lower()
        if any(f.get(k) not in (None, "none") for k in ("vcodec", "acodec")) or ext not in IMAGE_EXTS:
            return False
    return True


def stop_with_app():
    """The app holds our input open. When it goes away, stop everything we started."""
    with contextlib.suppress(Exception):
        sys.stdin.read()
    if IS_WIN:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(os.getpid())], capture_output=True, **NO_WINDOW)
    else:
        os.killpg(os.getpgid(0), signal.SIGKILL)
    os._exit(1)


if __name__ == "__main__":
    spec = json.loads(sys.stdin.readline())
    sys.stdout = sys.stderr   # anything an engine prints goes to the log, not into the progress lines
    threading.Thread(target=stop_with_app, daemon=True).start()
    try:
        Job(spec).run()
    except Exception as e:  # noqa: BLE001
        print("engine:", repr(e), file=sys.stderr)
        Job.fail(clean_error(e))
    os._exit(0)

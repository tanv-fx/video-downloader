#!/usr/bin/env python3
"""Video Downloader: YouTube, Facebook, Instagram, Pinterest, TikTok, X and more.
Runs a local web app on http://127.0.0.1:8765 (only your computer can open it).
The downloading itself happens in engine.py, one process per link.
"""
import json
import os
import queue
import re
import shutil
import signal
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from core import APP_DIR, APP_VERSION, DOWNLOAD_DIR, IS_MAC, IS_WIN, SUPPORT, find_ffmpeg, platform_of

PORT = int(os.environ.get("VD_PORT", "8765"))
WEBSITE = "https://tanv-fx.github.io/"
RELEASES = "https://api.github.com/repos/tanv-fx/video-downloader/releases/latest"
AT_ONCE = 3        # more than this and sites start refusing
KEEP = 60          # finished downloads remembered between launches
FINISHED = ("done", "error", "cancelled", "ask")
NO_WINDOW = {"creationflags": 0x08000000} if IS_WIN else {}
LOCK = threading.RLock()
JOBS, PROCS, WAITING = {}, {}, queue.Queue()
WINDOW = None
UPDATE = None
REFRESHING = False   # the download engine is being updated


# ---- things remembered between launches ----
def load(name, empty):
    try:
        data = json.loads((SUPPORT / name).read_text(encoding="utf-8"))
        return data if isinstance(data, type(empty)) else empty
    except (OSError, ValueError):
        return empty


def save(name, data):
    try:
        SUPPORT.mkdir(parents=True, exist_ok=True)
        tmp = SUPPORT / (name + ".new")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(SUPPORT / name)
    except OSError as e:
        print("save:", e)


SETTINGS = {"prefs": {}, "folder": None, "recent": [], **load("settings.json", {})}


def save_history():
    with LOCK:
        jobs = sorted(JOBS.values(), key=lambda j: j["created"])[-KEEP:]
        save("history.json", jobs)


def load_history():
    for j in load("history.json", []):
        if j.get("status") not in FINISHED:
            j.update(status="error", error="The app was closed before this finished.", speed=None, eta=None, item="")
        JOBS[j["id"]] = j
    # leftovers of downloads that can't be continued any more
    keep = {j["id"] for j in JOBS.values() if j["status"] == "error"}
    homes = [DOWNLOAD_DIR, *(DOWNLOAD_DIR.iterdir() if DOWNLOAD_DIR.is_dir() else []), *map(Path, SETTINGS["recent"])]
    for home in homes:
        for tmp in home.glob(".vd-*") if home.is_dir() else []:
            if tmp.is_dir() and re.fullmatch(r"\.vd-[0-9a-f]{10}", tmp.name) and tmp.name[4:] not in keep:
                shutil.rmtree(tmp, ignore_errors=True)


# ---- folders ----
def folder_for(site):
    """A folder the person chose gets the files directly; the app's own folder is sorted by site."""
    return Path(SETTINGS["folder"]) if SETTINGS["folder"] else DOWNLOAD_DIR / site


def pick_folder():
    start = SETTINGS["folder"] or str(DOWNLOAD_DIR)
    if WINDOW:
        import webview
        kind = webview.FileDialog.FOLDER if hasattr(webview, "FileDialog") else webview.FOLDER_DIALOG
        got = WINDOW.create_file_dialog(kind, directory=start)
        return (got[0] if isinstance(got, (list, tuple)) else got) if got else None
    code = ("import sys, tkinter as t; from tkinter import filedialog as f; r = t.Tk(); r.withdraw(); "
            "r.attributes('-topmost', True); "
            "sys.stdout.buffer.write((f.askdirectory(parent=r, initialdir=sys.argv[1], title='Save to') or '').encode())")
    r = subprocess.run([sys.executable, "-c", code, start], capture_output=True, **NO_WINDOW)
    if r.returncode:
        raise OSError(r.stderr.decode(errors="replace")[-300:])
    return r.stdout.decode().strip() or None


def set_folder(path):
    path = str(Path(path)) if path and Path(path) != DOWNLOAD_DIR else None
    SETTINGS["folder"] = path
    if path:
        SETTINGS["recent"] = [path, *(p for p in SETTINGS["recent"] if p != path)][:4]
    save("settings.json", SETTINGS)


# ---- downloads ----
def update(job_id, **kw):
    with LOCK:
        if job_id in JOBS:
            JOBS[job_id].update(kw)


def add_job(url, opts):
    job_id = uuid.uuid4().hex[:10]
    site = platform_of(url)
    with LOCK:
        JOBS[job_id] = {"id": job_id, "url": url, "platform": site, "title": url, "opts": opts, "out": str(folder_for(site)),
                        "custom": bool(SETTINGS["folder"]), "created": time.time(), "files": []}
        start(job_id)
    return job_id


def start(job_id):
    update(job_id, status="queued", percent=0, speed=None, eta=None, item="", error=None, note="", label=None, count=None,
           mode=JOBS[job_id]["opts"].get("mode"))
    WAITING.put(job_id)


def temp_of(job):
    return Path(job["out"]) / f".vd-{job['id']}"


def worker():
    while True:
        job_id = WAITING.get()
        with LOCK:
            job = JOBS.get(job_id)
            if not job or job["status"] != "queued":
                continue   # cancelled while it was waiting
            job["status"] = "starting"
        try:
            run_job(job_id, job)
        except Exception as e:  # noqa: BLE001
            print("job:", repr(e))
            update(job_id, status="error", error="Something went wrong inside the app. Try again, or close and reopen the app.")
        PROCS.pop(job_id, None)
        if JOBS.get(job_id, {}).get("status") != "error":
            shutil.rmtree(temp_of(job), ignore_errors=True)   # after an error, Try again continues from here
        save_history()


def run_job(job_id, job):
    out = Path(job["out"])
    try:
        if job.get("custom") and not out.is_dir():
            raise OSError
        temp_of(job).mkdir(parents=True, exist_ok=True)
    except OSError:
        update(job_id, status="error", error=f"The app can't save in {out}. If it's on another drive, connect it. "
                                             "Or choose another folder under \"Save to\" and try again.")
        return
    if IS_WIN:
        import ctypes
        ctypes.windll.kernel32.SetFileAttributesW(str(temp_of(job)), 2)   # hidden
    own_group = {"creationflags": 0x08000200} if IS_WIN else {"start_new_session": True}
    proc = subprocess.Popen([sys.executable, "-u", str(APP_DIR / "engine.py")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace",
                            env=dict(os.environ, PYTHONIOENCODING="utf-8"), **own_group)
    with LOCK:
        PROCS[job_id] = proc
        gone = JOBS.get(job_id, {}).get("status") != "starting"
    if gone:
        stop(proc)
    try:
        proc.stdin.write(json.dumps({"url": job["url"], "opts": job["opts"], "platform": job["platform"],
                                     "out": job["out"], "tmp": str(temp_of(job))}) + "\n")
        proc.stdin.flush()
    except OSError:
        pass
    for line in proc.stdout:
        try:
            change = json.loads(line)
        except ValueError:
            continue
        with LOCK:
            if JOBS.get(job_id, {}).get("status") in (None, "cancelled"):
                break
            if change.get("title", "") is None:
                del change["title"]
            JOBS[job_id].update(change)
    proc.wait()
    with LOCK:
        now = JOBS.get(job_id, {}).get("status")
        if now == "done":
            JOBS[job_id]["finished"] = time.time()
        elif now not in FINISHED and now:
            update(job_id, status="error", error="The download stopped unexpectedly. Try again.", speed=None, eta=None, item="")


def stop(proc):
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, **NO_WINDOW)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass


def cancel(job_id):
    with LOCK:
        job = JOBS.get(job_id)
        if not job or job["status"] in FINISHED:
            return
        job.update(status="cancelled", speed=None, eta=None, item="")
        proc = PROCS.get(job_id)
    if proc:
        stop(proc)


def retry(job_id, body):
    with LOCK:
        job = JOBS.get(job_id)
        if not job or job["status"] not in ("error", "cancelled", "ask") or job_id in PROCS:
            return
        if body.get("cookies"):
            job["opts"]["cookies"] = body["cookies"]   # errors often say "choose a browser login and try again"
        if body.get("playlist"):
            job["opts"]["playlist"] = True
        folder = str(folder_for(job["platform"]))
        if folder != job["out"] and job["status"] != "ask":
            shutil.rmtree(temp_of(job), ignore_errors=True)
        job.update(out=folder, custom=bool(SETTINGS["folder"]))
        start(job_id)


def clear_finished():
    with LOCK:
        gone = [j for j in JOBS.values() if j["status"] in FINISHED and j["id"] not in PROCS]
        for j in gone:
            del JOBS[j["id"]]
    for j in gone:
        shutil.rmtree(temp_of(j), ignore_errors=True)
    save_history()


def quit_app():
    save_history()
    for proc in list(PROCS.values()):
        stop(proc)
    os._exit(0)


# ---- opening things ----
def open_path(p):
    p = str(p)
    if IS_WIN:
        os.startfile(p)  # noqa: S606
    else:
        subprocess.Popen(["open" if IS_MAC else "xdg-open", p])


def reveal(p):
    p = str(p)
    if IS_WIN:
        subprocess.Popen(f'explorer /select,"{p}"')
    elif IS_MAC:
        subprocess.Popen(["open", "-R", p])
    else:
        open_path(Path(p).parent)


def clean_opts(body):
    """Only the choices the app knows, whatever the page sends."""
    pick = lambda key, allowed: body.get(key) if body.get(key) in allowed else allowed[0]  # noqa: E731
    mode = pick("mode", ("edit", "max", "audio"))
    opts = {"mode": mode,
            "quality": pick("quality", ("flac", "mp3", "best") if mode == "audio" else ("best", "2160", "1440", "1080", "720", "480")),
            "cookies": pick("cookies", ("none", "chrome", "safari", "firefox", "edge", "brave")),
            "thumbnail": bool(body.get("thumbnail")), "subtitles": bool(body.get("subtitles")), "playlist": bool(body.get("playlist"))}
    trim = body.get("trim")
    if trim:
        a, b = float(trim[0] or 0), float(trim[1]) if trim[1] is not None else None
        if a < 0 or (b is not None and b <= a):
            raise ValueError("The end has to be later than the start.")
        if a or b:
            opts["trim"] = [a, b]
    return opts


class Server(ThreadingHTTPServer):
    allow_reuse_address = not IS_WIN   # on Windows this would let two copies share the port


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _local_only(self):
        return (self.headers.get("Host") or "").split(":")[0] in ("127.0.0.1", "localhost")

    def do_GET(self):
        if not self._local_only():
            return self._send(403, {})
        if self.path in ("/", "/index.html"):
            prefs = json.dumps(SETTINGS["prefs"]).replace("<", "\\u003c")
            page = (APP_DIR / "ui.html").read_text(encoding="utf-8").replace("/*PREFS*/{}", prefs, 1)
            return self._send(200, page, "text/html")
        if self.path == "/api/jobs":
            with LOCK:
                jobs = [{k: v for k, v in j.items() if k not in ("opts", "files")} | {"trim": j["opts"].get("trim")}
                        for j in sorted(JOBS.values(), key=lambda j: j["created"], reverse=True)]
                return self._send(200, {"jobs": jobs, "home": str(DOWNLOAD_DIR), "folder": SETTINGS["folder"],
                                        "recent": SETTINGS["recent"], "ffmpeg": bool(FFMPEG_DIR), "update": UPDATE, "refreshing": REFRESHING})
        return self._send(404, {})

    def do_POST(self):
        origin = self.headers.get("Origin", "").split("://")[-1].split(":")[0]
        if not self._local_only() or origin not in ("", "127.0.0.1", "localhost"):
            return self._send(403, {})
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        action = getattr(self, "api_" + self.path.removeprefix("/api/").replace("-", "_"), None)
        if not self.path.startswith("/api/") or not action:
            return self._send(404, {})
        return self._send(*(action(body) or (200, {})))

    def api_download(self, body):
        urls = list(dict.fromkeys(u.strip() for u in body.get("urls", []) if re.match(r"https?://", u.strip(), re.I)))
        if not urls:
            return 400, {"error": "No valid link found."}
        try:
            opts = clean_opts(body)
        except (ValueError, TypeError, IndexError) as e:
            return 400, {"error": str(e)}
        ids = [add_job(u, dict(opts)) for u in urls]
        save_history()
        return 200, {"ids": ids}

    def api_cancel(self, body):
        cancel(body.get("id"))

    def api_retry(self, body):
        retry(body.get("id"), body)

    def api_clear(self, _):
        clear_finished()

    def api_prefs(self, body):
        SETTINGS["prefs"].update({str(k)[:30]: str(v)[:60] for k, v in list(body.items())[:20]})
        save("settings.json", SETTINGS)

    def api_folder(self, body):
        """Files only ever go to the app's folder, one used before, or one picked in the system's own dialog."""
        if body.get("pick"):
            try:
                path = pick_folder()
            except Exception as e:  # noqa: BLE001
                print("folder dialog:", e)
                return 200, {"error": "The folder window couldn't open. Close and reopen the app, then try again."}
            if path:
                set_folder(path)
        elif body.get("path") in SETTINGS["recent"]:
            set_folder(body["path"])
        else:
            set_folder(None)
        return 200, {}

    def api_open_folder(self, _):
        folder = Path(SETTINGS["folder"]) if SETTINGS["folder"] else DOWNLOAD_DIR
        if folder == DOWNLOAD_DIR:
            folder.mkdir(parents=True, exist_ok=True)
        if not folder.is_dir():
            return 200, {"error": f"{folder} isn't there right now."}
        open_path(folder)
        return 200, {}

    def api_reveal(self, body):
        files = [f for f in JOBS.get(body.get("id"), {}).get("files", []) if os.path.exists(f)]
        if not files:
            return 200, {"error": "That file was moved or deleted."}
        reveal(files[0])
        return 200, {}

    def api_open_update(self, _):
        webbrowser.open(WEBSITE)

    def api_version(self, _):
        return 200, {"app": APP_VERSION}


# ---- staying up to date ----
def newer(a, b):
    nums = lambda v: [int(n) for n in re.findall(r"\d+", v)]  # noqa: E731
    return nums(a) > nums(b)


def check_app_update():
    """Ask GitHub once a day whether there is a newer version of the app, and only say so."""
    global UPDATE
    seen = load("update.json", {})
    if time.time() - seen.get("checked", 0) > 86400:
        try:
            context = ssl.create_default_context()
            try:
                import certifi
                context.load_verify_locations(certifi.where())   # the bundled Python has no certificates of its own on a Mac
            except ImportError:
                pass
            req = urllib.request.Request(RELEASES, headers={"User-Agent": "video-downloader", "Accept": "application/vnd.github+json"})
            with urllib.request.urlopen(req, timeout=15, context=context) as r:
                tag = json.load(r)["tag_name"].lstrip("v")
            seen = {"checked": time.time(), "version": tag if re.fullmatch(r"\d+(\.\d+){0,3}", tag) else ""}
            save("update.json", seen)
        except Exception as e:  # noqa: BLE001
            print("version check:", e)
    if newer(seen.get("version", ""), APP_VERSION):
        UPDATE = seen["version"]


def update_engine():
    """Keep yt-dlp fresh (sites change often). Runs at most once a day, never in the middle of a download."""
    uv = os.environ.get("VD_UV")
    stamp = SUPPORT / ".last-update"
    if not uv or (stamp.exists() and time.time() - stamp.stat().st_mtime < 86400):
        return
    try:
        r = subprocess.run([uv, "pip", "install", "-q", "-U", "--python", sys.executable, "yt-dlp[default]", "deno", "gallery-dl"],
                           capture_output=True, text=True, timeout=600, **NO_WINDOW)
        if r.returncode == 0:
            stamp.touch()
        else:
            print("update failed:", r.stderr[-500:])
    except Exception as e:  # noqa: BLE001
        print("update error:", e)


def housekeeping():
    global REFRESHING
    threading.Thread(target=check_app_update, daemon=True).start()
    engine = threading.Thread(target=update_engine, daemon=True)
    REFRESHING = True
    engine.start()
    engine.join(120)   # a slow connection must not hold the downloads back for longer than this
    REFRESHING = False
    for _ in range(AT_ONCE):   # started after the engine is up to date
        threading.Thread(target=worker, daemon=True).start()


def set_mac_identity():
    """Show the app's own name and icon in the Dock / menu bar."""
    try:
        from Foundation import NSBundle
        from AppKit import NSApplication, NSImage
        info = NSBundle.mainBundle().localizedInfoDictionary() or NSBundle.mainBundle().infoDictionary()
        if info is not None:
            info["CFBundleName"] = "Video Downloader"
        icon = NSImage.alloc().initWithContentsOfFile_(str(APP_DIR / "icon.png"))
        if icon:
            NSApplication.sharedApplication().setApplicationIconImage_(icon)
    except Exception as e:  # noqa: BLE001
        print("identity:", e)


class WindowApi:
    def clipboard(self):
        try:
            from AppKit import NSPasteboard, NSPasteboardTypeString
            return NSPasteboard.generalPasteboard().stringForType_(NSPasteboardTypeString) or ""
        except Exception:  # noqa: BLE001
            return ""


FFMPEG_DIR = find_ffmpeg()


def main():
    global WINDOW
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    webview = None
    if "--window" in sys.argv:
        try:
            import webview  # pywebview
        except Exception as e:  # noqa: BLE001
            print("pywebview unavailable, using browser:", e)
            webview = None
    try:
        server = Server(("127.0.0.1", 0 if webview else PORT), Handler)
    except OSError:
        print(f"Already running -> opening http://127.0.0.1:{PORT}")
        webbrowser.open(f"http://127.0.0.1:{PORT}")
        return
    load_history()
    threading.Thread(target=housekeeping, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    print(f"Video Downloader {APP_VERSION} running -> {url}  |  saving to {DOWNLOAD_DIR}")
    if webview:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        set_mac_identity()
        WINDOW = webview.create_window("Video Downloader", url, width=960, height=840, min_size=(720, 620),
                                       background_color="#0d0f12", js_api=WindowApi(), text_select=True)
        webview.start()
        quit_app()
    if not os.environ.get("VD_NO_BROWSER"):
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    signal.signal(signal.SIGTERM, lambda *_: quit_app())
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    quit_app()


if __name__ == "__main__":
    main()

"""Start the packaged app the way a person would, on a clean computer, and use it.

    python tests/smoke.py <unzipped folder>

Everything is downloaded from a small server on this machine, so the result doesn't depend on any website.
"""
import contextlib
import functools
import http.server
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(sys.argv[1]).resolve()
WIN = platform.system() == "Windows"
WORK = Path(tempfile.mkdtemp(prefix="vd smoke "))   # with a space, like real folders
OUT = WORK / "Saved here" if WIN else Path.home() / "Movies/Video Downloader"   # the Mac app sets its own folder
SRV = WORK / "server"
SRV.mkdir()
ENV = dict(os.environ, VD_NO_BROWSER="1", VD_DIR=str(OUT))
if WIN:
    SUP = Path(os.environ["LOCALAPPDATA"]) / "Video Downloader"
    PY = SUP / "venv/Scripts/python.exe"
    LAUNCH = ["cmd", "/c", str(next(ROOT.rglob("Start Video Downloader.bat")))]
    LOG = WORK / "app.log"
else:
    SUP = Path.home() / "Library/Application Support/Video Downloader"
    PY = SUP / "venv/bin/python"
    LAUNCH = [str(next(ROOT.rglob("Contents/MacOS/Video Downloader")))]
    LOG = Path.home() / "Library/Logs/Video Downloader.log"
    LOG.unlink(missing_ok=True)
failed = []


def check(name, ok, extra=""):
    print(("ok    " if ok else "FAILED"), name, extra, flush=True)
    if not ok:
        failed.append(name)


def log_text():
    return LOG.read_text(encoding="utf-8", errors="replace") if LOG.exists() else ""


def launch():
    seen = log_text().count("running ->")
    app = subprocess.Popen(LAUNCH, env=ENV, stdin=subprocess.DEVNULL, stderr=subprocess.STDOUT,
                           stdout=open(LOG, "a", encoding="utf-8") if WIN else subprocess.DEVNULL)
    for _ in range(600):
        urls = re.findall(r"running -> (http://127\.0\.0\.1:\d+)", log_text())
        if len(urls) > seen:
            return app, urls[-1]
        time.sleep(1)
    print(log_text()[-3000:])
    sys.exit("the app never started")


def call(path, body=None):
    data = None if body is None else json.dumps(body).encode()
    with urllib.request.urlopen(urllib.request.Request(BASE + path, data, {"Content-Type": "application/json"}), timeout=30) as r:
        return json.load(r)


def job(i):
    return next(j for j in call("/api/jobs")["jobs"] if j["id"] == i)


def get(name, until=("done", "error", "ask", "cancelled"), **opts):
    body = {"urls": [f"http://127.0.0.1:{PORT}/{name}"], "mode": "edit", "quality": "best", "cookies": "none", **opts}
    i = call("/api/download", body)["ids"][0]
    for _ in range(600):
        j = job(i)
        if j["status"] in until:
            return j
        time.sleep(.2)
    return j


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def copyfile(self, src, dst):
        slow = "slow" in self.path
        with contextlib.suppress(ConnectionError):   # a cancelled download hangs up on us
            while data := src.read(65536):
                dst.write(data)
                if slow:
                    time.sleep(.3)


def info(path):
    exe = subprocess.run([str(PY), "-c", "import imageio_ffmpeg as i; print(i.get_ffmpeg_exe())"], capture_output=True, text=True).stdout.strip()
    return exe, subprocess.run([exe, "-hide_banner", "-i", str(path)], capture_output=True, text=True, errors="replace").stderr if path else ""


def engines():
    if WIN:
        cmd = ["powershell", "-NoProfile", "-Command",
               "@(Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -like '*engine.py*' }).Count"]
        return int(subprocess.run(cmd, capture_output=True, text=True).stdout.strip() or 0)
    return len(subprocess.run(["pgrep", "-f", "app/engine.py"], capture_output=True, text=True).stdout.split())


started = time.time()
app, BASE = launch()
print(f"first launch took {time.time() - started:.0f} s ->", BASE, flush=True)
check("version", re.fullmatch(r"\d+\.\d+", call("/api/version", {})["app"]) is not None, call("/api/version", {})["app"])
check("helpers found", call("/api/jobs")["ffmpeg"])

ff = info(None)[0]
make = lambda *a: subprocess.run([ff, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=640x360:r=30:d=6", "-f", "lavfi", "-i", "sine=d=6", *a], check=True)  # noqa: E731
make("-c:v", "libvpx-vp9", "-c:a", "libopus", str(SRV / "vp9.webm"))
make("-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(SRV / "one.mp4"))
subprocess.run([ff, "-v", "error", "-y", "-i", str(SRV / "one.mp4"), "-frames:v", "1", str(SRV / "photo.png")], check=True)
shutil.copy(SRV / "one.mp4", SRV / "three.mp4")
(SRV / "slow.mp4").write_bytes((SRV / "one.mp4").read_bytes() + os.urandom(20_000_000))
server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(SRV)))
PORT = server.server_address[1]
threading.Thread(target=server.serve_forever, daemon=True).start()
item = "<item><title>{0}</title><link>http://127.0.0.1:{1}/{0}.mp4</link></item>"
(SRV / "feed.xml").write_text('<?xml version="1.0"?><rss version="2.0"><channel><title>Mix</title>'
                              + "".join(item.format(n, PORT) for n in ("one", "two", "three")) + "</channel></rss>")

j = get("vp9.webm")
f = next(OUT.rglob("vp9*.mp4"), None)
check("VP9 becomes H.264 and AAC", j["status"] == "done" and f and "Video: h264" in info(f)[1] and "Audio: aac" in info(f)[1], j.get("error") or "")
j = get("one.mp4", trim=[1, 3])
f = next(OUT.rglob("one*0.01-0.03.mp4"), None)
check("only a part is 2 seconds", j["status"] == "done" and f and "Duration: 00:00:02.0" in info(f)[1], j.get("error") or "")
j = get("one.mp4", mode="audio", quality="mp3")
check("MP3", j["status"] == "done" and next(OUT.rglob("*.mp3"), None), j.get("error") or "")
j = get("photo.png")
check("photo", j["status"] == "done" and next(OUT.rglob("*.png"), None), j.get("error") or "")
j = get("feed.xml")
check("a list asks first", j["status"] == "ask" and j["count"] == 3)
j = get("feed.xml", playlist=True)
check("a missing video doesn't stop the list", j["status"] == "done" and next(OUT.rglob("three*.mp4"), None) and "1 video" in j["note"], j.get("error") or "")
j = get("slow.mp4", until=("downloading", "error", "done"))
check("a download is running", j["status"] == "downloading" and engines() > 0, j.get("error") or "")
call("/api/cancel", {"id": j["id"]})
time.sleep(4)
check("cancel stops it at once", job(j["id"])["status"] == "cancelled" and engines() == 0)
check("cancel leaves nothing behind", not list(OUT.rglob(".vd-*")), str(list(OUT.rglob(".vd-*"))))
check("choices are saved", call("/api/prefs", {"mode": "max"}) == {} and '"max"' in (SUP / "settings.json").read_text())
if WIN:
    second = subprocess.run(LAUNCH, env=ENV, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=60)
    check("a second start finds the first", "Already running" in second.stdout, second.stdout[-300:] if "Already" not in second.stdout else "")

j = get("slow.mp4", until=("downloading", "error", "done"))
if WIN:   # closing the black window ends python itself; the download has to notice
    pid = subprocess.run(["powershell", "-NoProfile", "-Command", "(Get-CimInstance Win32_Process | Where-Object "
                          "{ $_.Name -like 'python*' -and $_.CommandLine -like '*app.py*' }).ProcessId"], capture_output=True, text=True).stdout.split()
    for p in pid:
        subprocess.run(["taskkill", "/F", "/PID", p], capture_output=True)
else:
    subprocess.run(["pkill", "-9", "-f", "app/app.py"])
time.sleep(5)
check("downloads stop with the app", engines() == 0)
app, BASE = launch()
j = job(j["id"])
check("the list comes back", j["status"] == "error" and "closed" in j["error"], j["status"])
print("\n".join(["", "log:", log_text()[-1500:]]) if failed else "\nall good")
if WIN:
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(app.pid)], capture_output=True)
else:
    subprocess.run(["pkill", "-f", "app/app.py"])
os._exit(1 if failed else 0)

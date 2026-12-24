"""Shared pieces of Video Downloader: places on disk, site names, plain error messages."""
import os
import platform
import re
import shutil
import sys
from pathlib import Path
from urllib.parse import urlsplit

APP_VERSION = "1.3"
APP_DIR = Path(__file__).resolve().parent
SUPPORT = Path(os.environ.get("VD_SUPPORT") or APP_DIR / ".data")
DOWNLOAD_DIR = Path(os.environ.get("VD_DIR") or Path.home() / "Downloads" / "Video Downloader")
IS_WIN = platform.system() == "Windows"
IS_MAC = platform.system() == "Darwin"
IMAGE_EXTS = {"jpg", "jpeg", "png", "webp", "gif", "avif", "heic", "bmp", "svg"}

# Make the venv's bin (deno lives there) visible to yt-dlp
os.environ["PATH"] = str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", "")


def find_ffmpeg():
    """Return a directory containing a binary named ffmpeg / ffmpeg.exe."""
    name = "ffmpeg.exe" if IS_WIN else "ffmpeg"
    system = shutil.which("ffmpeg")
    if system:
        return str(Path(system).parent)
    try:
        import imageio_ffmpeg
        exe = Path(imageio_ffmpeg.get_ffmpeg_exe())
    except Exception:  # noqa: BLE001
        return None
    if exe.name == name:
        return str(exe.parent)
    local = SUPPORT / ".bin"
    target = local / name
    try:
        local.mkdir(parents=True, exist_ok=True)
        if not target.exists() or target.stat().st_size != exe.stat().st_size:
            shutil.copy2(exe, target)
            if not IS_WIN:
                target.chmod(0o755)
    except OSError:
        return None
    return str(local)


# ---- links ----
SITES = (("YouTube", ("youtube.com", "youtu.be", "youtube-nocookie.com")), ("Facebook", ("facebook.com", "fb.watch", "fb.com")),
         ("Instagram", ("instagram.com", "instagr.am")), ("Pinterest", ("pin.it",)), ("TikTok", ("tiktok.com",)),
         ("X", ("x.com", "twitter.com", "t.co")), ("Vimeo", ("vimeo.com",)), ("Reddit", ("reddit.com", "redd.it")),
         ("LinkedIn", ("linkedin.com", "lnkd.in")), ("SoundCloud", ("soundcloud.com",)))


def host_of(url):
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def platform_of(url):
    host = host_of(url)
    for label, domains in SITES:
        if any(host == d or host.endswith("." + d) for d in domains):
            return label
    if re.search(r"(^|\.)pinterest\.[a-z.]+$", host):   # pinterest.com, pinterest.co.uk, ...
        return "Pinterest"
    return "Web"


def path_parts(url):
    return [p for p in urlsplit(url).path.split("/") if p]


def is_photo_first(url):
    """Links that are usually photos (or mixed photo and video posts) go to gallery-dl first."""
    site, parts = platform_of(url), path_parts(url)
    if site == "Instagram":
        return not any(k in parts for k in ("reel", "reels", "tv"))
    if site == "Pinterest":
        return "pin" not in parts and host_of(url) != "pin.it"   # boards and profiles; single pins try video first
    return urlsplit(url).path.lower().endswith(tuple("." + e for e in IMAGE_EXTS))


def photo_collection(url):
    """'profile' or 'board' when the link holds a person's whole feed instead of one post."""
    site, parts = platform_of(url), path_parts(url)
    if site == "Instagram" and len(parts) == 1 and parts[0] not in ("explore", "stories", "direct"):
        return "profile"
    if site == "Pinterest" and host_of(url) != "pin.it" and parts and parts[0] != "pin":
        return "board" if len(parts) > 1 else "profile"
    return None


# ---- errors ----
LOGIN = object()
FIXES = [
    # (what identifies the problem, what the person should do). Matched as whole words, first hit wins.
    (r"dpapi|app-?bound",
     "Windows does not let other apps read Chrome or Edge logins. Choose \"Use my Firefox login\" instead, "
     "and log in to the site in Firefox first."),
    (r"could not copy|database is locked|failed to decrypt|keychain|safe storage|secretstorage|cookies database"
     r"|failed to load cookies|could not find .* cookies",
     "The app couldn't read your browser login. Close that browser completely and try again. On a Mac, "
     "click Always Allow when it asks for Keychain access. If it still fails, choose another browser."),
    (r"binarycookies|operation not permitted",
     "Reading Safari logins needs permission. Open System Settings, Privacy & Security, Full Disk Access, "
     "and turn on Video Downloader. Or choose \"Use my Chrome login\" instead."),
    (r"no space left|disk full|errno 28", "Your disk is full. Free up some space, then try again."),
    (r"permission denied|read-only file system|errno 13|errno 30",
     "The app isn't allowed to save in that folder. Choose another folder under \"Save to\" and try again."),
    (r"not a bot",
     "YouTube is checking for bots right now. Wait a few minutes and try again. If it keeps asking, choose a browser "
     "login and try again."),
    (r"removed|video unavailable|no longer available|has been terminated|account .* (deleted|closed)|been deleted",
     "This video was removed or isn't available any more. Open the link in your browser to check it."),
    (r"login[ _]required|logged[- ]in|requires login|need to log in|members[- ]only|sign in|log ?in|private"
     r"|age[- ]restricted|confirm your age|inappropriate|checkpoint|401|authori[sz]ation|authentication"
     r"|requires account|registered users|use --cookies", LOGIN),
    (r"drm( protected)?", "This video is copy-protected (DRM), like Netflix, Spotify or Apple Music. It can't be downloaded."),
    (r"in your country|geo[- ]?restrict\w*|not available from your location",
     "This is blocked in your country. A VPN set to another country may work."),
    (r"live event will begin|premieres in|is live|live stream|this live event",
     "This is a live stream or premiere that hasn't finished. Try again after it ends."),
    (r"429|too many requests|rate[- ]?limit\w*|try again later",
     "The site is limiting downloads for now. Wait 10 to 15 minutes, then try again."),
    (r"getaddrinfo|name or service not known|nodename nor servname|temporary failure in name|failed to resolve|timed out"
     r"|connection reset|connection refused|no route to host|network is unreachable|connectionerror|connection aborted"
     r"|remote end closed",
     "The internet connection dropped or is blocked. Check that you're online, then try again."),
    (r"(ffmpeg|ffprobe)[\w ]* not (found|installed)|ffmpeg is not installed",
     "A helper the app needs is missing. Close the app and open it again so it can repair itself."),
    (r"postprocessing|conversion failed|could not convert",
     "The video was downloaded but couldn't be turned into this format. Try again, or choose \"Max quality\"."),
    (r"404|does not exist|page not found",
     "That page doesn't exist. Open the link in your browser to check it, then copy it again."),
    (r"403|forbidden",
     "The site refused the download. Wait a few minutes and try again, the download engine updates itself each day and "
     "that often fixes it. If it keeps happening, choose a browser login and try again."),
    (r"unsupported url|no video|no media|no formats|nothing to save|no photos or videos|not a video|no suitable"
     r"|does not contain any video|requested format is not available",
     "Nothing to save was found at that link. Check that it opens a video, photo or song in your browser. "
     "If the post is private, choose a browser login."),
]
NO_VIDEO = ("no video", "there is no video", "unsupported url", "no media", "does not contain any video",
            "no formats", "requested format is not available", "not a video")


def plain(msg):
    """The engine's own message without colours, engine names, video IDs or links."""
    raw = re.sub(r"\x1b\[[0-9;]*m", "", str(msg)).strip()
    raw = re.sub(r"^(ERROR: ?)+", "", raw)
    raw = re.sub(r"^\[[\w:.+-]+\] (?:[^\s:]{1,80}: )?", "", raw)
    return re.sub(r"\s*\(caused by .*\)$", "", raw, flags=re.S).strip()


def clean_error(msg):
    """Turn an engine error into one plain instruction the person can act on."""
    detail = plain(msg)
    low = re.sub(r"https?://\S+", "", detail).replace("\u2019", "'").lower()
    for pattern, fix in FIXES:
        if re.search(rf"(?<!\w)(?:{pattern})(?!\w)", low):
            if fix is LOGIN:
                return ("This needs you to be logged in. Log in to the site in your browser, choose "
                        f"\"Use my {'Chrome' if IS_MAC else 'Firefox'} login\" here, and try again.")
            return fix
    return detail[:300].rstrip(" .") + ". If this keeps happening, close and reopen the app, it updates itself."


# ---- times ----
def clock(seconds):
    """75 -> 1.15, for file names (a colon isn't allowed there)."""
    s = int(seconds)
    h, m, sec = s // 3600, s % 3600 // 60, s % 60
    frac = f"{seconds - s:.2f}"[1:].rstrip("0").rstrip(".").replace(".", "_")
    return (f"{h}.{m:02d}.{sec:02d}" if h else f"{m}.{sec:02d}") + frac

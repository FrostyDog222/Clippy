"""Autopost control panel. Run dashboard.bat -> http://127.0.0.1:8765 (local only).
Autopilot ON = this process checks every minute whether a post is due (tick.py rules) and starts a hidden run. Keep it running."""
import datetime as dt, http.server, importlib.util, json, os, pathlib, re, shutil, subprocess, sys, threading, time

R = pathlib.Path(__file__).parent
os.environ["PYTHONUTF8"] = "1"  # everything the dashboard starts writes UTF-8 (emoji in titles must not crash runs)
sys.path.insert(0, str(R)); sys.path.insert(0, str(R / "scripts"))
import tick  # noqa: E402
import cleanup  # noqa: E402
import common  # noqa: E402


def lock_busy():
    """An upload (or the stats job) is using the signed-in browser profile right now: post.lock exists and its owner is still alive."""
    lf = R / "post.lock"
    return lf.exists() and not common.lock_is_stale(lf)


import textutil  # noqa: E402
import ai_title  # noqa: E402
import gpu_speech  # noqa: E402
import secretstore  # noqa: E402
from friendly import friendly  # noqa: E402
from urllib.parse import urlparse  # noqa: E402

CFG, STATE, PAUSE, LOG, PROG = (R / "autopost_config.json", R / "autopost_state.json", R / "PAUSED.txt",
                                R / "autopost_log.md", R / "progress.json")
NOWIN, DETACHED = 0x08000000, 0x00000008
HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def now_iso():
    return dt.datetime.now().isoformat(timespec="seconds")


def read_cfg():
    c = json.loads(CFG.read_text(encoding="utf-8"))
    if "ai_profiles" not in c:  # migrate the old single API fields into the first profile (key file copied, old one kept)
        c["ai_profiles"], c["ai_active"] = [], ""
        if c.get("title_api_url") or c.get("title_api_model"):
            c["ai_profiles"] = [{"id": "p1", "name": "My API", "url": c.get("title_api_url", ""), "model": c.get("title_api_model", "")}]; c["ai_active"] = "p1"
            if secretstore.exists("title_api_key") and not secretstore.exists("key_p1"):
                secretstore.save("key_p1", secretstore.load("title_api_key"))
    c.setdefault("live_watch", False); c.setdefault("live_max_streams", 3); c.setdefault("ai_check", False); c.setdefault("quality", "strict")
    c.setdefault("twitch_clips", "first"); c.setdefault("twitch_period", "week"); c.setdefault("twitch_per_streamer", 6); c.setdefault("videos_per_creator", 5); c.setdefault("youtube_cookies", True); c.setdefault("twitch_priority", False); c.setdefault("use_kick", True); c.setdefault("platforms", textutil.platforms(c)); c.setdefault("ai_examples", False)  # Twitch clips (made by viewers): where to look, how far back, how many per streamer
    for k_, v_ in (("window_start", "09:00"), ("window_end", "22:30"), ("creator_mode", "rotate"), ("creators", []), ("posts_per_day", 3), ("min_gap_minutes", 120), ("max_per_creator_per_day", 1),
                   ("start_date", dt.date.today().isoformat()), ("use_trending_fallback", True)):  # the basics an old or hand-made settings file may lack
        c.setdefault(k_, v_)
    try:  # channels that are not on the list but gave a good moment (found by the trending search): offered as one-click suggestions in Settings
        have = {str(x).lower() for x in c.get("creators", [])}
        disc = json.loads((R / "autopost_state.json").read_text(encoding="utf-8")).get("discovered", {})
        c["suggested_creators"] = [n for n, h in sorted(disc.items(), key=lambda kv: -kv[1]) if n.lower() not in have][:6]
    except Exception:
        c["suggested_creators"] = []
    c["_rev"] = cfg_rev()
    return c


_GPU = {"hw": None, "thread": None}


def gpu_info():
    """For Settings > Faster speech recognition: the graphics cards found, what is installed, and what an install is doing. Cheap (the card names are looked up once, in the background)."""
    if _GPU["hw"] is None:
        _GPU["hw"] = {"gpus": [], "nvidia": False, "pending": True}
        threading.Thread(target=lambda: _GPU.update(hw=gpu_speech.hardware()), daemon=True).start()
    try:
        st = json.loads(gpu_speech.STATE.read_text(encoding="utf-8"))
    except Exception:
        st = {}
    t_ = _GPU.get("thread")
    return {**_GPU["hw"], "nvidia_ready": gpu_speech.nvidia_ready(), "vulkan": {k: gpu_speech.vk_ready(k) for k in gpu_speech.VK_MODELS}, "vulkan_program": bool(gpu_speech.vk_exe()),
            "busy": bool(t_ and t_.is_alive()), "state": st, "info": gpu_speech.info()}


def cfg_rev():
    """A short fingerprint of the settings file: the page sends back the one it loaded, and a save from an out-of-date page is refused."""
    import hashlib
    try:
        return hashlib.md5(CFG.read_bytes()).hexdigest()[:12]
    except OSError:
        return ""


def save_cfg(c):
    CFG.write_text(json.dumps({k: v for k, v in c.items() if k not in ("_rev", "suggested_creators")}, indent=2), encoding="utf-8")  # (those two only exist for the page)


def read_posts():
    return json.loads(STATE.read_text(encoding="utf-8")).get("posts", []) if STATE.exists() else []


def set_prog(pct, msg):
    PROG.write_text(json.dumps({"pct": pct, "msg": msg, "ts": now_iso()}), encoding="utf-8")


def progress():
    return json.loads(PROG.read_text(encoding="utf-8")) if PROG.exists() else None


def _pid_alive(pid):
    try:
        import ctypes
        k = ctypes.windll.kernel32; h = k.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong(); ok = k.GetExitCodeProcess(h, ctypes.byref(code)); k.CloseHandle(h)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    except Exception:
        return True  # cannot tell: assume it is alive


def _run_pid():
    t = (R / "autorun.pid").read_text().strip()
    return int(json.loads(t)["pid"]) if t.startswith("{") else int(t)  # the file holds {"pid", "start"} (older runs: just the number)


def run_timing():
    """How long the run has been going, how long a typical run takes (from the last runs) and a rough time left. None when no run of ours is being tracked."""
    try:
        d = json.loads((R / "autorun.pid").read_text())
        if not _pid_alive(d["pid"]):
            return None
        elapsed = time.time() - float(d["start"])
    except Exception:
        return None
    try:
        hist = [h["secs"] / max(1, h.get("clips", 1)) for h in json.loads((R / "run_history.json").read_text(encoding="utf-8"))[-8:] if h.get("secs", 0) >= 90 and h.get("result") == "0"]  # seconds PER CLIP  # only runs that finished normally count: a crashed or stopped run says nothing about how long a run takes
    except Exception:
        hist = []
    typical = (sum(hist) / len(hist)) * max(1, int(d.get("want", 1))) if hist else None  # a typical clip times the clips this run wants
    pct = (progress() or {}).get("pct") or 0
    slow = bool(typical and elapsed >= typical)  # past the typical length: say so instead of a made-up countdown
    eta = None if (not typical or slow) else max(60, typical - elapsed)
    if eta is not None and pct >= 50:  # already cutting / checking: only the end of the run is left
        eta = min(eta, 240 if pct < 65 else 90)
    return {"elapsed": int(elapsed), "typical": int(typical) if typical else None, "eta": int(eta) if eta else None, "slow": slow}


def run_alive():
    """Is something that reports progress still working? (the autorun process, an upload holding post.lock, a post started from Ready to post)"""
    try:
        if _pid_alive(_run_pid()):
            return True
    except Exception:
        pass
    return lock_busy() or any((s or {}).get("state") == "posting" for s in REVIEW_STATUS.values()) or live_status() is not None  # the live watcher counts as running too


def run_stale():
    """A progress note says 'working' but nothing is running and it has been quiet for a minute: the run died without saying so."""
    p = progress()
    if not p or not (0 < p["pct"] < 100):
        return False
    return (dt.datetime.now() - dt.datetime.fromisoformat(p["ts"])).total_seconds() >= 60 and not run_alive()


def running():
    p = progress()
    return bool(p) and 0 < p["pct"] < 100 and (dt.datetime.now() - dt.datetime.fromisoformat(p["ts"])).total_seconds() < 45 * 60 and not run_stale()


def run_now(force=False, clips=1, manual=False):
    """Clippy's own pipeline (scripts/autorun.py, no Claude). force=True is the manual "Run now" button (ignores the daily limit / window / gap);
    the autopilot calls it without force so tick.py decides. (This used to start run_slot.bat, the old Claude-driven mode.)"""
    set_prog(1, "Starting")
    subprocess.Popen([BGPY, "scripts/autorun.py", *(["--force"] if force else []), *(["--manual"] if manual else []), "--clips", str(max(1, min(10, int(clips))))], cwd=R, creationflags=NOWIN | DETACHED,
                     stdout=open(R / "autorun.log", "a", encoding="utf-8"), stderr=subprocess.STDOUT)


SUSP = R / "suspended.json"  # pids frozen by Pause, so Resume can unfreeze exactly those (even after a dashboard restart)


def _tree(root):
    """pid + all descendants (the run, moments.py, yt-dlp, ffmpeg ...), from a Windows process snapshot. No extra packages."""
    import ctypes
    from ctypes import wintypes
    class PE(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]
    k = ctypes.windll.kernel32; snap = k.CreateToolhelp32Snapshot(0x2, 0); kids = {}
    e = PE(); e.dwSize = ctypes.sizeof(PE)
    ok = k.Process32FirstW(snap, ctypes.byref(e))
    while ok:
        kids.setdefault(e.th32ParentProcessID, []).append(e.th32ProcessID); ok = k.Process32NextW(snap, ctypes.byref(e))
    k.CloseHandle(snap)
    out, todo = [], [int(root)]
    while todo:
        p = todo.pop()
        if p not in out:
            out.append(p); todo += kids.get(p, [])
    return out


def _suspend(pids, resume=False):
    import ctypes
    k = ctypes.windll.kernel32; nt = ctypes.windll.ntdll; n = 0
    for pid in pids:
        h = k.OpenProcess(0x0800, False, int(pid))  # PROCESS_SUSPEND_RESUME
        if h:
            (nt.NtResumeProcess if resume else nt.NtSuspendProcess)(h); k.CloseHandle(h); n += 1
    return n


def run_suspended():
    try:
        return any(_pid_alive(p) for p in json.loads(SUSP.read_text())["pids"])
    except Exception:
        return False


def pause_run():
    """Pause: freeze the running run (and everything it started) exactly where it is, and stop new runs from starting. Resume continues it."""
    PAUSE.write_text("paused from dashboard\n")
    try:
        root = _run_pid()
    except Exception:
        return "Paused: no run is going right now, so nothing is frozen; new runs will not start until you press Resume."
    if not _pid_alive(root):
        return "Paused (no run was active)."
    if lock_busy():
        PAUSE.unlink(missing_ok=True)
        raise RuntimeError("An upload is running right now: freezing it halfway could break it. Wait until it finishes, or use Stop now.")
    pids = _tree(root)
    SUSP.write_text(json.dumps({"pids": pids}))
    _suspend(pids)
    return f"Paused: the run is frozen ({len(pids)} processes) and continues when you press Resume."


def resume_run():
    try:
        pids = [p for p in json.loads(SUSP.read_text())["pids"] if _pid_alive(p)]
        _suspend(pids, resume=True)
    except Exception:
        pass
    SUSP.unlink(missing_ok=True); PAUSE.unlink(missing_ok=True)


HOLD = R / "autopilot_hold.txt"  # after "Stop now": Autopilot stays ON but waits before its next automatic run
HOLD_MIN = 20


def hold_active():
    try:
        return time.time() < float(HOLD.read_text())
    except (OSError, ValueError):
        return False


def failed_run_switches_autopilot_off(p):
    """A run that FAILED switches Autopilot off (no blind retrying); a run YOU stopped does not."""
    return bool(p) and p["pct"] < 0 and not str(p.get("msg", "")).startswith("Stopped by you")


def stop_runs():
    """Stop now: kill the run and everything it started (downloads, analysis, cutting, uploads) for good: there is no resuming it (that is what Pause is for).
    Autopilot stays ON (it is your switch) but waits HOLD_MIN minutes before its next automatic run, so Stop is not undone a minute later; a live run is ended too."""
    c = read_cfg()
    LIVE_RUN.unlink(missing_ok=True)  # a live run ends; the Settings switch "Live mode" is yours and is not touched
    HOLD.write_text(str(time.time() + HOLD_MIN * 60))
    try:  # the whole tree under the run (moments, yt-dlp, ffmpeg ... even the ones the name search below cannot see)
        subprocess.run(["taskkill", "/PID", str(_run_pid()), "/T", "/F"], creationflags=NOWIN, capture_output=True)
    except Exception:
        pass
    ps = ("Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne %d -and $_.CommandLine -match "
          "'AUTOPOST\\.md|run_slot\\.bat|serve_file\\.py|%s.*(autorun|cut|moments|check|live_watch|live|post_clip|upload|stats)\\.py' } | "
          "ForEach-Object { taskkill /PID $_.ProcessId /T /F | Out-Null }" % (os.getpid(), re.escape(str(R)).replace("'", "''")))
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], creationflags=NOWIN)
    try:  # the live watcher by its own process id (the name search can miss it), and then CHECK that it is really gone
        subprocess.run(["taskkill", "/PID", str(int((R / "live_watch.pid").read_text())), "/T", "/F"], creationflags=NOWIN, capture_output=True)
    except (OSError, ValueError):
        pass
    for _ in range(10):
        if not _pidfile_alive(R / "live_watch.pid"):
            break
        time.sleep(0.3)
    still = _pidfile_alive(R / "live_watch.pid")
    if not still:
        LIVE_STATUS.unlink(missing_ok=True)  # a fresh-looking status of the dead watcher would block the next Run now for 90 s
    for f in (R / "autorun.pid", R / "post.lock", SUSP):
        f.unlink(missing_ok=True)
    for s in REVIEW_STATUS.values():
        if (s or {}).get("state") == "posting":
            s.update(state="error", msg="Stopped by you.")
    PAUSE.unlink(missing_ok=True)
    set_prog(-1, "Stopped by you: the run was ended (it cannot be resumed; press Run now to start a new one)" + (". The live watcher is still shutting down: press Stop now again if it is still there in a minute" if still else "") + (f". Autopilot stays ON and starts its next run in about {HOLD_MIN} minutes." if c.get("autopilot") else ""))


CUSTOM_URL = re.compile(r"^https://((www\.|m\.)?youtube\.com/(watch\?v=|shorts/|live/)[\w-]{6,}|youtu\.be/[\w-]{6,}|(www\.)?twitch\.tv/videos/\d+|clips\.twitch\.tv/[\w-]+|(www\.)?twitch\.tv/\w+/clip/[\w-]+|(www\.)?kick\.com/[\w-]+/(videos|clips)/[\w-]+)([&?#/][^\s]*)?$")


def run_custom(url, clips=1, start=None, length=None, relaxed=False):
    """Clip one link the user chose (a YouTube video / Short or a Twitch / Kick VOD or clip): the normal pipeline, but on that source only."""
    url = str(url).strip()
    if not CUSTOM_URL.match(url):
        raise ValueError("That link is not supported. Use a YouTube video / Short link, a Twitch VOD (twitch.tv/videos/123...), or a Twitch or Kick clip / VOD link.")
    clips = max(1, min(5, int(clips or 1)))
    args = [BGPY, "scripts/autorun.py", "--force", "--url", url, "--clips", str(clips)]
    for flag, val, hi in (("--cstart", start, 100000), ("--clen", length, 600)):
        if val not in (None, ""):
            v = int(val)
            if not 0 <= v <= hi:
                raise ValueError("Start and length are minutes: start 0 to 100000, length 1 to 600.")
            args += [flag, str(v)]
    if relaxed:
        args.append("--relaxed")
    set_prog(1, "Starting (custom link)")
    subprocess.Popen(args, cwd=R, creationflags=NOWIN | DETACHED, stdout=open(R / "autorun.log", "a", encoding="utf-8"), stderr=subprocess.STDOUT)


_cli = {"t": 0, "ok": False}


def claude_logged_in():
    """claude auth status, cached 60 s (the page polls every 5 s)."""
    if time.time() - _cli["t"] > 60:
        try:
            r = subprocess.run(["claude", "auth", "status"], capture_output=True, text=True, timeout=10, creationflags=NOWIN)
            _cli["ok"] = bool(json.loads(r.stdout).get("loggedIn"))
        except Exception:
            _cli["ok"] = False
        _cli["t"] = time.time()
    return _cli["ok"]


def checks():
    mods = importlib.util.find_spec("faster_whisper") is not None
    extra = [("Claude CLI signed in (run: claude auth login)", claude_logged_in())] if read_cfg().get("uploader", "claude") == "claude" else []
    try:  # the network guard: only YouTube / TikTok / Twitch / official APIs may be contacted (scripts/netguard.py)
        sc = R / ".venv" / "Lib" / "site-packages" / "sitecustomize.py"
        extra.append(("Network guard on: nothing but YouTube, TikTok, Twitch, Kick and official APIs can be reached",
                      sc.exists() and "netguard" in sc.read_text(encoding="utf-8", errors="ignore") and read_cfg().get("network_guard", "enforce") == "enforce"))
    except Exception:
        pass
    try:  # the headless-browser test (a real sign-in check done once): TikTok accepts a hidden browser; YouTube Studio does not
        hc = json.loads((R / "headless_check.json").read_text(encoding="utf-8"))
        extra.append(("Headless browser (no window), TikTok: works, but not used (both sites share one browser)", bool(hc.get("tiktok"))))
        extra.append(("YouTube refuses a hidden (headless) browser, so uploads use a background window that never takes the focus (nothing to fix)", True))
    except Exception:
        pass
    try:  # YouTube asked Clippy to "confirm you are not a bot": video downloads are paused for a while (see scripts/autorun.py)
        left = int(json.loads((R / "yt_block.json").read_text(encoding="utf-8"))["until"] - time.time())
        if left > 0:
            extra.append((f"YouTube is blocking video downloads (bot check), pausing {left // 60} more min", False))
    except Exception:
        pass
    return extra + [("ffmpeg installed", bool(shutil.which("ffmpeg"))), ("JavaScript runtime for yt-dlp (Deno or Node.js)", bool(shutil.which("deno") or shutil.which("node"))), ("yt-dlp installed", importlib.util.find_spec("yt_dlp") is not None or bool(shutil.which("yt-dlp"))),
            ("Claude CLI installed", bool(shutil.which("claude"))), ("Python packages installed", mods),
            ("At least 1 streamer in the list", bool(read_cfg()["creators"])),
            ("Not paused", not PAUSE.exists())] + ([("AI frame check can run (title writer must be Claude signed in, or your own API)", (read_cfg().get("title_writer") == "claude" and claude_logged_in()) or (read_cfg().get("title_writer") == "api" and all(ai_title.api_settings(read_cfg())[:2])))] if read_cfg().get("ai_check") else [])


SIGNIN = R / "signin_status.json"
VPY = str(R / ".venv" / "Scripts" / "python.exe")
PORT = int(os.environ.get("CLIPPY_PORT", "8765"))  # (only tests use another port)
BOOT = str(int(time.time() * 1000))  # identifies THIS running dashboard: the page reloads itself when it sees a different one
class OneServer(http.server.ThreadingHTTPServer):
    """Only ONE dashboard per port: by default Python lets a second copy share the port on Windows, which ran two schedulers at once (a clip could post twice).
    Without port sharing a second copy cannot start ('the dashboard port is in use') and ends."""
    allow_reuse_address = False


SERVER = None


def code_sig():
    """A fingerprint of the program files the running dashboard loaded at start (dashboard.py, tick.py, scripts/*.py): when it differs from the one taken at start, the files changed
    (an update, or a new version) and the dashboard should be restarted to use them."""
    try:
        files = [R / "dashboard.py", R / "tick.py", *sorted((R / "scripts").glob("*.py"))]
        return "|".join(f"{f.name}:{int(f.stat().st_mtime)}:{f.stat().st_size}" for f in files if f.exists())
    except Exception:
        return ""


START_SIG = code_sig()


def restart_wanted():
    return code_sig() != START_SIG


def restart_helper_source(rollback=False):
    """The tiny program that brings the dashboard back after a restart: it waits until the old dashboard has let go of the port, starts a new one and CHECKS that the new one
    answers; when it does not (it crashed, or something took the port), it starts it again (3 tries), so a restart does not end with nothing running.
    rollback=True (a restart right after an update): when the new version still does not come up, the previous version is put back and started, so an update can never leave the user without Clippy."""
    lines = ["import socket, subprocess, time",
             "def free():",
             "    s = socket.socket()",
             "    try:",
             f"        s.bind(('127.0.0.1', {PORT})); return True",
             "    except OSError:",
             "        return False",
             "    finally:",
             "        s.close()",
             "def up():",
             "    try:",
             f"        socket.create_connection(('127.0.0.1', {PORT}), 1).close(); return True",
             "    except OSError:",
             "        return False",
             "time.sleep(1.0)",
             "for _ in range(3):",
             "    for _ in range(60):",
             "        if free():",
             "            break",
             "        time.sleep(0.5)",
             f"    subprocess.Popen([{BGPY!r}, 'dashboard.py'], cwd={str(R)!r}, creationflags=0x08000000 | 0x00000008, close_fds=True)",
             "    for _ in range(40):",
             "        time.sleep(0.5)",
             "        if up():",
             "            raise SystemExit"]
    if rollback:
        lines += [f"subprocess.run([{BGPY!r}, 'scripts/update_clippy.py', 'rollback'], cwd={str(R)!r}, creationflags=0x08000000)",
                  "for _ in range(60):",
                  "    if free():",
                  "        break",
                  "    time.sleep(0.5)",
                  f"subprocess.Popen([{BGPY!r}, 'dashboard.py'], cwd={str(R)!r}, creationflags=0x08000000 | 0x00000008, close_fds=True)"]
    return chr(10).join(lines)


def restart_self(after_update=False):
    """Hard restart: a tiny helper process (no window, survives this one) waits until this dashboard has let go of the port, then starts a fresh dashboard and checks it came up; then this one exits.
    Runs that are already going (their own processes) and the saved settings are not touched."""
    helper = restart_helper_source(rollback=after_update)
    subprocess.Popen([BGPY, "-c", helper], cwd=R, creationflags=NOWIN | DETACHED, close_fds=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.5)
    try:
        if SERVER:
            SERVER.shutdown()
    finally:
        os._exit(0)


BGPY = str(R / ".venv" / "Scripts" / "pythonw.exe")  # every background launch uses the no-console Python: a visible console window (that closing would kill the run) can never appear
_busy = {"what": None}


def signin_state():
    s = json.loads(SIGNIN.read_text(encoding="utf-8")) if SIGNIN.exists() else {"youtube": None, "tiktok": None, "ts": None}
    s["busy"] = _busy["what"]
    return s


def _bg(what, args, flags):
    def w():
        try:
            subprocess.run([BGPY, "scripts/upload.py", *args], cwd=R, creationflags=flags, timeout=900)
        finally:
            _busy["what"] = None
    _busy["what"] = what
    threading.Thread(target=w, daemon=True).start()


NO_BROWSER = "No browser found: Clippy needs Google Chrome or Microsoft Edge to sign in and upload. Edge comes with Windows 10 and 11; if it was removed, install Chrome (google.com/chrome) and restart Clippy."


def start_signin():
    """Open the dedicated browser window (Chrome, or Edge when Chrome is not installed) so the user signs in; when it is closed, re-check status automatically."""
    if not getattr(__import__("upload"), "CHROME", None):
        return NO_BROWSER
    if _busy["what"] or running():
        return "Busy: wait for the current run or check to finish"
    if lock_busy():
        return "Busy: an upload is running right now. Try again when it is done."
    def w():
        try:
            subprocess.run([BGPY, "scripts/upload.py", "login"], cwd=R, timeout=3600)
        finally:
            _busy["what"] = None
        start_check()
    _busy["what"] = "login"
    threading.Thread(target=w, daemon=True).start()


def start_check():
    if not getattr(__import__("upload"), "CHROME", None):
        return NO_BROWSER
    if _busy["what"] or running():
        return "Busy: wait for the current run or sign-in to finish"
    _bg("check", ["status"], NOWIN)


MAX_WAITING = 8  # prepare-only mode: stop preparing new clips while this many wait in "Ready to post"


def waiting_clips(include_reviewed=False):
    """Clips in Ready to post that WAIT FOR YOU: not posted, not scheduled and not looked at yet (a 👍, 😐 or 👎 means you have seen it): (stem, creation time).
    include_reviewed=True: every clip that is not posted yet (what counts toward the day's quota of prepared clips)."""
    out = []
    for f in (REVIEW.glob("*__clip_*.json") if REVIEW.exists() else []):
        if f.name.endswith(".posted.json") or not f.with_suffix(".mp4").exists() or not STEM.match(f.stem):
            continue
        sf = REVIEW / (f.stem + ".posted.json")
        try:
            if sf.exists() and any(json.loads(sf.read_text(encoding="utf-8")).values()):
                continue
            if not include_reviewed:
                d = json.loads(f.read_text(encoding="utf-8"))
                if d.get("rating") in (1, -1) or d.get("reviewed") or d.get("scheduled"):
                    continue
            out.append((f.stem, dt.datetime.fromtimestamp(int(f.stem.split("__")[0]))))
        except Exception:
            continue
    return out


def sched_posts(c):
    """What the schedule counts. Auto-Post ON: the real posts. Auto-Post OFF ('prepare only'): a prepared clip counts like a post (daily limit, minimum gap,
    time window), so Autopilot prepares about as many clips as it would have posted instead of running non-stop."""
    posts = read_posts()
    if c.get("auto_post"):
        return posts
    return posts + [{"date": t.strftime("%Y-%m-%d"), "ts": t.isoformat(timespec="seconds")} for _, t in waiting_clips(include_reviewed=True)]


def log_text(limit=2500, run_limit=1500):
    """What the Current run log shows: the live watcher's log while live watching is on (it has its own file), otherwise the log of the last normal run."""
    try:
        lf = R / "live_watch.log"
        if (live_status() is not None or live_run_active()) and lf.exists():
            raw = lf.read_bytes()
            try:
                raw = raw[int((R / "live_log_mark.txt").read_text()):]  # "Clear log" while the watcher runs only moves this mark (emptying the file under a running writer leaves a hole of NUL bytes)
            except (OSError, ValueError):
                pass
            t = raw.decode("utf-8", errors="replace").replace(chr(0), "")
            i = t.rfind("live watcher started")
            return t[max(0, i - 9):][-limit:] if i >= 0 else t[-limit:]
        # the run's own log (autorun.log: every step of the search, the checks and the cut, as it happens) first, then the last few posts from the post history
        rl = R / "autorun.log"
        run = rl.read_bytes().decode("utf-8", errors="replace").replace(chr(0), "") if rl.exists() else ""
        run = "\n".join(x for x in run.splitlines() if not x.startswith("[ WARN"))[-run_limit:]
        posts = ""
        if LOG.exists():
            raw = LOG.read_bytes()
            try:
                raw = raw[int((R / "run_log_mark.txt").read_text()):]  # "Clear log" moves this mark: the post history file itself is never emptied
            except (OSError, ValueError):
                pass
            posts = "\n".join(raw.decode("utf-8", errors="replace").splitlines()[-4:]).strip()
        return (run + ("\n\nLast posts:\n" + posts if posts else "")).strip()
    except OSError:
        return ""


def start_live(by, target):
    """Start a live run: write live_run.json (the watcher stops when it is gone) and launch the watcher. Only Run now and Autopilot call this; the Settings switch never does. by = "manual" (you pressed Run now: the schedule does not apply) or "auto" (Autopilot: the schedule applies);
    target = how many clips it makes when Auto-Post is OFF, then it switches itself off."""
    LIVE_RUN.write_text(json.dumps({"by": by, "target": max(1, min(10, int(target))), "ts": time.time()}), encoding="utf-8")
    spawn_live()


def autopilot_loop():
    while True:
        time.sleep(60)
        try:
            c = read_cfg(); p = progress()
            if not c.get("autopilot"):
                continue
            if blocked_msg(c):  # list emptied (or trending switched off) while running: stop the bot
                c["autopilot"] = False; save_cfg(c); continue
            if failed_run_switches_autopilot_off(p):  # last run failed: switch off instead of retrying blindly (a run you stopped does not switch it off)
                c["autopilot"] = False; save_cfg(c); continue
            if hold_active():  # you pressed Stop now a few minutes ago
                continue
            if running() or live_run_active():  # a live run is going: it makes the clips
                continue
            if c.get("auto_source") == "live":  # Autopilot clips from live streams (only the "Automation" choice decides)  # Autopilot clips from live streams (manual runs can still use videos): start the live watcher when the schedule allows
                ok, _, _ = tick.decide(c, sched_posts(c), dt.datetime.now(), PAUSE.exists(), gap=bool(c.get("auto_post")))
                if ok and (c.get("auto_post") or len(waiting_clips()) < MAX_WAITING):
                    today = dt.date.today().isoformat()
                    left = int(c.get("posts_per_day", 1)) - len([p for p in sched_posts(c) if p.get("date") == today and not p.get("deleted")])
                    start_live("auto", max(1, min(int(c.get("auto_clips_per_run", 1) or 1), left)))
                continue
            if c.get("auto_post"):
                ok, _, _ = tick.decide(c, read_posts(), dt.datetime.now(), PAUSE.exists())
                if ok:
                    run_now()
            else:  # prepare only: find and prepare clips on the same schedule, never post, and stop while enough are waiting
                if len(waiting_clips()) >= MAX_WAITING:
                    continue
                ok, _, _ = tick.decide(c, sched_posts(c), dt.datetime.now(), PAUSE.exists(), gap=False)  # preparing clips does not wait for the posting gap
                if ok:
                    today = dt.date.today().isoformat()
                    left = int(c.get("posts_per_day", 1)) - len([p for p in sched_posts(c) if p.get("date") == today and not p.get("deleted")])
                    run_now(force=True, clips=max(1, min(int(c.get("auto_clips_per_run", 1) or 1), left)))  # several clips per automatic run, never past the day's quota  # our own check above already applied the schedule (autorun would only look at real posts)
        except Exception:
            pass


def perf():
    """Performance table + 'what works' lines from the numbers stats.py stored on each post."""
    posts = [p for p in read_posts() if not p.get("deleted")]
    rows = []
    for p in posts:
        s = (p.get("stats") or [{}])[-1]
        yt, tt = s.get("yt"), s.get("tt")
        rows.append({"ts": p.get("ts", ""), "title": p.get("title") or p.get("caption") or "", "yt_link": p.get("youtube_link"), "tt_status": p.get("tiktok_status"), "who": p.get("channel") or p.get("creator") or "?", "layout": p.get("layout") or "?", "origin": p.get("origin") or "video",
                     "seconds": p.get("seconds"), "mode": p.get("mode"), "yt": yt, "tt": tt, "views": ((yt or {}).get("views") or 0) + ((tt or {}).get("views") or 0),
                     "has": bool(yt or tt), "hour": int(p["ts"][11:13]) if p.get("ts") else None, "seen": s.get("ts"),
                     "len": ("up to 20 s" if float(p.get("seconds") or 0) <= 20 else "20 to 35 s" if float(p.get("seconds") or 0) <= 35 else "over 35 s") if p.get("seconds") else None,
                     "score": p.get("score")})
    have = [r for r in rows if r["has"]]
    ins = []
    if len(have) >= 5:
        def best(key, label, fmt=lambda v: v):
            g = {}
            for r in have:
                if r[key] not in (None, "?"):
                    g.setdefault(r[key], []).append(r["views"])
            g = {k: sum(v) / len(v) for k, v in g.items() if len(v) >= 2}
            if len(g) >= 2:
                k, v = max(g.items(), key=lambda kv: kv[1]); ins.append(f"Best {label}: {fmt(k)} (about {int(v)} views per post)")
        best("who", "streamer"); best("layout", "layout"); best("origin", "source", lambda v: "live streams" if v == "live" else "videos")
        best("hour", "posting hour", lambda h: f"{int(h):02d}:00")
        best("len", "clip length")
        try:  # does Clippy's own energy score predict views? (helps you decide the minimum score)
            hi = [r["views"] for r in have if r.get("score") is not None and float(r["score"]) >= 6]
            lo = [r["views"] for r in have if r.get("score") is not None and float(r["score"]) < 6]
            if len(hi) >= 2 and len(lo) >= 2:
                a, b = sum(hi) / len(hi), sum(lo) / len(lo)
                ins.append(f"Clips with an energy score of 6+ got about {int(a)} views, the others about {int(b)}" + (" (the score is a good guide for you)" if a > b * 1.2 else " (the score does not predict views for you yet)" if a < b * 0.8 else ""))
        except Exception:
            pass
    return {"rows": list(reversed(rows))[:300], "insights": ins, "need": max(0, 5 - len(have)), "updated": max((r["seen"] or "" for r in rows), default="")}


def stats_loop():
    """Refresh the numbers every 6 hours while the dashboard runs (never while a run is posting)."""
    time.sleep(120)
    while True:
        try:
            if not running() and not _busy["what"] and any(not p.get("deleted") for p in read_posts()):
                subprocess.run([BGPY, "scripts/stats.py"], cwd=R, creationflags=NOWIN, timeout=900)
        except Exception:
            pass
        time.sleep(6 * 3600)


LIVE_STATUS = R / "live_status.json"
_live = {"p": None}


def live_status():
    """Status written by live_watch.py; None when the watcher is not running (file older than 90 s)."""
    try:
        s = json.loads(LIVE_STATUS.read_text(encoding="utf-8"))
        return s if (dt.datetime.now() - dt.datetime.fromisoformat(s["ts"])).total_seconds() < 90 else None
    except Exception:
        return None


def _pidfile_alive(f):
    """Is the process whose id is in this file still running? (the live watcher writes live_watch.pid)"""
    try:
        import ctypes
        h = ctypes.windll.kernel32.OpenProcess(0x100000, False, int(pathlib.Path(f).read_text()))
        if not h:
            return False
        try:
            return ctypes.windll.kernel32.WaitForSingleObject(h, 0) == 0x102
        finally:
            ctypes.windll.kernel32.CloseHandle(h)
    except Exception:
        return False


LIVE_RUN = R / "live_run.json"  # exists while a live run is going (written by Run now / Autopilot, removed when the run ends or you press Stop now)


def live_run_active():
    return LIVE_RUN.exists()


def spawn_live():
    """Launch the live watcher process (only one can run: it refuses to start when another is alive)."""
    if live_status() is not None or _pidfile_alive(R / "live_watch.pid"):
        return
    _live["p"] = subprocess.Popen([BGPY, "scripts/live_watch.py"], cwd=R, creationflags=NOWIN,
                                  stdout=open(R / "live_watch.log", "a", encoding="utf-8"), stderr=subprocess.STDOUT)


def live_loop():
    """Never starts live watching by itself. It only restarts a watcher that crashed during a live run this dashboard started."""
    while True:
        time.sleep(20)
        try:
            p = _live["p"]
            if p is not None and p.poll() is not None:
                _live["p"] = None
                if p.returncode and live_run_active() and not PAUSE.exists():  # crashed in the middle of a run you started: start it again
                    spawn_live()
        except Exception:
            pass


def blocked_msg(c):
    """The bot cannot run when it has no source at all: empty streamer list AND trending off."""
    if not c.get("post_youtube", True) and not c.get("post_tiktok", True):
        return "Posting is switched OFF for both YouTube and TikTok, so the bot has nowhere to post. Turn on at least one in \"Where to post\"."
    if not c.get("creators") and not c.get("use_trending_fallback") and not c.get("trending_any"):
        return ("There are no streamers in your list and the trending option is OFF, so the bot has nothing to post. "
                "Add at least one streamer or turn on 'Use trending videos as a backup'.")
    return None


def clean(new, old):
    out = dict(old)
    out["cleanup_sources"] = bool(new.get("cleanup_sources", True))
    out["clip_seconds"] = int(new.get("clip_seconds", 30)); assert 10 <= out["clip_seconds"] <= 60, "clip length must be 10 to 60 seconds"
    out["live_max_streams"] = int(new.get("live_max_streams", 3)); assert 1 <= out["live_max_streams"] <= 5, "streams to watch must be 1 to 5"
    assert new.get("title_writer", "template") in ("template", "claude", "api"); out["title_writer"] = new.get("title_writer", "template")
    url = str(new.get("title_api_url", "")).strip()
    assert not url or re.match(r"^(https://|http://(127\.0\.0\.1|localhost)[:/])", url), "API address must start with https:// (http:// only for localhost)"
    out["title_api_url"] = url; out["title_api_model"] = str(new.get("title_api_model", "")).strip()[:100]
    langs = new.get("languages", ["en"]); langs = [] if langs == "any" else ([langs] if isinstance(langs, str) else langs)
    assert all(x in textutil.LANGS for x in langs), "unknown language code"; out["languages"] = list(dict.fromkeys(langs))
    assert new.get("layout", "auto") in ("auto", "facecam", "blur"); out["layout"] = new.get("layout", "auto")
    for k in ("posts_per_day", "min_gap_minutes", "max_per_creator_per_day", "private_days", "keep_clips_days"):
        new.setdefault(k, 3 if k == "keep_clips_days" else 0)
        out[k] = int(new[k]); assert 0 <= out[k] <= 1440, k
    for k in ("window_start", "window_end"):
        assert HHMM.match(new[k]), f"{k} must be HH:MM"; out[k] = new[k]
    assert new["creator_mode"] in ("rotate", "random", "fixed"); out["creator_mode"] = new["creator_mode"]
    assert re.match(r"^\d{4}-\d{2}-\d{2}$", new["start_date"]); out["start_date"] = new["start_date"]
    if out["private_days"] != int(old.get("private_days", 0) or 0):
        out["start_date"] = dt.date.today().isoformat()  # "private for N days" counts from the moment the user sets N (there is no start-date field any more)
    out["creators"] = [str(s)[:60] for s in new["creators"]][:50]
    out["twitch_clips"] = new.get("twitch_clips") if new.get("twitch_clips") in ("first", "only", "off") else "first"
    out["twitch_period"] = new.get("twitch_period") if new.get("twitch_period") in ("week", "month", "all") else "week"
    import cut
    out["caption_style"] = new.get("caption_style") if new.get("caption_style") in cut.STYLES else "classic"
    out["caption_force"] = new.get("caption_force") if new.get("caption_force") in textutil.LANGS else ""  # "" = captions in the language of the clip
    out["use_vulkan"] = bool(new.get("use_vulkan", False))  # speech recognition on the graphics card (only used when the Vulkan program and model are installed)
    out["translate_english"] = bool(new.get("translate_english", False))  # also look for English videos and translate their captions and titles into ONE of the picked languages
    out["caption_language"] = new.get("caption_language") if new.get("caption_language") in textutil.LANGS and new.get("caption_language") != "en" else ""
    try:
        out["twitch_per_streamer"] = max(3, min(15, int(new.get("twitch_per_streamer", 6) or 6)))
    except (TypeError, ValueError):
        out["twitch_per_streamer"] = 6
    out["twitch_priority"] = bool(new.get("twitch_priority", False))
    out["use_kick"] = bool(new.get("use_kick", True))
    out["platforms"] = textutil.platforms(new)  # where to look, in order
    out["ai_examples"] = bool(new.get("ai_examples", False))
    out["use_trending_fallback"] = bool(new["use_trending_fallback"])
    out["trending_any"] = bool(new.get("trending_any", False))
    out["time_format"] = new.get("time_format") if new.get("time_format") in ("12", "24") else "12"  # 12-hour (US) or 24-hour (Europe) times and dates
    out["min_score"] = round(max(1.0, min(10.0, float(new.get("min_score", 7)))) * 2) / 2  # the lowest score a clip may have to be added (default 7, steps of 0.5)
    out["videos_per_creator"] = max(1, min(10, int(new.get("videos_per_creator", 5) if new.get("videos_per_creator") not in (None, "") else 5)))  # videos / VODs looked at per streamer before moving on
    out["max_hashtags"] = max(0, min(15, int(new.get("max_hashtags", 5) if new.get("max_hashtags") not in (None, "") else 5)))  # the most automatic hashtags per video (0 = none)
    out["display_name"] = re.sub(r"\s+", " ", str(new.get("display_name", ""))).strip()[:40]  # the name in the welcome line
    out["auto_clips_per_run"] = max(1, min(10, int(new.get("auto_clips_per_run", 1) or 1)))  # clips per automatic (Autopilot) run; the manual "clips this run" is saved right away by /api/clips
    out["blocked_streamers"] = ", ".join(x.strip() for x in re.split(r"[,;\n]", str(new.get("blocked_streamers", ""))) if x.strip())[:300]  # streamers that are never clipped
    for k_, d_ in (("min_score_live", 6.0),):  # live-stream clips have their own minimum score (default 6)
        try:
            out[k_] = round(max(1.0, min(10.0, float(new.get(k_, old.get(k_, d_))))) * 2) / 2
        except (TypeError, ValueError):
            out[k_] = d_
    for k_ in ("run_source", "auto_source"):  # where clips come from: manual runs and Autopilot choose separately (videos / VODs or live streams)
        out[k_] = new.get(k_) if new.get(k_) in ("video", "live") else (old.get(k_) if old.get(k_) in ("video", "live") else "video")
    out["notify"] = bool(new.get("notify", False))  # optional Windows pop-ups (run finished, scheduled post done / failed)
    out["auto_update"] = bool(new.get("auto_update", True))  # install new Clippy versions by itself (settings and clips are never touched)
    # auto_post is not set here: its switches (Ready to post and Settings) save immediately through /api/autopost; OFF (default) = finished clips wait in "Ready to post"
    out["post_youtube"] = bool(new.get("post_youtube", True)); out["post_tiktok"] = bool(new.get("post_tiktok", True))  # where to post
    out["topic"] = re.sub(r"\s+", " ", str(new.get("topic", "GTA 6"))).strip()[:60]  # what to look for (a game or any subject); empty = no topic
    out["stop_on_strike"] = bool(new.get("stop_on_strike", True))
    out["ai_check"] = bool(new.get("ai_check", False))
    assert new.get("quality", "strict") in ("relaxed", "strict"); out["quality"] = new.get("quality", "strict")
    profs = []
    for p in (new.get("ai_profiles") or [])[:10]:
        pid = str(p.get("id", ""))
        assert re.match(r"^[a-z0-9_-]{1,24}$", pid), "bad profile id"
        pu = str(p.get("url", "")).strip()
        assert not pu or re.match(r"^(https://|http://(127\.0\.0\.1|localhost)[:/])", pu), "API address must start with https:// (http:// only for localhost)"
        profs.append({"id": pid, "name": str(p.get("name", ""))[:40] or "Profile", "url": pu, "model": str(p.get("model", "")).strip()[:100]})
    out["ai_profiles"] = profs; out["ai_active"] = new.get("ai_active") if any(p["id"] == new.get("ai_active") for p in profs) else (profs[0]["id"] if profs else "")
    act = next((p for p in profs if p["id"] == out["ai_active"]), None)
    for k in ("ai_check_profile", "ai_title_profile"):  # which profile each job uses first ("" = the selected one)
        out[k] = new.get(k, "") if any(p["id"] == new.get(k) for p in profs) else ""
    out["title_api_url"], out["title_api_model"] = (act["url"], act["model"]) if act else ("", "")  # kept in sync for older code paths
    assert new.get("uploader", "claude") in ("claude", "script", "api"); out["uploader"] = new.get("uploader", "claude")
    return out




REVIEW = R / "review"  # finished clips waiting for the user's Post button (written by autorun.py when "Post videos automatically" is OFF)
REVIEW_STATUS = {}  # stem -> {"state": "posting" | "done" | "error", "msg": text}
STEM = re.compile(r"^\d+__clip_[A-Za-z0-9_-]+$")


def review_unlink(f, tries=6):
    """Delete a file; on Windows a video the page is still playing is locked for a moment: retry. Returns True when it is gone."""
    for _ in range(tries):
        try:
            f.unlink(missing_ok=True); return True
        except PermissionError:
            time.sleep(0.5)
    return False


def review_purge():
    """Remove leftovers of clips that were removed from the list but whose video was locked at that moment (a video without its info file, older than 10 minutes)."""
    if not REVIEW.exists():
        return
    for f in REVIEW.glob("*__clip_*.mp4"):
        try:
            if not f.with_suffix(".json").exists() and time.time() - max(f.stat().st_ctime, f.stat().st_mtime) > 600:
                for g in REVIEW.glob(f.stem + ".*"):
                    review_unlink(g, 1)
        except Exception:
            pass
    for f in REVIEW.glob("*__meta_*.json"):  # a title file whose clip is gone
        try:
            if not f.with_name(f.name.replace("meta_", "clip_")).exists() and time.time() - max(f.stat().st_ctime, f.stat().st_mtime) > 600:
                review_unlink(f, 1)
        except Exception:
            pass
    for f in REVIEW.glob("*__clip_*.raw"):  # raw footage kept for re-cutting: gone once the clip is posted or removed
        try:
            sf = f.with_suffix(".posted.json")
            if not f.with_suffix(".json").exists() or (sf.exists() and any(json.loads(sf.read_text(encoding="utf-8")).values())):
                review_unlink(f, 1); review_unlink(f.with_suffix(".kit"), 1)
        except Exception:
            pass
    for f in REVIEW.glob("*__clip_*.posted.json"):
        if not f.with_name(f.name.replace(".posted.json", ".json")).exists() and not f.with_name(f.name.replace(".posted.json", ".mp4")).exists():
            review_unlink(f, 1)


TAG_TAIL = re.compile(r"(?:\s*#\w+)+\s*$")  # hashtags at the end of a title
TAG_OK = re.compile(r"^#\w{1,40}$")
LOCAL_PATH = re.compile(r"[A-Za-z]:[\\/]|[\\/]Users[\\/]|jobs[\\/]|file://|\.mp4\b|\bclip_\d|\bsource\.", re.I)  # same guard as post_clip.py: a file path must never reach a post


def split_meta(meta):
    """(title, description, hashtags) as the editor shows them, taken apart from the stored YouTube title / description."""
    t = meta.get("yt_title", "")
    m = TAG_TAIL.search(t)
    title = (t[:m.start()] if m else t).strip()
    lines = meta.get("yt_description", "").rstrip().split("\n")
    tags = []
    if lines and lines[-1].strip().startswith("#"):
        tags = re.findall(r"#\w+", lines[-1]); lines = lines[:-1]
    return title, "\n".join(lines).strip(), tags


def review_edit(stem, title, desc, tags, tiktok=""):
    """Save the user's title / description / hashtags into the clip's meta file; post_clip.py then uses them as they are. Raises ValueError with a plain message."""
    title, desc = re.sub(r"\s+", " ", str(title)).strip(), str(desc).replace("\r", "").strip()
    m = TAG_TAIL.search(title)
    if m and m.start() > 0:
        title = title[:m.start()].strip()  # hashtags typed at the end of the title are dropped: they are added from the Hashtags field
    tags = [("#" + str(t).strip().lstrip("#")) for t in tags if str(t).strip()]
    if not title or len(title) > 85:
        raise ValueError("The title must be 1 to 85 characters (hashtags are added after it).")
    if len(desc) > 2000:
        raise ValueError("The description is too long (2000 characters at most).")
    if len(tags) > 12 or not all(TAG_OK.match(t) for t in tags):
        raise ValueError("Hashtags: up to 12, letters, numbers and underscores only, separated by spaces (for example #GTA6 #Shorts).")
    if LOCAL_PATH.search(title + " " + desc):
        raise ValueError("The text looks like it contains a file path or file name, which must never be posted. Remove it.")
    mf = REVIEW / (stem.replace("clip_", "meta_") + ".json")
    meta = json.loads(mf.read_text(encoding="utf-8")) if mf.exists() else {}
    first = next((t for t in tags if t.lower() != "#shorts"), "")
    suffix = (first + " #Shorts").strip()
    tagline = " ".join(tags)
    tiktok = re.sub(r"\s+", " ", str(tiktok or "")).strip()
    if LOCAL_PATH.search(tiktok):
        raise ValueError("The TikTok caption looks like it contains a file path or file name, which must never be posted. Remove it.")
    streamer = next((x.strip() for x in desc.splitlines() if x.strip().startswith("\U0001F3AE")), "")  # the "🎮 Name" line
    base = tiktok or (title + (" " + streamer if streamer else ""))  # TikTok has no title, only a caption: by default it is the TITLE (+ the streamer), unless the user wrote their own
    meta["yt_title"] = f"{title} {suffix}"[:100]
    meta["yt_description"] = desc + ("\n\n" + tagline if tagline else "")
    meta["tiktok_caption"] = (base[: max(0, 150 - len(tagline) - 1)] + " " + tagline).strip()
    meta["tiktok_custom"] = tiktok
    meta["edited"] = True
    mf.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")


WHY = ("boring", "notfunny", "noaction", "slow", "nocontext", "offtopic", "nudity", "crop", "cutoff", "audio", "captions", "title", "language", "repeat", "other")  # why a clip was a 👎


def review_expiry(d, stem, days):
    """When this clip leaves Ready to post by itself: made-time + 'Keep finished clips for' days (epoch seconds), or None (0 days = never; a clip with a coming scheduled post is kept)."""
    try:
        days = float(d.get("expire_days", days))  # the period that was set when the clip was made (older clips get it stamped on first sight)
        if days <= 0 or d.get("keep"):  # 'Keep' on a clip (or a group) stops the automatic removal
            return None
        sc = d.get("scheduled")
        if sc and dt.datetime.fromisoformat(sc["at"]) > dt.datetime.now():
            return None
        return int(stem.split("__")[0]) + days * 86400
    except Exception:
        return None


def review_expire():
    """The 'Keep finished clips for' setting also empties Ready to post: older clips are removed with their raw copies (never one that is being posted / cut right now, or has a post scheduled)."""
    try:
        days = float(read_cfg().get("keep_clips_days", 3))
    except Exception:
        return
    if not REVIEW.exists() or lock_busy():
        return
    for f in list(REVIEW.glob("*__clip_*.json")):
        if f.name.endswith(".posted.json") or not STEM.match(f.stem):
            continue
        try:
            if (REVIEW_STATUS.get(f.stem) or {}).get("state") == "posting":
                continue
            d = json.loads(f.read_text(encoding="utf-8"))
            if "expire_days" not in d:  # a clip from before this existed: it gets today's setting once, and keeps it
                d["expire_days"] = days; f.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
            t = review_expiry(d, f.stem, days)
            if t and time.time() > t:
                review_remove(f.stem, auto=True)
        except Exception:
            pass


def review_remove(stem, auto=False):
    """Take a clip out of Ready to post (its video and files are deleted; this cannot be undone)."""
    d = {}
    try:  # removing a clip nobody rated and nobody posted = "meh": keep that as a learning example (the clip's signals are deleted with it)
        cf, pf = REVIEW / (stem + ".json"), REVIEW / (stem + ".posted.json")
        d = json.loads(cf.read_text(encoding="utf-8")) if cf.exists() else {}
        posted = pf.exists() and any(json.loads(pf.read_text(encoding="utf-8")).values())
        if d.get("features") and (d.get("rating") in (1, -1) or d.get("reviewed")):
            log_rating(stem, d, d.get("rating") or 0, removed=True); learn_refit()  # you rated it (👍 / 😐 / 👎): that rating is written down again before the clip goes, so Clippy keeps learning from it for good
        elif d.get("features") and not d.get("rating") and not posted and not auto:  # an automatic clean-up says nothing about the clip: no "meh" is learned from it
            log_rating(stem, d, 0, removed=True); learn_refit()
        elif d.get("features") and not d.get("rating") and posted:  # you posted it and never rated it: it stays a soft like after the clip is gone
            import learn
            log_rating(stem, d, 1, removed=True, w=learn.POSTED_WEIGHT); learn_refit()
    except Exception:
        pass
    (REVIEW / (stem + ".json")).unlink(missing_ok=True)  # the info file first: the clip leaves the list at once, even if the video is still locked
    for f in [REVIEW / (stem.replace("clip_", "meta_") + ".json")] + [g for g in REVIEW.glob(stem + ".*")]:
        review_unlink(f)  # a locked video is retried now and purged later (review_purge) if it still cannot go
    REVIEW_STATUS.pop(stem, None)
    try:  # the whole job folder of the clip goes too (not while a run or an upload may be using it: the next clean-up sweeps it then)
        if d and not running() and not lock_busy():
            import cleanup
            cleanup.drop_jobs_of(d, skip_stem=stem)
    except Exception:
        pass


def _job_for_url(url):
    """The job folder Clippy made for this source link (the same name common.job_dir gives it), without creating it."""
    import hashlib
    if not url:
        return None
    stem = re.sub(r"[^a-z0-9]+", "-", str(url).split("v=")[-1].split("/")[-1].lower())[:24].strip("-")
    p = R / "jobs" / f"{stem or 'job'}-{hashlib.sha1(str(url).encode()).hexdigest()[:8]}"
    return p if p.exists() else None


def clip_words(d, stem=None):
    """The words spoken in a clip. Looked up in this order: the job it was cut from (a live clip remembers its job), the job of its source link (Twitch clips and YouTube videos),
    the job found by the source video id, and last the small timing file kept next to the clip (words of the clip itself)."""
    a, b = float(d.get("start") or 0), float(d.get("end") or 0)
    def from_job(job):
        try:
            words = json.loads((pathlib.Path(job) / "transcript.json").read_text(encoding="utf-8"))
        except Exception:
            return ""
        return " ".join(w["w"] for w in words if a <= w["s"] < b).strip()
    jobs = []
    if d.get("job"):
        jobs.append(pathlib.Path(d["job"]))
    j = _job_for_url(d.get("source_url"))
    if j:
        jobs.append(j)
    sid = d.get("source_id")
    if sid:
        jobs += sorted((R / "jobs").glob(f"{sid}-*"))
    for job in jobs:
        txt = from_job(job)
        if txt:
            return txt
    if stem:  # the words saved with the clip itself (their times are shifted: clip start/end are inside the kept piece)
        try:
            k = json.loads((REVIEW / (stem + ".kit")).read_text(encoding="utf-8"))
            ca, cb = float(k["cand"]["start"]), float(k["cand"]["end"])
            txt = " ".join(w["w"] for w in k.get("words", []) if ca <= w["s"] < cb).strip()
            if txt:
                return txt
        except Exception:
            pass
    return ""


LAYOUTS = ("blur", "facecam", "fill")


def caption_preview(name):
    """PNG bytes of a caption style (drawn once, redrawn when cut.py changes); None when the name is unknown."""
    import cut
    if name not in cut.STYLES:
        return None
    png = R / "jobs" / "capstyles" / f"{name}-{int(pathlib.Path(cut.__file__).stat().st_mtime)}.png"
    if not png.exists():
        cut.style_preview(name, png)
    return png.read_bytes()


def review_frame(stem):
    """A still from the clip's own source footage (kept with the clip as .raw), for marking the webcam by hand. Returns JPEG bytes, or None."""
    raw = REVIEW / (stem + ".raw")
    if not raw.exists():
        return None
    out = REVIEW / (stem + ".frame.jpg")
    if not out.exists():
        try:
            subprocess.run([common.tool("ffmpeg"), "-y", "-v", "error", "-ss", "3", "-i", str(raw), "-frames:v", "1", "-vf", "scale=960:-2", "-q:v", "3", str(out)], creationflags=NOWIN, timeout=60)
        except Exception:
            return None
    return out.read_bytes() if out.exists() else None


def review_recut(stem, layout, nocaps=False, cam=None, withcaps=False):
    """Cut this clip again from its source with another crop (blurred background / webcam on top / fill the screen): same moment, same texts, same rating. The source video
    is downloaded again when it was cleaned up. Runs in the background (REVIEW_STATUS shows it); the clip stays as it was when anything fails."""
    def say(state, msg):
        REVIEW_STATUS[stem] = {"state": state, "msg": msg}
    try:
        from common import job_dir, ytdlp_base, run
        cj = REVIEW / (stem + ".json"); d = json.loads(cj.read_text(encoding="utf-8"))
        url, pick = d["source_url"], int(stem.split("clip_")[1])
        job = job_dir(url); src = job / "source.mp4"; kit_mode = None
        if d.get("origin") == "live":  # a live clip: cut again from the short raw clip that was kept with it (the stream itself is long gone)
            raw = REVIEW / (stem + ".raw")
            if not raw.exists() or not d.get("job") or not d.get("raw_src"):
                raise RuntimeError("This live clip's raw footage was not kept, so it cannot be cut again.")
            job = pathlib.Path(d["job"]); rs = pathlib.Path(d["raw_src"])
            if not rs.exists():
                rs.parent.mkdir(parents=True, exist_ok=True); shutil.copy2(raw, rs)
        elif d.get("kit") and (REVIEW / (stem + ".raw")).exists() and (REVIEW / (stem + ".kit")).exists():  # a video clip: cut again from the short raw piece kept with it (no new download)
            import rawkeep
            job, kit_s, kit_e, _, pick = rawkeep.restore_job(REVIEW / (stem + ".kit"), REVIEW / (stem + ".raw"), R / "jobs" / ("recut-" + stem)); kit_mode = (kit_s, kit_e)
        elif not src.exists():
            say("posting", "Re-cutting this clip: downloading the source again...")
            run(ytdlp_base(url) + ["-f", "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[height<=1080]/b", "--merge-output-format", "mp4", "-o", str(src), url])
        say("posting", f"Re-cutting this clip ({layout})...")
        caps = ["--captions", "none"] if not withcaps and (nocaps or d.get("no_caps") or d.get("recut")) else []
        tl = textutil.caption_target(read_cfg())  # "Also look for English videos and translate them": a re-cut keeps the translated captions
        if tl and not caps:
            caps = ["--caption-lang", tl]
        r = subprocess.run([str(R / ".venv" / "Scripts" / "python.exe"), "scripts/cut.py", str(job), "--pick", str(pick), "--layout", layout, "--hook", d.get("hook", ""),
                            "--start", str(kit_mode[0] if kit_mode else d["start"]), "--end", str(kit_mode[1] if kit_mode else d["end"]), *caps, *(["--cam", cam] if cam else [])], cwd=R, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800,
                           env={**os.environ, "PYTHONUTF8": "1", "CLIP_DESK_HOME": str(R)}, creationflags=0x08000000)
        new = job / "edits" / f"clip_{pick}.mp4"
        if r.returncode != 0 or not new.exists():
            raise RuntimeError("The cut failed" + (" (no webcam found in this video?)" if layout == "facecam" else "") + ": " + (r.stderr or r.stdout or "")[-160:])
        nj = json.loads((job / "edits" / f"clip_{pick}.json").read_text(encoding="utf-8"))
        if nj.get("layout") and nj["layout"] != layout:  # cut.py fell back to another layout (no usable webcam): do not swap in a video the user did not ask for
            raise RuntimeError(f"This video has no usable webcam, so the '{layout}' crop is not possible (it would have been '{nj['layout']}').")
        for _ in range(10):  # the page may still be holding the old video for a moment
            try:
                shutil.copy2(new, REVIEW / (stem + ".mp4")); break
            except PermissionError:
                time.sleep(1)
        else:
            raise RuntimeError("Could not replace the video (is it playing in another window?)")
        for k in ("trim", "orig_seconds"):
            d.pop(k, None)
        if withcaps:
            d.pop("no_caps", None); d.pop("captions_off", None)
        if nocaps:
            d["no_caps"] = True; d.pop("captions_off", None)  # the source has its own captions: Clippy's are left off from now on
        if withcaps and nj.get("captions_off"):
            d["captions_off"] = nj["captions_off"]  # still off (unsure language): the clip keeps saying why
        d["layout"] = layout; d["seconds"] = round(float(nj.get("end", d["end"])) - float(nj.get("start", d["start"])), 1)
        cj.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        (REVIEW / (stem + ".orig")).unlink(missing_ok=True)
        review_unpost(stem)  # a re-cut is a new video: it can be posted again (delete the old online one first)
        REVIEW_STATUS.pop(stem, None)
    except Exception as e:
        say("error", "Re-cut failed, the clip is unchanged: " + str(e)[:220])
    finally:
        shutil.rmtree(R / "jobs" / ("recut-" + stem), ignore_errors=True)  # the temporary folder made from the kept raw piece


def review_rejoke(stem):
    """Ask the AI title writer for a different one-line joke for this clip (the same writer and the same data as a normal run: the clip's words + the source title) and
    put it in the title and the first description line. Returns the new line. Raises ValueError with a plain message."""
    cj = REVIEW / (stem + ".json")
    d = json.loads(cj.read_text(encoding="utf-8"))
    mf = REVIEW / (stem.replace("clip_", "meta_") + ".json")
    meta = json.loads(mf.read_text(encoding="utf-8")) if mf.exists() else {}
    cfg = read_cfg()
    if cfg.get("title_writer") not in ("claude", "api"):
        raise ValueError("A new joke needs the AI title writer: choose one in Settings (Claude or your own API key).")
    text = clip_words(d, stem)
    if not text:
        raise ValueError("The words of this clip are no longer on this PC, so no new joke can be written. Use Edit text instead.")
    ai = ai_title.write(cfg, text, d.get("source_channel") or "", d.get("source_title") or "", kind=(d.get("features") or {}).get("kind"))
    if not ai:
        raise ValueError("The AI title writer did not answer (key, sign-in or limit). Try again in a moment.")
    line = ai["tiktok_line"][:85].strip()
    et, ed, eg = split_meta(meta)
    rest = [x for x in ed.splitlines()]
    rest = rest[1:] if rest and not rest[0].startswith("🎮") else rest
    review_edit(stem, line, chr(10).join([line] + rest), eg, meta.get("tiktok_custom", ""))
    return line


def log_rating(stem, d, rating, removed=False, w=None):
    """One line in ratings.jsonl (local only): the clip's rating (+1 stood out good, -1 stood out bad, 0 meh) with the signals behind it. The log outlives the clip."""
    with open(R / "ratings.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"id": stem, "rating": rating, "ts": dt.datetime.now().isoformat(timespec="seconds"), "rank": d.get("rank"), "features": d.get("features"),
                             "seconds": d.get("seconds"), "creator": d.get("source_channel") or d.get("creator"), **({"reason": d["reason"]} if d.get("reason") else {}), **({"reasons": d["reasons"]} if d.get("reasons") else {}), **({"w": w} if w is not None else {}), **({"removed": True} if removed else {})}, ensure_ascii=False) + chr(10))


_LEARN = {"t": 0.0, "v": None}
_FIT = {"on": False, "again": False}


def learn_refit():
    """Learn from the ratings again, in the background (right after a 👍 / 👎 / removal), so the next run already uses it."""
    def go():
        while _FIT["again"]:
            _FIT["again"] = False
            try:  # its own process: inside the dashboard the fit made every click wait for seconds
                subprocess.run([BGPY, "scripts/learn.py", "fit"], cwd=R, creationflags=NOWIN, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600, env={**os.environ, "PYTHONUTF8": "1"})
                _LEARN["t"] = 0.0
            except Exception:
                pass
        _FIT["on"] = False
    _FIT["again"] = True
    if not _FIT["on"]:  # several quick clicks: one more fit after the running one, not one each
        _FIT["on"] = True
        threading.Thread(target=go, daemon=True).start()


def learn_info():
    """What Clippy learned (plain words), cached for 20 s: the dashboard asks every few seconds."""
    if _LEARN["v"] is None or time.time() - _LEARN["t"] > 20:
        try:
            import learn
            _LEARN["v"] = learn.summary()
        except Exception:
            _LEARN["v"] = None
        _LEARN["t"] = time.time()
    return _LEARN["v"]


def review_items():
    review_purge()
    out = []
    try:
        _days = float(read_cfg().get("keep_clips_days", 3))
    except Exception:
        _days = 0
    for f in (sorted(REVIEW.glob("*__clip_*.json"), reverse=True) if REVIEW.exists() else []):
        if f.name.endswith(".posted.json") or not f.with_suffix(".mp4").exists() or not STEM.match(f.stem):
            continue
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            mf = REVIEW / (f.stem.replace("clip_", "meta_") + ".json")
            meta = json.loads(mf.read_text(encoding="utf-8")) if mf.exists() else {}
            sf = REVIEW / (f.stem + ".posted.json")
            if (REVIEW_STATUS.get(f.stem) or {}).get("state") == "done" and not sf.exists():  # marked as not posted (or re-cut): the old "Posted." line must go
                REVIEW_STATUS.pop(f.stem, None)
            et, ed, eg = split_meta(meta)
            out.append({"id": f.stem, "title": meta.get("yt_title", ""), "desc": meta.get("yt_description", ""), "caption": meta.get("tiktok_caption", ""),
                        "edit_title": et, "edit_desc": ed, "edit_tags": " ".join(eg), "edit_tiktok": meta.get("tiktok_custom", ""), "edited": bool(meta.get("edited")),
                        "seconds": d.get("seconds"), "v": int(f.with_suffix(".mp4").stat().st_mtime), "layout": d.get("layout"), "captions_off": d.get("captions_off"), "expires": review_expiry(d, f.stem, _days), "keep": bool(d.get("keep")), "origin": d.get("origin"), "raw": (REVIEW / (stem + ".raw")).exists() if d.get("origin") == "live" else None, "creator": d.get("source_channel"), "source": d.get("source_title"), "source_url": d.get("source_url"), "source_id": d.get("source_id"), "rating": d.get("rating", 0), "reviewed": bool(d.get("reviewed") or d.get("rating") in (1, -1)), "reason": d.get("reason"), "reasons": d.get("reasons"), "scheduled": d.get("scheduled"), "sched_missed": d.get("schedule_missed"), "sched_failed": d.get("schedule_failed"), "trim": d.get("trim"), "orig_seconds": d.get("orig_seconds") or d.get("seconds"), "rank": d.get("rank"), "score": d.get("score"), "features": d.get("features"),
                        "posted": json.loads(sf.read_text(encoding="utf-8")) if sf.exists() else {}, "status": REVIEW_STATUS.get(f.stem)})
        except Exception:
            continue
    return out


def _ffbin(name):
    import shutil
    p = shutil.which(name)
    if not p:
        raise RuntimeError(f"{name} was not found")
    return p


def _duration(f):
    r = subprocess.run([_ffbin("ffprobe"), "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(f)], capture_output=True, text=True, creationflags=NOWIN, timeout=60)
    return float(r.stdout.strip())


def _replace(src, dst, tries=8):
    """os.replace that waits for a video the page may still be playing (Windows locks it for a moment)."""
    for _ in range(tries):
        try:
            os.replace(src, dst); return
        except PermissionError:
            time.sleep(0.5)
    raise RuntimeError("the video is in use: pause it and try again")


def review_trim(stem, start, end, fade=True):
    """Cut a finished clip to [start, end] seconds of its ORIGINAL (kept beside it as <stem>.orig, so a second trim or Reset starts from the full clip). The clip's captions are
    burned in, so they stay in sync. The result replaces <stem>.mp4: that is the file Post uploads (with the saved title / description / hashtags)."""
    mp4, orig, cj = REVIEW / (stem + ".mp4"), REVIEW / (stem + ".orig"), REVIEW / (stem + ".json")
    if not mp4.exists() or not cj.exists():
        raise ValueError("clip not found")
    if not orig.exists():
        import shutil
        shutil.copy2(mp4, orig)
    dur = _duration(orig)
    start, end = float(start), float(end)
    if not (0 <= start < end <= dur + 0.05) or end - start < 1.0:
        raise ValueError(f"choose a start and end inside the clip (it is {dur:.1f} s long, at least 1 s must remain)")
    end = min(end, dur); n = end - start
    tmp = REVIEW / (stem + ".trim.tmp")
    vf = ["-vf", f"fade=t=out:st={max(0.0, n - 0.3):.2f}:d=0.3", "-af", f"afade=t=out:st={max(0.0, n - 0.35):.2f}:d=0.35"] if fade and n > 2 else []
    cmd = [_ffbin("ffmpeg"), "-y", "-v", "error", "-ss", f"{start:.2f}", "-to", f"{end:.2f}", "-i", str(orig), *vf, "-c:v", "libx264", "-preset", "medium", "-crf", "18",
           "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-movflags", "+faststart", "-f", "mp4", str(tmp)]
    r = subprocess.run(cmd, capture_output=True, text=True, creationflags=NOWIN, timeout=300)
    if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size < 1000:
        tmp.unlink(missing_ok=True); raise RuntimeError("cutting failed: " + (r.stderr or "")[-150:])
    _replace(tmp, mp4)
    d = json.loads(cj.read_text(encoding="utf-8"))
    d.setdefault("orig_seconds", d.get("seconds"))
    d["seconds"] = round(n, 1); d["trim"] = {"start": round(start, 2), "end": round(end, 2), "fade": bool(fade)}
    cj.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"seconds": d["seconds"]}


def review_trim_reset(stem):
    mp4, orig, cj = REVIEW / (stem + ".mp4"), REVIEW / (stem + ".orig"), REVIEW / (stem + ".json")
    if not orig.exists():
        return
    _replace(orig, mp4)
    d = json.loads(cj.read_text(encoding="utf-8"))
    if d.get("orig_seconds") is not None:
        d["seconds"] = d["orig_seconds"]
    d.pop("trim", None); d.pop("orig_seconds", None)
    cj.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")


SCHED_GRACE = 15  # minutes: a schedule that is overdue by more than this (Clippy was closed / the PC asleep) is NOT posted by itself any more


def review_schedule(stem, at, mode):
    """Put a time on a clip in Ready to post: the scheduler below posts it then (with the chosen visibility)."""
    cj = REVIEW / (stem + ".json")
    if not cj.exists():
        raise ValueError("clip not found")
    when = dt.datetime.fromisoformat(str(at)[:16])
    if when <= dt.datetime.now() + dt.timedelta(minutes=1):
        raise ValueError("choose a time in the future")
    if mode not in ("private", "public"):
        raise ValueError("bad visibility")
    d = json.loads(cj.read_text(encoding="utf-8"))
    d["scheduled"] = {"at": when.isoformat(timespec="minutes"), "mode": mode}; d.pop("schedule_missed", None); d.pop("schedule_failed", None)
    cj.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    sync_task_soon()


def plan_slots(now, n, per_day, start, end, gap, taken):
    """n posting times from `now` on: each day from `start` to `end` (HH:MM), at least `gap` minutes apart, at most `per_day` posts a day counting the times already in
    `taken` (scheduled or posted). Never in the past. Looks 21 days ahead."""
    sh, sm = map(int, start.split(":")); eh, em = map(int, end.split(":"))
    out = []
    for k in range(21):
        day = (now + dt.timedelta(days=k)).date()
        t, close = dt.datetime.combine(day, dt.time(sh, sm)), dt.datetime.combine(day, dt.time(eh, em))
        mine = sorted(x for x in taken if x.date() == day)
        count = len(mine)
        while t <= close and len(out) < n and count < per_day:
            if t > now + dt.timedelta(minutes=2) and all(abs((t - x).total_seconds()) >= gap * 60 for x in mine + [o for o in out if o.date() == day]):
                out.append(t); count += 1
            t += dt.timedelta(minutes=15)
        if len(out) >= n:
            break
    return out


def review_autoschedule(mode, now=None, ids=None):
    """Give every waiting clip you liked (👍; not posted, not scheduled), best rank first (or exactly the clips in `ids` when given, liked or not), a time that respects the daily limit and the posting window from Settings. Returns how many."""
    if mode not in ("private", "public"):
        raise ValueError("bad visibility")
    now, c = now or dt.datetime.now(), read_cfg()
    taken, todo = [], []
    for f in REVIEW.glob("*__clip_*.json"):
        if f.name.endswith(".posted.json") or not f.with_suffix(".mp4").exists():
            continue
        d = json.loads(f.read_text(encoding="utf-8"))
        if (REVIEW_STATUS.get(f.stem) or {}).get("state") == "posting":
            continue
        pf = f.with_name(f.stem + ".posted.json")
        if pf.exists():
            taken.append(dt.datetime.fromtimestamp(pf.stat().st_mtime))
        elif d.get("scheduled"):
            taken.append(dt.datetime.fromisoformat(d["scheduled"]["at"]))
        elif (f.stem in ids) if ids is not None else d.get("rating") == 1:  # only the clips you liked (👍) are spread out (or the ones you selected); the rest stay for you to look at
            todo.append((-(float(d.get("rank") or 0)), f.stem))
    todo.sort()
    slots = plan_slots(now, len(todo), int(c.get("posts_per_day", 6)), c.get("window_start", "09:00"), c.get("window_end", "22:30"), int(c.get("min_gap_minutes", 120)), taken)
    for (_, stem), when in zip(todo, slots):
        review_schedule(stem, when.isoformat(), mode)
    return len(slots)


def review_unschedule(stem):
    cj = REVIEW / (stem + ".json")
    if cj.exists():
        d = json.loads(cj.read_text(encoding="utf-8")); d.pop("scheduled", None); d.pop("schedule_missed", None); d.pop("schedule_failed", None)
        cj.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        sync_task_soon()


def review_unpost(stem):
    """'Mark as not posted': the clip gets its Post button back (the video that is already online is NOT touched: if it is not deleted there, posting again uploads it twice)."""
    (REVIEW / (stem + ".posted.json")).unlink(missing_ok=True)
    REVIEW_STATUS.pop(stem, None)


def sched_tick(now=None, wait=False):
    """Post the clips whose scheduled time has come. A time that was missed by more than SCHED_GRACE minutes is dropped (and shown as missed), never posted late by surprise."""
    now = now or dt.datetime.now(); started = []
    for f in (sorted(REVIEW.glob("*__clip_*.json")) if REVIEW.exists() else []):
        if f.name.endswith(".posted.json") or not STEM.match(f.stem):
            continue
        try:
            d = json.loads(f.read_text(encoding="utf-8")); sc = d.get("scheduled")
            if not sc:
                continue
            at = dt.datetime.fromisoformat(sc["at"])
            if at > now:
                continue
            if (REVIEW_STATUS.get(f.stem) or {}).get("state") == "posting":
                continue
            d.pop("scheduled", None)
            if (now - at) > dt.timedelta(minutes=SCHED_GRACE):
                d["schedule_missed"] = sc["at"]
            else:
                d["scheduled_run"] = now.isoformat(timespec="seconds"); started.append((f.stem, sc.get("mode", "private")))
            f.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception:
            continue
    for stem, mode in started:
        if wait:
            sched_post(stem, mode)
        else:
            threading.Thread(target=sched_post, args=(stem, mode), daemon=True).start()
    return [x[0] for x in started]


def views_loop():
    """About once an hour: read the public view counts of clips that were posted 2+ days ago (scripts/views.py), then learn from them."""
    while True:
        time.sleep(120)
        try:
            import views
            if views.refresh():
                learn_refit()
        except Exception:
            pass
        time.sleep(3500)


NOTIFY_PS = ("$ErrorActionPreference='Stop';"
             "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null;"
             "$t=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
             "$n=$t.GetElementsByTagName('text');$n.Item(0).AppendChild($t.CreateTextNode($env:CLIPPY_NT)) | Out-Null;$n.Item(1).AppendChild($t.CreateTextNode($env:CLIPPY_NM)) | Out-Null;"
             "$t.DocumentElement.SetAttribute('activationType','protocol');$t.DocumentElement.SetAttribute('launch',$env:CLIPPY_URL);"  # a click opens the dashboard
             "$id='{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe';"
             "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($id).Show([Windows.UI.Notifications.ToastNotification]::new($t))")
_NOTIFIED = {"ts": None}


def notify(title, msg):
    """An optional Windows pop-up (Settings > Notifications, OFF by default). Stays on this PC: a hidden PowerShell shows a normal Windows toast, nothing is sent anywhere."""
    try:
        if not read_cfg().get("notify"):
            return
        subprocess.Popen(["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", NOTIFY_PS], creationflags=NOWIN,
                         env={**os.environ, "CLIPPY_NT": str(title)[:60], "CLIPPY_NM": str(msg)[:180], "CLIPPY_URL": f"http://127.0.0.1:{PORT}"}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def notify_tick():
    """A run ended (done or failed): one pop-up per run."""
    p = progress()
    if not p or p.get("ts") == _NOTIFIED["ts"]:
        return
    if p["pct"] >= 100 or p["pct"] < 0:
        _NOTIFIED["ts"] = p["ts"]
        notify("Clippy: run finished" if p["pct"] >= 100 else "Clippy: run stopped", p.get("msg", ""))


def sched_post(stem, mode):
    """A scheduled post (nobody is watching): post it, then tell the user how it went."""
    review_post(stem, mode)
    st = REVIEW_STATUS.get(stem) or {}
    if st.get("state") == "error":  # keep the failure on the clip itself (this may run without the dashboard, where the in-memory status would be lost)
        try:
            cj = REVIEW / (stem + ".json"); d = json.loads(cj.read_text(encoding="utf-8"))
            d["schedule_failed"] = {"at": dt.datetime.now().isoformat(timespec="minutes"), "msg": str(st.get("msg", ""))[:300]}
            cj.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception:
            pass
    notify("Clippy: scheduled post " + ("failed" if st.get("state") == "error" else "done"), st.get("msg", ""))


TASK_NAME = "ClippyScheduled"
_SYNC = {"last": "?", "pending": False}


def next_scheduled():
    """The earliest time of a scheduled clip in Ready to post, or None."""
    best = None
    for f in (REVIEW.glob("*__clip_*.json") if REVIEW.exists() else []):
        if f.name.endswith(".posted.json"):
            continue
        try:
            sc = json.loads(f.read_text(encoding="utf-8")).get("scheduled")
            if sc:
                at = dt.datetime.fromisoformat(sc["at"])
                best = at if best is None or at < best else best
        except Exception:
            pass
    return best


def sync_task():
    """Posts must go out with Clippy closed: ONE Windows scheduled task (this user, no admin) is set to the earliest scheduled time and starts `dashboard.py --sched-once`,
    which posts what is due and exits. No scheduled clip = no task at all (nothing runs)."""
    try:
        if os.name != "nt" or REVIEW.parent != pathlib.Path(__file__).resolve().parent:  # (tests use another folder)
            return
        at = next_scheduled()
        key = at.isoformat() if at else ""
        if key == _SYNC["last"]:
            return
        env = {**os.environ}
        if at:
            py = pathlib.Path(sys.executable); pw = py.with_name("pythonw.exe")
            env.update(C_PY=str(pw if pw.exists() else py), C_ARG=f'"{pathlib.Path(__file__).resolve()}" --sched-once', C_DIR=str(R),
                       C_AT=max(at, dt.datetime.now() + dt.timedelta(minutes=1)).isoformat(timespec="seconds"))
            ps = ("$a=New-ScheduledTaskAction -Execute $env:C_PY -Argument $env:C_ARG -WorkingDirectory $env:C_DIR;"
                  "$t=New-ScheduledTaskTrigger -Once -At ([datetime]$env:C_AT);"
                  "$s=New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 3);"
                  f"Register-ScheduledTask -TaskName {TASK_NAME} -Action $a -Trigger $t -Settings $s -Force | Out-Null")
        else:
            ps = f"Unregister-ScheduledTask -TaskName {TASK_NAME} -Confirm:$false -ErrorAction SilentlyContinue"
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps], creationflags=NOWIN, env=env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
        if r.returncode == 0:
            _SYNC["last"] = key
    except Exception:
        pass


def sync_task_soon():
    """After a schedule changed: update the Windows task once (many changes at once = one update)."""
    if _SYNC["pending"]:
        return
    _SYNC["pending"] = True
    def go():
        time.sleep(2); _SYNC["pending"] = False; sync_task()
    threading.Thread(target=go, daemon=True).start()


def sched_once():
    """Started by the Windows task while the dashboard is closed: post what is due, then set the task for the next scheduled time. If the dashboard is open it posts by itself."""
    import socket
    try:
        socket.create_connection(("127.0.0.1", PORT), 1).close()
        return
    except OSError:
        pass
    sched_tick(wait=True)
    _SYNC["last"] = "?"; sync_task()


_CLEAN = {"t": 0.0}


def clean_tick():
    """Every 30 minutes while the dashboard runs: free the disk (source videos, old clips, job folders nobody needs). Skipped while an upload runs; cleanup.py itself never touches a job that was used recently."""
    if time.time() - _CLEAN["t"] < 1800 or lock_busy() or running():  # (never while a run is going: it keeps downloaded videos of moments it has not cut yet)
        return
    _CLEAN["t"] = time.time()
    cleanup.run()


def sched_loop():
    while True:
        time.sleep(30)
        try:
            sched_tick()
            sync_task()
            notify_tick()
            review_expire()
            clean_tick()
        except Exception:
            pass


def review_post(stem, mode="private", only=None, again=False):
    """Post one review clip (in a thread): only to the platforms that are switched on and not done yet (again=True: a deliberate repost, also to the ones that are done). One upload at a time (same lock file as autorun / live)."""
    st = REVIEW_STATUS[stem] = {"state": "posting", "msg": "Waiting for the upload slot...", "only": only}  # `only`: which button started it (the card marks just that one "Posting...")
    lock = R / "post.lock"
    try:
        end = time.time() + 1800
        while True:
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY); os.write(fd, str(os.getpid()).encode()); os.close(fd); break
            except FileExistsError:
                if common.lock_is_stale(lock):
                    lock.unlink(missing_ok=True)
                elif time.time() > end:
                    raise TimeoutError("another upload is still running")
                time.sleep(3)
        try:
            c, side = read_cfg(), REVIEW / (stem + ".posted.json")
            done = json.loads(side.read_text(encoding="utf-8")) if side.exists() else {}
            want = [p for p, k in (("youtube", "post_youtube"), ("tiktok", "post_tiktok")) if c.get(k, True) and (again or not done.get(p)) and (only is None or p == only)]
            if not want:
                st.update(state="done", msg="Already posted to the selected platforms."); return
            st["msg"] = "Uploading to " + " and ".join(w.capitalize() for w in want) + "..."
            r = subprocess.run([BGPY, "scripts/post_clip.py", str(REVIEW / (stem + ".mp4")), "--mode", mode] + (["--only", want[0]] if len(want) == 1 else []),
                               cwd=R, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=3000, creationflags=NOWIN)
            try:
                res = json.loads(r.stdout.strip().splitlines()[-1])
            except Exception:
                res = {"error": ((r.stdout or "") + (r.stderr or ""))[-200:] or "no answer from the post step"}
            for k in ("youtube", "tiktok"):
                if res.get(k):
                    done[k] = res[k]
            side.write_text(json.dumps(done), encoding="utf-8")
            ok_now = [k.capitalize() for k in ("youtube", "tiktok") if res.get(k)]  # what DID go out this time (the other platform may have failed)
            st.update(state="error" if res.get("error") else "done",
                      msg=(("Posted to " + " and ".join(ok_now) + ". " if ok_now else "") + friendly(res.get("error"))) if res.get("error") else ("Posted to " + " and ".join(ok_now) + ". " + res["note"] + ". Press Post again after that for YouTube." if res.get("note") and ok_now else "Posted."), detail=(res.get("error") or "")[:300])
            if "YOUTUBE_DAILY_LIMIT" in str(res.get("error")):
                _HEALTH["t"] = 0.0  # show the limit in the health card at once
        finally:
            lock.unlink(missing_ok=True)
    except Exception as e:
        st.update(state="error", msg=str(e)[:300])


class H(http.server.BaseHTTPRequestHandler):
    def send(self, code, body, ctype="application/json"):
        b = body.encode("utf-8")
        self.send_response(code); self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def serve_review(self, stem, orig=False):
        f = REVIEW / (stem + ".orig") if orig and (REVIEW / (stem + ".orig")).exists() else REVIEW / (stem + ".mp4")  # the untrimmed original for the trim preview (the clip itself when it was never trimmed)
        if not f.exists():
            return self.send(404, "no", "text/plain")
        size = f.stat().st_size; a, b, code = 0, size - 1, 200
        rng = self.headers.get("Range") or ""
        if rng.startswith("bytes="):
            x, _, y = rng[6:].partition("-")
            try:
                a = int(x or 0); b = min(int(y), size - 1) if y else size - 1; code = 206
            except ValueError:
                a, b, code = 0, size - 1, 200
        self.send_response(code); self.send_header("Content-Type", "video/mp4"); self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(b - a + 1))
        if code == 206:
            self.send_header("Content-Range", f"bytes {a}-{b}/{size}")
        self.end_headers()
        try:
            with open(f, "rb") as fh:
                fh.seek(a); left = b - a + 1
                while left > 0:
                    chunk = fh.read(min(262144, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk); left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if self.path == "/api/backup" and self.headers.get("Host", "").split(":")[0] in ("127.0.0.1", "localhost"):
            b = json.dumps(backup_bundle(), ensure_ascii=False, indent=1).encode("utf-8")
            self.send_response(200); self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="clippy-backup-{dt.date.today().isoformat()}.json"')
            self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b); return
        mc = re.match(r"^/api/capstyle/([a-z]+)\.png$", self.path.split("?")[0])
        if mc and self.headers.get("Host", "").split(":")[0] in ("127.0.0.1", "localhost"):
            try:
                pb = caption_preview(mc.group(1))
            except Exception:
                pb = None
            if not pb:
                return self.send(404, "no preview", "text/plain")
            self.send_response(200); self.send_header("Content-Type", "image/png"); self.send_header("Content-Length", str(len(pb))); self.end_headers(); self.wfile.write(pb); return
        mf = re.match(r"^/api/review/frame/(\d+__clip_[A-Za-z0-9_-]+)\.jpg$", self.path.split("?")[0])
        if mf and self.headers.get("Host", "").split(":")[0] in ("127.0.0.1", "localhost"):  # a still of the clip's source, to mark the webcam by hand
            jb = review_frame(mf.group(1))
            if not jb:
                return self.send(404, "no source footage kept for this clip", "text/plain")
            self.send_response(200); self.send_header("Content-Type", "image/jpeg"); self.send_header("Content-Length", str(len(jb))); self.end_headers(); self.wfile.write(jb); return
        m = re.match(r"^/review/(\d+__clip_[A-Za-z0-9_-]+)\.(mp4|orig)$", self.path.split("?")[0])
        if m and self.headers.get("Host", "").split(":")[0] in ("127.0.0.1", "localhost"):
            return self.serve_review(m.group(1), m.group(2) == "orig")
        if self.path == "/api/state":
            c, posts = read_cfg(), read_posts()
            today = dt.date.today().isoformat()
            ok, why, mode = tick.decide(c, sched_posts(c), dt.datetime.now(), PAUSE.exists(), gap=bool(c.get("auto_post")))
            log = log_text()
            return self.send(200, json.dumps({"config": c, "paused": PAUSE.exists(), "checks": checks(),
                                              "today": [p for p in posts if p.get("date") == today and not p.get("deleted")], "log": log,
                                              "progress": progress(), "signin": signin_state(), "browser": getattr(__import__("upload"), "BROWSER_NAME", None), "live_run": live_run_active(), "whisper": whisper_info(), "gpu": gpu_info(), "fix": {"what": FIX["what"], "state": FIX["state"], "msg": FIX["msg"]}, "jobs_mb": cleanup.jobs_mb(), "all_languages": textutil.LANGS, "perf": perf(), "ai_keys": {p["id"]: secretstore.exists(f"key_{p['id']}") for p in c.get("ai_profiles", [])}, "blocked": blocked_msg(c), "live": live_status(),
                                              "review": review_items(), "run_stale": run_stale(), "autostart": autostart_state(), "health": health_info(), "run_timing": run_timing(), "run_suspended": run_suspended(),
                                              "update": update_info(), "learn": learn_info(), "boot": BOOT, "restart_needed": restart_wanted(), "html": int((R / "dashboard.html").stat().st_mtime),
                                              "runlog": log_text(8000, 8000),  # the Current run log: the live watcher's log while live watching is on, else the last run's
                                              "why": "Next run is due now" if ok else "Waiting: " + why,
                                              "mode": tick.decide({**c, "posts_per_day": 99, "window_start": "00:00", "window_end": "23:59", "min_gap_minutes": 0}, [], dt.datetime.now())[2]}))
        self.send(200, (R / "dashboard.html").read_text(encoding="utf-8"), "text/html")

    def do_POST(self):
        if self.headers.get("Host", "").split(":")[0] not in ("127.0.0.1", "localhost"):  # DNS-rebinding guard
            return self.send(403, "bad host", "text/plain")
        org = self.headers.get("Origin")  # cross-site request guard: a web page you happen to have open must not be able to POST to this local dashboard
        if org and org not in (f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"):
            return self.send(403, "bad origin", "text/plain")
        n = int(self.headers.get("Content-Length", 0))
        if self.path == "/api/pause":  # a real pause: freezes the running run (Resume unfreezes it); also holds back new runs
            if PAUSE.exists():
                resume_run()
            else:
                try:
                    pause_run()
                except RuntimeError as e:
                    return self.send(409, str(e), "text/plain")
        elif self.path in ("/api/update/check", "/api/update/apply", "/api/update/rollback"):
            if not self.path.endswith("check") and run_alive():
                return self.send(409, "A run or post is in progress: update when it has finished", "text/plain")
            update_run(self.path.rsplit("/", 1)[1], wait=True)
        elif self.path == "/api/clearlog":
            (R / "autorun.log").write_text("", encoding="utf-8")
            if LOG.exists():
                (R / "run_log_mark.txt").write_text(str(LOG.stat().st_size))
            if (R / "live_watch.log").exists():
                (R / "live_log_mark.txt").write_text(str((R / "live_watch.log").stat().st_size))  # not emptied: the live watcher is still writing to it
        elif self.path == "/api/custom":
            if PAUSE.exists():
                return self.send(409, "Paused: press Resume first", "text/plain")
            if running():
                return self.send(409, "A run is in progress: wait until it finishes (or press Stop now)", "text/plain")
            try:
                b = json.loads(self.rfile.read(n))
                run_custom(b.get("url", ""), b.get("clips", 1), b.get("start"), b.get("length"), bool(b.get("relaxed")))
            except (ValueError, TypeError) as e:
                return self.send(400, str(e), "text/plain")
        elif self.path == "/api/learn/reset":  # start fresh: the learned model goes, the ratings log is set aside (renamed)
            import learn
            learn.reset(); _LEARN["v"] = None
        elif self.path == "/api/source":  # where clips come from, saved right away: which = run (manual runs) | auto (Autopilot); source = video | live
            try:
                b = json.loads(self.rfile.read(n)); assert b["which"] in ("run", "auto") and b["source"] in ("video", "live")
                c = read_cfg(); c[b["which"] + "_source"] = b["source"]; save_cfg(c)
            except Exception:
                return self.send(400, "bad source", "text/plain")
        elif self.path == "/api/clips":  # "how many clips should this run make" (manual runs), saved right away
            try:
                n = int(json.loads(self.rfile.read(n))["n"]); c = read_cfg(); c["clips_per_run"] = max(1, min(10, n)); save_cfg(c)
            except Exception:
                return self.send(400, "bad number", "text/plain")
        elif self.path == "/api/streams":  # "how many live streams to watch at once" (shown on the first page when Live streams is chosen), saved right away
            try:
                n = int(json.loads(self.rfile.read(n))["n"]); c = read_cfg(); c["live_max_streams"] = max(1, min(5, n)); save_cfg(c)
            except Exception:
                return self.send(400, "bad number", "text/plain")
        elif self.path == "/api/autopost":  # Auto-Post on/off right away (ON: finished clips are posted by Clippy; OFF: they wait in Ready to post)
            c = read_cfg(); c["auto_post"] = not c.get("auto_post", False); save_cfg(c)
        elif self.path == "/api/autopilot":
            c = read_cfg(); c["autopilot"] = not c.get("autopilot", False)
            if c["autopilot"] and blocked_msg(c):
                return self.send(409, blocked_msg(c), "text/plain")
            if c["autopilot"]:
                PAUSE.unlink(missing_ok=True)
                if (progress() or {}).get("pct", 0) < 0:
                    set_prog(0, "Autopilot on")
            save_cfg(c)
        elif self.path == "/api/run":
            if PAUSE.exists():
                return self.send(409, "Paused: press Pause / resume first", "text/plain")
            if read_cfg().get("run_source") == "live":  # a manual run on live streams (only the "Manual runs" choice decides: Videos / VODs or Live streams): the schedule (window, daily limit, gap) does not apply to it
                if live_run_active():
                    return self.send(409, "A live run is already going. Press Stop now to end it first.", "text/plain")
                start_live("manual", int(read_cfg().get("clips_per_run", 1) or 1)); set_prog(1, "Live: watching streams for chat spikes")
                return self.send(200, "{}")
            if live_run_active():
                return self.send(409, "A live run is going. Press Stop now first.", "text/plain")
            if blocked_msg(read_cfg()):
                return self.send(409, blocked_msg(read_cfg()), "text/plain")
            if running():  # two runs at once would work on the same videos and files
                return self.send(409, "A run is already going. Wait until it has finished, or press Stop now first.", "text/plain")
            run_now(True, int(read_cfg().get("clips_per_run", 1) or 1), manual=True)  # the manual button: run now even outside the schedule, with the "clips this run" number
        elif self.path in ("/api/signin", "/api/signcheck"):
            err = start_signin() if self.path == "/api/signin" else start_check()
            if err:
                return self.send(409, err, "text/plain")
        elif self.path == "/api/titlekey":  # write-only: the key is stored locally, never sent back to the page
            k = json.loads(self.rfile.read(n)).get("key", "").strip()
            secretstore.save("title_api_key", k) if k else secretstore.delete("title_api_key")
        elif self.path == "/api/stats":
            if _busy["what"] or running():
                return self.send(409, "Busy: wait for the current run or sign-in check to finish", "text/plain")
            def w():
                try:
                    subprocess.run([BGPY, "scripts/stats.py"], cwd=R, creationflags=NOWIN, timeout=900)
                finally:
                    _busy["what"] = None
            _busy["what"] = "stats"; threading.Thread(target=w, daemon=True).start()
        elif self.path == "/api/aikey":  # write-only, per profile
            j = json.loads(self.rfile.read(n)); pid = str(j.get("id", "")); k = str(j.get("key", "")).strip()
            if not re.match(r"^[a-z0-9_-]{1,24}$", pid):
                return self.send(400, "bad profile", "text/plain")
            secretstore.save(f"key_{pid}", k) if k else secretstore.delete(f"key_{pid}")  # encrypted for this Windows user only
        elif self.path in ("/api/models", "/api/aitest"):
            j = json.loads(self.rfile.read(n)); pid = str(j.get("id", "")); url = str(j.get("url", "")).strip().rstrip("/")
            if not re.match(r"^[a-z0-9_-]{1,24}$", pid):
                return self.send(400, "bad profile", "text/plain")
            key = secretstore.load(f"key_{pid}")
            th = (urlparse(url).hostname or "").lower()  # the address typed in Settings is not saved yet, so the network guard does not know it: allow just this host for this one request
            if re.match(r"^[a-z0-9.-]+$", th) and self.headers.get("Host", "").split(":")[0] in ("127.0.0.1", "localhost"):
                os.environ["CLIPPY_TEST_HOST"] = th
            try:
                if self.path == "/api/models":
                    return self.send(200, json.dumps({"models": ai_title.list_models(url, key)}))
                t0 = time.time(); ans = ai_title.complete(url, str(j.get("model", "")).strip(), key, "Reply with the single word OK.", max_tokens=300, temperature=0, timeout=90)
                return self.send(200, json.dumps({"ok": True, "text": ans.strip()[:60], "ms": int((time.time() - t0) * 1000)}))
            except Exception as e:
                msg = re.sub(r"(key|token)=[^&\s]+", r"\1=***", str(e))[:240]
                return self.send(200, json.dumps({"ok": False, "error": msg}))
            finally:
                os.environ.pop("CLIPPY_TEST_HOST", None)
        elif self.path == "/api/fix":  # the Health card's repair buttons: install what is missing (winget / pip), only after the user confirmed in the page
            if self.headers.get("Host", "").split(":")[0] not in ("127.0.0.1", "localhost"):
                return self.send(400, "refused", "text/plain")
            try:
                start_fix(str(json.loads(self.rfile.read(n)).get("what", "")))
            except (ValueError, RuntimeError) as e:
                return self.send(409, str(e), "text/plain")
            _HEALTH["t"] = 0
        elif self.path in ("/api/gpu/install", "/api/gpu/remove"):  # Settings > Faster speech recognition: only ever started by a button the user pressed (after a confirmation in the page)
            try:
                what = str(json.loads(self.rfile.read(n)).get("what", ""))
            except ValueError:
                what = ""
            if what not in ("nvidia", "vulkan"):
                return self.send(400, "unknown", "text/plain")
            t_ = _GPU.get("thread")
            if t_ and t_.is_alive():
                return self.send(409, "An install is already running", "text/plain")
            if self.path.endswith("remove"):
                if what == "vulkan":
                    gpu_speech.remove_vulkan()
                    c_ = read_cfg(); c_["use_vulkan"] = False; save_cfg(c_)
            else:
                size_ = "small" if textutil.allowed_languages(read_cfg()) == ["en"] else "medium"
                fn = gpu_speech.install_nvidia if what == "nvidia" else (lambda: gpu_speech.install_vulkan((size_,)))
                _GPU["thread"] = threading.Thread(target=fn, daemon=True); _GPU["thread"].start()
        elif self.path == "/api/diagnostics":  # "Copy diagnostics" on the Health card: a scrubbed block of text for a bug report (nothing is sent anywhere)
            if self.headers.get("Host", "").split(":")[0] not in ("127.0.0.1", "localhost"):
                return self.send(400, "refused", "text/plain")
            return self.send(200, json.dumps({"text": diagnostics_text()}))
        elif self.path == "/api/cleanup":
            if running():
                return self.send(409, "A run is in progress: wait until it finishes", "text/plain")
            n, mb = cleanup.run()
            left = cleanup.jobs_mb()
            if n:
                msg = f"Cleaned up: {n} file(s) deleted, {mb} MB freed. {left} MB are left on disk."
            elif not read_cfg().get("cleanup_sources", True):
                msg = "Nothing was deleted: the switch \"Delete source videos once their clips are cut\" is OFF."
            else:
                msg = f"Nothing to delete right now. The {left} MB on disk belong to clips made in the last 30 minutes, clips you still keep (the days above) or a run that is working."
            return self.send(200, json.dumps({"msg": msg}))
        elif self.path == "/api/stop":
            stop_runs()
        elif self.path == "/api/finish":  # "Finish now": the run cuts the clips it has found and ends (Stop now throws all of that away)
            if not running():
                return self.send(409, "No run is going right now", "text/plain")
            (R / "finish_now.flag").write_text("1", encoding="utf-8")
            set_prog(max(1, (progress() or {}).get("pct", 1)), "Finishing: Clippy cuts what it has found so far, then the run ends")
        elif self.path == "/api/restart":  # hard restart of the dashboard (the new code is loaded); refused while an upload is running
            if any((x or {}).get("state") == "posting" for x in REVIEW_STATUS.values()):  # only a clip being posted FROM THIS PAGE lives inside the dashboard and would be cut off; runs, the live watcher and background jobs (stats...) are their own programs and keep going
                return self.send(409, "An upload is running: Clippy restarts when it has finished", "text/plain")
            try:
                au = bool(json.loads(self.rfile.read(n) or b"{}").get("after_update"))  # the page restarts right after installing an update: then a version that does not start is rolled back
            except Exception:
                au = False
            self.send(200, "{}")
            threading.Thread(target=restart_self, args=(au,), daemon=True).start()
            return
        elif self.path == "/api/restore":
            if self.headers.get("Host", "").split(":")[0] not in ("127.0.0.1", "localhost") or n > 25_000_000:
                return self.send(400, "refused", "text/plain")
            try:
                restore_bundle(json.loads(self.rfile.read(n)))
            except (ValueError, KeyError, TypeError, AssertionError) as e:
                return self.send(400, str(e) or "This backup could not be restored.", "text/plain")
        elif self.path == "/api/live/swap":  # the user pressed Change on a watched streamer: tell the live watcher (it reads this file; nothing else ever writes it)
            try:
                if self.headers.get("Host", "").split(":")[0] not in ("127.0.0.1", "localhost"):
                    return self.send(400, "refused", "text/plain")
                b = json.loads(self.rfile.read(n)); url = str(b["url"]); to = str(b.get("to") or "").strip()[:200]
                assert re.match(r"^https://\S+$", url)
                if live_status() is None:
                    return self.send(409, "Live watching is not running", "text/plain")
                f = R / "live_cmd.json"
                cmds = json.loads(f.read_text(encoding="utf-8")) if f.exists() else []
                (f.with_suffix(".tmp")).write_text(json.dumps((cmds if isinstance(cmds, list) else []) + [{"url": url, "to": to}]), encoding="utf-8")
                os.replace(f.with_suffix(".tmp"), f)
            except Exception:
                return self.send(400, "bad request", "text/plain")
        elif self.path == "/api/autostart":  # start Clippy with Windows (only while Autopilot is on)
            try:
                on = bool(json.loads(self.rfile.read(n)).get("on"))
                if on and not read_cfg().get("autopilot"):
                    return self.send(400, "Turn Autopilot on first: Start with Windows only works while Autopilot is on.", "text/plain")
                autostart_set(on)
            except Exception as e:
                return self.send(400, "Could not change the Windows startup entry: " + str(e)[:120], "text/plain")
        elif self.path == "/api/quit":
            self.send(200, "{}"); threading.Thread(target=self.server.shutdown).start(); return
        elif self.path == "/api/review/edit":
            try:
                body = json.loads(self.rfile.read(n)); stem = body["id"]; assert STEM.match(stem) and (REVIEW / (stem + ".mp4")).exists()
            except Exception:
                return self.send(400, "bad id", "text/plain")
            if (REVIEW_STATUS.get(stem) or {}).get("state") == "posting":
                return self.send(409, "This clip is being posted right now: wait until it is done", "text/plain")
            try:
                review_edit(stem, body.get("title", ""), body.get("description", ""), str(body.get("hashtags", "")).split(), body.get("tiktok", ""))
            except ValueError as e:
                return self.send(400, str(e), "text/plain")
        elif self.path == "/api/review/recut":
            try:
                body = json.loads(self.rfile.read(n)); stem = body["id"]; layout = body["layout"]; nocaps = bool(body.get("nocaps")); assert STEM.match(stem) and layout in LAYOUTS and (REVIEW / (stem + ".mp4")).exists()
            except Exception:
                return self.send(400, "bad values", "text/plain")
            if (REVIEW_STATUS.get(stem) or {}).get("state") == "posting" or lock_busy():
                return self.send(409, "Busy: wait until the current post or re-cut has finished", "text/plain")
            try:
                dd = json.loads((REVIEW / (stem + ".json")).read_text(encoding="utf-8"))
                if dd.get("origin") == "live" and not (REVIEW / (stem + ".raw")).exists():  # no raw footage kept (older clip): the stream is gone, downloading it again would record the live stream instead
                    return self.send(409, "This live clip cannot be cut again: its raw footage was not kept (only clips made from now on keep it).", "text/plain")
            except Exception:
                pass
            cam = None
            if body.get("cam"):  # the webcam marked by hand on the page: x:y:w:h as fractions of the frame
                try:
                    cv_ = [float(t) for t in str(body["cam"]).split(":")]
                    assert len(cv_) == 4 and 0 <= cv_[0] < 1 and 0 <= cv_[1] < 1 and 0.03 <= cv_[2] <= 1 and 0.03 <= cv_[3] <= 1 and cv_[0] + cv_[2] <= 1.001 and cv_[1] + cv_[3] <= 1.001
                    cam = ":".join(f"{t:.4f}" for t in cv_)
                except Exception:
                    return self.send(400, "bad webcam area", "text/plain")
            REVIEW_STATUS[stem] = {"state": "posting", "msg": "Re-cutting this clip..."}
            threading.Thread(target=review_recut, args=(stem, layout, nocaps, cam, bool(body.get("caps"))), daemon=True).start()
        elif self.path == "/api/review/rejoke":
            try:
                stem = json.loads(self.rfile.read(n))["id"]; assert STEM.match(stem) and (REVIEW / (stem + ".mp4")).exists()
            except Exception:
                return self.send(400, "bad id", "text/plain")
            if (REVIEW_STATUS.get(stem) or {}).get("state") == "posting":
                return self.send(409, "This clip is being posted right now", "text/plain")
            try:
                return self.send(200, json.dumps({"line": review_rejoke(stem)}))
            except ValueError as e:
                return self.send(400, str(e), "text/plain")
        elif self.path == "/api/review/autoschedule":
            try:
                body = json.loads(self.rfile.read(n)); ids = body.get("ids"); assert ids is None or (isinstance(ids, list) and all(STEM.match(str(x)) for x in ids) and len(ids) <= 200)
                k = review_autoschedule(body.get("mode", "private"), ids=set(ids) if ids is not None else None)
            except (ValueError, KeyError, TypeError, AssertionError) as e:
                return self.send(400, str(e) or "bad values", "text/plain")
            return self.send(200, json.dumps({"scheduled": k}))
        elif self.path in ("/api/review/schedule", "/api/review/schedule/cancel", "/api/review/unpost"):
            try:
                body = json.loads(self.rfile.read(n)); stem = body["id"]; assert STEM.match(stem)
            except Exception:
                return self.send(400, "bad id", "text/plain")
            if (REVIEW_STATUS.get(stem) or {}).get("state") == "posting":
                return self.send(409, "This clip is being posted right now", "text/plain")
            try:
                if self.path.endswith("cancel"):
                    review_unschedule(stem)
                elif self.path.endswith("unpost"):
                    review_unpost(stem)
                else:
                    review_schedule(stem, body["at"], body.get("mode", "private"))
            except (ValueError, KeyError, TypeError) as e:
                return self.send(400, str(e) or "bad values", "text/plain")
        elif self.path in ("/api/review/trim", "/api/review/trim/reset"):  # cut a few seconds off a finished clip (or go back to the full clip)
            try:
                body = json.loads(self.rfile.read(n)); stem = body["id"]; assert STEM.match(stem)
            except Exception:
                return self.send(400, "bad id", "text/plain")
            if (REVIEW_STATUS.get(stem) or {}).get("state") == "posting":
                return self.send(409, "This clip is being posted right now: wait until it is done", "text/plain")
            try:
                if self.path.endswith("reset"):
                    review_trim_reset(stem)
                else:
                    review_trim(stem, body["start"], body["end"], bool(body.get("fade", True)))
            except (ValueError, KeyError, TypeError) as e:
                return self.send(400, str(e) or "bad values", "text/plain")
            except Exception as e:
                return self.send(500, str(e)[:200], "text/plain")
        elif self.path == "/api/review/rate":  # thumbs up / down on a clip: kept with the signals behind it (ratings.jsonl, local only) to learn what works
            try:
                body = json.loads(self.rfile.read(n)); stem = body["id"]; assert STEM.match(stem) and body["rating"] in (-1, 0, 1)
                cf = REVIEW / (stem + ".json"); d = json.loads(cf.read_text(encoding="utf-8")); d["rating"] = body["rating"]
                d["reviewed"] = bool(body["rating"] in (1, -1) or body.get("neutral"))  # 👍 / 😐 / 👎 = "I looked at it": it no longer counts as waiting for you
                d.pop("reason", None)
                d.pop("reasons", None)
                if body["rating"] == -1:
                    rs = body.get("reasons") if isinstance(body.get("reasons"), list) else ([body["reason"]] if body.get("reason") else [])
                    rs = [str(x).strip()[:40] for x in rs if isinstance(x, (str,)) and str(x).strip() in WHY][:8]  # only the reasons the list offers (the short list, plus the older ones that clips may still carry)
                    if rs:
                        d["reasons"] = rs; d["reason"] = next((x for x in rs if x in WHY), rs[0])
                cf.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
                log_rating(stem, d, body["rating"]); learn_refit()
            except Exception:
                return self.send(400, "bad rating", "text/plain")
        elif self.path == "/api/review/keep":  # stop (or allow again) the automatic removal of one clip or a group
            try:
                body = json.loads(self.rfile.read(n)); ids = body["ids"]; keep = bool(body["keep"]); assert isinstance(ids, list) and len(ids) <= 500 and all(STEM.match(i) for i in ids)
                for i in ids:
                    cf = REVIEW / (i + ".json")
                    if cf.exists():
                        d = json.loads(cf.read_text(encoding="utf-8")); d["keep"] = keep if keep else None
                        if not keep:
                            d.pop("keep", None)
                        cf.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
            except Exception:
                return self.send(400, "bad values", "text/plain")
        elif self.path in ("/api/review/post", "/api/review/remove"):
            try:
                body = json.loads(self.rfile.read(n)); stem = body["id"]; assert STEM.match(stem)
                vis = body.get("mode", "private"); assert vis in ("private", "public")
            except Exception:
                return self.send(400, "bad id", "text/plain")
            if (REVIEW_STATUS.get(stem) or {}).get("state") == "posting":
                return self.send(409, "This clip is being posted right now", "text/plain")
            if self.path == "/api/review/post":
                if not (REVIEW / (stem + ".mp4")).exists():
                    return self.send(404, "clip not found", "text/plain")
                only = body.get("only") if body.get("only") in ("youtube", "tiktok") else None  # the "Post on TikTok" / "Post on YouTube" buttons post to one platform
                threading.Thread(target=review_post, args=(stem, vis, only, bool(body.get("again"))), daemon=True).start()
            else:
                review_remove(stem)
        elif self.path == "/api/review/remove_all":  # every clip in Ready to post (not the one being posted right now); cannot be undone
            for f in list(REVIEW.glob("*__clip_*.json")):
                if not f.name.endswith(".posted.json") and STEM.match(f.stem) and (REVIEW_STATUS.get(f.stem) or {}).get("state") != "posting":
                    review_remove(f.stem)
        elif self.path == "/api/config":
            try:
                body = json.loads(self.rfile.read(n))
                if body.get("_rev") and body["_rev"] != cfg_rev():  # this page was loaded before the settings file changed (a run, another tab, a hand edit): saving it would put the old values back
                    return self.send(409, "The settings changed since this page was loaded (another tab, a run or an edit). Reload the page (F5) and make your change again, so nothing is overwritten.", "text/plain")
                c = clean(body, read_cfg())
                if blocked_msg(c) and c.get("autopilot"):
                    c["autopilot"] = False  # saving an empty list with trending off switches the bot off
                save_cfg(c)
            except Exception as e:
                return self.send(400, f"invalid: {e}", "text/plain")
        else:
            return self.send(404, "no", "text/plain")
        self.send(200, "{}")

    def log_message(self, *a): pass


def update_run(what, wait=False):
    """Runs scripts/update_clippy.py (check | apply) hidden; it only talks to GitHub and only replaces program files."""
    try:
        subprocess.run([BGPY, "scripts/update_clippy.py", what], cwd=R, creationflags=NOWIN, timeout=180 if wait else 300)
    except Exception:
        pass


def update_info():
    try:
        st = json.loads((R / "update_state.json").read_text(encoding="utf-8"))
    except Exception:
        st = {}
    st["off"] = (R / ".no_update").exists(); st["auto"] = bool(read_cfg().get("auto_update", True))
    try:
        st["can_rollback"] = any(p.is_dir() and not p.name.endswith(".used") and (p / "_prev.json").exists() for p in (R / "update_backup").iterdir())
    except OSError:
        st["can_rollback"] = False
    return st


def update_loop():
    """Every 6 hours (and shortly after start): look for a newer Clippy; with 'Update automatically' on, install it while nothing is running."""
    time.sleep(120)
    while True:
        try:
            if (R / ".no_update").exists():
                time.sleep(6 * 3600); continue
            update_run("check")
            if update_info().get("available") and read_cfg().get("auto_update", True) and not run_alive() and not running():
                update_run("apply")
                for _ in range(20):  # the new code is on disk: restart the dashboard by itself (open pages reload on their own), as soon as no clip is being posted from this page
                    if not restart_wanted():
                        break
                    if not any((x or {}).get("state") == "posting" for x in REVIEW_STATUS.values()):
                        restart_self(after_update=True)
                    time.sleep(30)
        except Exception:
            pass
        time.sleep(6 * 3600)


def ytdlp_loop():
    """yt-dlp daily update check while the dashboard runs (every run also checks before it starts; both share the 24 h / 6 h stamp in ytdlp_update.json)."""
    time.sleep(90)
    while True:
        try:
            subprocess.run([BGPY, "scripts/update_ytdlp.py"], cwd=R, creationflags=NOWIN, timeout=1200)
        except Exception:
            pass
        time.sleep(3 * 3600)


AUTOSTART_KEY, AUTOSTART_NAME = "Software" + chr(92) + "Microsoft" + chr(92) + "Windows" + chr(92) + "CurrentVersion" + chr(92) + "Run", "ClippyDashboard"


def autostart_cmd():
    return f'"{BGPY}" "{R / "dashboard.py"}" --startup'


def autostart_state():
    """Is Clippy set to start with Windows? (the Run entry of THIS Windows user: no admin rights, no scheduled task, no service)"""
    if os.name != "nt":
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY) as k:
            return winreg.QueryValueEx(k, AUTOSTART_NAME)[0] == autostart_cmd()
    except OSError:
        return False


def autostart_set(on):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, AUTOSTART_NAME, 0, winreg.REG_SZ, autostart_cmd())
        else:
            try:
                winreg.DeleteValue(k, AUTOSTART_NAME)
            except FileNotFoundError:
                pass


def startup_blocked(argv, cfg):
    """Started by Windows (--startup) while Autopilot is OFF: do nothing and end. Start with Windows only ever applies while Autopilot is on."""
    return "--startup" in argv and not cfg.get("autopilot")


_HEALTH = {"t": 0.0, "v": None}


FIXES = {"ffmpeg": ("ffmpeg", "Gyan.FFmpeg", "ffmpeg"), "browser": ("Google Chrome", "Google.Chrome", "chrome"), "deno": ("Deno", "DenoLand.Deno", "js"), "ytdlp": ("yt-dlp", "", "ytdlp"), "whisper": ("the better speech model", "", "whisper"), "whisper_redo": ("the better speech model", "", "whisper"), "whisper_test": ("the speech model test", "", "whisper")}
FIX = {"what": None, "state": "", "msg": ""}  # the repair started from the Health card (one at a time)


def refresh_path():
    """A program installed a moment ago is not in the PATH this process started with: add the current user + machine PATH and winget's Links folder."""
    try:
        import winreg
        parts = []
        for hive, sub in ((winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"), (winreg.HKEY_CURRENT_USER, "Environment")):
            try:
                with winreg.OpenKey(hive, sub) as k:
                    parts.append(os.path.expandvars(winreg.QueryValueEx(k, "Path")[0]))
            except OSError:
                pass
        new = [x for x in ";".join(parts).split(";") + [os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Links")] if x]
        cur = os.environ.get("PATH", "").split(";")
        low = [c.lower() for c in cur]
        os.environ["PATH"] = ";".join(cur + [x for x in new if x.lower() not in low])
    except Exception:
        pass


def _fix_worker(what):
    name, wid, _ = FIXES[what]
    try:
        if what == "whisper_test":  # does the model really load and run on this PC? (a short silent clip; nothing is downloaded)
            r = subprocess.run([VPY, "-c", "import sys; sys.path.insert(0, 'scripts'); import common, numpy as np; m = common.load_whisper('cpu', 'medium'); s, i = m.transcribe(np.zeros(32000, dtype=np.float32)); list(s); print('ready')"],
                               cwd=R, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600, creationflags=NOWIN, env={**os.environ, "CLIPPY_NOBG": "1"})
            ok = r.returncode == 0 and "ready" in (r.stdout or "")
            (R / "whisper_test.json").write_text(json.dumps({"ok": ok, "msg": "" if ok else ((r.stderr or r.stdout or "unknown error").strip().splitlines() or ["unknown error"])[-1][:160], "ts": time.time()}), encoding="utf-8")
            FIX.update(state="done" if ok else "failed", msg="The speech model works on this PC." if ok else "The speech model does not load: " + ((r.stderr or "").strip().splitlines() or ["unknown error"])[-1][:140])
            _HEALTH["t"] = 0
            return
        if what in ("whisper", "whisper_redo"):  # the medium speech model, once, from Hugging Face (the network guard lets this one process reach it); redo = download everything again
            env = {**os.environ, "CLIPPY_ALLOW_HF": "1", "HF_HUB_OFFLINE": "0"}  # (the network guard otherwise switches the model hub to offline once a model is cached)
            code = "from huggingface_hub import snapshot_download as s; s('Systran/faster-whisper-medium', force_download=True); print('ready')" if what == "whisper_redo" else "from faster_whisper import WhisperModel; WhisperModel('medium'); print('ready')"
            r = subprocess.run([VPY, "-c", code], cwd=R, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=3000, creationflags=NOWIN, env=env)
            (R / "whisper_test.json").unlink(missing_ok=True)  # a new download: the old test result no longer counts
        elif what == "ytdlp":
            r = subprocess.run([VPY, "-m", "pip", "install", "-U", "yt-dlp[default]"], cwd=R, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900, creationflags=NOWIN,
                               env={**os.environ, "CLIPPY_ALLOW_PYPI": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1"})
        else:
            if not shutil.which("winget"):
                raise RuntimeError(f"winget (the Windows installer) was not found. Install {name} yourself, then restart Clippy.")
            r = subprocess.run(["winget", "install", "-e", "--id", wid, "--silent", "--accept-package-agreements", "--accept-source-agreements"], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=1200, creationflags=NOWIN)
        out = (r.stdout or "") + (r.stderr or "")
        refresh_path()
        ok = r.returncode == 0 or "already installed" in out.lower() or "no available upgrade" in out.lower()
        FIX.update(state="done" if ok else "failed", msg=f"{name} is installed." if ok else f"Could not install {name}: " + (out.strip().splitlines() or ["unknown error"])[-1][:160])
    except Exception as e:
        FIX.update(state="failed", msg=str(e)[:200])
    _HEALTH["t"] = 0


def start_fix(what):
    if what not in FIXES:
        raise ValueError("unknown repair")
    if FIX["state"] == "running":
        raise RuntimeError("Another repair is already running: wait until it has finished")
    FIX.update(what=what, state="running", msg="")
    threading.Thread(target=_fix_worker, args=(what,), daemon=True).start()


def whisper_info():
    """The bigger speech model for non-English languages: {"state": ok | missing | downloading | broken | failed, "msg"}. Green / yellow / red in the page."""
    st, msg = common.whisper_status("medium")
    if FIX["what"] in ("whisper", "whisper_redo"):
        if FIX["state"] == "running":
            return {"state": "downloading", "msg": "Downloading... this takes a few minutes (about 1.5 GB)."}
        if FIX["state"] == "failed":
            return {"state": "failed", "msg": FIX["msg"] or "The download failed."}
    if st == "ok":
        try:
            t = json.loads((R / "whisper_test.json").read_text(encoding="utf-8"))
        except Exception:
            t = None
        if t and not t.get("ok"):
            return {"state": "broken", "msg": "The last test failed: " + str(t.get("msg") or "unknown error")}
        return {"state": "ok", "msg": "Tested: it works on this PC." if t else "Installed."}
    return {"state": st, "msg": msg}


def health_info():
    """The health check (scripts/health.py), cached for 20 s: the dashboard asks every few seconds."""
    if _HEALTH["v"] is None or time.time() - _HEALTH["t"] > 20:
        try:
            import health, shutil as _sh
            c = read_cfg()
            prof = next((p for p in c.get("ai_profiles", []) if p.get("id") == c.get("ai_active")), None)
            have = {"chrome": bool(getattr(__import__("upload"), "CHROME", None)), "browser": getattr(__import__("upload"), "BROWSER_NAME", None), "ffmpeg": bool(_sh.which("ffmpeg")), "ytdlp": bool(importlib.util.find_spec("yt_dlp") or _sh.which("yt-dlp")),
                    "js": bool(_sh.which("deno") or _sh.which("node")), "ai_key": bool(prof and secretstore.exists("key_" + str(prof.get("id"))))}
            try:
                free = _sh.disk_usage(str(R)).free / 1e9
            except OSError:
                free = None
            wl, wok, wbad = None, None, None
            try:
                langs = c.get("languages", ["en"])
                langs = [langs] if isinstance(langs, str) else list(langs or [])
                wi = whisper_info()
                if langs != ["en"] and wi["state"] in ("broken", "failed"):
                    wbad = wi["msg"]
                elif langs != ["en"] and not common.whisper_cached("medium"):  # any language other than English (an empty list = any language)
                    wl = textutil.LANGS.get(next((x for x in langs if x != "en"), ""), "other languages")
                elif langs != ["en"]:
                    wok = "Speech recognition: medium model installed (more accurate for " + (textutil.LANGS.get(next((x for x in langs if x != "en"), ""), "other languages")) + ")"
                else:
                    wok = "Speech recognition: small model (English)"
            except Exception:
                wl = None
            items = health.checks(c, signin_state(), update_info(), free, len(waiting_clips()), have, yt_limit_text(), yt_block_min=yt_block_minutes(), whisper_lang=wl, whisper_ok=wok, whisper_bad=wbad)
            for it in items:  # a repair started from here: show it on its own line
                if FIX["what"] and it["id"] == FIXES[FIX["what"]][2]:
                    if FIX["state"] == "running":
                        it.update(level="info", detail="Installing... this can take a minute or two. Clippy checks again by itself.", fix=None)
                    elif FIX["state"] == "failed" and it["level"] != "ok":
                        it["detail"] = FIX["msg"]
            _HEALTH["v"] = {"items": items, **health.summary(items)}
        except Exception:
            _HEALTH["v"] = {"items": [], "bad": 0, "warn": 0, "ok": True}
        _HEALTH["t"] = time.time()
    return _HEALTH["v"]


def scrub(t):
    """Make text safe to paste in a bug report: no user name, folders, e-mail addresses, keys or long tokens."""
    t = str(t)
    for real, shown in ((str(R), "<clippy folder>"), (str(pathlib.Path.home()), "<home>"), (os.environ.get("USERNAME", ""), "<user>")):
        if real and len(real) > 2:
            t = re.sub(re.escape(real), shown, t, flags=re.I)
            t = re.sub(re.escape(real.replace(chr(92), "/")), shown, t, flags=re.I)
    t = re.sub(r"[\w.+-]+@[\w-]+\.[\w.-]+", "<email>", t)
    t = re.sub(r"(?i)\b(api[_-]?key|key|token|secret|password|cookie)s?(=|:)\s*\S+", r"\1\2 ***", t)
    return re.sub(r"[A-Za-z0-9_\-]{32,}", "<secret>", t)


def diagnostics_text():
    """Everything a bug report needs, in one block of text: versions, what is installed, the health check, the settings that matter (no names, accounts or keys) and the last log lines,
    scrubbed. Nothing is sent anywhere: the page puts it on the clipboard."""
    import platform, shutil as _sh
    out = ["Clippy diagnostics (" + time.strftime("%Y-%m-%d %H:%M") + ")"]
    try:
        ver = json.loads((R / "version.json").read_text(encoding="utf-8")).get("sha", "") if (R / "version.json").exists() else ""
        out.append(f"Clippy version: {str(ver or update_info().get('installed') or 'not installed from GitHub (a copy of the project)')[:10]}  (update available: {bool(update_info().get('available'))})")
    except Exception:
        out.append("Clippy version: unknown")
    out.append(f"Windows: {platform.platform()}   Python: {sys.version.split()[0]}")
    try:
        import importlib.metadata as md
        out.append("yt-dlp: " + md.version("yt-dlp") + "   faster-whisper: " + md.version("faster-whisper"))
    except Exception as e:
        out.append(f"package versions unavailable ({str(e)[:40]})")
    try:
        import ctranslate2
        out.append(f"graphics cards usable for speech recognition: {ctranslate2.get_cuda_device_count()}")
    except Exception as e:
        out.append(f"ctranslate2: unavailable ({str(e)[:40]})")
    out.append("tools: " + ", ".join(f"{n}={'yes' if _sh.which(n) else 'NO'}" for n in ("ffmpeg", "ffprobe", "yt-dlp", "deno", "node", "winget")) + f", browser={getattr(__import__('upload'), 'BROWSER_NAME', None) or 'NONE'}")
    try:
        out.append(f"free disk: {_sh.disk_usage(str(R)).free / 1e9:.0f} GB   jobs folder: {cleanup.jobs_mb()} MB")
    except Exception:
        pass
    try:
        c = read_cfg()
        keys = ("title_writer", "languages", "topic", "quality", "run_source", "auto_source", "twitch_clips", "twitch_period", "twitch_per_streamer", "use_kick", "platforms", "videos_per_creator", "live_max_streams", "clip_seconds",
                "layout", "autopilot", "auto_post", "posts_per_day", "clips_per_run", "youtube_cookies", "ai_check", "network_guard", "post_youtube", "post_tiktok", "upload_method")
        out.append("settings: " + json.dumps({k: c.get(k) for k in keys if k in c}, ensure_ascii=False))
        out.append(f"streamers in the list: {len(c.get('creators') or [])}   AI models: {len(c.get('ai_profiles') or [])}")
    except Exception:
        pass
    try:
        s = signin_state(); out.append(f"signed in: YouTube={s.get('youtube')} TikTok={s.get('tiktok')}")
        bad = "; ".join(f"[{x['level']}] {x['label']}" for x in health_info().get("items", []) if x["level"] != "ok")
        out.append("health: " + (bad or "all fine"))
    except Exception:
        pass
    for name, lines in (("autorun.log", 70), ("live_watch.log", 30), ("netguard.log", 10)):
        try:
            f = R / name
            if f.exists():
                txt = f.read_bytes().decode("utf-8", errors="replace").replace(chr(0), "")
                out += ["", f"--- {name} (last {lines} lines) ---", *scrub(chr(10).join(txt.splitlines()[-lines:])).splitlines()]
        except OSError:
            pass
    return chr(10).join(out)


def yt_block_minutes():
    """Minutes left on the pause after YouTube asked to confirm 'not a bot' (0 = no pause)."""
    try:
        return max(0, int(json.loads((R / "yt_block.json").read_text(encoding="utf-8"))["until"] - time.time()) // 60)
    except Exception:
        return 0


def yt_limit_text():
    try:
        import ytlimit
        return ytlimit.text(read_cfg().get("time_format", "12") == "12")
    except Exception:
        return None


def dupes_backfill():
    """Once: remember the clips that are already in Ready to post (from before the duplicate guard existed), so the same moments are not made again."""
    try:
        import dupes
        if dupes.F.exists():
            return
        dupes.F.write_text("", encoding="utf-8")
        for f in sorted(REVIEW.glob("*__clip_*.json")):
            if f.name.endswith(".posted.json"):
                continue
            d = json.loads(f.read_text(encoding="utf-8"))
            if d.get("source_id") and d.get("source_channel") and d.get("start") is not None:
                dupes.record(d["source_id"], d["source_channel"], d["start"], d["end"], clip_words(d), now=f.stat().st_mtime)
    except Exception:
        pass


BACKUP_FILES = {"ratings": "ratings.jsonl", "weights": "learned_weights.json", "views": "views.jsonl", "seen": "seen_moments.jsonl"}  # what Clippy learned (local files)


def backup_bundle():
    """Everything worth keeping when you reinstall or move to another PC: your settings and what Clippy learned from your ratings. NEVER the sign-ins, API keys, videos or logs."""
    c = read_cfg()
    out = {"clippy_backup": 1, "created": dt.datetime.now().isoformat(timespec="seconds"), "config": c}
    for k, name in BACKUP_FILES.items():
        f = R / name
        out[k] = f.read_text(encoding="utf-8") if f.exists() else ""
    return out


def restore_bundle(b):
    """Put a backup back. Settings go through the same checks as a normal save; Autopilot and Auto-Post are always left OFF after a restore, so nothing starts by itself on a new PC."""
    if not isinstance(b, dict) or b.get("clippy_backup") != 1 or not isinstance(b.get("config"), dict):
        raise ValueError("This is not a Clippy backup file.")
    cur = read_cfg()
    new = clean({**cur, **b["config"]}, cur)
    new["autopilot"] = False; new["auto_post"] = False
    for k in ("ai_profiles", "ai_active"):
        new[k] = cur.get(k, new.get(k))  # your own AI setup on THIS PC is kept (keys never travel)
    save_cfg(new)
    for k, name in BACKUP_FILES.items():
        text = b.get(k, "")
        if isinstance(text, str) and text.strip() and len(text) < 20_000_000:
            (R / name).write_text(text, encoding="utf-8")
    learn_refit()
    return True


_LOCK = []  # keeps the single-dashboard lock alive for the whole run


def single_dashboard():
    """Only ONE dashboard per user, whatever the port: a named Windows lock that the system releases by itself when the program ends (no stale lock file). A second
    dashboard waits a few seconds (a restart hands over from the old one to the new one) and then ends. Test runs (CLIPPY_NOBG / CLIPPY_ALLOW_MULTI) are exempt."""
    if os.environ.get("CLIPPY_NOBG") or os.environ.get("CLIPPY_ALLOW_MULTI") or os.name != "nt":
        return
    import ctypes
    k = ctypes.windll.kernel32
    for _ in range(40):
        h = k.CreateMutexW(None, False, "Local" + chr(92) + "ClippyDashboardSingleInstance")
        if h and k.GetLastError() != 183:  # 183 = ERROR_ALREADY_EXISTS: another dashboard owns it
            _LOCK.append(h); return
        if h:
            k.CloseHandle(h)
        time.sleep(0.5)
    sys.exit("Another Clippy dashboard is already open. Only one can run at a time: use that one (or press Quit dashboard there first).")


if __name__ == "__main__":
    os.chdir(R)  # Windows starts it from another folder
    if "--sched-once" in sys.argv:  # started by the Windows task: post what is due and exit
        sched_once()
        sys.exit(0)
    try:
        _NOTIFIED["ts"] = (progress() or {}).get("ts")  # an old finished run must not pop up again after a restart
    except Exception:
        pass
    if startup_blocked(sys.argv, read_cfg()):
        sys.exit(0)
    single_dashboard()
    try:
        secretstore.migrate_all()  # any old plain-text key becomes an encrypted file
    except Exception:
        pass
    if live_status() is None and not _pidfile_alive(R / "live_watch.pid"):
        LIVE_RUN.unlink(missing_ok=True)  # a live run whose watcher is gone is over: a restart never starts watching by itself
    if not os.environ.get("CLIPPY_NOBG"):  # (tests start the server without the background loops)
        threading.Thread(target=ytdlp_loop, daemon=True).start()
        threading.Thread(target=update_loop, daemon=True).start()
        threading.Thread(target=autopilot_loop, daemon=True).start()
        threading.Thread(target=sched_loop, daemon=True).start()
        threading.Thread(target=views_loop, daemon=True).start()
        threading.Thread(target=dupes_backfill, daemon=True).start()
        threading.Thread(target=live_loop, daemon=True).start()
        threading.Thread(target=stats_loop, daemon=True).start()
    print(f"Clippy dashboard on http://127.0.0.1:{PORT}  (Ctrl+C to stop)")
    for _ in range(40):  # right after a restart the old dashboard may still be letting go of the port
        try:
            SERVER = OneServer(("127.0.0.1", PORT), H); break
        except OSError:
            time.sleep(0.5)
    else:
        sys.exit("the dashboard port is in use")
    SERVER.serve_forever()
    os._exit(0)  # after /api/quit the whole program ends (no leftover process)

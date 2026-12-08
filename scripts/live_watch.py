"""Live watcher: records several GTA 6 live streams (YouTube + Twitch) at once, reads their live chat, and when chat
explodes (WTF / OMG / NO WAY ...) cuts that moment, turns it into a Short and posts it (same rules/limits as autorun.py).
Switched on from the dashboard ("Live chat watching"). The dashboard starts it; it exits by itself when the switch is off.

python scripts/live_watch.py [--list] [--dry]    --list: only show which streams it would watch; --dry: cut clips but do not post
Sources: YouTube and Twitch live streams, plus the Kick streams of the streamers on your list. One upload at a time (post.lock is shared with autorun.py)."""
import argparse, datetime as dt, json, os, pathlib, random, re, shutil, subprocess, sys, time

import os as _os
_os.environ["PYTHONUTF8"] = "1"  # every child process this script starts then writes UTF-8 too: a video title with an emoji must never crash a run (the old Windows text encoding cannot hold it)
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

R = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(R)); sys.path.insert(0, str(R / "scripts"))
import autorun, streams, tick  # noqa: E402
from common import job_dir  # noqa: E402

PY = autorun.PY
NOWIN = 0x08000000
STATUS = R / "live_status.json"
SESSION_MIN = 180        # one recording session per stream, then it is picked up again if still live
DISCOVER_EVERY = 300     # seconds between searches for new live streams
SEG_KEEP = 15 * 60       # delete recorded 60 s segments older than this (a clip only needs the last minute)
QUEUE_KEEP = 15 * 60     # a chat spike not used within 15 min is dropped
QUIET_MIN = 40           # a stream with no chat spike for this long is a candidate to be swapped for a better one (a streamer who went idle, a stream that is over)
SWAP_VIEWERS = 2.0       # a new stream with this many times the viewers also replaces a stream that has been quiet for 15 minutes
BIG_CHAT_REL = 1.0       # after 4 spikes of a stream: only a spike at or above that stream's own median spike is worth cutting (chat of big streamers is busy all the time); 1.3 is stricter
norm = autorun.norm


def log(m):
    print(time.strftime("%H:%M:%S ") + m, flush=True)


def cfg_now():
    return json.loads((R / "autopost_config.json").read_text(encoding="utf-8"))


def discover(cfg):
    """Live streams on the dashboard topic (or just the most watched when no topic): the user's list first (when live), then the most watched. Returns dicts with platform/channel/title/url/viewers/creator."""
    import topic as topic_mod
    tp = topic_mod.info(cfg); found = []
    plat = autorun.textutil.platforms(cfg)
    for attempt in (1, 2) if "youtube" in plat else ():  # the YouTube search sometimes comes back empty under load: try once more
        try:
            yt = streams.youtube(tp["live_query"] + " live", 15)
        except BaseException as e:  # yt-dlp helpers call sys.exit on failure
            log(f"youtube search failed: {e}"); yt = []
        if yt:
            found += yt; break
        time.sleep(5)
    else:
        if "youtube" in plat:
            log("no YouTube live streams found")
    try:
        if not tp["any"] and "twitch" in plat:
            found += streams.twitch("Grand Theft Auto VI" if tp["gta"] else tp["name"])
    except Exception as e:
        log(f"twitch search failed: {e}")
    if "kick" in plat:  # Kick has no topic search here: only the streamers on your list
        import kick
        for c in list(cfg.get("creators") or [])[:10]:
            try:
                s = kick.live(c)
            except Exception as e:
                log(f"kick lookup failed: {e}"); continue
            if s and (tp["any"] or tp["matches"](s["game"]) or tp["matches"](s["title"])):
                found.append(s)
    creators, out = list(cfg.get("creators") or []), []
    for s in found:
        s["title"] = re.sub(r"\s*\d{4}-\d{2}-\d{2} \d{2}:\d{2}$", "", s.get("title") or "")  # yt-dlp appends the start time to live titles
        t, ch = s["title"], s.get("channel") or ""
        if re.search(r"no commentary|giveaways?|drops? giveaway", t, re.I):  # nobody talking / promo streams: no reactions to clip
            continue
        if s["platform"] == "YouTube" and not tp["matches"](t):
            continue
        if not autorun.textutil.stream_language_ok(s.get("lang"), cfg):  # the speech must be in a language you picked: otherwise every spike would be thrown away at the language check
            continue
        if autorun.BANNED.search(t):
            continue
        letters = [c for c in t if c.isalpha()]
        if autorun.textutil.allowed_languages(cfg) == ["en"] and letters and sum(c.isascii() for c in letters) / len(letters) < 0.85:
            continue
        mine = next((c for c in creators if norm(c) in norm(ch) or (norm(ch) and norm(ch) in norm(c))), None)
        out.append({**s, "creator": mine})
    return sorted(out, key=lambda s: (s["creator"] is None, plat.index(s["platform"].lower()), -(s.get("viewers") or 0)))  # your streamers, then your platform order, then viewers


class Watch:
    def __init__(self, s):
        self.s, self.url, self.t0 = s, s["url"], time.time()
        self.dir = job_dir(self.url) / "live"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.logf = open(self.dir / "watch.log", "w", encoding="utf-8")
        self.p = subprocess.Popen([PY, "scripts/live.py", self.url, "--minutes", str(SESSION_MIN), "--before", "25", "--viewers", str(int(self.s.get("viewers") or 0))], cwd=R, stdout=self.logf, stderr=subprocess.STDOUT,
                                  env={**os.environ, "CLIP_DESK_HOME": str(R), "PYTHONIOENCODING": "utf-8"}, creationflags=NOWIN)
        self.seen, self.spikes = {f.name for f in self.dir.glob("spike_*.mp4")}, 0  # spike clips left from an earlier session are stale: ignore them
        self.last_spike = self.t0  # when this stream last had a chat spike (for swapping quiet streams)
        self.rates = []  # chat rates of this stream's spikes so far: a spike is judged against its own stream's usual level, not against a bigger stream

    def alive(self):
        return self.p.poll() is None

    def stop(self):
        if self.alive():  # kill the whole tree: live.py's ffmpeg recorder and yt-dlp chat reader would otherwise keep running
            subprocess.run(["taskkill", "/PID", str(self.p.pid), "/T", "/F"], capture_output=True, creationflags=NOWIN)
        self.logf.close()

    def trim(self):
        """Keep disk small: old 60 s segments are not needed once their spike window has passed."""
        for f in self.dir.glob("seg_*.ts"):
            try:
                if time.time() - f.stat().st_mtime > SEG_KEEP:
                    f.unlink()
            except OSError:
                pass

    def new_spikes(self):
        rates = {}
        md = self.dir / "spikes.md"
        if md.exists():
            for ln in md.read_text(encoding="utf-8", errors="ignore").splitlines():
                m = re.search(r"\|\s*(\d+)\s*\|[^|]*\|\s*(spike_\d+\.mp4)\s*\|", ln)
                if m:
                    rates[m.group(2)] = int(m.group(1))
        out = []
        for f in sorted(self.dir.glob("spike_*.mp4")):
            if f.name not in self.seen and f.stat().st_size > 0 and time.time() - f.stat().st_mtime > 3:
                self.seen.add(f.name); self.spikes += 1; self.last_spike = time.time()
                r = rates.get(f.name, 0); self.rates.append(r)
                base = sorted(self.rates)[len(self.rates) // 2] or 1  # the median spike of this stream so far (the first one counts as 1.0)
                rel = r / base
                if len(self.rates) >= 4 and rel < BIG_CHAT_REL:  # a big streamer's chat is "going crazy" all the time: once there is a baseline, a spike must clearly beat THIS chat's usual spikes
                    log(f"  chat spike on {self.s['channel']} ({r} msgs / 10 s) is not above this chat's usual ({base}): skipped without spending time on it")
                    continue
                out.append({"path": f, "rate": r, "rel": rel, "born": time.time(), "s": self.s})
        return out


def stream_ended(url):
    """True when a YouTube broadcast is over: yt-dlp reports it as no longer live (post_live = it turned into a recording, was_live, not_live). A failed or unclear lookup says False."""
    try:
        from yt_dlp import YoutubeDL
        with YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True, "socket_timeout": 20}) as y:
            i = y.extract_info(url, download=False) or {}
        return i.get("live_status") in ("post_live", "was_live", "not_live") and not i.get("is_live")
    except Exception:
        return False


LANG_CACHE = {}  # stream url -> {"language", "p"} (or {} = could not be told), for this session


def stream_language_allowed(s, cfg):
    """Is the speech on this live stream in a language you picked in Settings? Twitch's language tag is checked first (fast), then Clippy listens to about 20 seconds of the
    stream once (YouTube has no tag at all). When it cannot tell, the stream is allowed."""
    allowed = autorun.textutil.allowed_languages(cfg)
    if allowed is None:
        return True
    if s.get("lang") and not autorun.textutil.stream_language_ok(s["lang"], cfg):  # the language the streamer set says no: no need to listen
        return False
    url = s["url"]  # the tag can be wrong (a streamer who left it on English): Clippy also listens to the stream once, and the speech has the last word
    if url not in LANG_CACHE:
        try:
            r = subprocess.run([PY, "scripts/stream_lang.py", url], cwd=R, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=150, creationflags=NOWIN)
            LANG_CACHE[url] = json.loads(r.stdout.strip().splitlines()[-1])
        except Exception:
            LANG_CACHE[url] = {}
    L = LANG_CACHE[url]
    if not L or float(L.get("p") or 0) < 0.5:
        return True
    ok = str(L.get("language", "")).lower() in [a.lower() for a in allowed]
    if not ok:
        log(f"  not watching {s['channel']}: the speech is {L.get('language')} ({L.get('p')}), not in your languages")
    return ok


def parse_target(to):
    """What the user typed under 'switch to': a link to a stream, or just a streamer name (taken as a Twitch name) -> (platform, url), or None when it is not usable."""
    to = (to or "").strip()
    if not to:
        return None
    m = re.match(r"^https?://(?:www\.|m\.)?(twitch\.tv|kick\.com|youtube\.com|youtu\.be)/\S+$", to, re.I)
    if m:
        return ({"twitch.tv": "Twitch", "kick.com": "Kick"}.get(m.group(1).lower(), "YouTube"), to)
    login = re.sub(r"[^A-Za-z0-9_]", "", to)
    return ("Twitch", f"https://twitch.tv/{login}") if 3 <= len(login) <= 25 else None


def lookup_live(platform, url, cfg):
    """The stream dict for a live stream the user chose, or None when it is not live right now (or cannot be read)."""
    if platform == "Kick":
        try:
            import kick
            name = url.split("kick.com/", 1)[1].split("/")[0].split("?")[0]
            row = kick.live_row(kick._api(f"https://kick.com/api/v2/channels/{kick.slug(name)}"))  # a link you typed: the verified mark is not required
        except Exception:
            return None
        return row and {**row, "creator": next((c for c in cfg.get("creators") or [] if norm(c) == norm(row["channel"])), None)}
    try:
        from yt_dlp import YoutubeDL
        with YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True, "socket_timeout": 20}) as y:
            i = y.extract_info(url, download=False) or {}
        if not i.get("is_live"):
            return None
        ch = i.get("uploader") or i.get("channel") or url.rstrip("/").rsplit("/", 1)[-1]
        creators = list(cfg.get("creators") or [])
        mine = next((c for c in creators if norm(c) in norm(ch) or (norm(ch) and norm(ch) in norm(c))), None)
        return {"platform": platform, "channel": ch, "title": re.sub(r"\s*\d{4}-\d{2}-\d{2} \d{2}:\d{2}$", "", i.get("title") or ""), "url": url,
                "viewers": i.get("concurrent_view_count") or i.get("view_count") or 0, "creator": mine}
    except BaseException:
        return None


def pick_other(found, watches, cooldown, avoid_url, lang_ok=lambda s: True):
    """A random live stream (from the trending / your list search, the same rules as always) that is not watched, for 'replace this one with something else'.
    Streams on your list are preferred when one is live; otherwise a random one of the best few."""
    free = [s for s in found if s["url"] != avoid_url and cooldown.get(s["url"], 0) <= time.time()
            and not any(norm(w.s["channel"]) == norm(s["channel"]) for w in watches)]
    mine = [s for s in free if s.get("creator")]
    pool = list(mine or free[:8])
    random.shuffle(pool)
    for s in pool[:4]:  # the language is checked before a stream is taken (a streamer in the wrong language is skipped and not tried again)
        if lang_ok(s):
            return s
        cooldown[s["url"]] = time.time() + 6 * 3600
    return None


def pick_victim(watches, cand, now=None):
    """Which watched stream should make room for `cand` (a live stream that is not watched yet)? None = nobody (keep what we have).
    - a streamer from your list who is live but not watched replaces the weakest stream that is NOT on your list (and has been quiet for 15 minutes);
    - any other stream replaces a stream that has had no chat spike for QUIET_MIN minutes, or one that has been quiet for 15 minutes when the newcomer has
      SWAP_VIEWERS times its viewers (a much more popular streamer just went live).
    Streams on your list are never swapped out. At most one swap per search."""
    now = now or time.time()
    quiet = lambda w, m: now - w.last_spike >= m * 60 and now - w.t0 >= m * 60
    others = [w for w in watches if not w.s.get("creator")]
    if cand.get("creator"):
        pool = [w for w in others if quiet(w, 15)]
    else:
        pool = [w for w in others if quiet(w, QUIET_MIN) or (quiet(w, 15) and (cand.get("viewers") or 0) >= SWAP_VIEWERS * max(1, w.s.get("viewers") or 1))]
    return min(pool, key=lambda w: (w.spikes, w.last_spike)) if pool else None


def process(item, cfg, dry):
    """Spike clip -> moments.py (best moment inside it) -> cut/check/post via autorun.try_candidate. True when posted/dry-run done."""
    s, src = item["s"], item["path"]
    try:
        autorun.CHAT_HINT = json.loads(src.with_suffix(".json").read_text(encoding="utf-8")).get("sample") or None
    except Exception:
        autorun.CHAT_HINT = None
    safe = re.sub(r"[^a-z0-9]+", "-", (s["channel"] or "live").lower()).strip("-")[:20]
    clip = src.with_name(f"{safe}-{int(item['born'])}.mp4")  # moments/job names come from the file name: make it unique per stream
    src.rename(clip)
    L0, L1 = autorun.LIMITS
    r = autorun.sh([PY, "scripts/moments.py", str(clip), "--top", "3", "--min", str(L0), "--max", str(L1), "--pre", "5"], timeout=1500)
    m = re.search(r"job: (.+)", r.stdout)
    if not m:
        log("  moments failed: " + (r.stderr or r.stdout)[-200:]); return False
    job = pathlib.Path(m.group(1).strip())
    (job / "info.json").write_text(json.dumps({"title": s["title"], "channel": s["channel"], "uploader": s["channel"], "webpage_url": s["url"],
                                               "id": safe}, ensure_ascii=False), encoding="utf-8")  # credit/link in the description point at the stream
    cj = json.loads((job / "candidates.json").read_text(encoding="utf-8"))
    cj["info"] = {"title": s["title"], "channel": s["channel"], "uploader": s["channel"], "webpage_url": s["url"], "id": safe}  # cut.py takes credit/link from here
    (job / "candidates.json").write_text(json.dumps(cj, ensure_ascii=False, indent=1), encoding="utf-8")
    cands = sorted(cj["candidates"], key=lambda c: -c["score"])
    v = {"id": f"{safe}-{int(item['born'])}", "title": s["title"], "channel": s["channel"], "duration": 0, "views": s.get("viewers") or 0}
    for c in cands[:2]:  # chat already proved this moment matters, so no loudness gate here; the layout/face checks still apply
        code = autorun.try_candidate(v, c["score"], job, c["n"], c, s.get("creator"), dry)
        if code is not None:
            return code == 0
    log("  nothing usable in this spike")
    return False


def write_progress(watches, posted, want, last, prepare_only, done=False):
    """The dashboard's Current run bar: what the live watcher is doing right now (so the run never looks 'interrupted' while it is just waiting for chat to explode)."""
    try:
        if done:
            pct, msg = 100, f"Done: {posted} clip(s) are in Ready to post"
        else:
            pct = 5 + int(90 * min(posted, want) / want) if prepare_only else 5
            msg = f"Live: watching {len(watches)} stream(s)" + (f" - {posted} of {want} clip(s) ready" if prepare_only else f" - {posted} posted") + ("" if last in ("starting", "") else f" - {last}")
        (R / "progress.json").write_text(json.dumps({"pct": pct, "msg": msg[:200], "ts": dt.datetime.now().isoformat(timespec="seconds")}), encoding="utf-8")
    except Exception:
        pass


PIDF = R / "live_watch.pid"
RUN = R / "live_run.json"  # exists while a live run is going (written by the dashboard: Run now / Autopilot); the watcher stops when it is gone


def run_info():
    try:
        return json.loads(RUN.read_text(encoding="utf-8"))
    except Exception:
        return {}


def pid_alive(pid):
    """Is a process with this id still running (Windows)? Used so two live watchers never run at the same time."""
    import ctypes
    h = ctypes.windll.kernel32.OpenProcess(0x100000, False, int(pid))  # SYNCHRONIZE
    if not h:
        return False
    try:
        return ctypes.windll.kernel32.WaitForSingleObject(h, 0) == 0x102  # still running
    finally:
        ctypes.windll.kernel32.CloseHandle(h)


def write_status(watches, queue, posted, last):
    STATUS.write_text(json.dumps({"ts": dt.datetime.now().isoformat(timespec="seconds"), "queued": len(queue), "posted": posted, "last": last,
                                  "watching": [{"platform": w.s["platform"], "channel": w.s["channel"], "title": w.s["title"][:80], "url": w.url,
                                                "viewers": w.s.get("viewers"), "since": int(w.t0), "spikes": w.spikes} for w in watches]}), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--list", action="store_true"); ap.add_argument("--dry", action="store_true")
    ap.add_argument("--force", action="store_true", help="test: ignore daily limit / window / gap")
    a = ap.parse_args()
    cfg = cfg_now()
    if a.list:
        for s in discover(cfg):
            print(f"{s['platform']:8} {s.get('viewers') or '':>7}  {'*' if s['creator'] else ' '} {s['channel'][:24]:24} {s['title'][:60]}")
        return 0
    try:  # one live watcher at a time: a second one (for example one left over from before a dashboard restart) would record the same streams twice and could post twice
        old = int(PIDF.read_text())
    except (OSError, ValueError):
        old = 0
    if old and old != os.getpid() and pid_alive(old):
        log(f"another live watcher is already running (process {old}): this one stops")
        return 0
    PIDF.write_text(str(os.getpid())); (R / "finish_now.flag").unlink(missing_ok=True)
    autorun.configure(cfg); autorun.ORIGIN = "live"
    try:  # same rule as a normal run: yt-dlp is checked for updates before the watcher starts
        import update_ytdlp
        update_ytdlp.main(before_run=True)
    except BaseException as e:
        log(f"yt-dlp update check skipped ({str(e)[:60]})")
    watches, queue, cooldown, posted, last, next_find = [], [], {}, 0, "starting", 0.0
    made_by = {}  # prepare-only: clips made per streamer in this session
    log("live watcher started")
    write_status([], [], 0, "starting")  # the dashboard shows "Starting..." only until this first status
    try:
        while True:
            cfg = cfg_now()
            if not RUN.exists() or (R / "PAUSED.txt").exists():
                log("the live run ended (or paused): stopping"); break
            autorun.configure(cfg)
            cmdf = R / "live_cmd.json"
            if cmdf.exists():  # the user pressed Change on a streamer in the dashboard: only a click writes this file
                try:
                    cmds = json.loads(cmdf.read_text(encoding="utf-8")); cmdf.unlink(missing_ok=True)
                except Exception:
                    cmds = []
                for cmd in cmds if isinstance(cmds, list) else []:
                    old = next((w for w in watches if w.url == cmd.get("url")), None)
                    if not old:
                        continue
                    to = str(cmd.get("to") or "").strip()
                    if to:
                        tgt = parse_target(to)
                        new = lookup_live(*tgt, cfg) if tgt else None
                        if not new:
                            last = f"could not switch {old.s['channel']}: {to[:40]} is not live right now (or is not a streamer name or stream link)"; log("  " + last); continue
                    else:
                        new = pick_other(discover(cfg), watches, cooldown, old.url, lambda s_: stream_language_allowed(s_, cfg))
                        if not new:
                            last = f"no other live stream found to replace {old.s['channel']}: kept"; log("  " + last); continue
                    watches.remove(old); old.stop(); cooldown[old.url] = time.time() + 3 * 3600
                    log(f"switching {old.s['channel']} for {new['channel']} (you asked for it)")
                    watches.append(Watch(new)); last = f"switched {old.s['channel']} to {new['channel']}"
            maxn = max(1, min(5, int(cfg.get("live_max_streams", 3))))
            for w in [w for w in watches if not w.alive()]:
                watches.remove(w); w.stop(); log(f"stream finished: {w.s['channel']}")
                # died early (Twitch ad breaks can break the recorder) -> retry soon; ran a long time -> stream probably ended
                cooldown[w.url] = time.time() + (30 if time.time() - w.t0 < 1800 else 600); next_find = 0.0
            while len(watches) > maxn:  # user lowered the number
                w = watches.pop(); w.stop()
            if time.time() >= next_find:  # every few minutes, also with all slots taken: a better stream may be live now
                next_find = time.time() + DISCOVER_EVERY
                for w in [w for w in watches if w.s["platform"] == "YouTube" and stream_ended(w.url)]:  # a YouTube broadcast that turned into a recording is not "live" any more
                    log(f"stream is over: {w.s['channel']} (YouTube says the broadcast ended)")
                    watches.remove(w); w.stop(); cooldown[w.url] = time.time() + 6 * 3600
                have = {w.url for w in watches}
                swapped = False
                for s in discover(cfg):
                    if s["url"] in have or cooldown.get(s["url"], 0) > time.time():
                        continue
                    if any(norm(w.s["channel"]) == norm(s["channel"]) for w in watches):  # the same streamer simulcasting on two platforms is watched once
                        continue
                    if len(watches) >= maxn:
                        v = None if swapped else pick_victim(watches, s)
                        if not v:
                            continue
                        if not stream_language_allowed(s, cfg):
                            cooldown[s["url"]] = time.time() + 6 * 3600; continue
                        swapped = True; watches.remove(v); v.stop(); have.discard(v.url); cooldown[v.url] = time.time() + 1800
                        log(f"swapping {v.s['channel']} (no chat spike for {int((time.time() - v.last_spike) // 60)} min) for {s['channel']} ({s.get('viewers')} viewers{', on your list' if s.get('creator') else ''})")
                    if len(watches) < maxn and not stream_language_allowed(s, cfg):
                        cooldown[s["url"]] = time.time() + 6 * 3600; continue
                    log(f"watching {s['platform']} {s['channel']} ({s.get('viewers')} viewers): {s['title'][:60]}")
                    watches.append(Watch(s)); have.add(s["url"])
            for w in watches:
                w.trim()
                for sp in w.new_spikes():
                    log(f"chat spike on {w.s['channel']} ({sp['rate']} msgs / 10 s)"); queue.append(sp)
            queue[:] = [q for q in queue if time.time() - q["born"] < QUEUE_KEEP and q["path"].exists()]
            if queue:
                st = json.loads((R / "autopost_state.json").read_text(encoding="utf-8")) if (R / "autopost_state.json").exists() else {"posts": []}
                ok, why, _ = tick.decide(cfg, st.get("posts", []), dt.datetime.now(), False, gap=bool(cfg.get("auto_post")))  # same posting window and daily limit as everything else; the gap only matters when it posts by itself
                by = run_info().get("by") or ("auto" if (cfg.get("autopilot") or cfg.get("auto_post")) else "manual")
                ok = ok or a.force or by == "manual"  # the schedule (window, daily limit, gap) only applies to automation (started by Autopilot); a live run you started yourself ignores it
                if ok:
                    today = dt.datetime.now().strftime("%Y-%m-%d")
                    cnt = {}
                    for p in st.get("posts", []):
                        if p.get("date") == today and not p.get("deleted"):
                            cnt[norm(p.get("channel") or "")] = cnt.get(norm(p.get("channel") or ""), 0) + 1
                    for k_, n_ in made_by.items():
                        cnt[k_] = cnt.get(k_, 0) + n_
                    maxc = 10 ** 6 if by == "manual" else int(cfg.get("max_per_creator_per_day", 1))  # the per-streamer daily limit is an Autopilot rule: a live run you started yourself ignores it
                    queue.sort(key=lambda q: (-q.get("rel", 1.0), -q["rate"]))  # relative to each stream's own usual spikes, so a small stream's real peak is not buried by a big stream's normal chat
                    pick = next((q for q in queue if cnt.get(norm(q["s"]["channel"]), 0) < maxc), None)
                    if pick:
                        queue.remove(pick)
                        last = f"processing spike from {pick['s']['channel']}"; write_status(watches, queue, posted, last)
                        try:
                            if process(pick, cfg, a.dry):
                                posted += 1; last = (f"posted a clip from {pick['s']['channel']}" if cfg.get("auto_post", False) else f"clip ready from {pick['s']['channel']} (in Ready to post)")
                                made_by[norm(pick["s"]["channel"])] = made_by.get(norm(pick["s"]["channel"]), 0) + 1
                            else:
                                last = f"spike from {pick['s']['channel']} was not good enough"
                        except Exception as e:
                            last = f"error: {e}"; log(last)
                        for f in pick["path"].parent.glob(f"{re.sub(r'[^a-z0-9]+', '-', (pick['s']['channel'] or 'live').lower()).strip('-')[:20]}-{int(pick['born'])}.*"):
                            f.unlink(missing_ok=True)  # the spike clip is no longer needed (the finished Short is kept by cleanup.py rules)
                        log(last)
            write_status(watches, queue, posted, last)
            want = max(1, int(run_info().get("target") or cfg.get("clips_per_run", 1) or 1))
            write_progress(watches, posted, want, last, not cfg.get("auto_post", False))
            if not cfg.get("auto_post", False) and posted >= want:  # prepare-only live mode: "clips this run" is how many clips it makes, then it switches itself off
                log(f"{posted} clip(s) ready (the number you chose for this run): the live run ends")
                RUN.unlink(missing_ok=True)  # the run is over (your Settings are not touched)
                last = f"done: {posted} clip(s) are in Ready to post"; write_progress(watches, posted, want, last, True, done=True); break
            fin = R / "finish_now.flag"
            if fin.exists() and not queue:  # "Finish now": every recorded spike has been processed: the run ends with the clips it has
                fin.unlink(missing_ok=True); log(f"finish requested: {posted} clip(s) ready, the live run ends")
                RUN.unlink(missing_ok=True)
                last = f"done: {posted} clip(s) are in Ready to post"; write_progress(watches, posted, want, last, True, done=True); break
            time.sleep(10)
    finally:
        for w in watches:
            w.stop()
            for f in list(w.dir.glob("seg_*.ts")) + [w.dir / "segments.csv"]:
                try:
                    f.unlink(missing_ok=True)
                except OSError:
                    pass  # the recorder was only just killed and still holds the file: the next cleanup removes it
        write_status([], [], posted, "stopped")
        try:  # the run is over: the dashboard must not keep showing "Running..." (it would refuse Clean up and other actions for the next 45 minutes)
            pf = R / "progress.json"; pr = json.loads(pf.read_text(encoding="utf-8"))
            if 0 < pr.get("pct", 0) < 100:
                pf.write_text(json.dumps({"pct": 100, "msg": f"Done: the live run ended ({posted} clip(s) made)", "ts": dt.datetime.now().isoformat(timespec="seconds")}), encoding="utf-8")
        except Exception:
            pass
        log("live watcher stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())

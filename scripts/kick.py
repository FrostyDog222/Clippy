"""Kick helpers: no account, no API key, read only (the same things a signed-out visitor of kick.com gets).

channel_clips() / channel_videos(): listed by yt-dlp.   live(): is this streamer live right now?   chat(): live chat, written like twitch.irc_chat writes it.
Only channels Kick marks as verified are used when all we have is a streamer's name: anyone can register a famous name. Gambling streams are always skipped.
Kick changes its chat service now and then (October 2026: Pusher -> Centrifugo); if live clips stop appearing, look here first."""
import json, re, sys, threading, time, urllib.request, uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

try:
    import truststore
    truststore.inject_into_ssl()
except Exception:
    pass

GAMBLING = re.compile(r"slots?\b|casino|gambl|roulette|blackjack|baccarat|poker|\bstake\b|betting|\brainbet\b", re.I)
EMOTE = re.compile(r"\[emote:\d+:([^\]]*)\]")
_CHANNELS = {}  # slug -> (time, data or None): a name is looked up once, not once per step


def slug(name):
    return re.sub(r"[^a-z0-9_-]", "", str(name).lower())


def _api(url, body=None):
    req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(),
                                 headers={"User-Agent": "Mozilla/5.0 (Clippy)", "Accept": "application/json", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def channel(name, fresh=False):
    """Kick's public record of this streamer's channel, or None (no such channel, not verified, or Kick not answering)."""
    s = slug(name)
    hit = _CHANNELS.get(s)
    if hit and not fresh and time.time() - hit[0] < 600:
        return hit[1]
    data = None
    for cand in dict.fromkeys((s, s.replace("_", "-"))):
        if not cand:
            continue
        try:
            d = _api(f"https://kick.com/api/v2/channels/{cand}")
        except Exception:
            continue
        if d.get("verified"):
            data = d
            break
    _CHANNELS[s] = (time.time(), data)
    return data


def _flat(url, n):
    from common import run, ytdlp_base
    r = run(ytdlp_base(url) + ["--flat-playlist", "-J", "--playlist-end", str(n), url], capture=True, check=False)
    if r.returncode != 0 or not (r.stdout or "").strip():
        print(f"kick listing failed: {(r.stderr or '')[-200:]}", file=sys.stderr)
        return []
    return [e for e in json.loads(r.stdout).get("entries") or [] if e and e.get("url")]


def rows(entries, prefix, name):
    """yt-dlp's list entries -> the same rows as twitch.channel_clips, without gambling or subscriber-only items."""
    out = []
    for e in entries:
        game = " ".join(e.get("categories") or [])
        title = e.get("title") or ""
        url = e["url"].split("#")[0]
        if GAMBLING.search(game) or GAMBLING.search(title) or e.get("availability") in ("subscriber_only", "private") or e.get("is_live"):
            continue
        out.append({"id": prefix + str(e.get("id") or url.rsplit("/", 1)[-1]), "url": url, "title": title, "channel": e.get("channel") or name,
                    "duration": e.get("duration") or 0, "views": e.get("view_count") or 0, "game": game, "kick": True})
    return out


def channel_clips(name, limit=15, period="LAST_WEEK"):
    """The most viewed clips of ONE streamer's Kick channel (period as for Twitch). [] when they are not on Kick."""
    ch = channel(name)
    if not ch:
        return []
    rng = {"LAST_MONTH": "month", "ALL_TIME": "all"}.get(period, "week")
    got = rows(_flat(f"https://kick.com/{ch['slug']}/clips?sort=view&range={rng}", limit), "kc:", name)
    return sorted(got, key=lambda x: -x["views"])


def channel_videos(name, limit=3):
    """The newest past broadcasts (VODs) of this streamer on Kick."""
    ch = channel(name)
    if not ch:
        return []
    return rows(_flat(f"https://kick.com/{ch['slug']}/videos", limit * 2), "kv:", name)[:limit]


def live_row(ch):
    """Kick channel record -> a live stream dict (as streams.py makes them), or None when not live or gambling."""
    ls = (ch or {}).get("livestream")
    if not ls:
        return None
    game = " ".join(c.get("name") or "" for c in ls.get("categories") or [])
    title = ls.get("session_title") or ""
    if GAMBLING.search(game) or GAMBLING.search(title):
        return None
    import textutil
    lang = {v.lower(): k for k, v in textutil.LANGS.items()}.get(str(ls.get("language") or "").lower(), "")
    return {"platform": "Kick", "channel": (ch.get("user") or {}).get("username") or ch["slug"], "title": title, "game": game,
            "url": f"https://kick.com/{ch['slug']}", "viewers": ls.get("viewer_count") or 0, "lang": lang}


def live(name):
    return live_row(channel(name, fresh=True))


def chat_line(raw):
    """One line from Kick's chat socket -> (user, text) or None."""
    try:
        pub = json.loads(raw)["push"]["pub"]["data"]
        if "ChatMessage" not in pub["event"]:
            return None
        d = json.loads(pub["data"])
        text = EMOTE.sub(r"\1", d.get("content") or "").strip()
        return (d["sender"]["username"], text) if text else None
    except Exception:
        return None


def chat(name, out_path, stop_event=None):
    """Append {t, user, text} JSON lines to out_path until stop_event is set; reconnects on a drop. Reads only (a guest connection: it cannot write)."""
    from websockets.sync.client import connect
    stop_event = stop_event or threading.Event()
    with open(out_path, "a", encoding="utf-8", buffering=1) as out:
        while not stop_event.is_set():
            try:
                ch = _api(f"https://kick.com/api/v2/channels/{slug(name)}")
                client = str(uuid.uuid4())
                where = _api(f"https://web.kick.com/api/v1/realtime/channels/{int(ch['id'])}/chat/connection",
                             {"client": {"id": client, "type": "web"}, "capabilities": {"accepted_providers": [{"provider": "centrifugo"}]}})
                url = where["data"]["connections"][0]["credentials"]["url"]
                if not re.match(r"wss://[a-z0-9.-]+\.kick\.com/", url):  # the address comes from Kick: it must still be Kick's
                    raise RuntimeError("unexpected chat address")
                token = _api("https://web.kick.com/api/v1/realtime/auth/connection", {"client_id": client})["data"]["token"]
                with connect(url, origin="https://kick.com", open_timeout=15) as ws:
                    ws.send(json.dumps({"connect": {"token": token}, "id": 1}))
                    ws.recv(timeout=15)
                    ws.send(json.dumps({"subscribe": {"channel": f"chatrooms.{int(ch['chatroom']['id'])}.v2"}, "id": 2}))
                    while not stop_event.is_set():
                        try:
                            frame = ws.recv(timeout=3)
                        except TimeoutError:
                            continue
                        for line in frame.split("\n"):
                            if line == "{}":  # the server's ping
                                ws.send("{}")
                                continue
                            m = chat_line(line)
                            if m:
                                out.write(json.dumps({"t": time.time(), "user": m[0], "text": m[1]}, ensure_ascii=False) + "\n")
            except Exception as ex:
                print(f"kick chat: {str(ex)[:120]} (trying again)", flush=True)
            stop_event.wait(5)

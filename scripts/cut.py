"""Cut one candidate into a finished vertical clip.

1080x1920, 30 fps, word-by-word burned captions (slurs and swears masked), hook box in the first seconds,
loudness normalised to -14 LUFS. Writes jobs/<id>/edits/clip_<n>.mp4 + .json (metadata for check.py).

usage: python cut.py jobs/<id> --pick 1 [--layout fill|blur|facecam|react] [--hook "TEXT"]
                     [--cam auto|x:y:w:h] [--title "TEXT" --title-style box|outline --title-secs 0] [--captions word|bubble|none]
"""
import argparse, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from common import load_json, run, save_json, tool

W, H = 1080, 1920


def ts(t):
    t = max(0, t); h = int(t // 3600); m = int(t % 3600 // 60); s = t % 60
    return f"{h}:{m:02d}:{s:05.2f}"


import re as _re
_SLURS = _re.compile(r"\b(nigg\w*|n[i1]gg?a\w*|f[a@]gg?\w*|retard\w*|tranny\w*|chink\w*|spic\w*|kike\w*|jidan\w*|ț[iî]g[aă]n\w*|poponar\w*|handicapat\w*|retardat\w*)\b", _re.I)  # + Romanian


_SWEARS = _re.compile(r"\b(fuck\w*|motherfuck\w*|shit\w*|bitch\w*|cunt\w*|dick\w*|pussy\w*|asshole\w*|bastard\w*|whore\w*|slut\w*|pul[aăeiu]|pizd\w*|mui[ei]\w*|f[uû]t(?:u|e|ut|ui|ere|eți|ând)|c[aă]c[aă][tț]\w*|rahat\w*|curv\w*|dracu\w*)\b", _re.I)  # + Romanian (the same words as the title masking in textutil.py)


def _mask(m):
    w = m.group(0)
    return w[0] + '*' * (len(w) - 1)


def clean(s, profanity=False):
    """Slurs are always masked (n-word -> n****); hard swears too unless profanity=True."""
    s = _SLURS.sub(_mask, s)
    return s if profanity else _SWEARS.sub(_mask, s)


def esc(s):
    return s.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")


def wrap(text, width):
    lines, cur = [], ''
    for wd in text.split():
        if cur and len(cur) + 1 + len(wd) > width:
            lines.append(cur); cur = wd
        else:
            cur = (cur + ' ' + wd).strip()
    return lines + ([cur] if cur else [])


def _fonts(text):
    """Words in a script Arial cannot draw (Arabic, Korean, Japanese, Chinese, Hindi) get a Windows font that can; everything else is returned untouched."""
    try:
        import langkit
    except Exception:
        return text
    out = []
    for tok in text.split(' '):
        f = langkit.font_for_script(langkit.script_of(tok))
        out.append("{\\fn" + f + "}" + tok + "{\\fn}" if f else tok)
    return ' '.join(out)


def _tidy(ws):
    """The speech model sometimes stretches a word over the silence next to it (a word 'lasting' 6 seconds). A word is as long as it takes to say: the stretch is trimmed away.
    A stretched word that comes right after a pause was said at its END (the pause is before it); any other was said at its start."""
    out = []
    for i, w in enumerate(ws):
        s, e = float(w["s"]), float(w["e"])
        cap = min(1.3, 0.4 + 0.1 * len(w["w"]))
        if e - s > cap:
            first = i == 0 or s - float(ws[i - 1]["e"]) > 0.3
            if first and (i + 1 < len(ws) and float(ws[i + 1]["s"]) - e < 0.3):
                s = e - cap
            else:
                e = s + cap
        out.append(dict(w, s=round(s, 2), e=round(e, 2)))
    return out


def _rtl(g):
    try:
        import langkit
        return all(langkit.script_of(x["w"]) == "arabic" for x in g)
    except Exception:
        return False


def _upper(text, lang):
    try:
        import langkit
        return langkit.upper(text, lang)
    except Exception:
        return text.upper()


# Settings > Captions. line = Fontname..Shadow of the ASS "Cap" style (colours are &H00BBGGRR), hi = colour of the word being said (None = no highlight), n = words on screen at once.
YELLOW, GREEN = "&H0000E5FF", "&H0039FF4A"
STYLES = {
    "classic": {"label": "Classic", "line": "Arial Black,92,&H00FFFFFF,&H0000E5FF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,7,3", "hi": YELLOW, "n": 3, "upper": True},
    "green": {"label": "Impact green", "line": "Impact,112,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,0,0,0,0,100,100,1,0,1,8,4", "hi": GREEN, "n": 3, "upper": True},
    "one": {"label": "One big word", "line": "Impact,160,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,0,0,0,0,100,100,1,0,1,10,4", "hi": YELLOW, "n": 1, "upper": True},
    "box": {"label": "Black box", "line": "Arial Black,76,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,3,14,0", "hi": YELLOW, "n": 3, "upper": True},
    "clean": {"label": "Clean subtitles", "line": "Arial,66,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,4,2", "hi": None, "n": 4, "upper": False},
    "bubble": {"label": "White bubble", "line": None, "hi": None, "n": 3, "upper": False},
}


def build_ass(words, s0, e0, hook, cap_y, title=None, caps='word', profanity=False, lang=None, style='classic'):
    st_ = STYLES.get(style) or STYLES["classic"]
    if style == 'bubble' and caps == 'word':
        caps = 'bubble'
    hdr = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,{st_['line'] or STYLES['classic']['line']},5,60,60,0,1
Style: Hook,Arial Black,68,&H00000000,&H00000000,&H00FFFFFF,&H00FFFFFF,-1,0,0,0,100,100,0,0,3,18,0,8,70,70,170,1
Style: TitleBox,Arial Black,66,&H00000000,&H00000000,&H00FFFFFF,&H00FFFFFF,-1,0,0,0,100,100,0,0,1,0,0,5,40,40,0,1
Style: TitleOut,Arial Black,96,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,9,2,8,50,50,0,1
Style: Bubble,Arial,58,&H00000000,&H00000000,&H00FFFFFF,&H00FFFFFF,-1,0,0,0,100,100,0,0,3,16,0,5,60,60,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    ev = []
    ws = _tidy([dict(w, w=clean(w["w"], profanity)) for w in words if s0 <= w["s"] < e0 and w["w"].strip(" -–—.,;:!?…<>\"'()[]")])  # a lone dash (speaker change) is not a caption word
    # groups of up to 3 words, break on punctuation or pauses
    groups, cur = [], []
    for w in ws:
        if cur and (len(cur) == st_["n"] or w["s"] - cur[-1]["e"] > 0.6 or cur[-1]["w"][-1:] in ".?!,"):
            groups.append(cur); cur = []
        cur.append(w)
    if cur:
        groups.append(cur)
    hook_end = 2.6 if hook else 0
    for gi, g in enumerate(groups):
        g_end = groups[gi + 1][0]["s"] if gi + 1 < len(groups) else g[-1]["e"] + 0.4
        g_end = min(g_end, g[-1]["e"] + 0.8)
        for k, w in enumerate(g):
            a = w["s"] - s0; b = (g[k + 1]["s"] - s0) if k + 1 < len(g) else g_end - s0
            if b <= a:
                continue
            parts = []
            for j, x in enumerate(g):
                t = _fonts(esc(_upper(x["w"], lang) if st_["upper"] else x["w"]))
                parts.append("{\\c" + st_["hi"] + "&}" + t + "{\\c&H00FFFFFF&}" if j == k and st_["hi"] else t)
            pop = "{\\fscx112\\fscy112\\t(0,90,\\fscx100\\fscy100)}" if k == 0 else ""
            fit = f"{{\\fs{1700 // len(g[0]['w'])}}}" if st_['n'] == 1 and len(g[0]['w']) > 10 else ""  # one huge word cannot wrap: a long one is made smaller
            if _rtl(g):
                parts.reverse()  # this ffmpeg lays words out left to right: Arabic lines are put in reading order by hand
            if caps == 'bubble':
                if k == 0:
                    txt = _fonts(esc(' '.join(x['w'] for x in (g[::-1] if _rtl(g) else g)))).strip()
                    txt = txt[:1].upper() + txt[1:]
                    ev.append(f"Dialogue: 0,{ts(a)},{ts(g_end - s0)},Bubble,,0,0,0,,{{\\pos({W // 2},{cap_y})}}{pop}{txt}")
                continue
            ev.append(f"Dialogue: 0,{ts(a)},{ts(b)},Cap,,0,0,0,,{{\\pos({W // 2},{cap_y})}}{pop}{fit}{' '.join(parts)}")
    if title:  # reaction title: (style, text, y, seconds)
        st, text, ty, secs = title
        end = (e0 - s0) if secs <= 0 else secs
        if st == 'outline':  # big caps; one key word (GTA 6 if present, else the longest word) in yellow like the reference style
            text = text.upper()
        lines = [_fonts(ln) for ln in wrap(esc(text), 26 if st == 'box' else 24)]
        body = '\\N'.join(lines)
        if st == 'outline':
            key = 'GTA 6' if 'GTA 6' in body else max(body.replace('\\N', ' ').split(), key=len, default='')
            if key:
                body = body.replace(key, "{\\c&H0000E5FF&}" + key + "{\\c&H00FFFFFF&}", 1)
        if st == 'box':
            ev.append(f"Dialogue: 2,{ts(0)},{ts(end)},TitleBox,,0,0,0,,{{\\pos({W // 2},{ty})}}{body}")
        else:
            ev.append(f"Dialogue: 2,{ts(0)},{ts(end)},TitleOut,,0,0,0,,{{\\pos({W // 2},{ty})\\an8}}{body}")
        hook = ''
    if hook:
        ev.append(f"Dialogue: 1,{ts(0)},{ts(hook_end)},Hook,,0,0,0,,{{\\fad(0,180)\\fscx92\\fscy92\\t(0,120,\\fscx100\\fscy100)}}{_fonts(esc(hook))}")
    return hdr + "\n".join(ev) + "\n"


def style_preview(name, png):
    """A picture of one caption style, drawn by the same code and renderer as the real clips (Settings > Captions)."""
    import subprocess
    png = Path(png); png.parent.mkdir(parents=True, exist_ok=True)
    words = [{"w": w, "s": i * 0.4, "e": i * 0.4 + 0.4} for i, w in enumerate(["That", "was", "insane", "bro"])]
    ass = png.with_suffix(".ass")
    ass.write_text(build_ass(words, 0.0, 2.0, "", 960, style=name), encoding="utf-8")
    at = 0.2 if STYLES[name]["n"] == 1 else 0.6  # a moment with the highlight on a word in the middle
    r = subprocess.run([tool("ffmpeg"), "-y", "-v", "error", "-f", "lavfi", "-i", f"gradients=s={W}x{H}:c0=0x3a2a6a:c1=0x1d5a63:x0=0:y0=760:x1={W}:y1=1160:speed=0.00001:d=2",
                        "-vf", f"ass={ass.name},crop={W}:400:0:760,scale=540:200", "-ss", str(at), "-frames:v", "1", png.name],
                       cwd=png.parent, capture_output=True, timeout=60, creationflags=0x08000000 if sys.platform == "win32" else 0)
    ass.unlink(missing_ok=True)
    if r.returncode or not png.exists():
        raise RuntimeError(r.stderr.decode("utf-8", "replace")[-200:])
    return png


CAP_Y = {"fill": 1380, "blur": 1460, "facecam": 1120, "react": 1560}
TOP = 730  # react layout: face panel height = seam y (even)
GAME_H = H - TOP  # 1190


def even(n):
    return int(n) // 2 * 2


def webcam_ok(r):
    """Is what find_cam() found really the streamer's webcam, not a face that belongs to the game (an NPC, a photo in a phone app)? Returns (ok, why not).
    A webcam overlay: sits at the side or on an edge of the screen, stays put, and shows the same face the whole time. If in doubt the caller uses the blur layout."""
    mode = r.get('mode')
    if mode == 'face':
        fx, fy, fw, fh = [float(v) for v in r['face']]
        cx = fx + fw / 2
        if 0.30 < cx < 0.70:
            return False, f"the face sits in the middle of the screen ({cx:.0%} across)"
        tr = r.get('face_track') or []
        if len(tr) < 6:
            return False, "the face was not seen steadily enough"
        xs, ys = [float(t['cx']) for t in tr], [float(t['cy']) for t in tr]
        mean = lambda a: sum(a) / len(a)
        sd = lambda a: (sum((v - mean(a)) ** 2 for v in a) / len(a)) ** 0.5
        if sd(xs) > 0.05 or sd(ys) > 0.06:
            return False, "the face moves around the screen (a game character, not a fixed webcam)"
    elif mode == 'cam':
        x, y, w, h = [float(v) for v in r['box']]
        if not (x < 0.10 or x + w > 0.90 or y < 0.10 or y + h > 0.90):
            return False, "the box floats in the middle of the screen (a game interface, not a webcam)"
    return True, ""


def panel_crop(box, face, sw, sh, ph=int(H * 0.38), zoom=3.4):
    """The webcam panel of the 'facecam' layout: a crop of the SAME shape as the panel, centred on the face, face about 30% of the panel height (head and
    hair fit, nothing cut in half), kept inside the detected cam box when it fits there (so chat lines or the game next to the webcam stay out).
    box / face are fractions of the source frame; returns (w, h, x, y) in source pixels."""
    A = W / ph
    bx, by, bw, bh = box[0] * sw, box[1] * sh, box[2] * sw, box[3] * sh
    m = 0.10  # a little of what lies behind / next to the webcam is fine (the streamer's choice), a squeezed or cut head is not: the box may grow 10% each side
    bx2, by2 = max(0, bx - m * bw), max(0, by - m * bh)
    bw, bh = min(sw, bx + bw + m * bw) - bx2, min(sh, by + bh + m * bh) - by2
    bx, by = bx2, by2
    fx, fy, fw, fh = face[0] * sw, face[1] * sh, face[2] * sw, face[3] * sh
    ch = fh * zoom  # the face is about 30% of the panel height: head, shoulders and some room around it, not a close-up
    cw = ch * A
    if cw > bw or ch > bh:  # bigger than the cam box: shrink to fit inside it...
        s = min(bw / cw, bh / ch); cw, ch = cw * s, ch * s
    if ch < fh * 2.6:  # ...but never so tight that the head is cut: then take a little from outside the box
        ch = fh * 2.6; cw = ch * A
    if cw > sw:
        cw = sw; ch = cw / A
    if ch > sh:
        ch = sh; cw = ch * A
    x0, y0 = fx + fw / 2 - cw / 2, fy + fh / 2 - 0.46 * ch  # the face sits a bit above the middle: room for hair on top
    lx, hx = (bx, bx + bw - cw) if cw <= bw else (0, sw - cw)
    ly, hy = (by, by + bh - ch) if ch <= bh else (0, sh - ch)
    x0 = min(max(x0, lx), max(lx, hx)); y0 = min(max(y0, ly), max(ly, hy))
    x0 = min(max(x0, 0), sw - cw); y0 = min(max(y0, 0), sh - ch)
    ev = lambda v: int(v) // 2 * 2
    return ev(cw), ev(ch), ev(x0), ev(y0)


def pull_late_words(words, speech, tol=0.15):
    """The speech recognition sometimes stamps the first word after a pause late (the caption then appears after the voice). Each time speech starts again after a quiet moment,
    the first word near it that begins more than `tol` seconds late is moved to that start. Words are only ever moved EARLIER. speech = [(start, end)] in the same clock
    as the words; returns a new list."""
    out = [dict(w) for w in words]
    prev_end = None
    for on, off in speech:
        quiet_before = prev_end is None or on - prev_end >= 0.4
        prev_end = off
        if not quiet_before:
            continue
        i = next((i for i, w in enumerate(out) if on - 0.3 <= w["s"] <= min(off, on + 1.2)), None)
        if i is not None and out[i]["s"] > on + tol and (i == 0 or out[i - 1]["s"] < on):
            out[i]["s"] = round(on, 2)
            if i and out[i - 1]["e"] > on:
                out[i - 1]["e"] = round(on, 2)
    return out


def retime(words, heard):
    """The words of the transcript with the times of a second, accurate listen (heard) to just this clip. The text stays: only matched words move; a word the
    second listen did not match stays where it is when that still fits between its neighbours, else it goes right before the next one (never early).
    Less than 3 in 10 matched = the two do not agree: nothing is changed."""
    import difflib, re
    norm = lambda w: re.sub(r"\W", "", w["w"].lower())
    sm = difflib.SequenceMatcher(None, [norm(w) for w in words], [norm(w) for w in heard], autojunk=False)
    hit = {i + k: heard[j + k] for i, j, n in sm.get_matching_blocks() for k in range(n) if abs(words[i + k]["s"] - heard[j + k]["s"]) < 8}  # the same word far away is another saying of it
    if len(hit) < max(2, 0.3 * len(words)):
        return words
    out = [dict(w, s=hit[i]["s"], e=hit[i]["e"]) if i in hit else dict(w) for i, w in enumerate(words)]
    i = 0
    while i < len(out):
        if i in hit:
            i += 1; continue
        j = i
        while j < len(out) and j not in hit:
            j += 1
        lo = out[i - 1]["e"] if i else float("-inf")
        hi = out[j]["s"] if j < len(out) else float("inf")
        if not all(lo - 0.1 <= out[k]["s"] <= hi for k in range(i, j)):
            step = 0.3
            if hi != float("inf"):
                a = max(lo, hi - step * (j - i)); step = max(0.0, hi - a) / (j - i)
            else:
                a = lo
            for k in range(i, j):
                out[k]["s"] = round(a + step * (k - i), 2); out[k]["e"] = round(a + step * (k - i + 1), 2)
        i = j
    return out


def listen_again(video, s0, e0):
    """Word times of just this clip from the normal speech engine (it skips silence before timing the words, which the graphics-card engine does not)."""
    import subprocess
    import numpy as np
    import ctranslate2
    from common import load_whisper, whisper_size
    r = subprocess.run([tool("ffmpeg"), "-v", "error", "-ss", f"{s0:.3f}", "-to", f"{e0:.3f}", "-i", str(video), "-ac", "1", "-ar", "16000", "-f", "s16le", "-"], capture_output=True, timeout=120)
    pcm = np.frombuffer(r.stdout, np.int16).astype(np.float32) / 32768
    model = load_whisper("cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu", whisper_size())
    segs, _ = model.transcribe(pcm, word_timestamps=True, vad_filter=True, condition_on_previous_text=False)
    return [{"w": w.word.strip(), "s": round(s0 + w.start, 2), "e": round(s0 + w.end, 2)} for s in segs for w in (s.words or [])]


def speech_starts(video, s0, e0):
    """[(start, end)] of speech between s0 and e0 of the video, in the video's clock (the voice detector that comes with the speech recognition)."""
    import subprocess
    import numpy as np
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    r = subprocess.run([tool("ffmpeg"), "-v", "error", "-ss", f"{s0:.3f}", "-to", f"{e0:.3f}", "-i", str(video), "-ac", "1", "-ar", "16000", "-f", "s16le", "-"], capture_output=True, timeout=120)
    pcm = np.frombuffer(r.stdout, np.int16).astype(np.float32) / 32768
    return [(s0 + x["start"] / 16000, s0 + x["end"] / 16000) for x in get_speech_timestamps(pcm, VadOptions(min_silence_duration_ms=400, speech_pad_ms=0))]


def group_crop(faces, sw, sh, ph=int(H * 0.38)):
    """The webcam panel when two or three people sit in the webcam: one crop of the panel's shape that holds all of them (shoulders included), instead of a close-up of
    one face with the others cut off. faces are fractions of the source frame; returns (w, h, x, y) in source pixels."""
    A = W / ph
    x0 = min(f[0] for f in faces) * sw; x1 = max(f[0] + f[2] for f in faces) * sw
    y0 = min(f[1] for f in faces) * sh; y1 = max(f[1] + f[3] for f in faces) * sh
    fw = max(f[2] for f in faces) * sw; fh = max(f[3] for f in faces) * sh
    x0, x1 = x0 - 0.9 * fw, x1 + 0.9 * fw          # room for the shoulders either side
    y0, y1 = y0 - 0.8 * fh, y1 + 1.6 * fh          # hair above, chest below
    cw, ch = x1 - x0, y1 - y0
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    if cw / ch < A:
        cw = ch * A
    else:
        ch = cw / A
    if cw > sw:
        cw = sw; ch = cw / A
    if ch > sh:
        ch = sh; cw = ch * A
    nx = min(max(cx - cw / 2, 0), sw - cw); ny = min(max(cy - ch / 2, 0), sh - ch)
    ev = lambda v: int(v) // 2 * 2
    return ev(cw), ev(ch), ev(nx), ev(ny)


CAM_CLEAN = "hqdn3d=2:1.5:3:3"      # light noise cleanup of the webcam picture before it is enlarged (webcams are grainy)
CAM_SHARP = "unsharp=5:5:0.5:3:3:0.0"  # a little sharpening after the enlargement (picture only, no colour change)


def video_filter(layout, cam, ass, band=None, cam_side='right', src=None, game_x=None, face_expr=None, fc=None, crop_x=None):
    """Layout + burned-caption filter graph ending in [vo]. Reused by translate.py."""
    if layout == "fill":
        v = f"[0:v]scale=-2:{H},crop={W}:{H}[v]"
    elif layout == "blur":
        v = (f"[0:v]split[a][b];[a]scale=-2:{H},crop={W}:{H},boxblur=24:2,eq=brightness=-0.08[bg];"
             f"[b]crop=iw*0.75:ih{'' if crop_x is None else f':iw*{crop_x:.4f}:0'},scale={W}:-2:flags=lanczos[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2-80[v]")
    elif layout == 'react':
        sw, sh = src
        if face_expr:  # tracked face crop (no cam frame)
            cw, chh, ex, ey = face_expr
            top = f"crop={cw}:{chh}:{ex}:{ey}"
        else:
            x, y, w, h = map(float, cam.split(':'))
            cw, chh = even(sw * w), even(sh * h)
            top = f"crop={cw}:{chh}:{even(sw * x)}:{even(sh * y)}"
        gw = even(sw * GAME_H / sh) if sw * GAME_H / sh >= W else W
        gx = game_x if game_x is not None else ((gw - W) if cam_side == 'left' else 0)
        v = (f"[0:v]split[a][b];[a]{CAM_CLEAN},{top},scale={W}:{TOP}:force_original_aspect_ratio=increase:flags=lanczos,crop={W}:{TOP},{CAM_SHARP},setsar=1[cam];"
             f"[b]scale={gw}:{GAME_H},crop={W}:{GAME_H}:{even(gx)}:0,setsar=1[game];[cam][game]vstack[v]")
        if band:
            y0, bh, secs = band
            en = f":enable='lte(t,{secs})'" if secs > 0 else ''
            v = v[:-3] + f"[v0];[v0]drawbox=x=0:y={y0}:w=iw:h={bh}:color=white@1:t=fill{en}[v]"
    elif fc:  # facecam with a known face: a face-centred crop in the panel's own shape
        ph = int(H * 0.38)
        v = (f"[0:v]split[a][b];[a]{CAM_CLEAN},crop={fc[0]}:{fc[1]}:{fc[2]}:{fc[3]},scale={W}:{ph}:flags=lanczos,{CAM_SHARP},setsar=1[cam];"
             f"[b]scale=-2:{H - ph},crop={W}:{H - ph}[game];[cam][game]vstack[v]")
    else:
        x, y, w, h = map(float, cam.split(":"))
        # as before: webcam zoomed on top, the whole game centred below. The webcam stays visible in the corner of the game part (no blur patch).
        v = (f"[0:v]split[a][b];[a]{CAM_CLEAN},crop=iw*{w}:ih*{h}:iw*{x}:ih*{y},scale={W}:{int(H * 0.38)}:force_original_aspect_ratio=increase:flags=lanczos,"
             f"crop={W}:{int(H * 0.38)},{CAM_SHARP}[cam];[b]scale=-2:{H - int(H * 0.38)},crop={W}:{H - int(H * 0.38)}[game];[cam][game]vstack[v]")
    sub = str(ass).replace("\\", "/").replace(":", "\\:")
    # pad+crop guarantees exactly WxH even if a layout's pieces round to 1-2 px short/long (facecam gave 1080x1918)
    return v + f";[v]pad={W}:{H}:0:0:black,crop={W}:{H}:0:0,fps=30,subtitles='{sub}'[vo]"


def game_offset(video, s0, e0, src, cam_box):
    """Pick the x offset of the 1080-wide game crop that avoids static overlays (viewer counters,
    alerts, chat boxes) and the webcam. Static = pixels that barely change across sampled frames
    but carry edges (text/graphics)."""
    try:
        import cv2, numpy as np
    except ImportError:
        return None
    sw, sh = src
    gw = even(sw * GAME_H / sh)
    if gw <= W:
        return 0
    cap = cv2.VideoCapture(str(video)); frames = []
    for k in range(12):
        cap.set(cv2.CAP_PROP_POS_MSEC, (s0 + (e0 - s0) * (k + 0.5) / 12) * 1000)
        ok, f = cap.read()
        if ok:
            frames.append(cv2.resize(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), (gw, GAME_H)).astype(np.float32))
    cap.release()
    if len(frames) < 4:
        return None
    st = np.stack(frames)
    std = st.std(0); med = np.median(st, 0)
    edges = cv2.Canny(med.astype(np.uint8), 60, 160) > 0
    bad = (std < 6) & cv2.dilate(edges.astype(np.uint8), np.ones((9, 9), np.uint8)).astype(bool)
    x, y, w, h = cam_box  # the cam itself also counts as overlay
    bad[int(y * GAME_H):int((y + h) * GAME_H), int(x * gw):int((x + w) * gw)] = True
    col = bad.sum(0).astype(np.float64); cs = np.concatenate([[0], np.cumsum(col)])
    best, bx = None, 0
    camcols = np.zeros(gw); camcols[int(x * gw):int((x + w) * gw)] = 1; cc = np.concatenate([[0], np.cumsum(camcols)])
    for ox in range(0, gw - W + 1, 8):
        # never show the cam twice; otherwise stay near the centre (game subtitles and action sit there),
        # moving off-centre only when that clearly removes a static overlay (counters, alerts, chat)
        if cc[ox + W] - cc[ox] > 0 and (cc[-1] < gw - W):
            continue
        cost = (cs[ox + W] - cs[ox]) * 0.2 + abs(ox - (gw - W) / 2) * GAME_H * 0.05
        if best is None or cost < best:
            best, bx = cost, ox
    return bx


def caption_goal(cfg, translate_to, trusted_lang, heard):
    """The language the captions must be translated into, or None. Settings > Captions "force a language" wins: every clip not already in it. Otherwise only
    translate_to (the "translate English videos" choice), and only for speech that is surely English."""
    force = cfg.get("caption_force")
    if force:
        return force if heard != force else None
    return translate_to if translate_to and trusted_lang == "en" and translate_to != "en" else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("job"); ap.add_argument("--pick", type=int, default=1)
    ap.add_argument("--layout", choices=["fill", "blur", "facecam", "react"], default="blur")
    ap.add_argument("--title", default="", help="reaction title, e.g. 'Speed REALIZED why GTA 6 took 13 YEARS'")
    ap.add_argument("--title-style", choices=["box", "outline"], default="box")
    ap.add_argument("--title-secs", type=float, default=0, help="0 = whole clip")
    ap.add_argument("--captions", choices=["word", "bubble", "none"], default="word")
    ap.add_argument("--hook", default="")
    ap.add_argument("--caption-style", choices=list(STYLES), help="default: Settings > Captions")
    ap.add_argument("--caption-lang", help="translate the captions into this language code (Settings > Caption language); the audio stays as it is")
    ap.add_argument("--allow-profanity", action="store_true", help="keep swear words in captions (slurs are always masked)")
    ap.add_argument("--cam", default="auto", help="auto (find the webcam) or x:y:w:h fractions")
    ap.add_argument("--start", type=float); ap.add_argument("--end", type=float)
    a = ap.parse_args()
    d = Path(a.job); c = load_json(d / "candidates.json")
    pick = next(x for x in c["candidates"] if x["n"] == a.pick)
    s0 = a.start if a.start is not None else pick["start"]; e0 = a.end if a.end is not None else pick["end"]
    words = load_json(d / "transcript.json")
    out = d / "edits"; out.mkdir(exist_ok=True)
    layout, cam, side = a.layout, a.cam, 'right'
    face_expr, face_frac, gfaces = None, None, None
    if layout in ('react', 'facecam') and cam == 'auto':
        from facecam import find_cam
        r = find_cam(c['source'], s0, e0)
        if r.get('mode') in ('cam', 'face'):  # game characters and photos inside the game have faces too: only a face that behaves like a real webcam counts
            ok_cam, why_not = webcam_ok(r)
            if not ok_cam:
                print(f"facecam: not a streamer webcam ({why_not}); using the blur layout")
                r = {'mode': 'none', 'reason': why_not}
        if layout == 'react' and r.get('mode') not in ('cam', 'face'):
            sys.exit(f"skipped: no streamer face over gameplay in this moment ({r.get('mode')}: {r.get('reason', '')}). "
                     "React clips need the game on screen with the cam as a separate box. Pick another moment or stream.")
        if layout == 'react':
            from facecam import has_gameplay, face_crop_expr
            if not has_gameplay(c['source'], s0, e0, r['box']):
                sys.exit("skipped: the area outside the webcam is not gameplay (same scene or no game on screen). "
                         "Pick a moment where GTA 6 is on screen.")
            if r.get('mode') == 'face' and r.get('face_track'):
                from common import ffprobe as _fp
                _vs = [x for x in _fp(c['source'])['streams'] if x.get('codec_type') == 'video'][0]
                from facecam import inner_edges
                sw_, sh_ = int(_vs['width']), int(_vs['height'])
                bnd = inner_edges(c['source'], s0, e0, r['face'], sw_, sh_)
                print(f'facecam: cam borders L{bnd[0]} T{bnd[1]} R{bnd[2]} B{bnd[3]} px')
                fe = face_crop_expr(r['face_track'], sw_, sh_, W, TOP, bounds=bnd)
                face_expr = (fe['w'], fe['h'], fe['x'], fe['y'])
                print(f"facecam: no clean cam frame, tracking the face ({r.get('summary', '')})")
        if r.get('mode') in ('cam', 'face'):
            bx = [float(v) for v in r['box']]; mode = r['mode']
            if (bx[2] > 0.5 or bx[3] > 0.5) and r.get('face'):  # implausibly large "webcam" (detector took part of the game): rebuild from the face itself
                bx = [float(v) for v in r['face']]; mode = 'face'
                print(f"facecam: detected cam box was too large ({r['box']}), using the detected face instead")
            if mode == 'face' and bx[2] < 0.12:  # a bare face box (a box 12-22% wide is already a webcam-sized crop: widening it took in the game, as with xQc's corner cam): widen it so it is not a blurry close-up (find_cam's face box is already a ~30% crop; widening that again covered 78% of the screen)
                cx, cy = bx[0] + bx[2] / 2, bx[1] + bx[3] / 2
                bw, bh = min(1.0, bx[2] * 2.6), min(1.0, bx[3] * 2.2)
                bx = [min(max(0.0, cx - bw / 2), 1 - bw), min(max(0.0, cy - bh / 2), 1 - bh), bw, bh]
            cam = ':'.join(f'{v:.4f}' for v in bx)
            face_frac = r.get('face')
            gfaces = r.get('faces')  # two or three people in the webcam
            side = 'left' if r['box'][0] + r['box'][2] / 2 < 0.5 else 'right'
            print(f"facecam: {r.get('mode')} box {cam} ({r.get('summary', '')})")
        else:
            print(f"facecam: no stable face found ({r.get('reason', '')}), using the blur layout")
            layout = 'blur'
    elif layout in ('react', 'facecam') and cam != 'auto':
        side = 'left' if float(cam.split(':')[0]) + float(cam.split(':')[2]) / 2 < 0.5 else 'right'
    cap_y = CAP_Y[layout]
    title, band = None, None
    if a.title and layout in ('react', 'facecam'):  # facecam: outline title on the seam (face panel above, game below), like the reference style
        n = len(wrap(a.title, 26 if a.title_style == 'box' else 24))
        if a.title_style == 'box' and layout == 'react':
            bh = n * 78 + 44
            band = (TOP - bh // 2, bh, a.title_secs)
            title = ('box', a.title, TOP, a.title_secs)
        else:
            title = ('outline', a.title, TOP + 40, a.title_secs)
    if title and layout == 'facecam':
        cap_y = 1500  # keep the word captions clear of the seam title
    ass = out / f"clip_{a.pick}.ass"
    try:
        cfg = load_json(Path(__file__).resolve().parent.parent / "autopost_config.json")
    except Exception:
        cfg = {}
    caps = a.captions
    lang_code, captions_off, info_lang = None, None, None
    try:
        import langkit
        lf = d / "lang.json"
        info = info_lang = load_json(lf) if lf.exists() else None
        lang_code = (info or {}).get("language") if langkit.trusted(info) else None
        if caps != 'none' and info:
            plan = langkit.caption_plan(info, [w for w in words if s0 <= w["s"] < e0])
            if not plan["captions"]:
                caps, captions_off = 'none', plan["reason"]
                print(f"captions: {plan['reason']}: leaving the captions off")
    except Exception as ex:
        print(f"captions: language check skipped ({str(ex)[:60]})")
    cap_words = words if caps != 'none' else []
    if cap_words:
        try:  # the graphics-card speech engine puts words into the silence before they are said: take the times from a second listen to this clip
            import gpu_speech
            if gpu_speech.want_vulkan():
                near = [w for w in words if s0 - 6 <= w["s"] < e0]
                words = sorted([w for w in words if not s0 - 6 <= w["s"] < e0] + retime(near, listen_again(c['source'], s0, e0)), key=lambda w: w["s"])
                cap_words = words
        except Exception as ex:
            print(f"captions: second timing listen skipped ({str(ex)[:60]})")
        try:  # captions that appear late after a pause are pulled back to where the voice really starts
            words = pull_late_words(words, speech_starts(c['source'], s0, e0))
            cap_words = words
        except Exception as ex:
            print(f"captions: timing check skipped ({str(ex)[:60]})")
    heard = lang_code or ((info_lang or {}).get("language"))
    target = caption_goal(cfg, a.caption_lang, lang_code, heard)
    if cap_words and target:
        try:
            import captions_translate, textutil
            tw = captions_translate.translate_words([w for w in words if s0 <= w["s"] < e0 and w["w"]], textutil.LANGS.get(target, target), cfg)
            if tw:
                cap_words, lang_code = tw, target
                print(f"captions: translated into {target}")
            else:
                print("captions: translation unavailable (no AI set up or no valid answer): keeping the original captions")
        except Exception as ex:
            print(f"captions: translation skipped ({str(ex)[:60]})")
    ass.write_text(build_ass(cap_words, s0, e0, "", cap_y, title=title, caps=caps, profanity=a.allow_profanity, lang=lang_code,
                             style=a.caption_style or cfg.get("caption_style") or "classic"), encoding="utf-8")
    src = None; gx = None
    if layout == 'react':
        from common import ffprobe
        vs = [x for x in ffprobe(c['source'])['streams'] if x.get('codec_type') == 'video'][0]
        src = (int(vs['width']), int(vs['height']))
        gx = game_offset(c['source'], s0, e0, src, [float(t) for t in cam.split(':')])
    fc = None
    if layout == 'facecam' and face_frac:
        try:
            from common import ffprobe as _fp
            _vs = [x for x in _fp(c['source'])['streams'] if x.get('codec_type') == 'video'][0]
            if gfaces and len(gfaces) >= 2:
                fc = group_crop(gfaces, int(_vs['width']), int(_vs['height']))
                print(f"facecam: {len(gfaces)} people in the webcam: one panel crop holding all of them {fc}")
            else:
                fc = panel_crop([float(t) for t in cam.split(':')], face_frac, int(_vs['width']), int(_vs['height']), zoom=3.4 if r.get('mode') == 'cam' else 2.9)  # no clean cam border found: a bit tighter so less of the game around a small corner cam shows
                print(f"facecam: face-centred panel crop {fc}")
        except Exception as ex:
            print(f"facecam: face-centred crop not possible ({str(ex)[:60]}), using the cam box")
    blur_x = None
    if layout == 'blur' and a.layout == 'blur':  # the blurred layout crops 12.5% off each side: a webcam on that edge must not be shown half (polish 1)
        try:
            import pick_rules as PR
            cb = None
            if cam == 'auto':
                from facecam import find_cam
                rr = find_cam(c['source'], s0, e0)
                if rr.get('mode') in ('cam', 'face') and webcam_ok(rr)[0]:
                    cb = [float(v) for v in rr['box']]
                    if rr['mode'] == 'face' and cb[2] < 0.12:
                        cx_, cw_ = cb[0] + cb[2] / 2, min(1.0, cb[2] * 2.6)
                        cb = [min(max(0.0, cx_ - cw_ / 2), 1 - cw_), cb[1], cw_, cb[3]]
            elif cam.count(':') == 3:
                cb = [float(t) for t in cam.split(':')]
            blur_x = PR.blur_crop_x(cb) if cb else None
            if blur_x is not None:
                print(f"blur: a webcam sits on the edge ({cb[0]:.2f}-{cb[0] + cb[2]:.2f}): the crop starts at {blur_x:.2f} so it is not cut in half")
        except Exception as ex:
            print(f"blur: webcam check skipped ({str(ex)[:60]})")
    v = video_filter(layout, cam, ass, band=band, cam_side=side, src=src, game_x=gx, face_expr=face_expr, fc=fc, crop_x=blur_x)
    mp4 = out / f"clip_{a.pick}.mp4"
    dur = max(1.0, e0 - s0)  # a short fade-out (picture + sound) so the clip ends on purpose instead of looking like a random cut
    vmap = "[vo]"
    if v.rstrip().endswith("[vo]") and dur > 6:
        v = v.rstrip() + f";[vo]fade=t=out:st={dur - 0.3:.2f}:d=0.3[vf]"; vmap = "[vf]"
    run([tool("ffmpeg"), "-y", "-v", "error", "-ss", f"{s0:.2f}", "-to", f"{e0:.2f}", "-i", c["source"],
         "-filter_complex", v, "-map", vmap, "-map", "0:a?", "-af", f"loudnorm=I=-14:TP=-1.5:LRA=11,afade=t=out:st={dur - 0.35:.2f}:d=0.35",
         "-c:v", "libx264", "-preset", "slow", "-crf", "17", "-maxrate", "10M", "-bufsize", "20M", "-profile:v", "high", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
         "-ar", "48000", "-movflags", "+faststart", str(mp4)])
    info = c.get("info", {})
    save_json(out / f"clip_{a.pick}.json", {"file": str(mp4), "start": s0, "end": e0, "layout": layout, "hook": a.hook or a.title, "title": a.title, "cam": cam,
                                            "source_url": info.get("webpage_url"), "source_title": info.get("title"),
                                            "source_channel": info.get("channel") or info.get("uploader"),
                                            **({"captions_off": captions_off} if captions_off else {})})
    print(mp4)


if __name__ == "__main__":
    main()

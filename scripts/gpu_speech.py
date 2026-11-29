"""Optional faster speech recognition on a graphics card (Settings > Faster speech recognition). NOTHING here runs or downloads by itself: every download starts from a
button the user presses after reading what it is. Two routes:
  NVIDIA  - NVIDIA's own CUDA libraries from PyPI (pip), which the normal speech engine (faster-whisper) then uses automatically.
  Vulkan  - works on AMD, Intel and NVIDIA cards. whisper.cpp has no official Windows download, so this uses an UNOFFICIAL community build (pinned below by size and SHA-256:
            a different file is refused) plus the official Whisper model files from Hugging Face. If anything fails, Clippy silently goes on with the CPU.
"""
import hashlib, json, os, re, shutil, subprocess, sys, tempfile, time, urllib.request, zipfile
from pathlib import Path

R = Path(os.environ.get("CLIP_DESK_HOME") or Path(__file__).resolve().parent.parent)
GPU_DIR = R / "gpu"
VK_DIR = GPU_DIR / "whisper-vulkan"
MODEL_DIR = GPU_DIR / "models"
STATE = R / "gpu_state.json"   # what an install is doing right now (the dashboard polls it)
NOWIN = 0x08000000

VK_PROGRAM = {"url": "https://github.com/jerryshell/whisper.cpp-windows-vulkan-bin/releases/download/v1.0.0/whisper.cpp-windows-vulkan.zip",
              "size": 18340920, "sha256": "a5d408c72e460433b39875f74a0b6e27e60a3724301d478fe9873db7ff4098e0",
              "source": "github.com/jerryshell/whisper.cpp-windows-vulkan-bin, release v1.0.0 (an unofficial community build of whisper.cpp)"}
VK_MODELS = {"small": {"file": "ggml-small.bin", "size": 487601967, "sha256": "1be3a9b2063867b937e64e2ec7483364a79917e157fa98c5d94b5c1fffea987b"},
             "medium": {"file": "ggml-medium.bin", "size": 1533763059, "sha256": "6c14d5adee5f86394037b4e4e8b59f1673b6cee10e3cf0b11bbdbee79c156208"}}
MODEL_URL = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/"   # the official Whisper models in whisper.cpp format
NVIDIA_PACKAGES = ["nvidia-cublas-cu12", "nvidia-cudnn-cu12"]   # NVIDIA's own packages on PyPI (about 1 GB together)


def info():
    """What the dashboard shows before anything is downloaded."""
    return {"vulkan_source": VK_PROGRAM["source"], "vulkan_program_mb": round(VK_PROGRAM["size"] / 1e6), "vulkan_models_mb": {k: round(v["size"] / 1e6) for k, v in VK_MODELS.items()},
            "nvidia_packages": NVIDIA_PACKAGES, "nvidia_mb": 1000}


def hardware():
    """Names of the graphics cards (Windows), and whether one is NVIDIA. Never raises."""
    names = []
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", "(Get-CimInstance Win32_VideoController).Name"], capture_output=True, text=True, timeout=20, creationflags=NOWIN)
        names = [x.strip() for x in r.stdout.splitlines() if x.strip()]
    except Exception:
        pass
    return {"gpus": names, "nvidia": any("nvidia" in n.lower() for n in names)}


# ---------- shared: pinned, verified downloads ----------

def set_state(**kw):
    s = {"what": "", "pct": 0, "msg": "", "done": False, "error": ""}
    try:
        s.update(json.loads(STATE.read_text(encoding="utf-8")))
    except Exception:
        pass
    s.update(kw)
    s["ts"] = time.time()
    STATE.write_text(json.dumps(s), encoding="utf-8")


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download(url, dest, size, sha256, progress=None, opener=None):
    """Download https://... to dest, then check size and SHA-256 against the pinned values. A file that does not match is deleted and an error is raised."""
    if not url.startswith("https://"):
        raise ValueError("only https downloads are allowed")
    dest = Path(dest); dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    got = 0
    try:
        with (opener or urllib.request.urlopen)(urllib.request.Request(url, headers={"User-Agent": "Clippy"}), timeout=60) as r, open(part, "wb") as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                got += len(chunk)
                if got > size + (1 << 20):
                    raise ValueError("the file is bigger than expected")
                f.write(chunk)
                if progress:
                    progress(got / size)
        if got != size or sha256_of(part) != sha256:
            raise ValueError("the downloaded file is not the expected one (size or SHA-256 differs): it was deleted")
        os.replace(part, dest)
    finally:
        part.unlink(missing_ok=True)
    return dest


def safe_extract(zpath, dest, max_bytes=400 * 1024 * 1024):
    """Unzip, refusing anything that would land outside dest (zip-slip), absolute paths, and absurd sizes."""
    dest = Path(dest).resolve(); dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zpath) as z:
        total = 0
        for m in z.infolist():
            target = (dest / m.filename).resolve()
            if dest != target and dest not in target.parents:
                raise ValueError(f"unsafe path in the zip: {m.filename}")
            total += m.file_size
            if total > max_bytes:
                raise ValueError("the zip is bigger than expected")
        z.extractall(dest)


# ---------- NVIDIA ----------

def nvidia_dll_dirs():
    """The bin folders of NVIDIA's pip packages (cuBLAS, cuDNN) inside this Python environment."""
    out = []
    for p in sys.path:
        base = Path(p) / "nvidia"
        if base.is_dir():
            out += [str(d / "bin") for d in base.iterdir() if (d / "bin").is_dir()]
    return list(dict.fromkeys(out))


def add_nvidia_dlls():
    """Make the pip-installed NVIDIA libraries findable (Windows does not look in site-packages by itself). Called before a CUDA model is loaded."""
    for d in nvidia_dll_dirs():
        try:
            os.add_dll_directory(d)
        except (OSError, AttributeError):
            pass
        os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")


def nvidia_ready():
    dirs = nvidia_dll_dirs()
    have = " ".join(f.name.lower() for d in dirs for f in Path(d).glob("*.dll"))
    return "cublas64_12" in have and "cudnn" in have


def install_nvidia(py=None):
    """pip install NVIDIA's packages into this project's Python environment. Returns (ok, message)."""
    py = py or str(R / ".venv" / "Scripts" / "python.exe")
    set_state(what="nvidia", pct=5, msg="Downloading NVIDIA's CUDA libraries from PyPI (about 1 GB, this takes a few minutes)...", done=False, error="")
    try:
        # Clippy's network guard blocks everything but the sites it needs: PyPI is opened for this one pip call, which you started with a button
        r = subprocess.run([py, "-m", "pip", "install", "--disable-pip-version-check", *NVIDIA_PACKAGES], capture_output=True, text=True, timeout=3600, creationflags=NOWIN,
                           env={**os.environ, "CLIPPY_ALLOW_PYPI": "1"})
        ok = r.returncode == 0 and nvidia_ready()
        msg = "NVIDIA libraries installed: the speech recognition uses your NVIDIA card from the next run." if ok else "The install did not finish: " + (r.stderr or r.stdout)[-200:]
    except Exception as e:
        ok, msg = False, f"The install failed: {str(e)[:150]}"
    set_state(what="nvidia", pct=100, msg=msg, done=True, error="" if ok else msg)
    return ok, msg


# ---------- Vulkan (whisper.cpp) ----------

def vk_exe():
    for p in VK_DIR.rglob("whisper-cli.exe") if VK_DIR.is_dir() else []:
        return p
    return None


def vk_model_path(size):
    return MODEL_DIR / VK_MODELS[size]["file"]


def vk_ready(size="small"):
    m = VK_MODELS.get(size)
    return bool(m and vk_exe() and vk_model_path(size).exists() and vk_model_path(size).stat().st_size == m["size"])


def install_vulkan(sizes=("small",), opener=None):
    """Program (18 MB) + the model files asked for, each pinned and verified. Returns (ok, message)."""
    flags = ("CLIPPY_ALLOW_GITHUB", "CLIPPY_ALLOW_HF")   # Clippy's network guard opens GitHub and Hugging Face only while this install (started by a button) runs
    for f in flags:
        os.environ[f] = "1"
    try:
        return _install_vulkan(sizes, opener)
    finally:
        for f in flags:
            os.environ.pop(f, None)


def _install_vulkan(sizes, opener):
    try:
        if not vk_exe():
            set_state(what="vulkan", pct=2, msg="Downloading the Vulkan speech program (18 MB)...", done=False, error="")
            z = download(VK_PROGRAM["url"], GPU_DIR / "whisper-vulkan.zip", VK_PROGRAM["size"], VK_PROGRAM["sha256"], opener=opener)
            safe_extract(z, VK_DIR); z.unlink(missing_ok=True)
            if not vk_exe():
                raise ValueError("whisper-cli.exe was not found in the download")
        for i, s in enumerate(sizes):
            m = VK_MODELS[s]
            if vk_ready(s):
                continue
            set_state(what="vulkan", pct=5 + 90 * i // len(sizes), msg=f"Downloading the {s} speech model ({round(m['size'] / 1e6)} MB, official Whisper model)...")
            download(MODEL_URL + m["file"], vk_model_path(s), m["size"], m["sha256"],
                     progress=lambda f, i=i: set_state(pct=int(5 + 90 * (i + f) / len(sizes))), opener=opener)
        set_state(what="vulkan", pct=100, msg="Ready: tick \"Use the graphics card\" to switch it on.", done=True, error="")
        return True, "ready"
    except Exception as e:
        msg = f"The install did not finish: {str(e)[:160]}"
        set_state(what="vulkan", pct=100, msg=msg, done=True, error=msg)
        return False, msg


def remove_vulkan():
    shutil.rmtree(GPU_DIR, ignore_errors=True)
    STATE.unlink(missing_ok=True)


def parse_words(doc):
    """whisper.cpp's full JSON (made with one word per entry) -> ([{w, s, e}], language code). Bracketed non-speech marks like [MUSIC] are dropped; a piece without a leading
    space continues the word before it."""
    lang = str(((doc.get("result") or {}).get("language")) or "").lower() or None
    out = []
    for seg in doc.get("transcription") or []:
        t = str(seg.get("text") or "")
        off = seg.get("offsets") or {}
        if not t.strip() or re.fullmatch(r"\s*[\[(].*[\])]\s*", t) or off.get("to") is None:
            continue
        s, e = off["from"] / 1000.0, off["to"] / 1000.0
        if out and not t.startswith(" "):
            out[-1]["w"] += t.strip(); out[-1]["e"] = round(e, 2)
        else:
            out.append({"w": t.strip(), "s": round(s, 2), "e": round(e, 2)})
    return out, lang


def vk_transcribe(wav, size, threads=None, exe=None, model=None, runner=None):
    """Run whisper-cli on the graphics card. Returns (words, language). Raises on any problem: the caller goes on with the CPU."""
    exe = Path(exe) if exe else vk_exe()
    model = Path(model) if model else vk_model_path(size)
    if not exe or not exe.exists() or not model.exists():
        raise RuntimeError("the Vulkan speech program or model is not installed")
    base = Path(tempfile.mkdtemp()) / "out"
    cmd = [str(exe), "-m", str(model), "-f", str(wav), "-l", "auto", "-ojf", "-of", str(base), "--max-len", "1", "--split-on-word", "-np", "-t", str(threads or os.cpu_count() or 4)]
    r = (runner or subprocess.run)(cmd, capture_output=True, text=True, timeout=3 * 3600, creationflags=NOWIN, cwd=str(exe.parent))
    jf = Path(str(base) + ".json")
    if r.returncode != 0 or not jf.exists():
        raise RuntimeError("the Vulkan speech program failed: " + ((r.stderr or r.stdout or "")[-160:]))
    words, lang = parse_words(json.loads(jf.read_text(encoding="utf-8")))
    shutil.rmtree(base.parent, ignore_errors=True)
    return words, lang


def want_vulkan(cfg=None):
    """True only when the user switched 'Use the graphics card' on AND the program and the model for the size that would be used are installed."""
    try:
        if cfg is None:
            cfg = json.loads((R / "autopost_config.json").read_text(encoding="utf-8-sig"))
        if not cfg.get("use_vulkan"):
            return None
        langs = cfg.get("languages", ["en"])
        size = "small" if langs in (["en"], "en") else "medium"  # the same rule as the CPU engine: a bigger model for languages other than English
        return size if vk_ready(size) else None
    except Exception:
        return None

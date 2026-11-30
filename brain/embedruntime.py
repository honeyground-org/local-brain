"""Set up the local EmbeddingGemma service — ★one command, on any machine★ (2026-11-04).

## Why this exists

The local embedding engine (`engines.embeddinggemma`, §brain/localembed.py) needs a model service that
the core cannot import: a separate Python 3.11+ environment with `torch` and `sentence-transformers`,
a gated model that a person must accept on Hugging Face, a download pinned to one commit, and a process
that keeps running. Until now that was six manual steps in `runtime/embeddinggemma/README.md`, and the
installer did not mention the engine at all — measured on a fresh install (2026-11-04): Qdrant and Neo4j
came up, the vector store held 0 vectors, and nothing said why.

`./install.sh --embed embeddinggemma` (or `--recommended`) now calls `setup()`, which does every step
it can and ★stops with the exact next command★ at the one step only a person can take (accepting the
model's terms and signing in to Hugging Face). Run it again afterwards; every step is idempotent.

## ⛔ What it never does

- It never installs model libraries into the core's Python. The runtime lives in its own environment
  under the brain's home (`<home>/runtime/embeddinggemma/venv`), outside the checkout.
- It never accepts a licence or handles a token for the person. The token-free mirror is the same
  revision redistributed under the Gemma Terms of Use, which travel with it (2026-11-06).
- It never falls back to a paid or remote engine when a step fails. It says which step failed.

Standard library only, like the rest of `brain/`; the model libraries are only ever imported by
`runtime/embeddinggemma/service.py` (run through `idle.py`, which gives the accelerator cache back while it
waits), inside that environment.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from typing import Callable, Dict, List, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODEL = "google/embeddinggemma-300m"
# ⛔ Pinned: the device, library versions and model files are part of the vector space's fingerprint,
#    so a silently newer model would be a different space. Change it on purpose, with `vec build`.
REVISION = "57c266a740f537b4dc058e1b0cda161fd15afa75"
PORT = int(os.environ.get("BRAIN_EMBED_PORT", "18081") or 18081)
BASE_URL = "http://127.0.0.1:%d/v1" % PORT
LABEL = "com.local-brain.embeddinggemma"
MODEL_PAGE = "https://huggingface.co/" + MODEL
# ★A copy that needs no token★ (2026-11-06). The gated model stopped every install at a step only a
#  person could take. Honeyground redistributes the same revision under the Gemma Terms of Use (which
#  allow it, with the terms and the notice attached). ⛔ Byte-identical, not "a model of the same size":
#  the files are part of the vector space's fingerprint, so a different copy would be a different space.
MIRROR_URL = ("https://github.com/honeyground-org/local-brain/releases/download/"
              "model-embeddinggemma-300m-57c266a/embeddinggemma-300m-57c266a.tar")
MIRROR_SHA256 = "d885d927dcbb3c9ee460c75cf4b495771954753651313fdd3533a157cdde14e8"
MIRROR_DIR = "embeddinggemma-300m-57c266a"          # the one top-level folder inside the archive
TERMS_PAGE = "https://ai.google.dev/gemma/terms"
# ★A machine with neither uv nor Python 3.11+★ (2026-11-06) — most Macs a Cosmos user owns. The
#  installer used to stop there and print `brew install uv`. It now fetches this pinned uv build itself
#  (hash-checked); uv then fetches Python 3.11 and the pinned requirements. Same library versions →
#  the same vector-space fingerprint as any other install.
UV_VERSION = "0.13.4"
UV_ASSETS = {
    ("darwin", "arm64"): ("uv-aarch64-apple-darwin.tar.gz",
                          "e0b1d4743ce64c55d9f0f4a444afa6b81125680070ee04e853fcd0f6c1ebf8f1"),
    ("darwin", "x86_64"): ("uv-x86_64-apple-darwin.tar.gz",
                           "7be2dcd316122f4b3e5a0a7889f6248266c14425374e105ff7dc9779184603a6"),
    ("linux", "x86_64"): ("uv-x86_64-unknown-linux-gnu.tar.gz",
                          "2b428396f12572d4429cf210ca234dd599a33b3af0958a4d5ed569d63e3f344f"),
    ("linux", "aarch64"): ("uv-aarch64-unknown-linux-gnu.tar.gz",
                           "1ae72b4718729e2ccc4f1ae2c6d1e531ca8467800e0546e9130b3886023a60ab"),
    ("win32", "amd64"): ("uv-x86_64-pc-windows-msvc.zip",
                         "ccec7508a07d9933d7cb1261880633efcf1f30d6e6eddab21823f1dae6f23225"),
}
UV_BASE = "https://github.com/astral-sh/uv/releases/download/"
TOKENS_PAGE = "https://huggingface.co/settings/tokens"
MIN_PY = (3, 11)


def home() -> str:
    from brain import store
    return store.brain_home()


def runtime_dir() -> str:
    return os.path.join(home(), "runtime", "embeddinggemma")


def venv_python() -> str:
    sub = ("Scripts", "python.exe") if os.name == "nt" else ("bin", "python")
    return os.path.join(runtime_dir(), "venv", *sub)


def venv_hf() -> str:
    sub = ("Scripts", "hf.exe") if os.name == "nt" else ("bin", "hf")
    return os.path.join(runtime_dir(), "venv", *sub)


def manifest_path() -> str:
    return os.environ.get("BRAIN_EMBED_MANIFEST") or os.path.join(home(), "embeddinggemma.json")


def _run(argv: List[str], timeout: float = 600, env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=timeout,
                          env=dict(os.environ, **(env or {})))


def _py_version(exe: str) -> Optional[tuple]:
    try:
        p = _run([exe, "-c", "import sys; print('%d.%d' % sys.version_info[:2])"], timeout=20)
        if p.returncode == 0:
            return tuple(int(x) for x in p.stdout.strip().split("."))
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return None


def find_python() -> Optional[str]:
    """A Python ≥ 3.11 already on this machine — the newest first."""
    for name in ("python3.13", "python3.12", "python3.11", "python3", "python"):
        exe = shutil.which(name)
        if exe and (_py_version(exe) or (0, 0)) >= MIN_PY:
            return exe
    return None


def python_hint() -> str:
    if sys.platform == "darwin":
        return "brew install uv   (or: brew install python@3.12)"
    if os.name == "nt":
        return "winget install astral-sh.uv   (or: winget install Python.Python.3.12)"
    return "curl -LsSf https://astral.sh/uv/install.sh | sh   (or your package manager's python3.12)"


# ── the steps ───────────────────────────────────────────────────────────────
# Each returns {"ok": bool, "step": name, ...}. `setup` stops at the first that is not ok and returns
# it, so the installer can print exactly one next action.

def step_env(say: Callable[[str], None]) -> dict:
    """The runtime's own environment, with its declared requirements."""
    req = os.path.join(ROOT, "runtime", "embeddinggemma", "requirements.txt")
    if os.path.isfile(venv_python()) and (_py_version(venv_python()) or (0, 0)) >= MIN_PY:
        p = _run([venv_python(), "-c", "import sentence_transformers, torch"], timeout=120)
        if p.returncode == 0:
            return {"ok": True, "step": "env", "python": venv_python(), "reused": True}
    os.makedirs(runtime_dir(), exist_ok=True)
    venv = os.path.join(runtime_dir(), "venv")
    uv = shutil.which("uv") or (bundled_uv() if os.path.isfile(bundled_uv()) else "")
    if not uv and not find_python():
        got = bootstrap_uv(say)
        if not got.get("ok"):
            return {"ok": False, "step": "env", "why": got.get("why"), "next": python_hint()}
        uv = got["uv"]
    say("creating the runtime environment (Python 3.11+, torch, sentence-transformers — a few minutes, once)")
    if uv:
        # ★--allow-existing★ (2026-11-08) — an install cut off while the packages were going in leaves the
        #  venv behind; plain `uv venv` then fails with "already exists" on every later run, so the
        #  install could never finish. Keeping what is there lets `uv pip install` pick up where it stopped
        #  (nothing is deleted: the folder may be in use by the running embedding service).
        p = _run([uv, "venv", "--python", "3.11", "--allow-existing", venv], timeout=900)
        if p.returncode == 0:
            p = _run([uv, "pip", "install", "--python", venv_python(), "-r", req], timeout=3600)
    else:
        py = find_python()
        if not py:
            return {"ok": False, "step": "env", "why": "no Python 3.11+ and no uv", "next": python_hint()}
        p = _run([py, "-m", "venv", venv], timeout=300)
        if p.returncode == 0:
            p = _run([venv_python(), "-m", "pip", "install", "--disable-pip-version-check", "-r", req],
                     timeout=3600)
    if p.returncode != 0:
        return {"ok": False, "step": "env", "why": (p.stderr or p.stdout).strip()[-300:]}
    return {"ok": True, "step": "env", "python": venv_python()}


def snapshot_path() -> str:
    from_env = os.environ.get("HF_HUB_CACHE") or os.path.join(
        os.environ.get("HF_HOME") or os.path.join(os.path.expanduser("~"), ".cache", "huggingface"), "hub")
    return os.path.join(from_env, "models--" + MODEL.replace("/", "--"), "snapshots", REVISION)


def mirror_url() -> str:
    """Where the token-free copy comes from. `BRAIN_EMBED_MIRROR=off` keeps Hugging Face only."""
    return (os.environ.get("BRAIN_EMBED_MIRROR") or MIRROR_URL).strip()


def _sha256_file(path: str) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _download(url: str, dest: str) -> None:
    """★The one door this module opens★ — a GET; nothing from the brain is ever sent."""
    import urllib.request
    with urllib.request.urlopen(url, timeout=60) as resp, open(dest, "wb") as out:
        shutil.copyfileobj(resp, out, 1 << 20)


def uv_asset(plat: str = "", machine: str = "") -> Optional[tuple]:
    import platform
    plat = plat or ("darwin" if sys.platform == "darwin" else ("win32" if os.name == "nt" else "linux"))
    m = (machine or platform.machine()).lower()
    if plat == "darwin":
        m = "arm64" if m in ("arm64", "aarch64") else m
    elif plat == "linux":
        m = "aarch64" if m in ("arm64", "aarch64") else ("x86_64" if m in ("x86_64", "amd64") else m)
    else:
        m = "amd64" if m in ("x86_64", "amd64") else m
    return UV_ASSETS.get((plat, m))


def bundled_uv() -> str:
    return os.path.join(runtime_dir(), "uv", "uv.exe" if os.name == "nt" else "uv")


def bootstrap_uv(say: Callable[[str], None], base: str = "") -> dict:
    """Fetch the pinned uv build into the runtime folder. ⛔ Placed only after its SHA-256 matches."""
    import tarfile
    import tempfile
    import zipfile
    target = bundled_uv()
    if os.path.isfile(target):
        return {"ok": True, "uv": target, "reused": True}
    asset = uv_asset()
    if not asset:
        return {"ok": False, "why": "no pinned uv build for this platform"}
    name, digest = asset
    os.makedirs(os.path.dirname(target), exist_ok=True)
    work = tempfile.mkdtemp(prefix=".uv-", dir=os.path.dirname(target))
    try:
        archive = os.path.join(work, name)
        say("fetching uv %s (a small, pinned tool that brings Python 3.11 — once)" % UV_VERSION)
        try:
            _download((base or UV_BASE) + UV_VERSION + "/" + name, archive)
        except Exception as e:
            return {"ok": False, "why": "uv download failed: %s" % e}
        if _sha256_file(archive) != digest:
            return {"ok": False, "why": "the uv download does not match its pinned hash"}
        exe = os.path.basename(target)
        data = None
        if name.endswith(".zip"):
            with zipfile.ZipFile(archive) as z:
                hits = [n for n in z.namelist() if n.rsplit("/", 1)[-1] == exe]
                data = z.read(hits[0]) if hits else None
        else:
            with tarfile.open(archive) as t:
                hits = [m for m in t.getmembers() if m.isfile() and m.name.rsplit("/", 1)[-1] == exe]
                data = t.extractfile(hits[0]).read() if hits else None
        if not data:
            return {"ok": False, "why": "the uv archive holds no %s" % exe}
        tmp = os.path.join(work, exe)
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.chmod(tmp, 0o755)
        os.replace(tmp, target)
        return {"ok": True, "uv": target}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def fetch_mirror(snap: str, say: Callable[[str], None], url: str = "",
                 expected: str = "") -> dict:
    """Download the archived snapshot, prove it, and put it exactly where Hugging Face would.

    ⛔ Nothing is placed until both proofs pass: the archive's SHA-256 (pinned here) and every model
    file's SHA-256 (listed inside it). A half-written or tampered copy leaves no snapshot behind, so
    the next run starts clean and the Hugging Face path stays available.
    """
    import tarfile
    import tempfile
    url = url or mirror_url()
    expected = expected or MIRROR_SHA256
    parent = os.path.dirname(snap)
    os.makedirs(parent, exist_ok=True)
    work = tempfile.mkdtemp(prefix=".mirror-", dir=parent)
    try:
        archive = os.path.join(work, "snapshot.tar")
        say("downloading %s @ %s from the Honeyground mirror (about 1.27 GB, once — no token needed)"
            % (MODEL, REVISION[:12]))
        try:
            _download(url, archive)
        except Exception as e:
            return {"ok": False, "step": "model", "why": "mirror download failed: %s" % e}
        got = _sha256_file(archive)
        if got != expected:
            return {"ok": False, "step": "model",
                    "why": "mirror archive does not match the pinned hash (%s…)" % got[:12]}
        dest = os.path.join(work, "x")
        with tarfile.open(archive) as tar:
            for m in tar.getmembers():          # ⛔ only plain files and folders under the one folder
                name = m.name.replace("\\", "/")
                parts = name.split("/")
                if (not (m.isfile() or m.isdir()) or name.startswith("/") or ".." in parts
                        or parts[0] != MIRROR_DIR):
                    return {"ok": False, "step": "model", "why": "unexpected entry in the archive: %s" % name}
            tar.extractall(dest)
        root = os.path.join(dest, MIRROR_DIR)
        listed = os.path.join(root, "files.sha256")
        if not os.path.isfile(listed):
            return {"ok": False, "step": "model", "why": "the archive has no files.sha256"}
        count = 0
        with open(listed, encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                digest, rel = line.strip().split(None, 1)
                path = os.path.join(root, rel.lstrip("*"))
                if not os.path.isfile(path) or _sha256_file(path) != digest:
                    return {"ok": False, "step": "model", "why": "file does not match its hash: %s" % rel}
                count += 1
        if not os.path.isfile(os.path.join(root, "config.json")) or not count:
            return {"ok": False, "step": "model", "why": "the archive holds no model"}
        if os.path.isdir(snap):
            shutil.rmtree(snap)                 # an incomplete folder (no config.json) from an old try
        os.replace(root, snap)
        say("verified %d files; the model is covered by the Gemma Terms of Use (%s), "
            "a copy is in %s" % (count, TERMS_PAGE, os.path.join(snap, "GEMMA_TERMS_OF_USE.txt")))
        return {"ok": True, "step": "model", "path": snap, "source": "mirror", "files": count}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def step_model(say: Callable[[str], None]) -> dict:
    """The pinned model, downloaded once — from the token-free mirror first, Hugging Face second.

    ⛔ The Hugging Face copy is gated: there the person accepts its terms and signs in."""
    snap = snapshot_path()
    if os.path.isfile(os.path.join(snap, "config.json")):
        return {"ok": True, "step": "model", "path": snap, "reused": True}
    if mirror_url().lower() not in ("off", "0", "none", ""):
        got = fetch_mirror(snap, say)
        if got.get("ok"):
            return got
        say("the mirror did not work (%s); trying Hugging Face" % got.get("why"))
    hf = venv_hf() if os.path.isfile(venv_hf()) else (shutil.which("hf") or "")
    if not hf:
        return {"ok": False, "step": "model", "why": "the `hf` command is missing from the runtime environment"}
    who = _run([hf, "auth", "whoami"], timeout=60)
    if who.returncode != 0 or "Not logged in" in (who.stdout + who.stderr):
        return {"ok": False, "step": "model", "why": "not signed in to Hugging Face",
                "next": "1) accept the model's terms: %s\n2) create a read token: %s\n3) %s auth login"
                        % (MODEL_PAGE, TOKENS_PAGE, hf)}
    say("downloading %s @ %s (about 1.2 GB, once)" % (MODEL, REVISION[:12]))
    p = _run([hf, "download", MODEL, "--revision", REVISION], timeout=7200)
    text = p.stdout + p.stderr
    if p.returncode != 0:
        if "requires approval" in text or "gated" in text.lower() or "403" in text:
            return {"ok": False, "step": "model", "why": "the model's terms are not accepted for this account",
                    "next": "accept the terms at %s, then run the installer again" % MODEL_PAGE}
        return {"ok": False, "step": "model", "why": text.strip()[-300:]}
    for line in text.splitlines():                       # the CLI prints where it put the snapshot
        if line.startswith("path="):
            snap = line[5:].strip()
        elif os.path.isdir(line.strip()):
            snap = line.strip()
    return {"ok": True, "step": "model", "path": snap}


def service_argv(snap: str, device: str) -> List[str]:
    # idle.py runs service.py's main() and gives the accelerator cache back while it waits; the vector space stays
    # service.py's (runtime/embeddinggemma/idle.py).
    return [venv_python(), os.path.join(ROOT, "runtime", "embeddinggemma", "idle.py"),
            "--model-path", snap, "--revision", REVISION,
            "--manifest", manifest_path(),
            "--cache", os.path.join(home(), "embeddinggemma-cache.sqlite"),
            "--device", device, "--port", str(PORT), "--batch", "4"]


def ready(timeout: float = 2.0) -> bool:
    """Is the service up: its manifest published (it is written only after the port is bound) and the
    loopback port accepting connections. ⛔ The service has no GET route, so the port is the probe."""
    if not os.path.isfile(manifest_path()):
        return False
    import socket
    try:
        with socket.create_connection(("127.0.0.1", PORT), timeout=timeout):
            return True
    except OSError:
        return False


def step_service(snap: str, device: str, say: Callable[[str], None], wait: float = 240) -> dict:
    """Kept running by this platform's service manager — started now, at sign-in, and after a crash."""
    from brain import scheduler
    if ready():
        return {"ok": True, "step": "service", "reused": True}
    log = os.path.join(home(), "embeddinggemma.log")
    r = scheduler.active().install_service(LABEL, service_argv(snap, device), log)
    if not r.get("ok"):
        return {"ok": False, "step": "service", "why": r.get("why") or "could not register the service",
                "next": " ".join(service_argv(snap, device))}
    say("waiting for the model service to load")
    t0 = time.time()
    while time.time() - t0 < wait:
        if ready():
            return {"ok": True, "step": "service", "registered": r.get("path") or LABEL}
        time.sleep(2)
    return {"ok": False, "step": "service", "why": "registered, but not answering after %ds — see %s"
                                                   % (int(wait), log)}


def default_device() -> str:
    """`cpu` everywhere: the portable reference the runtime is measured on. `mps`/`cuda` are a choice."""
    return os.environ.get("BRAIN_EMBED_DEVICE", "cpu")


def setup(say: Callable[[str], None] = print, device: str = "") -> dict:
    """Every step in order; stops at the first one that needs a person, and says what to do."""
    device = device or default_device()
    env = step_env(say)
    if not env["ok"]:
        return env
    model = step_model(say)
    if not model["ok"]:
        return model
    svc = step_service(model["path"], device, say)
    if not svc["ok"]:
        return svc
    from brain import engines
    engines.set_choice("embed", "embeddinggemma", model=MODEL, base_url=BASE_URL)
    return {"ok": True, "step": "done", "base_url": BASE_URL, "device": device,
            "manifest": manifest_path(), "service": svc}


def status() -> dict:
    """What `brain status` and the installer show about this runtime."""
    return {"environment": os.path.isfile(venv_python()), "model": os.path.isfile(
        os.path.join(snapshot_path(), "config.json")), "service": ready(), "port": PORT,
        "manifest": manifest_path()}


if __name__ == "__main__":
    out = setup()
    print(json.dumps(out, ensure_ascii=False, indent=1))
    sys.exit(0 if out.get("ok") else 1)

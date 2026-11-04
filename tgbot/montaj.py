"""Montaj on the phone: raw clip -> vertical Reel with captions and a cover, using the reel and pixel skill scripts.

The bot calls edit() when you send it a video (or /edit <file>). It runs the same steps as the reel and
pixel skills: cut pauses and fillers, burn in 3-word captions, pick a cover frame with short bold text,
write notes.md, then move the raw clip from inbox/ to done/. Nothing is posted anywhere.

Needs ffmpeg and a speech-to-text engine. On Android (Termux) that is whisper.cpp: set WHISPER_CPP_MODEL
in .env (setup-termux.sh does it). Brand rules (length, colors) are read from brain/memory.jsonl.

CLI test:  python3 tgbot/montaj.py inbox/clip.mp4 [--cover "UCH SO'Z MATN"]
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REEL = ROOT / ".claude" / "skills" / "reel" / "scripts"
PIXEL = ROOT / ".claude" / "skills" / "pixel" / "scripts"
INBOX, OUT, DONE = ROOT / "inbox", ROOT / "out", ROOT / "done"
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mkv", ".webm", ".3gp", ".avi"}
TG_SEND_LIMIT = 48 * 1024 * 1024          # bots may upload up to 50 MB
_lock = asyncio.Lock()                    # one edit at a time: a phone CPU is busy enough with one

sys.path.insert(0, str(REEL))


def brand() -> dict:
    """Length, pause and colors from the shared brain (brain/memory.jsonl, entity "Brand rules"); .env overrides."""
    rules = {"max": 45.0, "pause": 0.45, "color": "#FFD400", "cover_color": "#FFD400", "words": 3}
    try:
        for line in (ROOT / "brain" / "memory.jsonl").read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            if row.get("type") != "entity" or row.get("name") != "Brand rules":
                continue
            for obs in row.get("observations", []):
                low = obs.lower()
                if m := re.search(r"(\d+)\s*seconds?\s*max", low):
                    rules["max"] = float(m[1])
                if "half a second" in low:
                    rules["pause"] = 0.5
                elif m := re.search(r"pause longer than ([\d.]+)", low):
                    rules["pause"] = float(m[1])
                hexes = re.findall(r"#[0-9a-fA-F]{6}", obs)
                if low.startswith("caption") and hexes:
                    rules["color"] = hexes[0]
                    if m := re.search(r"(\d+)\s*words? per line", low):
                        rules["words"] = int(m[1])
                if low.startswith("cover") and hexes:
                    rules["cover_color"] = hexes[0]
    except (OSError, json.JSONDecodeError):
        pass
    if os.getenv("EDIT_MAX"):
        rules["max"] = float(os.environ["EDIT_MAX"])
    if os.getenv("EDIT_COLOR"):
        rules["color"] = rules["cover_color"] = os.environ["EDIT_COLOR"]
    return rules


def ready() -> str | None:
    """None when editing can run here, otherwise what is missing (in Uzbek, shown to the user)."""
    if not shutil.which(os.getenv("FFMPEG", "ffmpeg")):
        return "ffmpeg topilmadi. Termux: pkg install ffmpeg (Render serverida montaj ishlamaydi)."
    try:
        import numpy  # noqa: F401
        import PIL  # noqa: F401
    except ImportError:
        return "numpy / pillow yo'q. Termux: pkg install python-numpy python-pillow"
    from media import whisper_cpp
    if whisper_cpp():
        return None
    for mod in ("faster_whisper", "sherpa_onnx"):
        try:
            __import__(mod)
            return None
        except ImportError:
            continue
    return ("Nutqni tanish (speech-to-text) yo'q. Termux: bash setup-montaj.sh, "
            "keyin .env da WHISPER_CPP_MODEL ni tekshiring.")


def is_video(path: Path) -> bool:
    return path.suffix.lower() in VIDEO_EXT


def clips() -> list[Path]:
    return sorted((p for p in INBOX.glob("*") if p.is_file() and is_video(p)), key=lambda p: p.stat().st_mtime)


def _phone_dirs() -> dict[str, Path]:
    s = Path.home() / "storage"
    return {"Kamera": s / "dcim" / "Camera", "Download": s / "downloads",
            "Telegram": s / "shared" / "Android" / "media" / "org.telegram.messenger" / "Telegram" / "Telegram Video",
            "Movies": s / "shared" / "Movies"}


def phone_videos(limit: int = 10) -> list[Path]:
    """Newest videos in the phone's camera, downloads, Telegram and Movies folders (not our own finished Reels)."""
    gal = gallery_dir()
    found = []
    for d in _phone_dirs().values():
        if d.is_dir():
            try:
                found += [p for p in d.iterdir() if p.is_file() and is_video(p) and not (gal and gal in p.parents)]
            except OSError:
                continue
    return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)[:limit]


def where(p: Path) -> str:
    if p.parent.resolve() == INBOX.resolve():
        return "inbox"
    for label, d in _phone_dirs().items():
        if d in p.parents or p.parent == d:
            return label
    return p.parent.name


def safe_name(name: str) -> str:
    stem = re.sub(r"[^\w-]+", "_", Path(name).stem, flags=re.UNICODE).strip("_")[:40]
    return stem or datetime.now().strftime("clip_%Y%m%d_%H%M%S")


def _unique(path: Path) -> Path:
    if not path.exists():
        return path
    for i in range(2, 1000):
        p = path.with_name(f"{path.stem}_{i}{path.suffix}")
        if not p.exists():
            return p
    raise RuntimeError(f"too many copies of {path.name}")


def take_in(src: Path) -> Path:
    """Copy a clip from phone storage into inbox/ (the original stays where it was)."""
    src = src.expanduser().resolve()
    if src.parent == INBOX.resolve():
        return src
    INBOX.mkdir(parents=True, exist_ok=True)
    dst = _unique(INBOX / (safe_name(src.name) + src.suffix.lower()))
    shutil.copy2(src, dst)
    return dst


async def _step(script: Path, *args: str) -> dict:
    """Run one skill script; it prints one JSON line with its result."""
    proc = await asyncio.create_subprocess_exec(sys.executable, str(script), *args, cwd=str(ROOT),
                                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"{script.name}: {err.decode(errors='replace')[-700:]}")
    lines = [ln for ln in out.decode(errors="replace").splitlines() if ln.startswith("{")]
    return json.loads(lines[-1]) if lines else {}


def _texts(transcript: str, hint: str | None) -> tuple[str, str]:
    """(title, cover text). Your caption on the video wins; then Claude if a key is set; then simple rules."""
    if hint and hint.strip():
        hint = " ".join(hint.split())
        return hint[:60], " ".join(hint.split()[:3]).upper()
    try:
        import extract
        if extract._want_claude() and transcript:
            js = extract._claude_json(
                "You write titles and cover text for short vertical videos. Title: under 60 characters, plain and "
                "specific, no clickbait. Cover: the strongest idea in at most 3 words. Use the video's language.",
                transcript[:4000],
                {"type": "object", "additionalProperties": False, "required": ["title", "cover"],
                 "properties": {"title": {"type": "string"}, "cover": {"type": "string"}}})
            return js["title"].strip()[:60], " ".join(js["cover"].split()[:3]).upper()
    except Exception:  # no key, no network, API error: fall back to rules
        pass
    first = re.split(r"(?<=[.!?])\s+", transcript.strip())[0] if transcript.strip() else "Yangi video"
    words = [w for w in re.sub(r"[^\w\s'-]", "", first).split() if w]
    return first[:60], " ".join(words[:3]).upper() or "YANGI VIDEO"


async def _telegram_copy(edit: Path) -> Path:
    """The edit itself if it fits Telegram's 50 MB bot upload limit, else a lighter 720p copy next to it."""
    if edit.stat().st_size <= TG_SEND_LIMIT:
        return edit
    small = edit.with_name("edit_telegram.mp4")
    proc = await asyncio.create_subprocess_exec(
        os.getenv("FFMPEG", "ffmpeg"), "-hide_banner", "-loglevel", "error", "-y", "-i", str(edit),
        "-vf", "scale=720:1280", "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-c:a", "aac", "-b:a", "128k",
        str(small))
    await proc.wait()
    return small


async def edit(src: Path, hint: str | None = None, progress=None) -> dict:
    """Edit one clip. progress(text) is awaited between steps, if given."""
    async def say(text):
        if progress:
            await progress(text)

    async with _lock:
        rules = brand()
        name = safe_name(src.name)
        out = OUT / name
        if out.exists():
            out = _unique(out)
        out.mkdir(parents=True)
        cut, final, srt, cover = out / "cut.mp4", out / "edit.mp4", out / "captions.srt", out / "cover.jpg"

        opts = style()
        mb = src.stat().st_size / 1048576
        await say(f"✂️ 1/3 Kesish, rang, shovqin tozalash… ({mb:.0f} MB, telefonda bir necha daqiqa)")
        args = ["--max", str(rules["max"]), "--pause", str(rules["pause"]), "--look", opts["look"],
                "--zoom", str(opts["zoom"]), "--preset", opts["preset"], "--crf", str(opts["crf"])]
        args += ["--denoise"] * opts["denoise"] + ["--stabilize"] * opts["stabilize"]
        c = await _step(REEL / "cut.py", str(src), str(cut), *args)
        await say("💬 2/3 Subtitrlar yozilmoqda…")
        cap = await _step(REEL / "captions.py", str(cut), str(final), "--srt", str(srt), "--color", rules["color"],
                          "--words", str(rules["words"]), "--size", "56")
        transcript = cap.get("transcript", "")
        title, cover_text = await asyncio.to_thread(_texts, transcript, hint)
        await say("🖼 3/3 Muqova tayyorlanmoqda…")
        th = await _step(PIXEL / "thumbnail.py", str(cut), str(cover), "--text", cover_text, "--color", rules["cover_color"])

        hook = re.split(r"(?<=[.!?])\s+", transcript.strip())[0] if transcript.strip() else ""
        (out / "notes.md").write_text(
            f"# {title}\n\n"
            f"- Hook: {hook}\n"
            f"- Raw length: {c.get('raw_seconds')} s\n"
            f"- Edit length: {c.get('edit_seconds')} s\n"
            f"- Seconds removed: {c.get('removed_seconds')} s\n"
            f"- Fillers removed: {', '.join(c.get('fillers_removed') or []) or '-'}\n"
            f"- Pauses cut: {c.get('pauses_cut')}\n"
            f"- Effects: {', '.join(c.get('effects') or []) or '-'}\n"
            f"- Source: {c.get('source')}\n"
            f"- Speech-to-text: {cap.get('engine')}\n"
            f"- Cover text: {cover_text}\n\n"
            f"## Transcript\n\n{transcript}\n", encoding="utf-8")

        moved = None
        if src.resolve().parent == INBOX.resolve():       # finished: raw clip goes to done/ (never deleted)
            DONE.mkdir(exist_ok=True)
            moved = _unique(DONE / src.name)
            shutil.move(str(src), moved)
        send = await _telegram_copy(final)
        gallery = to_gallery(name, final, cover)
        res = {"folder": str(out.relative_to(ROOT)), "edit": str(final), "send": str(send), "cover": str(cover),
               "notes": str(out / "notes.md"), "title": title, "cover_text": cover_text, "hook": hook,
               "raw_seconds": c.get("raw_seconds"), "edit_seconds": c.get("edit_seconds"),
               "removed_seconds": c.get("removed_seconds"), "pauses_cut": c.get("pauses_cut"),
               "fillers": len(c.get("fillers_removed") or []), "effects": c.get("effects") or [],
               "words": cap.get("words"), "engine": cap.get("engine"), "size_mb": round(final.stat().st_size / 1048576, 1),
               "frame_at": th.get("frame_at_seconds"), "gallery": gallery,
               "raw_moved_to": str(moved.relative_to(ROOT)) if moved else None}
        notify(res)
        return res


def style() -> dict:
    """Look of the edit; .env can turn each part off (EDIT_LOOK=natural, EDIT_STABILIZE=0...)."""
    phone = "com.termux" in os.getenv("PREFIX", "")
    env = lambda k, d: os.getenv(k) or d          # an empty line in .env means "default"
    return {"look": env("EDIT_LOOK", "cinematic"), "zoom": float(env("EDIT_ZOOM", "1.08")),
            "denoise": env("EDIT_DENOISE", "1") == "1", "stabilize": env("EDIT_STABILIZE", "1") == "1",
            "preset": env("EDIT_PRESET", "veryfast" if phone else "medium"),
            "crf": int(env("EDIT_CRF", "20" if phone else "18"))}


def gallery_dir() -> Path | None:
    """Phone gallery folder (Movies/AI-team), if Termux storage access is set up (termux-setup-storage)."""
    if os.getenv("GALLERY_DIR"):
        return Path(os.environ["GALLERY_DIR"]).expanduser()
    shared = Path.home() / "storage" / "shared"
    return shared / "Movies" / "AI-team" if shared.exists() else None


def to_gallery(name: str, final: Path, cover: Path) -> list[str]:
    """Copy the Reel and its cover to the gallery and ask Android to index them. Returns the paths."""
    d = gallery_dir()
    if d is None:
        return []
    try:
        d.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M")
        paths = [_unique(d / f"{name}_{stamp}_reel.mp4"), _unique(d / f"{name}_{stamp}_cover.jpg")]
        shutil.copy2(final, paths[0])
        shutil.copy2(cover, paths[1])
    except OSError:
        return []
    if shutil.which("termux-media-scan"):
        subprocess.run(["termux-media-scan", *map(str, paths)], capture_output=True, timeout=60)
    return [str(p) for p in paths]


def notify(res: dict) -> None:
    """Android notification (Termux:API), so you know even when Telegram is closed. Silent if not available."""
    if not shutil.which("termux-notification"):
        return
    where = "Galereya: Movies/AI-team" if res["gallery"] else res["folder"]
    subprocess.run(["termux-notification", "--id", "ai-team-montaj", "--title", f"🎬 Reel tayyor: {res['title'][:40]}",
                    "--content", f"{res['raw_seconds']} s → {res['edit_seconds']} s · {where}"],
                   capture_output=True, timeout=30)


def main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Raw clip -> Reel with captions and a cover")
    ap.add_argument("clip")
    ap.add_argument("--cover", default=None, help="cover text / title (default: from the transcript)")
    a = ap.parse_args(argv)
    problem = ready()
    if problem:
        print(json.dumps({"ok": False, "error": problem}, ensure_ascii=False))
        return 1
    src = take_in(Path(a.clip))

    async def progress(text):
        print(text, file=sys.stderr)

    res = asyncio.run(edit(src, a.cover, progress))
    print(json.dumps({"ok": True, **res}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    import db  # noqa: F401  (loads .env / .env.local, e.g. WHISPER_CPP_MODEL)
    sys.exit(main(sys.argv[1:]))

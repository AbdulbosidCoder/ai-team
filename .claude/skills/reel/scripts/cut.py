"""Rough cut: drop every pause, keep the talking, cap the length and reframe to vertical 1080x1920.

usage: python3 tools/cut.py <raw clip> <out.mp4> [--max 45] [--pause 0.45] [--frame crop|blur] [--keep-fillers]
       [--look natural|cinematic|none] [--zoom 1.08] [--denoise] [--stabilize] [--preset medium] [--crf 18]
Phrases that are only filler words ("um", "uh", "ee", "ну"...) are dropped unless --keep-fillers is given.
--look cinematic: graded color (warm skin, cool shadows), contrast, light sharpening, vignette, fine grain.
--zoom: every other phrase is pushed in by this factor, so jump cuts read as deliberate punch-ins.
--denoise: cleans background hiss and hum from the voice. --stabilize: smooths a shaky handheld shot.
"""
import argparse, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from media import STT, audio, only_fillers, probe, report, run, speech_segments

ap = argparse.ArgumentParser()
ap.add_argument("src"); ap.add_argument("out")
ap.add_argument("--max", type=float, default=45, help="longest allowed edit in seconds")
ap.add_argument("--pause", type=float, default=0.45, help="cut pauses longer than this (s)")
ap.add_argument("--pad", type=float, default=0.12, help="breathing room kept around each phrase (s)")
ap.add_argument("--frame", choices=["crop", "blur"], default="crop", help="how a wide clip becomes vertical")
ap.add_argument("--keep-fillers", action="store_true", help="keep phrases that are only um/uh")
ap.add_argument("--look", choices=["natural", "cinematic", "none"], default="natural", help="color treatment")
ap.add_argument("--zoom", type=float, default=1.0, help="punch-in factor for every other phrase (1.0 = off)")
ap.add_argument("--denoise", action="store_true", help="remove background noise from the voice")
ap.add_argument("--stabilize", action="store_true", help="smooth camera shake")
ap.add_argument("--preset", default=(os.environ.get("EDIT_PRESET") or "medium"), help="x264 preset (veryfast on a phone)")
ap.add_argument("--crf", type=int, default=int(os.environ.get("EDIT_CRF") or "18"))
a = ap.parse_args()

info = probe(a.src)
segs = speech_segments(a.src, min_silence=a.pause)
fillers = []
if not a.keep_fillers:                              # a short phrase that is only "um"/"uh" goes
    stt, pcm, kept = STT(), audio(a.src), []
    for s, e in segs:
        txt = stt.text(pcm[int(s * 16000):int(e * 16000)]) if e - s < 1.6 else ""
        if txt and only_fillers(txt, e - s):
            fillers.append((round(s, 2), txt))
        else:
            kept.append((s, e))
    segs = kept
keep, total = [], 0.0
for s, e in segs:                                   # pad each phrase, merge overlaps, stop at --max
    s, e = max(0.0, s - a.pad), min(info["duration"], e + a.pad)
    if keep and s <= keep[-1][1]:
        keep[-1] = (keep[-1][0], e)
    else:
        keep.append((s, e))
out, total = [], 0.0
for s, e in keep:
    if total + (e - s) > a.max:
        e = s + (a.max - total)
    if e - s > 0.2:
        out.append((s, e)); total += e - s
    if total >= a.max - 0.05:
        break

LOOKS = {
    "none": "",
    "natural": "eq=contrast=1.03:saturation=1.05,unsharp=5:5:0.4",
    # clean phone sensor noise, lift contrast, warm highlights / cool shadows, sharpen, vignette, fine film grain
    "cinematic": "hqdn3d=1.5:1.5:6:6,eq=contrast=1.08:saturation=1.10:gamma=0.98,"
                 "colorbalance=rs=-0.04:gs=-0.01:bs=0.05:rm=0.02:bm=-0.01:rh=0.05:gh=0.02:bh=-0.04,"
                 "unsharp=5:5:0.5,vignette=angle=PI/6,noise=alls=3:allf=t",
}


def graph(look, zoom, denoise, stabilize):
    """filter_complex for the cut; every phrase is framed (and punched in) on its own, then joined."""
    g, effects, n = [], [], len(out)
    # scale the source once (a 4K phone clip is decoded and resized a single time), then one branch per phrase
    pre = "scale=1080:1920:force_original_aspect_ratio=increase" if a.frame == "crop" else "scale=1080:-2"
    g.append(f"[0:v]{pre},split={n}" + "".join(f"[p{i}]" for i in range(n)) + ";")
    for i, (s, e) in enumerate(out):
        if a.frame == "crop":
            fr = f"[s{i}]crop=1080:1920"
        else:
            fr = (f"[s{i}]split[b{i}][f{i}];[b{i}]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,gblur=sigma=40[bg{i}];"
                  f"[bg{i}][f{i}]overlay=(W-w)/2:(H-h)/2")
        z = zoom if (zoom > 1.001 and i % 2 == 1) else 1.0
        if z > 1.0:
            fr += f",scale=iw*{z:.3f}:-2,crop=1080:1920"
        g.append(f"[p{i}]trim={s:.3f}:{e:.3f},setpts=PTS-STARTPTS[s{i}];{fr},setsar=1,fps=30[v{i}];"
                 f"[0:a]atrim={s:.3f}:{e:.3f},asetpts=PTS-STARTPTS[a{i}];")
    g.append("".join(f"[v{i}][a{i}]" for i in range(len(out))) + f"concat=n={len(out)}:v=1:a=1[cv][ca];")
    post = []
    if stabilize:
        post.append("deshake=rx=32:ry=32:edge=mirror"); effects.append("stabilize")
    if LOOKS[look]:
        post.append(LOOKS[look]); effects.append(look)
    if zoom > 1.001 and len(out) > 1:
        effects.append(f"punch-in x{zoom:g}")
    g.append(f"[cv]{','.join(post) or 'null'}[v];")
    audio_fx = ["highpass=f=80", "afftdn=nf=-25:tn=1"] if denoise else []
    if denoise:
        effects.append("denoise")
    g.append(f"[ca]{','.join(audio_fx + ['loudnorm=I=-14:TP=-1.5'])}[a]")
    return "".join(g), effects


os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
enc = ["-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", a.preset, "-crf", str(a.crf), "-pix_fmt", "yuv420p", "-r", "30",
       "-movflags", "+faststart", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", a.out]
fg, effects = graph(a.look, a.zoom, a.denoise, a.stabilize)
try:
    run(["-i", a.src, "-filter_complex", fg] + enc)
except RuntimeError as err:                       # e.g. an ffmpeg build without some filter: fall back to the plain cut
    if not effects:
        raise
    print(f"effects failed, plain cut instead: {str(err)[-300:]}", file=sys.stderr)
    fg, effects = graph("none", 1.0, False, False)
    effects.append("plain (effects failed)")
    run(["-i", a.src, "-filter_complex", fg] + enc)
report(tool="cut", out=a.out, raw_seconds=round(info["duration"], 1), edit_seconds=round(total, 1), removed_seconds=round(info["duration"] - total, 1), phrases_kept=len(out),
       pauses_cut=max(0, len(segs) - 1), fillers_removed=[f"{t}s {w}" for t, w in fillers], effects=effects,
       source=f"{info['width']}x{info['height']} {info['fps']:g}fps")

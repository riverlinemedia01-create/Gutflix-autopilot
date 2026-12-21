"""Cut a teaser and Shorts out of a long episode, for free, on the GitHub runner.

  python -m autopost clips-transcribe --name EP4 --drive <file id or link>
      downloads the episode from Drive, writes clips/EP4/transcript.txt (what is said, with
      timestamps, by the free open-source Whisper model running on the runner) and
      clips/EP4/source.yaml.
  python -m autopost clips-cut --name EP4
      reads clips/EP4/cuts.yaml and cuts each clip with ffmpeg into out/EP4/.

No paid service and no AI credits are used.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import yaml

from .config import Secrets, Settings
from .platforms.base import PublishError


def drive_id(ref: str) -> str:
    m = re.search(r"/d/([\w-]{20,})", ref) or re.search(r"[?&]id=([\w-]{20,})", ref)
    return m.group(1) if m else ref.strip()


def ts(sec: float) -> str:
    sec = max(0.0, float(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):02d}:{int(m):02d}:{s:06.3f}" if h else f"{int(m):02d}:{s:06.3f}"


def parse_ts(v) -> float:
    if isinstance(v, (int, float)):
        return float(v)
    parts = [float(p) for p in str(v).strip().split(":")]
    sec = 0.0
    for p in parts:
        sec = sec * 60 + p
    return sec


def probe(path: Path) -> dict:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=width,height,r_frame_rate:format=duration", "-of", "json", str(path)],
                         capture_output=True, text=True, check=True).stdout
    import json
    j = json.loads(out)
    st = (j.get("streams") or [{}])[0]
    return {"width": st.get("width"), "height": st.get("height"),
            "duration": float(j.get("format", {}).get("duration") or 0)}


def fetch(settings: Settings, secrets: Secrets, ref: str, dest: Path, log=print) -> Path:
    from .drive import download
    if dest.exists():
        return dest
    download(drive_id(ref), secrets.get("GOOGLE_API_KEY"), dest, log)
    return dest


def transcribe(settings: Settings, secrets: Secrets, name: str, ref: str, model: str = "small",
               language: str | None = None, log=print) -> Path:
    folder = settings.root / "clips" / name
    folder.mkdir(parents=True, exist_ok=True)
    work = settings.root / "work"
    work.mkdir(exist_ok=True)
    src = fetch(settings, secrets, ref, work / f"{name}.mp4", log)
    info = probe(src)
    log(f"{name}: {info['width']}x{info['height']}, {info['duration'] / 60:.1f} min")
    audio = work / f"{name}.wav"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-vn", "-ac", "1", "-ar", "16000",
                    "-c:a", "pcm_s16le", str(audio)], check=True)
    from faster_whisper import WhisperModel
    m = WhisperModel(model, device="cpu", compute_type="int8")
    # Hand Whisper the samples directly (avoids a PyAV version clash in its file reader).
    import wave
    import numpy as np
    with wave.open(str(audio), "rb") as w:
        samples = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    segments, meta = m.transcribe(samples, language=language, vad_filter=True, beam_size=1)
    lines = [f"# {name} transcript ({meta.language}, Whisper '{model}'), {info['duration'] / 60:.1f} min, "
             f"{info['width']}x{info['height']}", "# [start - end] text", ""]
    for s in segments:
        lines.append(f"[{ts(s.start)} - {ts(s.end)}] {s.text.strip()}")
    out = folder / "transcript.txt"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    (folder / "source.yaml").write_text(yaml.safe_dump(
        {"drive_file": drive_id(ref), "width": info["width"], "height": info["height"],
         "duration_seconds": round(info["duration"], 2)}, sort_keys=False), encoding="utf-8")
    log(f"wrote {out.relative_to(settings.root)} ({len(lines) - 3} lines)")
    return out


def cut(settings: Settings, secrets: Secrets, name: str, log=print, src: Path | None = None) -> list[Path]:
    folder = settings.root / "clips" / name
    spec = yaml.safe_load((folder / "cuts.yaml").read_text(encoding="utf-8"))
    source = yaml.safe_load((folder / "source.yaml").read_text(encoding="utf-8")) if (folder / "source.yaml").exists() else {}
    work = settings.root / "work"
    work.mkdir(exist_ok=True)
    if src is None:
        src = fetch(settings, secrets, spec.get("drive_file") or source["drive_file"], work / f"{name}.mp4", log)
    info = probe(src)
    long_side = int(spec.get("max_long_side", 1920))   # 1080p (1920x1080 or 1080x1920) plays everywhere
    out_dir = settings.root / "out" / name
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    made = []
    for i, c in enumerate(spec["clips"], 1):
        # A clip is one range (start/end) or several joined (parts: [[start, end], ...]).
        ranges = [(parse_ts(a), parse_ts(b)) for a, b in (c.get("parts") or [[c["start"], c["end"]]])]
        for a, b in ranges:
            if not 0 <= a < b <= info["duration"] + 0.5:
                raise PublishError(f"clip {i} ({c.get('name')}): {ts(a)}-{ts(b)} is outside the video")
        fname = re.sub(r"[^\w\- ]+", "", str(c.get("name") or f"clip {i}")).strip().replace(" ", "_") + ".mp4"
        dest = out_dir / fname
        fade = float(c.get("fade", 0.3))
        total = sum(b - a for a, b in ranges)
        cmd = ["ffmpeg", "-y", "-v", "error"]
        for a, b in ranges:
            cmd += ["-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-i", str(src)]
        fc = []
        for k in range(len(ranges)):
            fc.append(f"[{k}:v]scale='if(gt(iw,ih),min({long_side},iw),-2)':'if(gt(iw,ih),-2,min({long_side},ih))',"
                      f"setsar=1,setpts=PTS-STARTPTS[v{k}]")
            fc.append(f"[{k}:a]aresample=48000,asetpts=PTS-STARTPTS[a{k}]")
        joined = "".join(f"[v{k}][a{k}]" for k in range(len(ranges)))
        fc.append(f"{joined}concat=n={len(ranges)}:v=1:a=1[vc][ac]")
        if fade:
            st_out = max(0.0, total - fade)
            fc.append(f"[vc]fade=t=in:st=0:d={fade},fade=t=out:st={st_out:.3f}:d={fade}[v]")
            fc.append(f"[ac]afade=t=in:st=0:d={fade},afade=t=out:st={st_out:.3f}:d={fade}[a]")
        else:
            fc += ["[vc]null[v]", "[ac]anull[a]"]
        cmd += ["-filter_complex", ";".join(fc), "-map", "[v]", "-map", "[a]",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(dest)]
        subprocess.run(cmd, check=True)
        p = probe(dest)
        where = " + ".join(f"{ts(a)}-{ts(b)}" for a, b in ranges)
        log(f"  {fname}: {where} ({p['duration']:.1f}s, {p['width']}x{p['height']}, "
            f"{dest.stat().st_size / 1e6:.1f} MB)")
        made.append(dest)
    return made

#!/usr/bin/env python3
"""Muse video analysis runner.

Runs on a GitHub Actions runner: fetches a signed media link from the Media Hub,
measures the video with FFmpeg, builds two contact sheets and (only when YouTube
had no captions) transcribes with Groq, then posts one small report back.

Nothing secret is printed: the media URL, the runner secret and the result token
stay in memory.
"""
import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ANALYSIS_VERSION = "muse-runner/1.0.0"
UA = "MediaHub-MuseRunner/1.0"
SHORT_CUT_SECONDS = 5.0
LONG_HOOK_SECONDS = 30.0


def log(message):
    print(message, flush=True)


def api(url, data=None, headers=None, method=None, timeout=120):
    body = None if data is None else json.dumps(data).encode("utf-8")
    req = urllib.request.Request(url, data=body, method=method or ("POST" if body else "GET"))
    req.add_header("User-Agent", UA)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            raw = res.read()
            return json.loads(raw.decode("utf-8")) if raw else {}
    except urllib.error.HTTPError as err:
        detail = err.read()[:400].decode("utf-8", "replace")
        raise SystemExit(f"API error {err.code}: {detail}")


def run(cmd, timeout=3600, check=True):
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if check and proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "")[-600:]
        raise RuntimeError(f"{' '.join(cmd[:4])} failed: {tail}")
    return proc


def probe(path):
    out = run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)]).stdout
    doc = json.loads(out or "{}")
    streams = doc.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    duration = float((doc.get("format") or {}).get("duration") or video.get("duration") or 0)
    fps = 0.0
    rate = str(video.get("avg_frame_rate") or "0/0")
    if "/" in rate:
        num, _, den = rate.partition("/")
        try:
            fps = float(num) / float(den) if float(den) else 0.0
        except ValueError:
            fps = 0.0
    return {
        "duration_sec": round(duration, 3),
        "width": video.get("width"),
        "height": video.get("height"),
        "fps": round(fps, 3),
        "has_audio": bool(audio),
        "video_codec": video.get("codec_name"),
        "audio_codec": (audio or {}).get("codec_name"),
    }


def visual_pass(path, duration, workdir):
    """One decode pass: cut points, black frames and frozen stretches."""
    sample_fps = 5 if duration <= 1200 else 2
    width = 640 if duration <= 1200 else 480
    scenes_file = workdir / "scenes.txt"
    graph = (
        f"[0:v]scale='min({width},iw)':-2,fps={sample_fps},split=3[v1][v2][v3];"
        f"[v1]select='gt(scene,0.35)',metadata=print:file={scenes_file}[s1];"
        f"[v2]blackdetect=d=0.2:pix_th=0.10[s2];"
        f"[v3]freezedetect=n=-60dB:d=0.5[s3]"
    )
    proc = run([
        "ffmpeg", "-hide_banner", "-nostdin", "-nostats", "-loglevel", "info", "-i", str(path),
        "-filter_complex", graph,
        "-map", "[s1]", "-f", "null", "/dev/null",
        "-map", "[s2]", "-f", "null", "/dev/null",
        "-map", "[s3]", "-f", "null", "/dev/null",
    ], timeout=3000, check=False)
    text = proc.stderr or ""
    cuts = []
    if scenes_file.exists():
        for line in scenes_file.read_text(errors="replace").splitlines():
            m = re.search(r"pts_time:([0-9.]+)", line)
            if m:
                value = float(m.group(1))
                if value > 0.05:
                    cuts.append(round(value, 3))
    black = events_from(text, "black_start", "black_end")
    freeze = events_from(text, "freeze_start", "freeze_end")
    return {"cuts": dedupe(cuts), "black": black, "freeze": freeze, "sample_fps": sample_fps}


def events_from(text, start_key, end_key):
    starts = [float(x) for x in re.findall(rf"{start_key}:\s*([0-9.]+)", text)]
    ends = [float(x) for x in re.findall(rf"{end_key}:\s*([0-9.]+)", text)]
    out = []
    for i, start in enumerate(starts):
        end = ends[i] if i < len(ends) else None
        out.append((round(start, 3), None if end is None else round(end, 3)))
    return out


def audio_pass(path):
    graph = ("[0:a]asplit=2[a1][a2];"
             "[a1]silencedetect=noise=-30dB:d=0.5[o1];"
             "[a2]ebur128=peak=true[o2]")
    proc = run([
        "ffmpeg", "-hide_banner", "-nostdin", "-nostats", "-loglevel", "info", "-i", str(path),
        "-filter_complex", graph,
        "-map", "[o1]", "-f", "null", "/dev/null",
        "-map", "[o2]", "-f", "null", "/dev/null",
    ], timeout=3000, check=False)
    text = proc.stderr or ""
    silence = []
    starts = [float(x) for x in re.findall(r"silence_start:\s*(-?[0-9.]+)", text)]
    ends = [float(x) for x in re.findall(r"silence_end:\s*([0-9.]+)", text)]
    for i, start in enumerate(starts):
        end = ends[i] if i < len(ends) else None
        silence.append((round(max(0.0, start), 3), None if end is None else round(end, 3)))
    loudness = peak = None
    summary = text[text.rfind("Summary:"):] if "Summary:" in text else ""
    m = re.search(r"I:\s*(-?[0-9.]+)\s*LUFS", summary)
    if m:
        loudness = float(m.group(1))
    m = re.search(r"Peak:\s*(-?[0-9.]+)\s*dBFS", summary)
    if m:
        peak = float(m.group(1))
    return {"silence": silence, "loudness_lufs": loudness, "peak_dbfs": peak}


def dedupe(values):
    out = []
    for value in values:
        if not out or value - out[-1] > 0.2:
            out.append(value)
    return out


def pct(values, part):
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * part))))
    return round(ordered[index], 3)


def spread(start, end, count):
    span = max(0.2, end - start)
    return [round(start + span * (i + 0.5) / count, 3) for i in range(count)]


def grab(path, time_sec, dest, width=480, height=270):
    run(["ffmpeg", "-y", "-v", "error", "-ss", str(max(0.0, time_sec)), "-i", str(path), "-frames:v", "1",
         "-vf", f"scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black",
         "-q:v", "3", str(dest)], timeout=120, check=False)


def sheet(path, times, workdir, name, cols):
    cells = []
    for i, t in enumerate(times):
        cell = workdir / f"{name}-{i:02d}.jpg"
        grab(path, t, cell)
        if cell.exists():
            cells.append(cell)
    if not cells:
        return None
    rows = (len(cells) + cols - 1) // cols
    first = cells[0]
    dest = workdir / f"{name}-sheet.jpg"
    run(["ffmpeg", "-y", "-v", "error", "-framerate", "1", "-i", str(workdir / f"{name}-%02d.jpg"),
         "-vf", f"tile={cols}x{rows}", "-frames:v", "1", "-q:v", "4", str(dest)], timeout=300, check=False)
    return dest if dest.exists() else None


def groq_transcribe(media, segments, workdir):
    key = os.environ.get("GROQ_API_KEY", "").strip()
    if not key:
        return None, ["GROQ_API_KEY is missing, so no transcript could be made."]
    out = []
    warnings = []
    for index, (start, length) in enumerate(segments):
        audio = workdir / f"asr-{index}.mp3"
        run(["ffmpeg", "-y", "-v", "error", "-ss", str(start), "-t", str(length), "-i", str(media),
             "-vn", "-ac", "1", "-ar", "16000", "-c:a", "libmp3lame", "-b:a", "64k", str(audio)], timeout=600)
        if not audio.exists() or audio.stat().st_size < 1024:
            continue
        try:
            doc = groq_call(audio, key)
        except Exception as err:  # noqa: BLE001 - reported as a warning, not a failed analysis
            warnings.append(f"Groq failed for {start:.0f}s: {str(err)[:160]}")
            continue
        for seg in doc.get("segments") or []:
            text = str(seg.get("text") or "").strip()
            if not text:
                continue
            out.append({"start": round(float(seg.get("start") or 0) + start, 3),
                        "end": round(float(seg.get("end") or 0) + start, 3), "text": text})
        if doc.get("language") and not out:
            warnings.append("Groq returned no text.")
    if not out:
        return None, warnings
    return {"language": "", "source": "groq_asr", "segments": out}, warnings


def groq_call(audio_path, key):
    boundary = "----museboundary7f3a"
    fields = {"model": "whisper-large-v3-turbo", "response_format": "verbose_json", "temperature": "0"}
    parts = []
    for name, value in fields.items():
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode())
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"audio.mp3\"\r\n"
        f"Content-Type: audio/mpeg\r\n\r\n".encode() + audio_path.read_bytes() + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)
    base = os.environ.get("GROQ_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/")
    req = urllib.request.Request(f"{base}/audio/transcriptions", data=body, method="POST")
    req.add_header("Authorization", f"Bearer {key}")
    req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    req.add_header("User-Agent", UA)
    with urllib.request.urlopen(req, timeout=600) as res:
        return json.loads(res.read().decode("utf-8"))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--job", required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--profile", default="auto")
    parser.add_argument("--duration", default="0")
    args = parser.parse_args()

    secret = os.environ.get("MUSE_RUNNER_SECRET", "").strip()
    if not secret:
        raise SystemExit("MUSE_RUNNER_SECRET is missing")
    base = args.base.rstrip("/")

    log(f"[muse] job {args.job}: asking the Hub for the media")
    ctx = api(f"{base}/v1/internal/jobs/{args.job}/context", data={}, headers={"x-muse-runner": secret}, timeout=60)
    job = ctx["job"]
    profile = job.get("profile") or args.profile
    media_url = ctx["media"]["url"]
    result_token = ctx["result_token"]

    workdir = Path(tempfile.mkdtemp(prefix="muse-"))
    media = workdir / "media.bin"
    try:
        log(f"[muse] downloading {round(ctx['media']['bytes'] / 1048576, 1)} MB")
        req = urllib.request.Request(media_url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=1800) as res, open(media, "wb") as fh:
            shutil.copyfileobj(res, fh, 1024 * 256)
        info = probe(media)
        duration = float(info.get("duration_sec") or job.get("duration_sec") or 0)
        is_short = profile == "short_screen"
        warnings = []

        log(f"[muse] measuring ({round(duration, 1)}s, {info.get('width')}x{info.get('height')})")
        visual = visual_pass(media, duration, workdir)
        audio = audio_pass(media) if info.get("has_audio") else {"silence": [], "loudness_lufs": None, "peak_dbfs": None}

        cuts = visual["cuts"]
        shot_lengths = [round(b - a, 3) for a, b in zip([0.0] + cuts, cuts + [duration]) if b - a > 0.05]
        black_sec = sum((end - start) for start, end in visual["black"] if end)
        freeze_sec = sum((end - start) for start, end in visual["freeze"] if end)
        silence_sec = sum((end - start) for start, end in audio["silence"] if end)

        transcript = None
        if ctx.get("captions") and ctx["captions"].get("segments"):
            transcript = {"language": ctx["captions"].get("language") or "", "source": ctx["captions"].get("source") or "youtube_captions",
                          "segments": ctx["captions"]["segments"]}
            log(f"[muse] using {len(transcript['segments'])} YouTube caption segments")
        elif ctx.get("transcript_needed"):
            windows = [(0.0, duration)] if duration <= 120 else [(0.0, 60.0), (max(0.0, duration - 60.0), 60.0)]
            log("[muse] no captions; transcribing with Groq")
            transcript, asr_warnings = groq_transcribe(media, windows, workdir)
            warnings += asr_warnings

        hook_end = min(duration, SHORT_CUT_SECONDS if is_short else LONG_HOOK_SECONDS)
        hook_times = spread(0.0, hook_end, 8)
        body_start = hook_end if is_short else 0.0
        body_times = spread(body_start, max(body_start + 1.0, duration), 12)
        hook = sheet(media, hook_times, workdir, "hook", 4)
        body = sheet(media, body_times, workdir, "body", 4)

        anomalies = []
        for start, end in visual["black"]:
            if end and end - start >= 0.3:
                anomalies.append({"kind": "black", "start": start, "end": end, "note": "black frames"})
        for start, end in visual["freeze"]:
            if end and end - start >= 1.0:
                anomalies.append({"kind": "freeze", "start": start, "end": end, "note": "frozen picture"})
        for start, end in audio["silence"]:
            if end and end - start >= 1.5:
                anomalies.append({"kind": "silence", "start": start, "end": end, "note": "no sound"})
        anomalies.sort(key=lambda a: a["start"])

        sheets = {}
        for slot, path in (("hook", hook), ("body", body)):
            if path and path.exists():
                sheets[slot] = {"base64": base64.b64encode(path.read_bytes()).decode("ascii"),
                                "times": hook_times if slot == "hook" else body_times}

        speech_sec = 0.0
        if transcript:
            speech_sec = sum(max(0.0, float(s["end"]) - float(s["start"])) for s in transcript["segments"])

        result = {
            "schema": ANALYSIS_VERSION,
            "analysis_version": ANALYSIS_VERSION,
            "job_id": args.job,
            "profile": profile,
            "duration_sec": round(duration, 3),
            "video": {"width": info.get("width"), "height": info.get("height"), "fps": info.get("fps"), "video_codec": info.get("video_codec")},
            "metrics": {
                "cuts": len(cuts),
                "cuts_per_min": round(len(cuts) / (duration / 60.0), 2) if duration > 0 else 0,
                "shot_median_sec": pct(shot_lengths, 0.5),
                "shot_p10_sec": pct(shot_lengths, 0.1),
                "shot_p90_sec": pct(shot_lengths, 0.9),
                "static_ratio": round(freeze_sec / duration, 4) if duration else 0,
                "silence_ratio": round(silence_sec / duration, 4) if duration else 0,
                "speech_ratio": round(speech_sec / duration, 4) if duration else 0,
                "loudness_lufs": audio.get("loudness_lufs"),
                "peak_dbfs": audio.get("peak_dbfs"),
                "black_seconds": round(black_sec, 3),
                "freeze_seconds": round(freeze_sec, 3),
                "fps": info.get("fps"),
                "sampled_fps": visual.get("sample_fps"),
            },
            "cuts": cuts[:400],
            "anomalies": anomalies[:40],
            "transcript": transcript,
            "sheets": sheets,
            "warnings": warnings + ([] if transcript else ["No transcript: no YouTube captions and no speech-to-text result."]),
        }

        log(f"[muse] {len(cuts)} cuts, {len(anomalies)} anomalies, sheets: {sorted(sheets)}")
        api(f"{base}/v1/internal/jobs/{args.job}/result", data=result,
            headers={"x-muse-result": result_token}, timeout=300)
        log("[muse] report delivered")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    started = time.time()
    try:
        main()
    except SystemExit:
        raise
    except Exception as error:  # noqa: BLE001 - workflow log needs a clear one-line reason
        print(f"[muse] failed: {error}", flush=True)
        sys.exit(1)
    log(f"[muse] done in {round(time.time() - started, 1)}s")

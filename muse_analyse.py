#!/usr/bin/env python3
"""Muse video analysis runner.

Runs on a GitHub Actions runner: fetches a signed media link from the Media Hub,
measures the video with FFmpeg, builds two contact sheets and (only when YouTube
had no captions) transcribes with Groq, then posts one small report back.

Every expected failure is reported to /v1/internal/jobs/<id>/failure with a stage,
stable error code, an owner (github_runner, muse_hub, vps, or external), and an
action. The workflow has a second, inline failure callback for failures before
this file can start. No signed media URL, runner secret, failure token, or result
token is printed.
"""
import argparse
import base64
import http.client
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ANALYSIS_VERSION = "muse-runner/1.4.0"
UA = "MediaHub-MuseRunner/1.4.0"

# Groq returns language names rather than consistently returning BCP-47 codes.
# Keep the hint and the returned transcript in the same small code vocabulary.
LANGUAGE_NAMES = {
    "english": "en", "hindi": "hi", "persian": "fa", "farsi": "fa",
    "arabic": "ar", "swedish": "sv", "german": "de", "french": "fr",
    "spanish": "es", "castilian": "es", "italian": "it", "portuguese": "pt",
    "russian": "ru", "japanese": "ja", "korean": "ko", "chinese": "zh",
    "mandarin": "zh", "cantonese": "yue", "turkish": "tr", "dutch": "nl",
    "polish": "pl", "ukrainian": "uk", "czech": "cs", "danish": "da",
    "norwegian": "no", "finnish": "fi", "greek": "el", "hebrew": "he",
    "hungarian": "hu", "romanian": "ro", "bengali": "bn", "tamil": "ta",
    "telugu": "te", "kannada": "kn", "malayalam": "ml", "marathi": "mr",
    "gujarati": "gu", "punjabi": "pa", "nepali": "ne", "thai": "th",
    "vietnamese": "vi", "indonesian": "id", "swahili": "sw",
}


def language_code(value):
    """Return a Groq-compatible base language code, or '' for unknown/auto."""
    raw = str(value or "").strip().lower().replace("_", "-")
    if not raw or raw in {"auto", "und", "unknown", "none", "null", "original"}:
        return ""
    raw = LANGUAGE_NAMES.get(raw, raw)
    if re.fullmatch(r"[a-z]{2,3}(?:-[a-z0-9]{2,8})*", raw):
        return raw.split("-", 1)[0]
    return ""


SHORT_CUT_SECONDS = 5.0
LONG_HOOK_SECONDS = 30.0

# The top-level handler uses this to report errors even when main() did not get
# far enough to return a context or a result token.
RUNTIME = {"job_id": "", "base_url": "", "runner_secret": "", "failure_token": "", "result_token": ""}


class RunnerError(Exception):
    """An error safe to send to Muse and to the Actions log."""

    def __init__(self, stage, code, message, source="github_runner", action=""):
        super().__init__(message)
        self.stage = stage
        self.code = code
        self.message = clean(message)
        self.source = source
        self.action = clean(action)

    def payload(self):
        return {"stage": self.stage, "code": self.code, "message": self.message,
                "source": self.source, "action": self.action}


def clean(value, limit=900):
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or "")).strip()
    return text[:limit]


def log(message):
    print(clean(message, 1200), flush=True)


def _response_error(raw):
    try:
        doc = json.loads(raw.decode("utf-8", "replace"))
        error = doc.get("error") if isinstance(doc, dict) else None
        if isinstance(error, dict):
            return clean(error.get("code"), 100), clean(error.get("message"), 500)
        if isinstance(doc, dict):
            return "", clean(doc.get("message"), 500)
    except (ValueError, AttributeError):
        pass
    return "", ""


def api(url, data=None, headers=None, method=None, timeout=120, *,
        stage="hub_context", code="HUB_CONTEXT_FAILED", action=""):
    """Call a JSON Hub endpoint and turn transport/HTTP failures into RunnerError."""
    body = None if data is None else json.dumps(data).encode("utf-8")
    req = urllib.request.Request(url, data=body, method=method or ("POST" if body else "GET"))
    req.add_header("User-Agent", UA)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    host = urllib.parse.urlsplit(url).hostname or "Muse Hub"
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            raw = res.read()
            if not raw:
                return {}
            try:
                doc = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as err:
                raise RunnerError(stage, code, f"Muse Hub returned invalid JSON during {stage.replace('_', ' ')}. Check the VPS Muse service and its logs.", "muse_hub", action or "Restart or inspect the Muse service on the VPS; do not retry the video download first.") from err
            if not isinstance(doc, dict):
                raise RunnerError(stage, code, "Muse Hub returned an unexpected JSON response. Check the VPS Muse service.", "muse_hub", action or "Inspect the Muse service response and logs on the VPS.")
            return doc
    except urllib.error.HTTPError as err:
        raw = err.read()[:2000]
        hub_code, hub_message = _response_error(raw)
        suffix = f" Hub error: {hub_code}: {hub_message}" if hub_message else ""
        if err.code in (401, 403):
            if stage == "result_delivery":
                raise RunnerError(stage, "RESULT_AUTH_FAILED", f"Muse Hub rejected the result token (HTTP {err.code}). The runner could not deliver its report.{suffix}", "github_runner", "Check that the runner received a fresh context and that the Hub job has not expired; then rerun the workflow.") from err
            raise RunnerError(stage, "HUB_AUTH_FAILED", f"Muse Hub rejected the GitHub runner credentials (HTTP {err.code}).{suffix}", "github_runner", "Make the GitHub repository secret MUSE_RUNNER_SECRET match the runner secret in the Muse setup page, then resync the workflow.") from err
        if err.code in (404, 410):
            raise RunnerError(stage, "HUB_JOB_UNAVAILABLE" if stage != "result_delivery" else "RESULT_DELIVERY_FAILED", f"Muse Hub could not find an active job for this run (HTTP {err.code}).{suffix}", "muse_hub", "Start a new analysis. If this repeats, check the Muse job cleanup/TTL settings on the VPS.") from err
        if err.code >= 500:
            raise RunnerError(stage, "HUB_UNAVAILABLE" if stage != "result_delivery" else "RESULT_DELIVERY_FAILED", f"Muse Hub/VPS returned HTTP {err.code} during {stage.replace('_', ' ')}.{suffix}", "muse_hub", "Check the Muse service, reverse proxy, and VPS logs; this is a Hub/VPS error, not an FFmpeg error.") from err
        raise RunnerError(stage, code, f"Muse Hub returned HTTP {err.code} during {stage.replace('_', ' ')}.{suffix}", "muse_hub", action or "Read the Hub error code and message, then correct the Muse configuration or start a new analysis.") from err
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as err:
        reason = clean(getattr(err, "reason", err), 240)
        if stage == "result_delivery":
            raise RunnerError(stage, "RESULT_DELIVERY_FAILED", f"The GitHub Actions runner could not reach Muse Hub/VPS to deliver the result ({reason}). Check the public base URL, DNS, Caddy, and VPS firewall.", "github_runner", "Verify that the GitHub runner can reach the Muse public URL and that the VPS is online; the analysis itself may have completed.") from err
        raise RunnerError(stage, "HUB_CONNECTIVITY_FAILED", f"The GitHub Actions runner could not reach Muse Hub/VPS at {host} ({reason}). Check the Muse public base URL, DNS, Caddy, and VPS firewall.", "github_runner", "Test the saved Muse public URL from the Actions runner and inspect the VPS proxy/firewall; do not blame the video or FFmpeg.") from err


def run(cmd, timeout=3600, *, stage="ffmpeg_analysis", code="FFMPEG_ANALYSIS_FAILED", action="Check the FFmpeg command and the Actions log; rerun after the runner tools are healthy."):
    """Run a required tool. Required FFmpeg passes never silently accept a partial result."""
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout)
    except FileNotFoundError as err:
        raise RunnerError("tool_provisioning", "TOOL_PROVISIONING_FAILED", f"{cmd[0]} is not installed on the GitHub Actions runner. The workflow must install FFmpeg/ffprobe before analysis.", "github_runner", "Update the workflow's Install FFmpeg step, verify apt can reach Ubuntu repositories, and rerun the Actions job.") from err
    except subprocess.TimeoutExpired as err:
        raise RunnerError(stage, code, f"{cmd[0]} exceeded its {timeout}-second limit during {stage.replace('_', ' ')}.", "github_runner", action) from err
    except OSError as err:
        raise RunnerError(stage, code, f"Could not execute {cmd[0]} on the GitHub Actions runner: {clean(err, 240)}", "github_runner", action) from err
    if proc.returncode != 0:
        tail = clean((proc.stderr or proc.stdout or "")[-700:], 700)
        raise RunnerError(stage, code, f"{cmd[0]} exited with code {proc.returncode} during {stage.replace('_', ' ')}: {tail}", "github_runner", action)
    return proc


def probe(path):
    out = run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
              stage="ffprobe", code="FFMPEG_PROBE_FAILED", action="Check that ffprobe is installed and that the downloaded file is a complete video.").stdout
    try:
        doc = json.loads(out or "{}")
    except ValueError as err:
        raise RunnerError("ffprobe", "FFMPEG_PROBE_FAILED", "ffprobe returned invalid JSON; refusing to guess video metadata.", "github_runner", "Check the ffprobe version and the media file in the Actions log.") from err
    streams = doc.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not video or not video.get("width") or not video.get("height"):
        raise RunnerError("ffprobe", "FFMPEG_PROBE_FAILED", "ffprobe found no usable video stream; refusing to report a partial analysis.", "github_runner", "Check that the media download is complete and contains a video stream, then rerun.")
    try:
        duration = float((doc.get("format") or {}).get("duration") or video.get("duration") or 0)
    except (TypeError, ValueError) as err:
        raise RunnerError("ffprobe", "FFMPEG_PROBE_FAILED", "ffprobe returned an invalid video duration.", "github_runner", "Check the media file and ffprobe output in the Actions log, then rerun.") from err
    if not math.isfinite(duration):
        raise RunnerError("ffprobe", "FFMPEG_PROBE_FAILED", "ffprobe returned a non-finite video duration.", "github_runner", "Check the media file and ffprobe output in the Actions log, then rerun.")
    fps = 0.0
    rate = str(video.get("avg_frame_rate") or "0/0")
    if "/" in rate:
        num, _, den = rate.partition("/")
        try:
            fps = float(num) / float(den) if float(den) else 0.0
        except ValueError:
            fps = 0.0
    if not math.isfinite(fps):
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
    """One required decode pass: cut points, black frames and frozen stretches."""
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
    ], timeout=3000)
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
    ], timeout=3000)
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
    if loudness is None or peak is None:
        raise RunnerError("ffmpeg_analysis", "FFMPEG_ANALYSIS_FAILED", "FFmpeg did not produce a complete ebur128 loudness/peak summary; refusing to report partial audio metrics.", "github_runner", "Check the FFmpeg build and the complete Actions log, then rerun the analysis.")
    # ebur128's ``peak=true`` summary is the *true* peak, not the sample peak.
    # Keep the old key as a deprecated alias for older Hub consumers.
    return {"silence": silence, "loudness_lufs": loudness, "true_peak_dbtp": peak, "peak_dbfs": peak}


def dedupe(values):
    out = []
    for value in values:
        if not out or value - out[-1] > 0.2:
            out.append(value)
    return out


def _non_speech_marker(text):
    """Fallback for old runner payloads that lack the Hub speech flag."""
    value = re.sub(r"<[^>]*>", " ", str(text or "")).strip()
    if len(value) < 2 or value[0] not in "[({<" or value[-1] not in "])}>":
        return False
    value = value[1:-1].replace("♪", " ").replace("♫", " ").strip()
    # Both useful events (applause/laughter) and generic music/SFX markers are
    # non-speech for coverage.  Unknown bracketed text is left as speech.
    return bool(re.search(
        r"music|musical|song|singing|sound|sfx|silence|inaudible|unintelligible|"
        r"crosstalk|noise|ambience|applause|laughter|cheering|cheers|crying|gasp|"
        r"snicker|chuckle|bell|ding|beep|संगीत|गाना|ध्वनि|आवाज़|शोर|हँसी|तालियाँ|रोना|घंटी",
        value, re.IGNORECASE))


def covered_seconds(items, duration):
    """Union of cleaned, non-overlapping *speech caption* intervals.

    Raw word timings are intentionally not preferred: rolling JSON3 windows
    can repeat those words.  The Hub cleans YouTube segments before this
function runs; the marker fallback also protects older runner payloads.
    This is transcript timing coverage, not an acoustic speech/VAD measurement.
    """
    try:
        duration = float(duration)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(duration) or duration <= 0:
        return 0.0
    intervals = []
    for item in items.get("segments") or []:
        if not isinstance(item, dict) or item.get("speech") is False or _non_speech_marker(item.get("text")):
            continue
        try:
            start = max(0.0, float(item.get("start") or 0))
            end = min(duration, float(item.get("end") or start))
        except (AttributeError, TypeError, ValueError):
            continue
        if end > start:
            intervals.append((start, end))
    if not intervals:
        return 0.0
    intervals.sort()
    total = 0.0
    cur_start, cur_end = intervals[0]
    for start, end in intervals[1:]:
        if start <= cur_end:
            cur_end = max(cur_end, end)
        else:
            total += cur_end - cur_start
            cur_start, cur_end = start, end
    return round(total + cur_end - cur_start, 3)


def evenly_pick(values, limit):
    """Keep a bounded list without silently keeping only the video's beginning."""
    if len(values) <= limit:
        return list(values)
    if limit <= 0:
        return []
    if limit == 1:
        return [values[0]]
    picked = []
    for i in range(limit):
        index = round(i * (len(values) - 1) / (limit - 1))
        value = values[index]
        if value not in picked:
            picked.append(value)
    return picked


def select_anomalies(anomalies, duration, limit=40):
    """Select severe examples in time buckets across the whole video.

    The public summary is small, but the totals still describe every detected
    event.  Round-robin buckets prevent a long run of one kind at the start from
    hiding black/freeze/silence events near the end.
    """
    if limit <= 0:
        return []
    if len(anomalies) <= limit:
        return sorted(anomalies, key=lambda a: a["start"])
    # Never use more buckets than the output can show; otherwise a small
    # summary could omit the final buckets entirely.
    bucket_count = min(12, limit)
    buckets = [[] for _ in range(bucket_count)]
    for anomaly in anomalies:
        if duration > 0:
            index = min(bucket_count - 1, max(0, int(float(anomaly["start"]) / duration * bucket_count)))
        else:
            index = 0
        buckets[index].append(anomaly)
    for bucket in buckets:
        bucket.sort(key=lambda a: (-(float(a.get("end") or a["start"]) - float(a["start"])), a["start"]))
    picked = []
    while len(picked) < limit:
        added = False
        for bucket in buckets:
            if bucket:
                picked.append(bucket.pop(0))
                added = True
                if len(picked) == limit:
                    break
        if not added:
            break
    return sorted(picked, key=lambda a: a["start"])


def pct(values, part):
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * part))))
    return round(ordered[index], 3)


def spread(start, end, count):
    # Never invent timestamps past EOF. Very short videos need overlapping
    # hook/body samples rather than a fabricated one-second tail.
    span = max(0.0, end - start)
    if span <= 0:
        return [round(start, 3) for _ in range(count)]
    return [round(start + span * (i + 0.5) / count, 3) for i in range(count)]


def sheet_layout(width, height):
    """Use portrait cells for portrait sources; never pillarbox a Short tiny."""
    try:
        portrait = float(height) > float(width) and float(width) > 0
    except (TypeError, ValueError):
        portrait = False
    if portrait:
        return {"orientation": "portrait", "width": 270, "height": 480}
    return {"orientation": "landscape", "width": 480, "height": 270}


def grab(path, time_sec, dest, width=480, height=270):
    run(["ffmpeg", "-y", "-v", "error", "-ss", str(max(0.0, time_sec)), "-i", str(path), "-frames:v", "1",
         "-vf", f"scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black",
         "-q:v", "3", str(dest)], timeout=120, stage="contact_sheets", code="FFMPEG_SHEET_FAILED")
    if not dest.is_file() or dest.stat().st_size == 0:
        raise RunnerError("contact_sheets", "FFMPEG_SHEET_FAILED", f"FFmpeg did not create the requested frame at {time_sec}s.", "github_runner", "Check the FFmpeg frame extraction errors in the Actions log and rerun.")


def sheet(path, times, workdir, name, cols, layout=None):
    layout = layout or sheet_layout(640, 360)
    cells = []
    for i, t in enumerate(times):
        cell = workdir / f"{name}-{i:02d}.jpg"
        grab(path, t, cell, layout["width"], layout["height"])
        cells.append(cell)
    if len(cells) != len(times) or not cells:
        raise RunnerError("contact_sheets", "FFMPEG_SHEET_FAILED", "Not every requested contact-sheet frame was produced.", "github_runner", "Do not accept a partial contact sheet; fix FFmpeg and rerun.")
    rows = (len(cells) + cols - 1) // cols
    dest = workdir / f"{name}-sheet.jpg"
    run(["ffmpeg", "-y", "-v", "error", "-framerate", "1", "-i", str(workdir / f"{name}-%02d.jpg"),
         "-vf", f"tile={cols}x{rows}", "-frames:v", "1", "-q:v", "4", str(dest)], timeout=300,
        stage="contact_sheets", code="FFMPEG_SHEET_FAILED")
    if not dest.is_file() or dest.stat().st_size == 0:
        raise RunnerError("contact_sheets", "FFMPEG_SHEET_FAILED", "FFmpeg did not create a complete contact sheet.", "github_runner", "Check the contact-sheet FFmpeg command in the Actions log and rerun.")
    return dest


def groq_transcribe(media, segments, workdir, language=""):
    key = os.environ.get("GROQ_API_KEY", "").strip()
    hint = language_code(language)
    if not key:
        return None, ["GROQ_API_KEY is missing, so no transcript could be made. Add the optional Groq secret if speech-to-text is required."]
    out = []
    word_timings = []
    warnings = []
    detected_languages = []
    for index, (start, length) in enumerate(segments):
        audio = workdir / f"asr-{index}.mp3"
        run(["ffmpeg", "-y", "-v", "error", "-ss", str(start), "-t", str(length), "-i", str(media),
             "-vn", "-ac", "1", "-ar", "16000", "-c:a", "libmp3lame", "-b:a", "64k", str(audio)],
            timeout=600, stage="speech_audio", code="FFMPEG_ANALYSIS_FAILED")
        if not audio.is_file() or audio.stat().st_size < 1024:
            raise RunnerError("speech_audio", "FFMPEG_ANALYSIS_FAILED", "FFmpeg did not create a usable audio clip for speech-to-text.", "github_runner", "Check the FFmpeg audio extraction command and rerun; no partial transcript will be reported as complete.")
        try:
            doc = groq_call(audio, key, hint)
        except urllib.error.HTTPError as err:
            err.read()
            if err.code in (401, 403):
                warnings.append(f"GROQ_AUTH_FAILED: Groq rejected the optional API key (HTTP {err.code}). Update GROQ_API_KEY if a transcript is required.")
            else:
                warnings.append(f"GROQ_REQUEST_FAILED: Groq returned HTTP {err.code}; the rest of the analysis can still be used.")
            continue
        except Exception as err:  # noqa: BLE001 - optional ASR is a warning, not a failed video analysis
            warnings.append(f"GROQ_CONNECTIVITY_FAILED: {clean(err, 180)}; the rest of the analysis can still be used.")
            continue
        detected = language_code(doc.get("language"))
        if detected:
            detected_languages.append(detected)
        before_count = len(out)
        for seg in doc.get("segments") or []:
            text = str(seg.get("text") or "").strip()
            if not text:
                continue
            out.append({"start": round(float(seg.get("start") or 0) + start, 3),
                        "end": round(float(seg.get("end") or 0) + start, 3), "text": text})
        for word in doc.get("words") or []:
            try:
                text = str(word.get("word") or word.get("text") or "").strip()
                word_start = float(word.get("start") or 0) + start
                word_end = float(word.get("end") or word_start - start) + start
                if text and word_end > word_start:
                    word_timings.append({"start": round(word_start, 3), "end": round(word_end, 3), "text": text})
            except (AttributeError, TypeError, ValueError):
                continue
        if len(out) == before_count:
            warnings.append("GROQ_EMPTY_RESULT: Groq returned no text for a sampled clip; no transcript was attached for that clip.")
    if not out:
        return None, warnings
    detected_language = max(set(detected_languages), key=lambda value: (detected_languages.count(value), value)) if detected_languages else ""
    return {"language": detected_language or hint, "source": "groq_asr", "segments": out, "word_timings": word_timings}, warnings


def groq_call(audio_path, key, language=""):
    boundary = "----museboundary7f3a"
    fields = {"model": "whisper-large-v3-turbo", "response_format": "verbose_json", "temperature": "0"}
    hint = language_code(language)
    if hint:
        fields["language"] = hint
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


def validate_base(base):
    parts = urllib.parse.urlsplit(base)
    host = (parts.hostname or "").lower()
    valid = parts.scheme in ("http", "https") and bool(parts.netloc) and not parts.username and not parts.password and not parts.query and not parts.fragment
    local_http = parts.scheme == "http" and host in ("localhost", "127.0.0.1", "::1")
    if not valid or (parts.scheme == "http" and not local_http):
        raise RunnerError("runner_startup", "RUNNER_CONFIG_ERROR", "MUSE_BASE_URL must be an HTTPS origin without credentials, query, or fragment (HTTP is allowed only for local tests).", "github_runner", "Correct the base_url input on the Muse setup page and dispatch a new analysis.")


def download_media(media_url, destination, expected_bytes):
    parts = urllib.parse.urlsplit(media_url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        raise RunnerError("media_download", "MEDIA_DOWNLOAD_FAILED", "Muse Hub returned an invalid signed media URL.", "muse_hub", "Start a new analysis so the VPS issues a fresh context and media link.")
    try:
        req = urllib.request.Request(media_url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=1800) as res, open(destination, "wb") as fh:
            shutil.copyfileobj(res, fh, 1024 * 256)
    except urllib.error.HTTPError as err:
        err.read()
        if err.code in (401, 403):
            raise RunnerError("media_download", "MEDIA_AUTH_FAILED", f"Muse Hub rejected the signed media link (HTTP {err.code}).", "muse_hub", "Start a new analysis for a fresh signed link; if it repeats, check the VPS file permissions and media TTL.") from err
        if err.code in (404, 410):
            raise RunnerError("media_download", "MEDIA_EXPIRED", f"The downloaded media is missing or expired on Muse Hub/VPS (HTTP {err.code}).", "muse_hub", "Start a new analysis; check the VPS media cleanup and TTL settings if this happens immediately.") from err
        raise RunnerError("media_download", "MEDIA_DOWNLOAD_FAILED", f"Muse Hub/VPS returned HTTP {err.code} while downloading the media.", "muse_hub", "Inspect the VPS Muse file storage and reverse-proxy logs; this is not a GitHub FFmpeg failure.") from err
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as err:
        reason = clean(getattr(err, "reason", err), 240)
        raise RunnerError("media_download", "HUB_CONNECTIVITY_FAILED", f"The GitHub Actions runner could not download media from Muse Hub/VPS ({reason}). Check DNS, Caddy, TLS, and the VPS firewall.", "github_runner", "Test the saved Muse public URL from the Actions runner and inspect VPS connectivity; do not treat this as an FFmpeg error.") from err
    if not destination.is_file() or destination.stat().st_size == 0:
        raise RunnerError("media_download", "MEDIA_DOWNLOAD_FAILED", "The media download produced an empty file.", "muse_hub", "Check VPS storage and start a new analysis.")
    actual = destination.stat().st_size
    if expected_bytes and actual != expected_bytes:
        raise RunnerError("media_download", "MEDIA_DOWNLOAD_FAILED", f"The media download is incomplete: expected {expected_bytes} bytes but received {actual}.", "muse_hub", "Check VPS storage/proxy buffering and start a new analysis; do not analyse a truncated file.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--job", required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--profile", default="auto")
    parser.add_argument("--duration", default="0")
    args = parser.parse_args()

    RUNTIME.update({"job_id": args.job, "base_url": args.base.rstrip("/"), "runner_secret": os.environ.get("MUSE_RUNNER_SECRET", "").strip(), "failure_token": os.environ.get("MUSE_FAILURE_TOKEN", "").strip(), "result_token": ""})
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,160}", args.job):
        raise RunnerError("runner_startup", "RUNNER_CONFIG_ERROR", "The Muse job id is missing or has an invalid format.", "github_runner", "Check the job_id workflow input and dispatch the analysis again.")
    base = RUNTIME["base_url"]
    validate_base(base)
    if not RUNTIME["runner_secret"]:
        raise RunnerError("runner_startup", "HUB_AUTH_FAILED", "MUSE_RUNNER_SECRET is missing on the GitHub repository.", "github_runner", "Add MUSE_RUNNER_SECRET using the Muse setup page's Write workflow and secrets action, then rerun.")

    log(f"[muse] job {args.job}: asking the Hub for the media")
    ctx = api(f"{base}/v1/internal/jobs/{args.job}/context", data={}, headers={"x-muse-runner": RUNTIME["runner_secret"]}, timeout=60,
              stage="hub_context", code="HUB_CONTEXT_FAILED", action="Check the runner secret, Muse public URL, and VPS Muse service; then rerun.")
    if ctx.get("ok") is not True:
        raise RunnerError("hub_context", "HUB_CONTEXT_FAILED", "Muse Hub did not confirm a valid analysis context.", "muse_hub", "Read the Hub error and correct the Muse configuration before rerunning.")
    try:
        job = ctx["job"]
        media_context = ctx["media"]
        if not isinstance(job, dict) or not isinstance(media_context, dict):
            raise TypeError("job/media must be objects")
        media_ref = media_context["url"]
        result_token = ctx["result_token"]
        expected_bytes = int(media_context.get("bytes") or 0)
    except (KeyError, TypeError, ValueError, AttributeError) as err:
        raise RunnerError("hub_context", "HUB_CONTEXT_FAILED", "Muse Hub returned an incomplete analysis context.", "muse_hub", "Check the VPS Muse service version and start a new analysis.") from err
    if not isinstance(media_ref, str) or not media_ref.strip() or expected_bytes < 0:
        raise RunnerError("hub_context", "HUB_CONTEXT_FAILED", "Muse Hub returned an invalid media reference or size.", "muse_hub", "Check the VPS media context and start a new analysis.")
    if not isinstance(result_token, str) or not result_token:
        raise RunnerError("hub_context", "HUB_CONTEXT_FAILED", "Muse Hub did not issue a result token.", "muse_hub", "Update and restart the Muse service on the VPS, then start a new analysis.")
    RUNTIME["result_token"] = result_token
    profile = job.get("profile") or args.profile
    try:
        media_url = urllib.parse.urljoin(base + "/", media_ref)
    except ValueError as err:
        raise RunnerError("media_download", "MEDIA_DOWNLOAD_FAILED", "Muse Hub returned a malformed signed media URL.", "muse_hub", "Start a new analysis so the VPS issues a fresh media link.") from err

    workdir = Path(tempfile.mkdtemp(prefix="muse-"))
    media = workdir / "media.bin"
    try:
        log(f"[muse] downloading {round(expected_bytes / 1048576, 1)} MB")
        download_media(media_url, media, expected_bytes)
        info = probe(media)
        try:
            duration = float(info.get("duration_sec") or job.get("duration_sec") or args.duration or 0)
        except (TypeError, ValueError) as err:
            raise RunnerError("ffprobe", "FFMPEG_PROBE_FAILED", "The video duration is invalid.", "github_runner", "Check the media metadata and ffprobe output in the Actions log, then rerun.") from err
        if not math.isfinite(duration) or duration <= 0:
            raise RunnerError("ffprobe", "FFMPEG_PROBE_FAILED", "The video duration could not be determined.", "github_runner", "Check that the downloaded media is complete and ffprobe can read its duration.")
        is_short = profile == "short_screen"
        warnings = []
        screening_context = ctx.get("screening") or {}
        if is_short and screening_context.get("warning"):
            warnings.append(clean(screening_context["warning"], 200))

        log(f"[muse] measuring ({round(duration, 1)}s, {info.get('width')}x{info.get('height')})")
        visual = visual_pass(media, duration, workdir)
        if info.get("has_audio"):
            audio = audio_pass(media)
        else:
            audio = {"silence": [], "loudness_lufs": None, "true_peak_dbtp": None, "peak_dbfs": None}
            warnings.append("No audio stream was present; audio metrics are unavailable.")

        cuts = visual["cuts"]
        shot_lengths = [round(b - a, 3) for a, b in zip([0.0] + cuts, cuts + [duration]) if b - a > 0.05]
        black_sec = sum((end - start) for start, end in visual["black"] if end)
        freeze_sec = sum((end - start) for start, end in visual["freeze"] if end)
        silence_sec = sum((end - start) for start, end in audio["silence"] if end)

        transcript = None
        if ctx.get("captions") and ctx["captions"].get("segments"):
            transcript = {"language": ctx["captions"].get("language") or job.get("language") or "", "source": ctx["captions"].get("source") or "youtube_captions",
                          "segments": ctx["captions"]["segments"],
                          "word_timings": ctx["captions"].get("word_timings") or [],
                          "caption_cleaned": bool(ctx["captions"].get("caption_cleaned")),
                          "total_segments": ctx["captions"].get("total_segments") or len(ctx["captions"]["segments"]),
                          "truncated": bool(ctx["captions"].get("truncated"))}
            log(f"[muse] using {len(transcript['segments'])} YouTube caption segments")
        elif ctx.get("transcript_needed"):
            windows = [(0.0, duration)] if duration <= 120 else [(0.0, 60.0), (max(0.0, duration - 60.0), 60.0)]
            log("[muse] no captions; transcribing with Groq")
            transcript, asr_warnings = groq_transcribe(media, windows, workdir, job.get("language") or ctx.get("language") or "")
            warnings += asr_warnings

        hook_end = min(duration, SHORT_CUT_SECONDS if is_short else LONG_HOOK_SECONDS)
        hook_times = spread(0.0, hook_end, 8)
        body_start = hook_end if is_short else 0.0
        if is_short and duration <= hook_end:
            # The whole clip is the hook window. Overlap the body sheet inside
            # the real duration instead of requesting frames after EOF.
            body_start = max(0.0, duration - min(1.0, duration * 0.25))
        body_times = spread(body_start, duration, 12)
        layout = sheet_layout(info.get("width"), info.get("height"))
        hook = sheet(media, hook_times, workdir, "hook", 4, layout)
        body = sheet(media, body_times, workdir, "body", 4, layout)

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
        anomaly_totals = {}
        for anomaly in anomalies:
            kind = str(anomaly.get("kind") or "unknown")
            anomaly_totals[kind] = anomaly_totals.get(kind, 0) + 1
        selected_anomalies = select_anomalies(anomalies, duration, 40)

        sheets = {}
        for slot, path in (("hook", hook), ("body", body)):
            sheets[slot] = {"base64": base64.b64encode(path.read_bytes()).decode("ascii"),
                            "times": hook_times if slot == "hook" else body_times,
                            "orientation": layout["orientation"],
                            "cell_width": layout["width"], "cell_height": layout["height"]}

        # Coverage is the union of cleaned speech caption intervals.  It is
        # not a claim about acoustic speech/VAD, and raw word timings are not
        # allowed to reintroduce rolling duplicates.
        transcript_sec = covered_seconds(transcript or {}, duration) if transcript else 0.0
        transcript_coverage = round(transcript_sec / duration, 4) if transcript and duration else None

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
                "transcript_coverage_ratio": transcript_coverage,
                # Deprecated compatibility alias for the same cleaned speech
                # caption coverage; it is not a voiced-audio measurement.
                "speech_ratio": transcript_coverage if transcript_coverage is not None else 0,
                "loudness_lufs": audio.get("loudness_lufs"),
                "true_peak_dbtp": audio.get("true_peak_dbtp"),
                "peak_dbfs": audio.get("true_peak_dbtp"),
                "black_seconds": round(black_sec, 3),
                "freeze_seconds": round(freeze_sec, 3),
                "fps": info.get("fps"),
                "sampled_fps": visual.get("sample_fps"),
            },
            "cuts": evenly_pick(cuts, 400),
            "cuts_truncated": len(cuts) > 400,
            "anomalies": selected_anomalies,
            "anomalies_truncated": len(selected_anomalies) < len(anomalies),
            "anomaly_total": len(anomalies),
            "anomaly_totals": anomaly_totals,
            "transcript": transcript,
            "sheets": sheets,
            "warnings": warnings + ([] if transcript else ["No transcript: no YouTube captions and no speech-to-text result."]),
        }

        log(f"[muse] {len(cuts)} cuts, {len(anomalies)} anomalies, sheets: {sorted(sheets)}")
        reply = api(f"{base}/v1/internal/jobs/{args.job}/result", data=result,
                    headers={"x-muse-result": RUNTIME["result_token"]}, timeout=300,
                    stage="result_delivery", code="RESULT_DELIVERY_FAILED", action="Check Hub/VPS connectivity and job TTL, then rerun the result delivery without losing the Actions log.")
        if reply.get("ok") is not True:
            raise RunnerError("result_delivery", "RESULT_DELIVERY_FAILED", "Muse Hub did not confirm the analysis result (the response was empty or refused).", "muse_hub", "Read the Hub error, check the job state and result size, then rerun; do not assume delivery succeeded.")
        log("[muse] report delivered")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def report_failure(error):
    """Best-effort callback; never hide the original error behind a callback error."""
    job = RUNTIME.get("job_id", "")
    base = RUNTIME.get("base_url", "")
    if not job or not base:
        log("[muse] failure could not be reported because job/base were not initialized")
        return False
    headers = {}
    if RUNTIME.get("failure_token"):
        headers["x-muse-failure"] = RUNTIME["failure_token"]
    elif RUNTIME.get("runner_secret"):
        headers["x-muse-runner"] = RUNTIME["runner_secret"]
    elif RUNTIME.get("result_token"):
        headers["x-muse-result"] = RUNTIME["result_token"]
    else:
        log("[muse] failure callback has no credential; set MUSE_RUNNER_SECRET or dispatch with a failure token")
        return False
    payload = error.payload() if isinstance(error, RunnerError) else {
        "stage": "analysis", "code": "RUNNER_INTERNAL_ERROR", "message": clean(error, 700),
        "source": "github_runner", "action": "Inspect the GitHub Actions log and rerun after fixing the runner error.",
    }
    for attempt in range(3):
        try:
            reply = api(f"{base}/v1/internal/jobs/{urllib.parse.quote(job, safe='')}/failure", data=payload, headers=headers, timeout=25,
                stage="failure_reporting", code="FAILURE_REPORT_FAILED", action="Check Muse Hub/VPS connectivity and runner credentials.")
            if reply.get("ok") is not True:
                raise RunnerError("failure_reporting", "FAILURE_REPORT_FAILED", "Muse Hub did not confirm the failure report.", "muse_hub", "Check the VPS Muse service and retry the failure callback.")
            log(f"[muse] failure reported: {payload['code']} ({payload['source']}/{payload['stage']})")
            return True
        except Exception as callback_error:  # noqa: BLE001 - the original failure is more important
            log(f"[muse] failure callback attempt {attempt + 1} failed: {clean(callback_error, 500)}")
            if attempt < 2:
                time.sleep(2)
    return False


def run_main():
    started = time.time()
    try:
        main()
    except RunnerError as error:
        log(f"[muse] {error.stage}/{error.code} ({error.source}): {error.message}")
        if error.action:
            log(f"[muse] action: {error.action}")
        report_failure(error)
        return 1
    except SystemExit as error:
        # argparse errors happen before main() can return a normal error. If the
        # job was initialized, still send a structured callback to the Hub.
        if RUNTIME.get("job_id"):
            wrapped = RunnerError("runner_startup", "RUNNER_STARTUP_FAILED", f"The runner exited during startup: {clean(error, 200)}", "github_runner", "Check the workflow inputs and Python installation, then rerun.")
            log(f"[muse] {wrapped.code}: {wrapped.message}")
            report_failure(wrapped)
        else:
            log(f"[muse] startup exited: {clean(error, 200)}")
        return int(error.code) if isinstance(error.code, int) else 1
    except Exception as error:  # noqa: BLE001 - last-resort structured failure report
        wrapped = RunnerError("analysis", "RUNNER_INTERNAL_ERROR", f"Unexpected GitHub runner error ({type(error).__name__}): {clean(error, 500)}", "github_runner", "Inspect the complete Actions log, fix the runner/worker error, and rerun; do not wait for the watchdog timeout.")
        log(f"[muse] {wrapped.stage}/{wrapped.code} ({wrapped.source}): {wrapped.message}")
        log(f"[muse] action: {wrapped.action}")
        report_failure(wrapped)
        return 1
    log(f"[muse] done in {round(time.time() - started, 1)}s")
    return 0


if __name__ == "__main__":
    sys.exit(run_main())

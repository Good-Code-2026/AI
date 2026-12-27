# Muse analysis runner

This repository runs the heavy part of the **Muse video-analysis API** of a Media Hub.

Nothing secret is stored in this repository. A run is started by the Hub and it:

1. asks the Hub for one job (`/v1/internal/jobs/<id>/context`) with the shared runner secret,
2. resolves and downloads the short-lived signed media URL from that same Hub,
3. measures it with FFmpeg (cuts, shot length, silence, loudness, peak, black, freeze),
4. builds a complete hook contact sheet and a complete body contact sheet,
5. when YouTube had no captions, transcribes the sound with Groq (optional ASR warnings are explicit),
6. posts one small JSON report back with a per-job token.

The media link and both tokens stay in memory and are never printed in the log.

## Files

| File | Purpose |
| --- | --- |
| `.github/workflows/muse-analyse.yml` | the workflow the Hub dispatches; installs and checks FFmpeg/ffprobe and Python |
| `muse_analyse.py` | the worker itself (Python 3 + FFmpeg, no extra packages) |

## Secrets

| Secret | Meaning |
| --- | --- |
| `MUSE_RUNNER_SECRET` | Shared with the Hub; authenticates context and early failure reports |
| `GROQ_API_KEY` | Optional. Used only when a video has no captions |

Both are written by the Hub when you press **Write workflow and secrets** on the service page; you do not type them by hand. Keep the repository secret and the Hub setting in sync.

## Failure reporting and troubleshooting

The workflow has a final **Report workflow failure to Muse** step. It is inline shell/Python, so it still runs when checkout, Python setup, or FFmpeg installation fails and `muse_analyse.py` never starts. The Python worker sends more specific failures itself. The Hub accepts them at:

`POST /v1/internal/jobs/<job_id>/failure`

with `x-muse-failure` (the per-job token supplied at dispatch), `x-muse-runner`, or the per-job result token after context. The failure token is limited to this endpoint: it cannot fetch media context or deliver a successful result. This is what lets the Hub record an authentication or checkout failure even when `MUSE_RUNNER_SECRET` is missing or wrong. The payload contains:

- `stage`: `tool_provisioning`, `hub_context`, `media_download`, `ffprobe`, `ffmpeg_analysis`, `contact_sheets`, `result_delivery`, and similar stages;
- `code`: a stable uppercase error code such as `TOOL_PROVISIONING_FAILED`, `HUB_CONNECTIVITY_FAILED`, `HUB_AUTH_FAILED`, `MEDIA_DOWNLOAD_FAILED`, `FFMPEG_ANALYSIS_FAILED`, or `RESULT_DELIVERY_FAILED`;
- `message`: a safe, actionable explanation without the signed URL or credentials;
- `source`: `github_runner`, `muse_hub`, `vps`, or `external`, so a runner problem is not mislabeled as a VPS/video problem;
- `action`: the concrete configuration or infrastructure check to perform.

The first failure is kept; a late workflow fallback cannot overwrite a specific Python error or turn a completed job into a failure. If the callback itself cannot reach the Hub, the Actions log contains the connectivity error and the watchdog remains a last resort, not the normal error path.

Required FFmpeg passes are checked for exit status and output files. A failed decode, probe, frame, contact sheet, or audio pass fails the job instead of silently returning partial metrics as success. Groq is optional transcription: its authentication/connectivity failures are explicit warnings when the rest of the analysis is usable.

## Notes

- One video per run. A batch of 20 videos becomes 20 runs, so a slow or blocked video cannot hold up the others.
- `workflow_dispatch` inputs are `job_id`, `base_url`, `profile`, `duration_sec`, and the Hub-generated, failure-only `failure_token`. The Hub API key and shared runner secret are not workflow inputs.
- Standard GitHub-hosted `ubuntu-24.04` runners are used; FFmpeg is installed by the workflow rather than assumed to exist.
- Results are delivered straight to the Hub. This repository keeps no analysis data.
- Runner 1.3 uses portrait contact-sheet cells for vertical sources, preserves exact sheet timestamps,
  reports cleaned non-overlapping speech-caption coverage separately from acoustic speech/voiced audio,
  names the ebur128 true peak as `true_peak_dbtp`, and marks bounded cut/anomaly lists with whole-video
  totals. Raw rolling word timings are not used for coverage; `speech_ratio` is only a deprecated alias
  of the same cleaned coverage value. The runner receives the Hub's spoken-language hint for Groq,
  retains Groq's detected language, and forwards any Shorts resolution-downgrade warning.

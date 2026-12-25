# Muse analysis runner

This repository runs the heavy part of the **Muse video-analysis API** of a Media Hub.

Nothing secret is stored in this repository. A run is started by the Hub and it:

1. asks the Hub for one job (`/v1/internal/jobs/<id>/context`) with the shared runner secret,
2. downloads a short-lived signed copy of the video,
3. measures it with FFmpeg (cuts, shot length, silence, loudness, peak, black, freeze),
4. builds a hook contact sheet and a body contact sheet,
5. when YouTube had no captions, transcribes the sound with Groq,
6. posts one small JSON report back with a per-job token.

The media link and both tokens stay in memory and are never printed in the log.

## Files

| File | Purpose |
| --- | --- |
| `.github/workflows/muse-analyse.yml` | the workflow the Hub dispatches |
| `muse_analyse.py` | the worker itself (Python 3 + FFmpeg, no extra packages) |

## Secrets

| Secret | Meaning |
| --- | --- |
| `MUSE_RUNNER_SECRET` | Shared with the Hub; only a holder may ask for a job |
| `GROQ_API_KEY` | Optional. Used only when a video has no captions |

Both are written by the Hub when you press "Write workflow and secrets" on the service page; you do not type them by hand.

## Notes

- One video per run. A batch of 20 videos becomes 20 runs, so a slow or blocked video cannot hold up the others.
- `workflow_dispatch` inputs are `job_id`, `base_url`, `profile` and `duration_sec`. None of them is secret.
- Public repository, standard runners: no minutes are consumed from the monthly quota.
- Results are delivered straight to the Hub. This repository keeps no analysis data.

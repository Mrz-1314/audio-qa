# audio-qa

**Your AI agent can't hear the video it just made. This gives it ears.**

We run an automated short-video pipeline: an AI agent renders, mixes, and
publishes episodes. Twice, a finished episode went out with **no audio track
at all** — the agent had checked the frames, the captions, the file size,
everything except the one thing it couldn't perceive: the sound.

audio-qa is the pre-publish gate we built after that. One command measures
what a human listener would catch in the first three seconds, and returns a
machine-readable PASS / WARN / FAIL with exit codes, so a pipeline can block
a bad publish without a human in the loop.

Zero paid services. `ffmpeg`/`ffprobe` + Python stdlib, `numpy` only for the
brand/beat checks.

## What it checks

| Check | Catches |
|---|---|
| Silence | missing audio track, pure silence, ≥90% silent windows, long mid-film silence, head/tail silence |
| Clipping | samples pinned at full scale (ratio + longest run) |
| Loudness | integrated LUFS + true peak vs per-channel targets (ffmpeg `loudnorm` measurement) |
| Brand fingerprint | wrong/old music bed: chroma-sequence + onset-envelope correlation vs your logo master |
| Click/drop | the signature hit is missing: quiet gap → HF transient → drop rise, at the expected timestamp |
| Beat sync | picture hits vs audio onsets: per-beat offset in ms, hit rate within tolerance (83 ms = 2 frames @24 fps) |

Profiles (`walker` / `kids` / `choice` in our setup — rename to your own
channels) carry per-channel loudness targets, because a kids' channel and an
action short should not ship at the same loudness.

## Usage

```bash
# gate a finished film (exit 0=PASS 1=WARN 2=FAIL; --strict makes WARN fail)
python3 scripts/audio_qa.py --profile walker film.mp4

# full gate: brand fingerprint + click + beat sync against a shot-card timeline
python3 scripts/audio_qa.py --profile walker --brand --beats examples/beats.json --strict film.mp4

# JSON for pipelines
python3 scripts/audio_qa.py --profile kids --json film.mp4

# fix loudness before gating: two-pass loudnorm, video stream untouched
python3 scripts/normalize.py --profile walker film.mp4 film.norm.mp4
```

`--brand` needs your own logo/brand master audio at `reference/brand.mp3`
(git-ignored; none ships with this repo) or pass `--reference path`.
`--click-at` sets the expected click/drop timestamp (default 15.0 s).

## Calibration, not vibes

Thresholds were calibrated on real published episodes, not picked from a
spec sheet. Two lessons worth stealing:

1. **Ideal targets failed every real film.** Platform-ideal loudness
   (-14 LUFS) flagged 100% of our published catalog, because production
   wasn't normalizing. The fix wasn't looser thresholds — it was adding
   two-pass `loudnorm` to the mix step (`normalize.py`), then tightening
   the gate to the ideal. Normalize first, then gate hard.
2. **Band-energy fingerprints don't discriminate.** Plain spectral-band
   features scored 0.94–0.97 for *any* music. Chroma-sequence + onset
   correlation separates cleanly: correct master ≈ 0.98–1.0, wrong beds
   0.11–0.26. A synthetic film with only the click muted scores 0.987 on
   fingerprint but fails the click check — exactly the discrimination a
   gate needs.

Measured on production films (2026-12): silent-track accident files fail
with `no_audio_track`; synthetic exact-beat clicks measure 3 ms median
offset, a +150 ms shift fails; after normalization a real episode passes
the full gate at -14.25 LUFS / -0.81 dBTP with fingerprint 0.984.

Note: `normalize.py` aims true peak 0.3 dB under the ceiling — AAC
re-encoding overshoots, and that headroom is the difference between PASS
and a spurious WARN.

## Tests

`tests/` holds synthetic failure samples (silent, clipped, too quiet,
mid-silence, exact/shifted beat clicks). Each should FAIL its check:

```bash
python3 scripts/audio_qa.py --profile walker tests/silent.m4a        # FAIL
python3 scripts/audio_qa.py --profile walker --beats 2,5,8,11,14 tests/beats-shift150.m4a  # FAIL beat_sync
```

## Requirements

- `ffmpeg` + `ffprobe` on PATH
- Python 3.10+; `numpy` for `--brand` / `--beats` only

## License

MIT

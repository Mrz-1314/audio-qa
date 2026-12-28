#!/usr/bin/env python3
"""audio-qa MVP (stage 1): machine listening gate for finished videos.

Checks M1 silence / M2 clipping / M3 loudness (integrated LUFS + true peak)
with ffmpeg/ffprobe only, zero paid deps, stdlib only.

Usage:
  audio_qa.py FILE [--profile walker|kids|choice] [--json] [--strict]

Exit codes: 0=PASS, 1=WARN (hold for human unless caller allows), 2=FAIL.
With --strict, WARN also exits 2 (auto-publish gate mode).

Thresholds calibrated 2026-12-28 on real published films; see
../calibration-2026-12-28.md. Stage 2 (brand click / logo fingerprint)
and stage 3 (beat sync) are NOT in this MVP.
"""
import argparse, json, math, struct, subprocess, sys

PROFILES = {
    # target_lufs / true-peak ceiling from Gemini plan (conversation c4ab82fd9e68092c).
    # Tolerances set from real-film calibration, not from the plan alone.
    # Gemini ideals, adopted as production standard 2026-12-28 after boss
    # approved loudnorm normalization in mixdown (scripts/normalize.py).
    # Normalized real films land within ~1 LU / TP at ceiling (calibration report).
    "walker": dict(target_lufs=-14.0, tp_ceiling=-1.0),
    "kids":   dict(target_lufs=-16.0, tp_ceiling=-2.0),
    "choice": dict(target_lufs=-15.0, tp_ceiling=-1.5),
}

# Shared accident thresholds (all profiles)
SILENCE_DBFS = -50.0        # window RMS below this counts as silent
WINDOW_S = 0.05             # silence analysis window
FAIL_SILENT_RATIO = 0.90    # >=90% silent windows -> effectively no sound
FAIL_LONGEST_SILENCE_S = 8.0
WARN_LONGEST_SILENCE_S = 4.0
WARN_HEAD_TAIL_SILENCE_S = 2.0
CLIP_LEVEL = 0.999          # |sample| >= this = at digital ceiling
FAIL_CLIP_RATIO = 0.001     # >=0.1% of samples at ceiling -> audible clipping
WARN_CLIP_RATIO = 0.0001
FAIL_CLIP_RUN_MS = 5.0      # >=5ms continuous at ceiling -> flat-topped
LUFS_WARN_DEV = 2.0         # |LUFS-target| > 3 -> WARN (drift, still shippable)
LUFS_FAIL_QUIET_DEV = -8.0 # dev below this -> FAIL (effectively inaudible)
LUFS_FAIL_LOUD_DEV = 5.0    # dev above this -> FAIL (blast)
TP_FAIL_ABS = 0.5           # TP above +0.5 dBTP -> FAIL
TP_WARN_MARGIN = 0.3        # AAC re-encode overshoot allowance before WARN


def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True)


def probe(path):
    r = run(["ffprobe", "-v", "error", "-show_entries",
             "stream=codec_type,codec_name,channels,sample_rate",
             "-show_entries", "format=duration", "-of", "json", path])
    if r.returncode != 0:
        return None, r.stderr.strip()[-300:]
    return json.loads(r.stdout), None


def loudnorm_measure(path):
    """ffmpeg loudnorm analysis pass -> integrated LUFS / true peak."""
    r = run(["ffmpeg", "-hide_banner", "-i", path, "-map", "0:a:0",
             "-af", "loudnorm=print_format=json", "-f", "null", "-"])
    txt = r.stderr
    start = txt.rfind("{")
    if start < 0:
        return None
    try:
        d = json.loads(txt[start:txt.rfind("}") + 1])
        vals = {k: float(d[k]) for k in ("input_i", "input_tp", "input_lra", "input_thresh")}
        if not all(math.isfinite(v) for v in vals.values()):
            return dict(lufs=None, true_peak=None, lra=None, thresh=None)  # pure silence
        return dict(lufs=vals["input_i"], true_peak=vals["input_tp"],
                    lra=vals["input_lra"], thresh=vals["input_thresh"])
    except (ValueError, KeyError):
        return None


def sample_stats(path, channels, sample_rate):
    """Decode audio to float32 mono-mixdown stats + per-channel ceiling count."""
    # Keep native channels for clipping count; mixdown would hide one-sided clipping.
    p = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-i", path, "-map", "0:a:0",
         "-f", "f32le", "-acodec", "pcm_f32le", "-"],
        stdout=subprocess.PIPE)
    win = max(1, int(sample_rate * WINDOW_S)) * channels
    total = clip = 0
    peak = 0.0
    sumsq = 0.0
    clip_run = max_clip_run = 0
    silent_windows = windows = 0
    longest_silence = cur_silence = 0.0
    head_silence = None
    tail_silence = 0.0
    buf = b""
    win_sumsq, win_n = 0.0, 0

    def flush_window():
        nonlocal silent_windows, windows, longest_silence, cur_silence
        nonlocal head_silence, tail_silence, win_sumsq, win_n
        if win_n == 0:
            return
        windows += 1
        rms = math.sqrt(win_sumsq / win_n)
        db = 20 * math.log10(rms) if rms > 0 else -999.0
        dur = (win_n / channels) / sample_rate
        if db < SILENCE_DBFS:
            silent_windows += 1
            cur_silence += dur
            longest_silence = max(longest_silence, cur_silence)
            tail_silence = cur_silence
            if head_silence is None or head_silence > 0:
                head_silence = cur_silence  # still in opening silence
        else:
            cur_silence = 0.0
            tail_silence = 0.0
            if head_silence is None:
                head_silence = 0.0
        win_sumsq, win_n = 0.0, 0

    while True:
        chunk = p.stdout.read(1 << 20)
        if not chunk:
            break
        buf += chunk
        usable = len(buf) - (len(buf) % 4)
        samples = struct.unpack("<%df" % (usable // 4), buf[:usable])
        buf = buf[usable:]
        for s in samples:
            a = abs(s)
            total += 1
            sumsq += s * s
            if a > peak:
                peak = a
            if a >= CLIP_LEVEL:
                clip += 1
                clip_run += 1
                if clip_run > max_clip_run:
                    max_clip_run = clip_run
            else:
                clip_run = 0
            win_sumsq += s * s
            win_n += 1
            if win_n >= win:
                flush_window()
    p.wait()
    flush_window()
    if total == 0:
        return None
    rms = math.sqrt(sumsq / total)
    return dict(
        samples=total,
        peak_dbfs=round(20 * math.log10(peak), 2) if peak > 0 else None,
        rms_dbfs=round(20 * math.log10(rms), 2) if rms > 0 else None,
        clip_ratio=clip / total,
        clip_run_ms=round(max_clip_run / channels / sample_rate * 1000, 2),
        silent_ratio=round(silent_windows / windows, 4) if windows else 1.0,
        longest_silence_s=round(longest_silence, 2),
        head_silence_s=round(head_silence or 0.0, 2),
        tail_silence_s=round(tail_silence, 2),
    )


def check(path, profile, brand=False, click_at=15.0, reference=None, beats=None, beat_tol=83.0):
    prof = PROFILES[profile]
    issues = []  # (level, code, message) level: FAIL|WARN
    info, err = probe(path)
    if info is None:
        return dict(file=path, profile=profile, verdict="FAIL",
                    issues=[["FAIL", "unreadable", err or "ffprobe failed"]])
    streams = info.get("streams", [])
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    duration = float(info.get("format", {}).get("duration") or 0)
    result = dict(file=path, profile=profile, duration_s=round(duration, 2))
    if not audio:
        issues.append(["FAIL", "no_audio_track", "no audio stream in file"])
        result.update(verdict="FAIL", issues=issues)
        return result
    a = audio[0]
    channels = int(a.get("channels") or 1)
    sample_rate = int(a.get("sample_rate") or 48000)
    result["audio"] = dict(codec=a.get("codec_name"), channels=channels,
                           sample_rate=sample_rate)

    stats = sample_stats(path, channels, sample_rate)
    loud = loudnorm_measure(path)
    result["stats"] = stats
    result["loudness"] = loud

    if stats is None or stats["peak_dbfs"] is None:
        issues.append(["FAIL", "silent", "audio track decodes to pure silence"])
    else:
        # M1 silence
        if stats["silent_ratio"] >= FAIL_SILENT_RATIO:
            issues.append(["FAIL", "mostly_silent",
                           f"{stats['silent_ratio']:.0%} of windows silent (<{SILENCE_DBFS} dBFS)"])
        if stats["longest_silence_s"] >= FAIL_LONGEST_SILENCE_S:
            issues.append(["FAIL", "long_silence",
                           f"longest silence {stats['longest_silence_s']}s >= {FAIL_LONGEST_SILENCE_S}s"])
        elif stats["longest_silence_s"] >= WARN_LONGEST_SILENCE_S:
            issues.append(["WARN", "long_silence",
                           f"longest silence {stats['longest_silence_s']}s"])
        for side in ("head", "tail"):
            v = stats[f"{side}_silence_s"]
            if v >= WARN_HEAD_TAIL_SILENCE_S:
                issues.append(["WARN", f"{side}_silence", f"{side} silence {v}s"])
        # M2 clipping
        if stats["clip_ratio"] >= FAIL_CLIP_RATIO or stats["clip_run_ms"] >= FAIL_CLIP_RUN_MS:
            issues.append(["FAIL", "clipping",
                           f"{stats['clip_ratio']:.3%} samples at ceiling, longest run {stats['clip_run_ms']}ms"])
        elif stats["clip_ratio"] >= WARN_CLIP_RATIO:
            issues.append(["WARN", "clipping",
                           f"{stats['clip_ratio']:.3%} samples at ceiling"])
    # M3 loudness
    if loud is None:
        issues.append(["FAIL", "loudness_unmeasurable", "loudnorm analysis failed"])
    elif loud["lufs"] is None:
        pass  # pure silence already FAILed above
    else:
        dev = loud["lufs"] - prof["target_lufs"]
        result["lufs_dev"] = round(dev, 2)
        if dev < LUFS_FAIL_QUIET_DEV or dev > LUFS_FAIL_LOUD_DEV:
            issues.append(["FAIL", "loudness",
                           f"{loud['lufs']} LUFS vs target {prof['target_lufs']} (dev {dev:+.1f})"])
        elif abs(dev) > LUFS_WARN_DEV:
            issues.append(["WARN", "loudness",
                           f"{loud['lufs']} LUFS vs target {prof['target_lufs']} (dev {dev:+.1f})"])
        over = loud["true_peak"] - prof["tp_ceiling"]
        if loud["true_peak"] > TP_FAIL_ABS:
            issues.append(["FAIL", "true_peak",
                           f"TP {loud['true_peak']} dBTP > +{TP_FAIL_ABS} hard limit"])
        elif over > TP_WARN_MARGIN:
            issues.append(["WARN", "true_peak",
                           f"TP {loud['true_peak']} dBTP over ceiling {prof['tp_ceiling']} by {over:.1f}"])

    if brand:
        metrics, b_issues = brand_check(path, reference or DEFAULT_REFERENCE, click_at)
        result["brand"] = metrics
        issues.extend(b_issues)
    if beats:
        metrics, b_issues = beats_check(path, beats, beat_tol)
        result["beats"] = metrics
        issues.extend(b_issues)
    levels = {i[0] for i in issues}
    result["verdict"] = "FAIL" if "FAIL" in levels else ("WARN" if "WARN" in levels else "PASS")
    result["issues"] = issues
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("files", nargs="+")
    ap.add_argument("--profile", choices=sorted(PROFILES), default="walker")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--strict", action="store_true", help="WARN exits 2 (auto-publish gate)")
    ap.add_argument("--brand", action="store_true",
                    help="stage 2: A+B logo fingerprint + click check (walker)")
    ap.add_argument("--click-at", type=float, default=15.0)
    ap.add_argument("--reference", default=None)
    ap.add_argument("--beats", default=None,
                    help="stage 3: expected hit times, JSON file or comma list of seconds")
    ap.add_argument("--beat-tolerance-ms", type=float, default=83.0)
    args = ap.parse_args()

    beats = _parse_beats(args.beats) if args.beats else None
    results = [check(f, args.profile, args.brand, args.click_at, args.reference, beats, args.beat_tolerance_ms) for f in args.files]
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=1))
    else:
        for r in results:
            loud = r.get("loudness") or {}
            stats = r.get("stats") or {}
            print(f"[{r['verdict']}] {r['file']} ({args.profile}) "
                  f"LUFS={loud.get('lufs')} TP={loud.get('true_peak')} "
                  f"peak={stats.get('peak_dbfs')}dBFS clip={stats.get('clip_ratio', 0):.3%} "
                  f"silent={stats.get('silent_ratio')} longest_sil={stats.get('longest_silence_s')}s")
            if r.get("brand"):
                b = r["brand"]
                print(f"    brand fingerprint={b['fingerprint']} offset={b['offset_s']}s "
                      f"click_ok={b['click_ok']} (quiet {b['quiet_run_s']}s, "
                      f"transient {b['transient_ratio']}, drop {b['drop_rise_db']}dB)")
            if r.get("beats"):
                bt = r["beats"]
                print(f"    beats hit={bt['hit_rate']:.0%} median|off|={bt['median_abs_offset_ms']}ms "
                      f"max={bt['max_abs_offset_ms']}ms tol={bt['tolerance_ms']:.0f}ms")
                for row in bt["beats"]:
                    print(f"      {row['expected']}s -> onset {row['nearest_onset']} off {row['offset_ms']}ms {'hit' if row['hit'] else 'MISS'}")
            for level, code, msg in r["issues"]:
                print(f"    {level} {code}: {msg}")
    worst = max(({"PASS": 0, "WARN": 1, "FAIL": 2}[r["verdict"]] for r in results), default=0)
    if args.strict and worst == 1:
        worst = 2
    sys.exit(worst)



# ---------------- Stage 2: brand click + logo fingerprint ----------------
# Reference: your brand/logo master audio (30s in our setup,
# click/drop near the middle). Supply your own; none ships with this repo.
import os
try:
    import numpy as _np
except ImportError:  # stage 1 still works without numpy
    _np = None

DEFAULT_REFERENCE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 "..", "reference", "brand.mp3")
BRAND_FAIL_SCORE = 0.45   # fingerprint below -> wrong/missing brand music
BRAND_WARN_SCORE = 0.70
CLICK_QUIET_RUN_S = 0.25
CLICK_DROP_RISE_DB = 15.0
CLICK_TRANSIENT_RATIO = 2.5


def _decode_mono(path, sr):
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-map", "0:a:0",
                        "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"],
                       capture_output=True)
    return _np.frombuffer(r.stdout, dtype=_np.float32).astype(_np.float64)


def _chroma(x, sr=22050):
    hop, win, frames = int(sr * 0.1), 4096, []
    freqs = _np.fft.rfftfreq(win, 1 / sr)
    mask = (freqs >= 55) & (freqs <= 4000)
    midi = _np.round(69 + 12 * _np.log2(freqs[mask] / 440)).astype(int) % 12
    for i in range(0, max(1, len(x) - win), hop):
        spec = _np.abs(_np.fft.rfft(x[i:i + win] * _np.hanning(win)))[mask]
        v = _np.zeros(12); _np.add.at(v, midi, spec)
        v = _np.log1p(v); v = v - v.mean()
        n = _np.linalg.norm(v); frames.append(v / n if n > 0 else v)
    return _np.array(frames)


def _onset(x, sr=22050):
    hop, win, prev, out = int(sr * 0.05), 2048, None, []
    for i in range(0, max(1, len(x) - win), hop):
        spec = _np.log1p(_np.abs(_np.fft.rfft(x[i:i + win] * _np.hanning(win))))
        out.append(0.0 if prev is None else float(_np.maximum(spec - prev, 0).sum()))
        prev = spec
    o = _np.array(out)
    return (o - o.mean()) / (o.std() + 1e-9)


def _best_sim(a, b, max_off):
    best, bo = -9.0, 0
    for off in range(-max_off, max_off + 1):
        A, B = (a[off:], b[:len(a) - off]) if off >= 0 else (a[:len(a) + off], b[-off:])
        m = min(len(A), len(B))
        if m < 0.5 * min(len(a), len(b)):
            continue
        s = float((A[:m] * B[:m]).sum(1).mean()) if a.ndim == 2 else float((A[:m] * B[:m]).mean())
        if s > best:
            best, bo = s, off
    return best, bo


def brand_check(path, reference=DEFAULT_REFERENCE, click_at=15.0):
    """Returns (metrics dict, issues list)."""
    if _np is None:
        return None, [["FAIL", "brand_unavailable", "numpy not installed"]]
    if not os.path.exists(reference):
        return None, [["FAIL", "brand_reference_missing", reference]]
    cand, ref = _decode_mono(path, 22050), _decode_mono(reference, 22050)
    if len(cand) == 0 or len(ref) == 0:
        return None, [["FAIL", "brand_undecodable", path]]
    chroma_sim, off_frames = _best_sim(_chroma(cand), _chroma(ref), 20)
    onset_sim, _ = _best_sim(_onset(cand), _onset(ref), 40)
    score = 0.6 * chroma_sim + 0.4 * onset_sim
    offset_s = off_frames * 0.1
    # Click pattern at expected time shifted by alignment offset
    x, sr = _decode_mono(path, 48000), 48000
    at = click_at + offset_s
    hop = sr // 100
    rms = _np.array([_np.sqrt((x[i:i + hop] ** 2).mean())
                     for i in range(0, max(1, len(x) - hop), hop)])
    db = 20 * _np.log10(rms + 1e-9)
    d = _np.abs(_np.diff(x))
    hf = _np.array([d[i:i + hop].mean() for i in range(0, max(1, len(d) - hop), hop)])
    def seg(a, b):
        return db[max(0, int(a * 100)):int(b * 100)]
    w, thr, run, mx = seg(at - 2, at), _np.median(db) - 25, 0, 0
    for v in w:
        run = run + 1 if v < thr else 0
        mx = max(mx, run)
    quiet_run = mx / 100
    hf_win = hf[max(0, int((at - 0.6) * 100)):int((at + 0.2) * 100)]
    transient = float(hf_win.max() / (_np.median(hf) + 1e-9)) if len(hf_win) else 0.0
    drop = float(seg(at, at + 0.5).mean() - seg(at - 1.0, at - 0.2).mean()) \
        if len(seg(at, at + 0.5)) and len(seg(at - 1.0, at - 0.2)) else 0.0
    click_ok = (quiet_run >= CLICK_QUIET_RUN_S and drop >= CLICK_DROP_RISE_DB
                and transient >= CLICK_TRANSIENT_RATIO)
    metrics = dict(fingerprint=round(score, 3), chroma=round(chroma_sim, 3),
                   onset=round(onset_sim, 3), offset_s=round(offset_s, 2),
                   click_at_s=round(at, 2), quiet_run_s=quiet_run,
                   transient_ratio=round(transient, 2), drop_rise_db=round(drop, 1),
                   click_ok=bool(click_ok))
    issues = []
    if score < BRAND_FAIL_SCORE:
        issues.append(["FAIL", "brand_fingerprint",
                       f"score {score:.3f} < {BRAND_FAIL_SCORE} (not A+B master)"])
    elif score < BRAND_WARN_SCORE:
        issues.append(["WARN", "brand_fingerprint", f"score {score:.3f}"])
    if not click_ok:
        issues.append(["FAIL", "brand_click",
                       f"click pattern missing at {at:.1f}s: quiet_run={quiet_run}s "
                       f"transient={transient:.2f} drop={drop:.1f}dB"])
    return metrics, issues


# ---------------- Stage 3: beat-sync offset ----------------
# Expected hit times from shot card (JSON list / {"beats":[...]} / comma list)
# vs audio onset peaks. Tolerance: big events <=42ms (1 frame), normal <=83ms
# (2 frames @24fps) per pixel_short_video rules.
BEAT_WARN_MEDIAN_MS = 42.0
BEAT_FAIL_MEDIAN_MS = 120.0
BEAT_WARN_HIT_RATE = 0.85
BEAT_FAIL_HIT_RATE = 0.60


def _onset_peaks(path, sr=22050):
    x = _decode_mono(path, sr)
    hop, win, prev, flux = 256, 1024, None, []
    for i in range(0, max(1, len(x) - win), hop):
        spec = _np.log1p(_np.abs(_np.fft.rfft(x[i:i + win] * _np.hanning(win))))
        flux.append(0.0 if prev is None else float(_np.maximum(spec - prev, 0).sum()))
        prev = spec
    f = _np.array(flux)
    if len(f) < 3 or f.max() <= 0:
        return []
    thr = _np.median(f) + 0.35 * (f.max() - _np.median(f)) * 0.5
    peaks = []
    for i in range(1, len(f) - 1):
        if f[i] >= f[i - 1] and f[i] >= f[i + 1] and f[i] > thr:
            if peaks and (i - peaks[-1]) * hop / sr < 0.12:
                if f[i] > f[peaks[-1]]:
                    peaks[-1] = i
            else:
                peaks.append(i)
    return [round(i * hop / sr + 0.03, 3) for i in peaks]  # +30ms window bias correction, calibrated on synthetic clicks


def beats_check(path, beats, tolerance_ms=83.0):
    if _np is None:
        return None, [["FAIL", "beats_unavailable", "numpy not installed"]]
    peaks = _onset_peaks(path)
    rows = []
    for b in beats:
        if peaks:
            nearest = min(peaks, key=lambda p: abs(p - b))
            off_ms = (nearest - b) * 1000
        else:
            nearest, off_ms = None, None
        rows.append(dict(expected=b, nearest_onset=nearest,
                         offset_ms=round(off_ms, 1) if off_ms is not None else None,
                         hit=bool(off_ms is not None and abs(off_ms) <= tolerance_ms)))
    offs = [abs(r["offset_ms"]) for r in rows if r["offset_ms"] is not None]
    hit_rate = sum(r["hit"] for r in rows) / len(rows) if rows else 0
    median_abs = float(_np.median(offs)) if offs else 9999.0
    metrics = dict(beats=rows, hit_rate=round(hit_rate, 3),
                   median_abs_offset_ms=round(median_abs, 1),
                   max_abs_offset_ms=round(max(offs), 1) if offs else None,
                   tolerance_ms=tolerance_ms, onset_peaks=len(peaks))
    issues = []
    if hit_rate < BEAT_FAIL_HIT_RATE or median_abs > BEAT_FAIL_MEDIAN_MS:
        issues.append(["FAIL", "beat_sync",
                       f"hit {hit_rate:.0%} within {tolerance_ms:.0f}ms, median |off| {median_abs:.0f}ms"])
    elif hit_rate < BEAT_WARN_HIT_RATE or median_abs > BEAT_WARN_MEDIAN_MS:
        issues.append(["WARN", "beat_sync",
                       f"hit {hit_rate:.0%} within {tolerance_ms:.0f}ms, median |off| {median_abs:.0f}ms"])
    return metrics, issues


def _parse_beats(spec):
    if spec.endswith(".json") and os.path.exists(spec):
        d = json.load(open(spec))
        return [float(x) for x in (d["beats"] if isinstance(d, dict) else d)]
    return [float(x) for x in spec.split(",") if x.strip()]

if __name__ == "__main__":
    main()

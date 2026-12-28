#!/usr/bin/env python3
"""Two-pass loudnorm normalization for production mixdown (boss decision 2026-12-28).

Usage: normalize.py --profile walker|kids|choice INPUT OUTPUT
Targets (Gemini ideals, now production standard):
  walker -14 LUFS / TP -1.0, kids -16 / -2.0, choice -15 / -1.5
Video stream copied untouched; audio re-encoded AAC 192k.
Run audio_qa.py after this; normalized film must PASS (walker: --brand too).
"""
import argparse, json, subprocess, sys

TARGETS = {"walker": (-14.0, -1.0), "kids": (-16.0, -2.0), "choice": (-15.0, -1.5)}


def measure(path):
    r = subprocess.run(["ffmpeg", "-hide_banner", "-i", path, "-map", "0:a:0",
                        "-af", "loudnorm=print_format=json", "-f", "null", "-"],
                       capture_output=True, text=True)
    txt = r.stderr
    return json.loads(txt[txt.rfind("{"):txt.rfind("}") + 1])


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--profile", choices=sorted(TARGETS), required=True)
    ap.add_argument("input"); ap.add_argument("output")
    args = ap.parse_args()
    lufs, tp = TARGETS[args.profile]
    m = measure(args.input)
    filt = (f"loudnorm=I={lufs}:TP={tp - 0.3}:LRA=11"  # -0.3 headroom for AAC overshoot
            f":measured_I={m['input_i']}:measured_TP={m['input_tp']}"
            f":measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}"
            f":offset={m['target_offset']}:linear=true")
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", args.input,
                        "-map", "0:v?", "-map", "0:a:0", "-c:v", "copy",
                        "-af", filt, "-ar", "48000", "-c:a", "aac", "-b:a", "192k",
                        args.output], capture_output=True, text=True)
    if r.returncode != 0:
        print(r.stderr[-500:], file=sys.stderr); sys.exit(2)
    after = measure(args.output)
    print(f"{args.profile}: {m['input_i']}->{after['input_i']} LUFS, "
          f"TP {m['input_tp']}->{after['input_tp']} dBTP  {args.output}")


if __name__ == "__main__":
    main()

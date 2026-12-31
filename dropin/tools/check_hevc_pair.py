#!/usr/bin/env python3
"""Check an existing local, zero-start, constant-rate 8-bit HEVC pair, including X5 INSV.

Only aggregate results are printed. All generated files live in a private
temporary directory. --full also checks every display timestamp and CRC32.
"""
import argparse
import csv
import itertools
import json
import math
from pathlib import Path
import subprocess
import tempfile

from test_hevc_extract import EXTRACT, FFMPEG, NATIVE, PROBE, SMEAR


def call(*args):
    native = args[0] in (SMEAR, EXTRACT)
    p = subprocess.run(list(map(str, args)), capture_output=True, env=NATIVE if native else None, timeout=14400)
    if p.returncode:
        raise RuntimeError(f"{Path(args[0]).name} exited with {p.returncode}")
    if args[0] == SMEAR:
        assert b"done by smear" in p.stderr and b"ffmpeg" not in p.stderr
        print(p.stderr.decode().strip())
    if args[0] == EXTRACT and "--hwaccel" in args:
        assert p.stderr.count(b"VideoToolbox hardware verified") == 2 and b"CPU" not in p.stderr
        if "metal" in args:
            assert b"Metal luma and chroma textures verified" in p.stderr
        print(p.stderr.decode().strip())
    return p.stdout


def compare(label, a, b, limit):
    assert len(a) == len(b) and a
    total = squares = peak = 0
    for i in range(0, len(a), 1 << 20):
        end = i + (1 << 20)
        d = [abs(x - y) for x, y in zip(a[i:end], b[i:end])]
        peak = max(peak, max(d))
        total += sum(d)
        squares += sum(x*x for x in d)
    print(label, f"MAE {total/len(a):.5f}, RMSE {math.sqrt(squares/len(a)):.5f}, max {peak}")
    assert total / len(a) <= limit


def check(src, out, full, videotoolbox=False):
    info = json.loads(call(PROBE, "-v", "error", "-select_streams", "v", "-show_packets", "-show_entries",
                           "stream=index,width,height,pix_fmt,time_base:packet=stream_index,pts,flags", "-of", "json", src))
    streams = info["streams"][:2]
    tracks = [s["index"] for s in streams]
    (w, h, pix, base), = {(s["width"], s["height"], s["pix_fmt"], s["time_base"]) for s in streams}
    assert len(tracks) == 2 and pix in ("yuvj420p", "yuv420p") and base.startswith("1/")
    scale = int(base[2:])
    stride = w * h * 3 // 2
    a, b = [sorted((p["pts"], "K" in p["flags"]) for p in info["packets"] if p["stream_index"] == k) for k in tracks]
    times = [t for t, _ in a]
    assert times == [t for t, _ in b] and times[0] == 0 and times[1] > 0
    assert all(t == i * times[1] for i, t in enumerate(times))
    n = len(times)
    indices = sorted({i for i in (0, 1, 2, 37, 38, 121, (n-1)//2, n-2, n-1) if 0 <= i < n})
    print(f"Dual {w}x{h} {pix}, {n} frames per track, clock {base}, indices {indices}", flush=True)

    def extract(selected, kind, size="native"):
        flags = ["--hwaccel", "videotoolbox"] if videotoolbox else []
        rows = call(EXTRACT, *flags, src, "pair", selected, kind, size, 3, out)
        wanted = range(n) if selected == "all" else [int(i) for i in selected.split(",")]
        assert [tuple(map(int, r)) for r in list(csv.reader(rows.decode().splitlines()))[1:]] == [
            (i, k, times[i], scale, w, h, 8) for i in wanted for k in tracks]

    ff = [FFMPEG, "-nostdin", "-v", "error", "-xerror", "-hwaccel", "none", "-threads:v", 3]
    wanted = ",".join(map(str, indices))
    extract(wanted, "yuv")
    keys = [i for i in range(n) if a[i][1] and b[i][1]]
    for start, group in itertools.groupby(indices, key=lambda i: max(k for k in keys if k <= i)):
        group = list(group)
        expr = "select=" + "+".join(f"eq(n\\,{i-start})" for i in group)
        # Keep the seek at or just before the keyframe, never after it.
        micros = times[start] * 1_000_000 // scale
        cmd = [*ff, "-ss", f"{micros}us", "-i", src]
        for lens in range(2):
            cmd.extend(["-map", f"0:v:{lens}", "-vf", expr, "-frames:v", len(group), "-pix_fmt", pix,
                        "-fps_mode", "passthrough", "-f", "rawvideo", out / f"ref-{lens}.yuv"])
        call(*cmd)
        for lens, track in enumerate(tracks):
            ref = out / f"ref-{lens}.yuv"
            with ref.open("rb") as expected, (out / f"track-{track}.yuv").open("rb") as actual:
                for i in group:
                    actual.seek(indices.index(i) * stride)
                    data = actual.read(stride)
                    assert len(data) == stride and data == expected.read(stride), (lens, i)
                assert not expected.read(1)
            ref.unlink()
    print("Exact sparse bytes and timestamps", stride * 2 * len(indices), flush=True)
    if videotoolbox:
        extract(wanted, "metal")
        for fmt in ("rgb24", "gray"):
            extract("0", fmt)
        extract("0", "png", "384x384")
    extract(wanted, "stack", "384x384")
    stack = (out / "stack.rgba").read_bytes()
    pixels = 384 * 384
    assert len(stack) == 8 * pixels * len(indices)
    assert stack[3::4] == bytes([255]) * (2 * pixels * len(indices))
    for lens in range(2):
        head = ["-i", src, "-map", f"0:v:{lens}", "-frames:v", 1]
        for fmt in (pix, "rgb24", "gray"):
            args = [*head, "-pix_fmt", fmt, "-f", "rawvideo", "-"]
            actual, expected = call(SMEAR, "-v", "error", *args), call(*ff, *args)
            if fmt == pix:
                assert len(actual) == stride and actual == expected
            else:
                if videotoolbox:
                    assert (out / f"track-{tracks[lens]}.{fmt}").read_bytes() == actual
                compare(f"track {lens} {fmt}", actual, expected, 1)
        png = out / f"{lens}.png"
        call(SMEAR, "-v", "error", *head, "-vf", "scale=384:384", png)
        if videotoolbox:
            assert (out / f"track-{tracks[lens]}-0.png").read_bytes() == png.read_bytes()
        rgb = ["-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
        png_pixels = call(*ff, "-i", png, *rgb)
        half = stack[lens * 4 * pixels:(lens + 1) * 4 * pixels]
        assert all(half[c::4] == png_pixels[c::3] for c in range(3))
        compare(f"track {lens} scaled PNG", png_pixels,
                call(*ff, *head, "-vf", "scale=384:384:flags=bicubic", *rgb), 3)
    if full:
        extract("all", "crc32")
        ref = call(*ff, "-i", src, "-map", "0:v:0", "-map", "0:v:1", "-c:v", "rawvideo",
                   "-fps_mode:v", "passthrough", "-enc_time_base:v", "demux", "-pix_fmt:v", pix,
                   "-threads:v", 1, "-hash", "crc32", "-f", "framehash", "-").decode().splitlines()
        frames = [[], []]
        for row in ref:
            if not row.startswith("#"):
                lens, _, pts, _, size, crc = row.split(",")
                frames[int(lens)].append((int(pts), int(size), int(crc, 16)))
        for lens, track in enumerate(tracks):
            checks = (out / f"track-{track}.crc32").read_text().splitlines()
            assert f"#tb {lens}: {base}" in ref and len(checks) == n
            assert frames[lens] == [(t, stride, int(crc)) for t, crc in zip(times, checks)]
        print("Exact CRC32, time base and PTS for both tracks", n, "frames each")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--full", action="store_true")
    parser.add_argument("--videotoolbox", action="store_true", help="require two hardware sessions and check Metal textures")
    opts = parser.parse_args()
    with tempfile.TemporaryDirectory(dir="build") as folder:
        check(opts.source.resolve(strict=True), Path(folder), opts.full, opts.videotoolbox)
    print("PASS local pair")

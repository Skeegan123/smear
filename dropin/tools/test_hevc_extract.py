#!/usr/bin/env python3
"""Black-box checks. Build dropin and dropin.extract.main first. See docs/hevc.md."""
import argparse
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib

FFMPEG = shutil.which("ffmpeg")
PROBE = shutil.which("ffprobe")
SMEAR = Path("build/smear").resolve()
EXTRACT = Path("build/smear-extract").resolve()
RETAIN = Path("build/hevc-retain").resolve()
EXTRACT_FLAGS = []
# No path to ffmpeg or ffprobe, no inherited overrides. 'ours' permits fallback.
NATIVE = {"PATH": "/nonexistent", "SMEAR_SAY": "1"}
SPARSE = [0, 2, 21, 22, 23, 24, 25, 26, 46, 72, 97, 107]


def run(*args, env=None, error=False):
    p = subprocess.run(list(map(str, args)), env=env, capture_output=True, timeout=180)
    if (error and p.returncode <= 0) or (not error and p.returncode):
        raise AssertionError((p.args, p.returncode, p.stderr.decode()[-1500:]))
    return p


def ff(*args):
    # The elst mutations below use milliseconds. Newer muxers may otherwise
    # pick a different movie clock even with a fixed video_track_timescale.
    if str(args[-1]).endswith((".mp4", ".mov")):
        args = (*args[:-1], "-movie_timescale", 1000, args[-1])
    return run(FFMPEG, "-nostdin", "-v", "error", "-xerror", *args).stdout


def native(*args):
    p = run(SMEAR, "-v", "error", *args, env=NATIVE)
    trace = p.stderr.decode().strip()
    assert "done by smear" in trace and "ffmpeg" not in trace, trace
    print(*args, "=>", trace)
    return p.stdout


def example(src, folder, selection="all", form="yuv", size="native", which="pair", workers=3, error=False):
    Path(folder).mkdir(exist_ok=True)
    indices = selection if isinstance(selection, str) else ",".join(map(str, selection))
    p = run(EXTRACT, *EXTRACT_FLAGS, src, which, indices, form, size, workers, folder, env=NATIVE, error=error)
    if error:
        assert p.returncode == 1 and p.stderr.startswith(b"smear-extract:"), p.stderr
        assert not p.stdout, "unexpected clocks before the first completed selection"
        print(src, which, indices, "rejected:", p.stderr.decode().strip())
        return p.stderr
    rows = [tuple(map(int, r)) for r in list(csv.reader(p.stdout.decode().splitlines()))[1:]]
    if EXTRACT_FLAGS:
        for k in {r[1] for r in rows}:
            assert f"VideoToolbox hardware verified, track {k}," in p.stderr.decode(), p.stderr
        assert b"CPU" not in p.stderr
        if form == "metal":
            assert b"Metal luma and chroma textures verified" in p.stderr and not list(Path(folder).iterdir())
    return rows


def decoder_choice(src, refs):
    wanted = [0, 1, 5, 23, 24, 47, 73, 119]
    expected = [refs[k][i][0] for i in wanted for k in refs]
    for mode in ("none", "auto"):
        folder = Path(f"choice-{mode}")
        folder.mkdir()
        p = run(EXTRACT, "--hwaccel", mode, src, "pair", ",".join(map(str, wanted)),
                "yuv", "native", 3, folder, env=NATIVE)
        assert [tuple(map(int, r)) for r in list(csv.reader(p.stdout.decode().splitlines()))[1:]] == expected
        if mode == "none" or sys.platform != "darwin":
            assert b"native CPU HEVC" in p.stderr
        elif EXTRACT_FLAGS:
            assert p.stderr.count(b"VideoToolbox hardware verified") == 2
        for k in refs:
            assert (folder / f"track-{k}.yuv").read_bytes() == b"".join(refs[k][i][1] for i in wanted)
    folder = Path("mode-errors")
    folder.mkdir()
    for mode in (["invalid"] if sys.platform == "darwin" else ["invalid", "videotoolbox"]):
        p = run(EXTRACT, "--hwaccel", mode, src, "pair", "0", "yuv", "native", 3, folder, env=NATIVE, error=True)
        assert p.returncode == 1 and not p.stdout and not list(folder.iterdir())
        if mode == "videotoolbox":
            assert b"requires macOS" in p.stderr and b"CPU" not in p.stderr
    if EXTRACT_FLAGS:
        assert example(src, "metal", wanted, "metal") == expected
        for mode, size in (("none", "native"), ("auto", "native"), ("videotoolbox", "160x96")):
            p = run(EXTRACT, "--hwaccel", mode, src, "pair", "0", "metal", size, 3, folder,
                    env=NATIVE, error=True)
            assert not p.stdout and b"metal needs" in p.stderr and not list(folder.iterdir())
        # Errors after beginning output must never restart on the CPU.
        (folder / "track-2-1.png").write_bytes(b"keep")
        p = run(EXTRACT, "--hwaccel", "auto", src, "pair", "0,1", "png", "native", 3, folder, env=NATIVE, error=True)
        assert p.returncode == 1 and p.stderr.count(b"hardware verified") == 2 and b"CPU" not in p.stderr
        assert [tuple(map(int, r)) for r in list(csv.reader(p.stdout.decode().splitlines()))[1:]] == expected[:2]
        assert (folder / "track-2-1.png").read_bytes() == b"keep" and not (folder / "track-0-1.png").exists()
        # Corrupt the size of a late NAL on the second lens. Earlier pairs
        # can be complete. A failed hardware decode must not replay them.
        packets = json.loads(run(PROBE, "-v", "error", "-select_streams", "v:1", "-show_packets",
                                 "-show_entries", "packet=pos", "-of", "json", src).stdout)["packets"]
        damaged = bytearray(Path(src).read_bytes())
        struct.pack_into(">I", damaged, int(packets[85]["pos"]), 0xffffffff)
        Path("late-error.mp4").write_bytes(damaged)
        p = run(EXTRACT, "--hwaccel", "auto", "late-error.mp4", "pair", "all", "yuv", "native", 3,
                folder, env=NATIVE, error=True)
        rows = [tuple(map(int, r)) for r in list(csv.reader(p.stdout.decode().splitlines()))[1:]]
        assert p.returncode == 1 and b"longer" in p.stderr and b"CPU" not in p.stderr
        assert 0 < len(rows) < 2 * len(refs[0]) and len(rows) % 2 == 0
        complete = range(len(rows) // 2)
        assert rows == [refs[k][i][0] for i in complete for k in refs]
        for k in refs:
            assert (folder / f"track-{k}.yuv").read_bytes() == b"".join(refs[k][i][1] for i in complete)
    print("PASS explicit decoder choice and fallback boundaries")


def conflicting_range(src, refs):
    # A container declaring a different range to the bitstream makes it
    # unsafe to request a particular VideoToolbox pixel format. The CPU
    # decoder can still deliver the original, unconverted samples.
    data = bytearray(Path(src).read_bytes())
    assert data.count(b"nclx") == 2
    data[data.rindex(b"nclx") + 10] ^= 128
    path = Path("conflict.mp4")
    path.write_bytes(data)
    out = Path("conflict")
    out.mkdir()
    if EXTRACT_FLAGS:
        assert b"disagree" in example(path, out, [0], error=True)
        assert not list(out.iterdir())
    p = run(EXTRACT, "--hwaccel", "auto", path, "pair", "0", "yuv", "native", 3, out, env=NATIVE)
    assert b"using CPU" in p.stderr and b"native CPU HEVC" in p.stderr
    assert [tuple(map(int, r)) for r in list(csv.reader(p.stdout.decode().splitlines()))[1:]] == [
        refs[k][0][0] for k in refs]
    for k in refs:
        assert (out / f"track-{k}.yuv").read_bytes() == refs[k][0][1]
    print("PASS mismatched sample range and automatic CPU fallback before output")


def converted_ten_bit(src):
    # The hardware download must unpack P010 into the same samples used
    # by both the luma-only and full-colour CPU conversion paths.
    for form in ("gray", "rgb24", "png", "stack", "yuv"):
        gpu = Path("hardware-" + form)
        serial = Path("single-worker-" + form)
        cpu = Path("cpu-" + form)
        indices = [0, 1, 23]
        rows = example(src, gpu, indices, form, "160x96")
        assert example(src, serial, indices, form, "160x96", workers=1) == rows
        cpu.mkdir()
        p = run(EXTRACT, "--hwaccel", "none", src, "pair", "0,1,23", form, "160x96", 3, cpu, env=NATIVE)
        assert rows == [tuple(map(int, r)) for r in list(csv.reader(p.stdout.decode().splitlines()))[1:]]
        assert sorted(f.name for f in gpu.iterdir()) == sorted(f.name for f in cpu.iterdir())
        for path in gpu.iterdir():
            assert path.read_bytes() == (cpu / path.name).read_bytes() == (serial / path.name).read_bytes()
    print("PASS 10-bit hardware and CPU converted outputs")


def partial_write(src, refs):
    """Fail after the first 1 MiB band. The limit applies only to the child."""
    if sys.platform not in ("linux", "darwin"):
        return
    import resource
    import signal

    limit = 1 << 20

    def cap():
        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
        resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))

    out = Path("partial-write")
    out.mkdir()
    p = subprocess.run([EXTRACT, "--hwaccel", "auto", src, "pair", "0", "yuv", "native", "1", out],
                       env=NATIVE, capture_output=True, restore_signals=False, preexec_fn=cap, timeout=60)
    assert p.returncode == 1 and not p.stdout and b"cannot write YUV" in p.stderr, p.stderr
    if EXTRACT_FLAGS:
        assert p.stderr.count(b"VideoToolbox hardware verified") == 2 and b"CPU" not in p.stderr
    assert len(refs[0][0][1]) > limit
    assert (out / "track-0.yuv").read_bytes() == refs[0][0][1][:limit]
    assert (out / "track-2.yuv").stat().st_size == 0
    print("PASS partial planar write stops without publishing clocks")


def generate(path, size="320x192", duration=5, preset="fast", pix="yuv420p", key=24, extra=(),
             bframes=4, open_gop=True):
    """Two moving testsrc2 patterns, one inverted and mirrored, with AAC between them."""
    source = f"testsrc2=s={size}:r=24:d={duration}"
    ff("-f", "lavfi", "-i", source,
       "-f", "lavfi", "-i", f"sine=frequency=750:sample_rate=48000:duration={duration}",
       "-f", "lavfi", "-i", source + ",hflip,negate", "-map", "0:v", "-map", "1:a", "-map", "2:v",
       "-c:a", "aac", "-c:v", "libx265", "-preset", preset, "-pix_fmt", pix,
       "-x265-params", f"pools=2:frame-threads=2:bframes={bframes}:b-adapt=0:keyint={key}:min-keyint={key}:scenecut=0:open-gop={int(open_gop)}:log-level=error",
       "-tag:v", "hvc1", "-movflags", "+faststart", "-video_track_timescale", "24000", *extra, path)


def edit_fixtures(src):
    """Modify only the generated video's stss and elst boxes (ISO/IEC 14496-12)."""
    original = Path(src).read_bytes()
    assert original.count(b"stss") == 2
    Path("no-sync.mp4").write_bytes(original.replace(b"stss", b"free"))
    data = bytearray(original)
    second = data.index(b"stss") + 16
    struct.pack_into(">I", data, second, struct.unpack_from(">I", data, second)[0] + 1)
    Path("bad-sync.mp4").write_bytes(data)
    data = bytearray(original)
    assert data.count(b"ctts") == 2
    at = data.rindex(b"ctts")
    last = at + 12 + 8 * (struct.unpack_from(">I", data, at + 8)[0] - 1)
    count, shift = struct.unpack_from(">II", data, last)
    struct.pack_into(">I", data, last + 4, shift + 1)
    Path("one-tick.mp4").write_bytes(data)
    struct.pack_into(">II", data, last, count - 1, shift)
    Path("missing-time.mp4").write_bytes(data)
    # Leave an actual gap before track 2's first sample. Extend the edit
    # so both tracks retain 120 frames. Rebasing each to its first sample
    # (as FFmpeg does here) would silently hide the mismatch.
    for delay in (1, 12000):
        data = bytearray(original)
        for i in range(at + 16, last + 8, 8):
            struct.pack_into(">I", data, i, struct.unpack_from(">I", data, i)[0] + delay)
        struct.pack_into(">I", data, data.rindex(b"elst") + 12, 5500)
        Path(f"gap-{delay}.mp4").write_bytes(data)
    data = bytearray(original)
    struct.pack_into(">i", data, data.index(b"elst") + 16, -1)
    Path("empty-first.mp4").write_bytes(data)
    # Damage the first lens's first NAL length. Neither a later GOP nor
    # the other video track should need the damaged bytes.
    first = json.loads(run(PROBE, "-v", "error", "-select_streams", "v:0",
                           "-show_entries", "packet=pos", "-of", "json", src).stdout)["packets"][0]
    data = bytearray(original)
    struct.pack_into(">I", data, int(first["pos"]), 0xffffffff)
    Path("damaged-first.mp4").write_bytes(data)
    # A later reference is stored before the last visible B picture.
    data = bytearray(original)
    assert data.count(b"elst") == 3
    for at in (data.index(b"elst"), data.rindex(b"elst")):
        assert struct.unpack_from(">III", data, at + 4) == (0, 1, 5000)
        struct.pack_into(">I", data, at + 12, 2125)
    Path("end.mp4").write_bytes(data)


def boxes(data, span, kind):
    at, end = span
    while at < end:
        n, name = struct.unpack_from(">I4s", data, at)
        assert 8 <= n <= end - at
        if name == kind:
            yield at + 8, at + n
        at += n


def double_clock(src, dst):
    """ISO/IEC 14496-12 version-0 mdhd, elst, stts and ctts in our small FFmpeg fixture."""
    data = bytearray(Path(src).read_bytes())

    def twice(at):
        struct.pack_into(">I", data, at, 2 * struct.unpack_from(">I", data, at)[0])

    movie = next(boxes(data, (0, len(data)), b"moov"))
    track = list(boxes(data, movie, b"trak"))[2]
    edts = next(boxes(data, track, b"edts"))
    edit, _ = next(boxes(data, edts, b"elst"))
    assert data[edit] == 0 and struct.unpack_from(">I", data, edit + 4)[0] == 1
    twice(edit + 12)
    mdia = next(boxes(data, track, b"mdia"))
    header, _ = next(boxes(data, mdia, b"mdhd"))
    assert data[header] == 0
    twice(header + 12)
    twice(header + 16)
    stbl = next(boxes(data, next(boxes(data, mdia, b"minf")), b"stbl"))
    for name in (b"stts", b"ctts"):
        at, end = next(boxes(data, stbl, name))
        assert data[at] == 0
        for i in range(at + 12, end, 8):
            twice(i)
    Path(dst).write_bytes(data)


def reference(src):
    info = json.loads(run(PROBE, "-v", "error", "-select_streams", "v", "-show_frames",
                          "-show_entries", "stream=index,time_base,pix_fmt,width,height:frame=stream_index,pts,pict_type",
                          "-of", "json", src).stdout)
    refs = {}
    for stream in info["streams"]:
        track = stream["index"]
        frames = [f for f in info["frames"] if f["stream_index"] == track]
        assert any(f["pict_type"] == "B" for f in frames)
        numerator, scale = map(int, stream["time_base"].split("/"))
        assert numerator == 1
        depth = 10 if stream["pix_fmt"] == "yuv420p10le" else 8
        w, h = stream["width"], stream["height"]
        data = ff("-i", src, "-map", f"0:{track}", "-fps_mode", "passthrough",
                  "-pix_fmt", stream["pix_fmt"], "-f", "rawvideo", "-")
        step = w * h * 3 // (1 if depth == 10 else 2)
        assert len(data) == len(frames) * step
        refs[track] = [((i, track, f["pts"], scale, w, h, depth), data[i*step:(i+1)*step])
                       for i, f in enumerate(frames)]
        print(src, "track", track, len(frames), "frames, first pts", frames[0]["pts"],
              "scale", scale, "sha256", hashlib.sha256(data).hexdigest())
    first, second = refs.values()
    assert first[0][1] != second[0][1]
    return refs


def check_pair(src, refs, indices, workers):
    folder = Path(f"{src}-{workers}")
    rows = example(src, folder, indices, workers=workers)
    wanted = range(len(refs[0])) if indices == "all" else indices
    assert rows == [refs[k][i][0] for i in wanted for k in refs], (src, rows[:4])
    for track, frames in refs.items():
        assert (folder / f"track-{track}.yuv").read_bytes() == b"".join(frames[i][1] for i in wanted)


def repeated_edits(src, refs):
    """Use unedited reference frames. FFmpeg can lose references on a jump back to an open GOP."""
    path = "repeated.mp4"
    ff("-i", src, "-map", "0", "-c", "copy", "-video_track_timescale", "24000", path)
    data = bytearray(Path(path).read_bytes())
    root = (0, len(data))
    movie = next(boxes(data, root, b"moov"))
    assert next(boxes(data, root, b"mdat"))[1] <= movie[0]
    # Half a second per edit. A pause, a backwards jump to a leading B
    # picture, then a repeat. Grow boxes from the end so offsets stay valid.
    starts = (48, -1, 21, 48)
    for track in reversed(list(boxes(data, movie, b"trak"))[::2]):
        edts = next(boxes(data, track, b"edts"))
        edit = next(boxes(data, edts, b"elst"))
        assert edit[1] - edit[0] == 20
        start = struct.unpack_from(">i", data, edit[0] + 12)[0]
        entries = b"".join(struct.pack(">IiI", 500, start + i * 1000 if i >= 0 else -1, 65536) for i in starts)
        for at, _ in (movie, track, edts, edit):
            length = struct.unpack_from(">I", data, at - 8)[0]
            struct.pack_into(">I", data, at - 8, length + len(entries) - 12)
        data[edit[0]:edit[1]] = struct.pack(">II", 0, len(starts)) + entries
    Path(path).write_bytes(data)
    points = [(s + i, j * 12000 + i * 1000) for j, s in enumerate(starts) if s >= 0 for i in range(12)]
    expected = {k: [((i, k, pts, 24000, 320, 192, 8), frames[p][1]) for i, (p, pts) in enumerate(points)]
                for k, frames in refs.items()}
    check_pair(path, expected, "all", 3)
    check_pair(path, expected, [4, 11, 12, 13, 23, 24, 35], 1)


def difference(name, a, b):
    assert len(a) == len(b) and len(a) > 0
    diff = [abs(x-y) for x, y in zip(a, b)]
    mean = sum(diff) / len(a)
    rms = math.sqrt(sum(x*x for x in diff) / len(a))
    print(f"{name} MAE {mean:.4f}, RMSE {rms:.4f}, max {max(diff)}")
    assert mean < 3 and rms < 5, name
    return max(diff)


def pixels(src, refs):
    selected = [23, 24, 25, 71, 119]
    for fmt in ("png", "gray", "stack", "rgb24"):
        example(src, fmt, selected, fmt, "160x96")
    example(src, "native", [0, 1], "stack")
    full = Path("native/stack.rgba").read_bytes()
    assert len(full) == 4 * 320 * 192 * 4
    assert b"odd size" in example(src, "odd", [0], "yuv", "159x96", error=True)
    rgba = Path("stack/stack.rgba").read_bytes()
    assert len(rgba) == len(selected) * 2 * 160 * 96 * 4
    for lens, track in enumerate(refs):
        args = ["-i", src, "-map", f"0:v:{lens}"]
        data = native(*args, "-pix_fmt", "yuv420p", "-f", "rawvideo", "-")
        assert data == b"".join(f[1] for f in refs[track])
        assert native("-ss", "4.5", *args, "-frames:v", "1", "-f", "rawvideo", "-") == refs[track][108][1]
        assert native(*args, "-ss", "4.5", "-frames:v", "1", "-f", "rawvideo", "-") == refs[track][108][1]
        for fmt in ("rgb24", "gray"):
            raw = ["-frames:v", "1", "-pix_fmt", fmt, "-f", "rawvideo", "-"]
            difference(f"native-size {fmt} {lens}", native(*args, *raw), ff(*args, *raw))
            ref = ff(*args, "-vf", "select=" + "+".join(f"eq(n\\,{i})" for i in selected) +
                     ",scale=160:96:flags=bicubic", "-fps_mode", "passthrough", "-pix_fmt", fmt, "-f", "rawvideo", "-")
            scaled = Path(f"{fmt}/track-{track}.{fmt}").read_bytes()
            difference(f"scaled {fmt} {lens}", scaled, ref)
        # Unscaled output packs one row at a time and reuses the mixer.
        rgb = native(*args, "-frames:v", "2", "-pix_fmt", "rgb24", "-f", "rawvideo", "-")
        for j in range(2):
            size = 320 * 192
            start = (2*j+lens)*size*4
            half = full[start:start+size*4]
            assert half[3::4] == bytes([255]) * size
            assert all(half[c::4] == rgb[j*size*3+c:(j+1)*size*3:3] for c in range(3))
        scaled_rgb = Path(f"rgb24/track-{track}.rgb24").read_bytes()
        png = f"lens-{lens}.png"
        native("-ss", "1", *args, "-frames:v", "1", "-vf", "scale=160:96", png)
        assert Path(png).read_bytes() == Path(f"png/track-{track}-24.png").read_bytes()
        for j, i in enumerate(selected):
            size = 160 * 96
            rgb = ff("-i", f"png/track-{track}-{i}.png", "-pix_fmt", "rgb24", "-f", "rawvideo", "-")
            assert rgb == scaled_rgb[j*size*3:(j+1)*size*3]
            at = (2*j+lens)*size*4
            half = rgba[at:at+size*4]
            assert half[3::4] == bytes([255]) * size
            assert all(half[c::4] == rgb[c::3] for c in range(3))


def boundaries(src, refs):
    ff("-i", src, "-map", "0:a", "-map", "0:v:1", "-c", "copy", "one.mov")
    want = refs[2][0][1]
    assert example("one.mov", "only", [0], which="0") == [(0, 1, 0, 24000, 320, 192, 8)]
    assert Path("only/track-1.yuv").read_bytes() == want
    raw = ["-frames:v", "1", "-pix_fmt", "yuv420p", "-f", "rawvideo", "-"]
    for flags in ([], ["-map", "0:v"], ["-map", "0:v:0"]):
        assert native("-i", "one.mov", *flags, *raw) == want
    assert native("-i", "empty-first.mp4", "-map", "0:v:1", *raw) == want
    for delay in (1, 12000):
        name = f"gap-{delay}.mp4"
        assert b"timestamp mismatch" in example(name, "bad", [2], error=True)
        rows = example(name, f"late-{delay}", [0, 119], which="1")
        assert [row[2] for row in rows] == [delay, 119000 + delay]
        assert Path(f"late-{delay}/track-2.yuv").read_bytes() == want + refs[2][-1][1]
    ff("-i", src, "-map", "0", "-c", "copy", "dual.mov")
    for lens, track in enumerate(refs):
        args = ["-i", "dual.mov", "-map", f"0:v:{lens}"]
        assert native(*args, *raw) == refs[track][0][1]
        native(*args, "-frames:v", "2", f"mov-{lens}-%d.png")
        for i in (1, 2):
            rgb = ff("-i", f"mov-{lens}-{i}.png", "-pix_fmt", "rgb24", "-f", "rawvideo", "-")
            assert rgb == ff(*args, "-vf", f"select=eq(n\\,{i-1})", "-frames:v", "1", "-pix_fmt", "rgb24", "-f", "rawvideo", "-")
    info = run(SMEAR, "-i", src, "-map", "0:v:1", *raw, env=NATIVE)
    assert b"done by smear" in info.stderr and b"#0:2 -> #0:0" in info.stderr and info.stdout == want
    assert native("-i", "damaged-first.mp4", "-map", "0:v:1", *raw) == want
    assert native("-ss", "4.5", "-i", "damaged-first.mp4", "-map", "0:v:0", *raw) == refs[0][108][1]
    check_pair("damaged-first.mp4", refs, [108, 119], 3)
    for i, name in enumerate((src, "no-sync.mp4")):
        folder = Path(f"single-{i}")
        assert example(name, folder, [118, 119], which="1") == [row[0] for row in refs[2][-2:]]
        assert (folder / "track-2.yuv").read_bytes() == b"".join(row[1] for row in refs[2][-2:])
        assert native("-i", name, "-ss", "4.5", "-map", "0:v:1", *raw) == refs[2][108][1]
        assert b"exists" in example(name, folder, [0], which="1", error=True).lower()
    ff("-i", src, "-map", "0", "-c", "copy", "-c:v:0", "libx264", "-preset", "ultrafast", "mixed.mp4")
    assert native("-i", "mixed.mp4", "-map", "0:v:1", *raw) == want
    ff("-i", src, "-t", "3", "-i", src, "-map", "0:v:0", "-map", "0:a", "-map", "1:v:1", "-c", "copy", "short.mp4")
    data = Path(src).read_bytes()
    Path("cut.mp4").write_bytes(data[:len(data)//2])
    for name, which, indices in [("short.mp4", "pair", "all"), ("mixed.mp4", "0", "all"),
                                 ("cut.mp4", "pair", "all"), ("mismatch.mp4", "pair", [1]),
                                 ("one.mov", "1", [0]), (src, "2", [0]), (src, "pair", [120]),
                                 (src, "pair", [4, 4]), (src, "pair", [4, 1]),
                                 ("bad-sync.mp4", "pair", [35]), ("one-tick.mp4", "pair", [0]),
                                 ("missing-time.mp4", "1", [0]), ("damaged-first.mp4", "pair", [0])]:
        example(name, "bad", indices, which=which, error=True)
        assert not list(Path("bad").iterdir())
    for name, flags in [(src, []), (src, ["-map", "0:v"]), (src, ["-map", "0:v:2"]),
                        (src, ["-map", "0:v:0", "-map", "0:v:1"]),
                        (src, ["-map", "0:v:1", "-vf", "hflip"]), ("one.mov", ["-map", "0:v:1"]),
                        ("mixed.mp4", ["-map", "0:v:0"]), ("cut.mp4", ["-map", "0:v:1"]),
                        ("vfr.mp4", ["-map", "0:v:1"]), ("gap-12000.mp4", ["-map", "0:v:1"]),
                        (src, ["-map", "0:v:1?"])]:
        args = ["-v", "error", "-i", name, *flags, *raw]
        failed = run(SMEAR, *args, env=NATIVE, error=True)
        assert failed.returncode == 127 and not failed.stdout, failed.stderr
        p = run(SMEAR, *args, env={**NATIVE, "SMEAR_FFMPEG": "/bin/echo"})
        assert p.stdout.decode() == " ".join(args) + "\n" and b"ffmpeg does it" in p.stderr
        print("intact fallback", name, flags, p.stderr.decode().strip())
    args = ["-v", "error", "-i", src, "-map", "0:v:1", "-vf", "hflip", *raw]
    p = run(SMEAR, *args, env={**NATIVE, "SMEAR_FFMPEG": FFMPEG})
    assert b"ffmpeg does it" in p.stderr and p.stdout == ff(*args)
    # The separate native caller takes --hwaccel. FFmpeg's -hwaccel
    # continues to reach the user's configured FFmpeg unchanged.
    args = ["-hwaccel", "videotoolbox", "-i", src, "-map", "0:v:1", *raw]
    p = run(SMEAR, *args, env={**NATIVE, "SMEAR_FFMPEG": "/bin/echo"})
    assert p.stdout.decode() == " ".join(args) + "\n" and b"ffmpeg does it" in p.stderr
    for workers in (0, 65):
        assert b"threads" in example(src, "bad", [0], workers=workers, error=True)
    assert not list(Path("bad").iterdir())
    # A failure opening one output must unwind both crews and leave the
    # existing file intact, even when both lenses are writing independently.
    existing = Path("bad/track-2.yuv")
    existing.write_bytes(b"keep")
    example(src, "bad", [0, 1], error=True)
    assert existing.read_bytes() == b"keep" and not Path("bad/track-0.yuv").exists()
    # The second pair hits an existing PNG. Only the first pair should
    # have files and clocks from this extraction.
    existing = Path("bad/track-2-1.png")
    existing.write_bytes(b"keep")
    p = run(EXTRACT, *EXTRACT_FLAGS, src, "pair", "0,1", "png", "native", 3, "bad", env=NATIVE, error=True)
    assert p.returncode == 1 and existing.read_bytes() == b"keep" and not Path("bad/track-0-1.png").exists()
    assert [tuple(map(int, r)) for r in list(csv.reader(p.stdout.decode().splitlines()))[1:]] == [
        refs[k][0][0] for k in refs]
    assert all(Path(f"bad/track-{k}-0.png").is_file() for k in refs)


def different_lenses(src):
    # Audio first, different dimensions and independent keyframe cadences.
    name = "different.mov"
    ff("-i", src, "-map", "0:a", "-map", "0:v:0", "-map", "0:v:1", "-c", "copy", "-c:v:1", "libx265",
       "-filter:v:1", "scale=256:160,setsar=1", "-tag:v", "hvc1", "-video_track_timescale", "24000",
       "-x265-params:v:1", "pools=1:frame-threads=1:keyint=16:min-keyint=16:scenecut=0:bframes=2:b-adapt=0:log-level=error", name)
    refs = reference(name)
    assert list(refs) == [1, 2] and [v[0][0][4:6] for v in refs.values()] == [(320, 192), (256, 160)]
    check_pair(name, refs, [0, 15, 16, 23, 24, 47, 48, 77, 101, 119], 3)
    check_pair(name, refs, [0, 1, 15, 89, 119], 1)
    example(name, "bad", [0], "stack", error=True)
    example(name, "resized", [0], "stack", "128x80")
    stack = Path("resized/stack.rgba").read_bytes()
    assert len(stack) == 2 * 128 * 80 * 4
    for i, frames in enumerate(refs.values()):
        args = ["-i", name, "-map", f"0:v:{i}"]
        assert native(*args, "-f", "rawvideo", "-") == b"".join(row[1] for row in frames)
        native(*args, "-vf", "scale=128:80", "-frames:v", "1", f"half-{i}.png")
        rgba = ff("-i", f"half-{i}.png", "-pix_fmt", "rgba", "-f", "rawvideo", "-")
        assert rgba == stack[i*len(rgba):(i+1)*len(rgba)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, help="fresh directory for synthetic files")
    parser.add_argument("--videotoolbox", action="store_true", help="require actual hardware for every indexed extraction")
    args = parser.parse_args()
    if args.videotoolbox:
        EXTRACT_FLAGS.extend(["--hwaccel", "videotoolbox"])
    assert FFMPEG and PROBE
    print(run(FFMPEG, "-version").stdout.decode().splitlines()[0])
    print(run(PROBE, "-version").stdout.decode().splitlines()[0])
    if args.work:
        args.work.mkdir(parents=True)
        os.chdir(args.work)
    else:
        tmp = tempfile.TemporaryDirectory(dir="build")
        os.chdir(tmp.name)
    src = "dual.mp4"
    generate(src)
    edit_fixtures(src)
    # Cross the 1 MiB streaming boundary in a 10-bit plane.
    generate("ten.mp4", size="1024x576", duration=1, pix="yuv420p10le")
    generate("closed.mp4", preset="medium", key=48, bframes=15, open_gop=False)
    generate("vfr.mp4", duration=3, extra=("-vf", r"select=not(eq(mod(n\,5)\,1))", "-fps_mode:v", "vfr"))
    full = ("-color_range", "pc", "-colorspace", "bt709", "-movflags", "+write_colr")
    generate("full.mp4", duration=1, extra=full)
    generate("ten-full.mp4", duration=1, pix="yuv420p10le", extra=full)
    for path, first in [("delay.mov", "0"), ("mismatch.mp4", "1")]:
        ff("-itsoffset", "0.5", "-i", src, "-i", src, "-map", first + ":v:0", "-map", "1:a", "-map", "0:v:1",
           "-c", "copy", "-video_track_timescale", "24000", "-movflags", "+faststart", path)
    for start, path in [("0.5", "trim.mp4"), ("0.51", "fraction.mp4")]:
        ff("-ss", start, "-i", src, "-map", "0", "-c", "copy", "-avoid_negative_ts", "disabled",
           "-video_track_timescale", "24000", "-movflags", "+faststart", path)
    double_clock(src, "clock.mp4")
    ff("-i", src, "-map", "0", "-c", "copy", "-movflags", "+negative_cts_offsets", "negative.mp4")
    ff("-i", src, "-map", "0", "-c", "copy", "-movflags", "empty_moov+default_base_moof+frag_keyframe", "fragments.mp4")
    for name in (src, "closed.mp4", "delay.mov", "trim.mp4", "fraction.mp4", "end.mp4", "clock.mp4",
                 "ten.mp4", "vfr.mp4", "full.mp4", "ten-full.mp4", "negative.mp4", "fragments.mp4"):
        refs = reference(name)
        if EXTRACT_FLAGS and name in (src, "ten.mp4", "full.mp4", "ten-full.mp4"):
            # The demo downloads the first pair after both decoders,
            # the file mapping and the input descriptor are gone.
            assert run(RETAIN, name, env=NATIVE).stdout == b"".join(refs[k][0][1] for k in refs)
            print(name, "PASS retained surfaces")
        check_pair(name, refs, "all", 3)
        check_pair(name, refs, [i for i in SPARSE if i < len(refs[0])], 1)
        if name == "closed.mp4":
            # Two forward jumps to IDR frames, including a deep first seek.
            check_pair(name, refs, [31, 49, 53, 97, 101], 2)
        if name == "ten.mp4":
            partial_write(name, refs)
            indices = [0, 12, 23]
            example(name, "ten-crc", indices, "crc32")
            for k in refs:
                assert list(map(int, Path(f"ten-crc/track-{k}.crc32").read_text().splitlines())) == [
                    zlib.crc32(refs[k][i][1]) for i in indices]
        if name in ("fraction.mp4", "end.mp4"):
            for lens, track in enumerate(refs):
                assert native("-i", name, "-map", f"0:v:{lens}", "-f", "rawvideo", "-") == b"".join(x[1] for x in refs[track])
        if name == "vfr.mp4":
            times = [row[0][2] for row in refs[0]]
            assert len(set(b - a for a, b in zip(times, times[1:]))) > 1
        if name == "ten.mp4" and EXTRACT_FLAGS:
            converted_ten_bit(name)
        if name == "full.mp4":
            conflicting_range(name, refs)
            example(name, "bt709", [0], "gray")
            for lens, track in enumerate(refs):
                args = ["-i", name, "-map", f"0:v:{lens}", "-frames:v", "1", "-pix_fmt", "gray", "-f", "rawvideo", "-"]
                gray = native(*args)
                assert Path(f"bt709/track-{track}.gray").read_bytes() == gray
                assert difference(f"BT.709 gray {lens}", gray, ff(*args)) <= 1
        if name == src:
            decoder_choice(src, refs)
            repeated_edits(src, refs)
            different_lenses(src)
            pixels(src, refs)
            boundaries(src, refs)
            example(src, "crc", [2, 86, 118], "crc32")
            for k in refs:
                assert list(map(int, Path(f"crc/track-{k}.crc32").read_text().splitlines())) == [
                    zlib.crc32(refs[k][i][1]) for i in [2, 86, 118]]
    print("PASS native HEVC extraction", *EXTRACT_FLAGS)


if __name__ == "__main__":
    main()

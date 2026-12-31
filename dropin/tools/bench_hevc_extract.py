#!/usr/bin/env python3
"""Linux or macOS wall time, RSS and disk use for two raw HEVC outputs.

Run from the repository root. See docs/hevc.md for the protocol. Each trial
includes all child processes and their file writes. Checks run after timing.
"""
import argparse
import csv
import hashlib
import itertools
import json
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import tempfile
import time

from test_hevc_extract import EXTRACT, FFMPEG, NATIVE, generate, run


def hashes(paths):
    h = hashlib.sha256()
    for p in paths:
        with p.open("rb") as f:
            for block in iter(lambda: f.read(1024 * 1024), b""):
                h.update(block)
    return h.hexdigest()


def commands(engine, source, threads, selected, output):
    """Seek once per group for ff-seek. ff-select reads from the beginning."""
    if engine.startswith("smear"):
        indices = ",".join(map(str, selected)) if selected else "all"
        flags = [] if engine == "smear" else ["--hwaccel", "videotoolbox"]
        form = "metal" if engine == "smear-metal" else "yuv"
        return [[EXTRACT, *flags, source, "pair", indices, form, "native", threads, output]]
    hardware = engine.startswith("ff-vt-")
    seek = engine.endswith("-seek")
    groups = [(0, selected)]
    if seek:
        groups = [(sec, [i % 24 for i in frames])
                  for sec, frames in itertools.groupby(selected, key=lambda i: i // 24)]
    jobs = []
    for k, (second, frames) in enumerate(groups):
        accel = ["-hwaccel", "videotoolbox", "-hwaccel_output_format", "videotoolbox_vld"] if hardware else ["-hwaccel", "none"]
        # Extra FFmpeg frame threads buffer more hardware surfaces. Use
        # one per track for VT and match CPU thread counts separately.
        cmd = [FFMPEG, "-nostdin", "-v", "error", "-xerror", "-filter_threads", 1, *accel, "-threads:v", 1 if hardware else threads]
        if second:
            cmd.extend(["-ss", second])
        if seek:
            # Stop reading after this selection, even if the other output
            # is still draining. Check open-GOP leading pictures against
            # the full sequential decode below.
            cmd.extend(["-t", f"{(max(frames) + 1) / 24:.6f}"])
        cmd.extend(["-i", source])
        for ordinal, track in enumerate((0, 2)):
            cmd.extend(["-map", f"0:v:{ordinal}"])
            filters = []
            if frames:
                expr = "+".join(f"eq(n\\,{i})" for i in frames)
                filters.append("select=" + expr)
                cmd.extend(["-frames:v", len(frames)])
            if hardware:
                # Keep unselected frames on the device. hwdownload requires a
                # hardware frame. A software fallback cannot satisfy this graph.
                filters.extend(["hwdownload", "format=nv12"])
            if filters:
                cmd.extend(["-vf", ",".join(filters)])
            cmd.extend(["-fps_mode", "passthrough", "-c:v", "rawvideo", "-pix_fmt", "yuv420p",
                        "-threads:v", 1, "-f", "rawvideo", output / f"track-{track}-{k}.yuv"])
        jobs.append(cmd)
    return jobs


def busy_time():
    # Linux CPU seconds across the host. This includes the timed child.
    # Exclude idle and iowait. Guest time is already counted in user time.
    if sys.platform == "darwin":
        return None
    with open("/proc/stat") as f:
        ticks = list(map(int, f.readline().split()[1:9]))
    return (sum(ticks[:3]) + sum(ticks[5:])) / os.sysconf("SC_CLK_TCK")


def measure(jobs, native, log):
    usage = []
    with log.open("wb") as out, log.with_suffix(".log").open("wb") as err:
        before = busy_time()
        start = time.perf_counter()
        for cmd in jobs:
            with subprocess.Popen(cmd, env=NATIVE if native else None, stdout=out, stderr=err) as child:
                _, status, stats = os.wait4(child.pid, 0)
                child.returncode = os.waitstatus_to_exitcode(status)
                if child.returncode:
                    raise RuntimeError((cmd, child.returncode, log.with_suffix(".log").read_text()[-1500:]))
                usage.append(stats)
        wall = time.perf_counter() - start
        busy = busy_time() - before if before is not None else None
    peak = max(u.ru_maxrss for u in usage)
    return dict(seconds=wall, host_busy_seconds=busy, peak_kib=peak // 1024 if sys.platform == "darwin" else peak,
                cpu_seconds=sum(u.ru_utime + u.ru_stime for u in usage),
                read_blocks=sum(u.ru_inblock for u in usage), written_blocks=sum(u.ru_oublock for u in usage))


def trial(options, engine, source, indices, reference, sample):
    with tempfile.TemporaryDirectory(dir=options.work) as folder:
        out = Path(folder)
        log = out / "clocks.csv"
        jobs = [list(map(str, job)) for job in commands(engine, source, options.threads, indices, out)]
        result = measure(jobs, engine.startswith("smear"), log)
        expected = indices or list(range(options.seconds * 24))
        w, h = map(int, options.size.split("x"))
        if engine.startswith("smear"):
            result["route"] = route = log.with_suffix(".log").read_text()
            if engine != "smear":
                for k in (0, 2):
                    assert f"VideoToolbox hardware verified, track {k}," in route and "CPU" not in route, route
            with log.open() as f:
                rows = list(csv.reader(f))
            assert [tuple(map(int, r)) for r in rows[1:]] == [
                (i, k, i * 1000, 24000, w, h, 8) for i in expected for k in (0, 2)]
        if engine == "smear-metal":
            assert "Metal luma and chroma textures verified" in route
            assert not list(out.glob("*.yuv"))
            return dict(result, engine=engine, commands=jobs, csv_bytes=log.stat().st_size, raw_bytes=0,
                        allocated_bytes=sum(p.stat().st_blocks * 512 for p in out.iterdir()))
        digest, picked = [], {mode: [] for mode in sample}
        for k in (0, 2):
            files = sorted(out.glob(f"track-{k}*.yuv"))
            assert len(files) == len(jobs)
            assert sum(p.stat().st_size for p in files) == w * h * 3 // 2 * len(expected)
            digest.append(hashes(files))
            if sample:
                # Derive sparse reference bytes from the full decode too.
                stride = w * h * 3 // 2
                with files[0].open("rb") as f:
                    for mode, frames in sample.items():
                        subset = hashlib.sha256()
                        for i in frames:
                            f.seek(i * stride)
                            subset.update(f.read(stride))
                        picked[mode].append(subset.hexdigest())
        assert digest[0] != digest[1]
        if reference:
            assert digest == reference, (engine, indices, digest, reference)
        return dict(result, engine=engine, commands=jobs, sha256=digest, picked=picked, csv_bytes=log.stat().st_size,
                    raw_bytes=w * h * 3 * len(expected),
                    allocated_bytes=sum(p.stat().st_blocks * 512 for p in out.iterdir()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, required=True, help="fresh directory on the measured filesystem")
    parser.add_argument("--size", default="1024x1024")
    parser.add_argument("--seconds", type=int, default=12)
    parser.add_argument("--preset", default="ultrafast")
    parser.add_argument("--threads", type=int, default=3, help="CPU decoder threads per track")
    parser.add_argument("--trials", type=int, default=6)
    parser.add_argument("--videotoolbox", action="store_true", help="add Smear and FFmpeg hardware runs on macOS")
    args = parser.parse_args()
    assert args.seconds >= 3 and args.trials >= 1 and FFMPEG
    if args.videotoolbox and sys.platform != "darwin":
        parser.error("--videotoolbox requires macOS")
    args.work.mkdir(parents=True)
    source = args.work / "dual.mp4"
    start = time.perf_counter()
    generate(source, args.size, args.seconds, args.preset)
    setup = time.perf_counter() - start
    groups = (0, args.seconds // 2, args.seconds - 1)
    samples = {name: [sec * 24 + i for sec in groups for i in offsets]
               for name, offsets in (("sparse", (1, 5)), ("deep", (17, 23)))}
    report = dict(options=vars(args), setup_seconds=setup, input_bytes=source.stat().st_size,
                  input_allocated_bytes=source.stat().st_blocks * 512,
                  source_sha256=hashes([source]), binary_sha256=hashes([EXTRACT]), **samples,
                  platform=platform.platform(), ffmpeg=run(FFMPEG, "-version").stdout.decode().splitlines()[0],
                  trials=[])
    if sys.platform == "darwin":
        report.update(cpu=run("sysctl", "-n", "machdep.cpu.brand_string").stdout.decode().strip(), cores=os.cpu_count())
    else:
        report.update(cpu=next(line.split(":")[1].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
                               if line.startswith("model name")), affinity=sorted(os.sched_getaffinity(0)))
    print(f"Setup {setup:.3f}s, {source.stat().st_size} input bytes, selections {samples}")
    picked = {}
    for mode, indices in (("dense", []), *samples.items()):
        engines = ["ff-select", "smear", "ff-seek"] if indices else ["ff-decode", "smear"]
        if args.videotoolbox:
            engines += ["ff-vt-select", "smear-vt", "ff-vt-seek"] if indices else ["ff-vt-decode", "smear-vt"]
            engines += ["smear-metal"]  # surface bindings only, reported separately
        reference = picked.get(mode)
        # Warm each engine. Reverse every other round and rotate the start.
        for cycle in range(args.trials + 1):
            shift = ((cycle - 1) // 2) % len(engines) if cycle else 0
            order = engines[shift:] + engines[:shift]
            if cycle % 2:
                order.reverse()
            for engine in order:
                row = trial(args, engine, source, indices, reference, samples if not reference else {})
                if row.get("picked"):
                    picked = row["picked"]
                if "sha256" in row:
                    reference = row["sha256"]
                row.update(mode=mode, round=cycle)
                report["trials"].append(row)
                print(mode, cycle, engine, f"{row['seconds']:.4f}s, {row['peak_kib']/1024:.1f} MiB", flush=True)
                (args.work / "results.json").write_text(json.dumps(report, indent=2, default=str) + "\n")
        for engine in engines:
            rows = [r for r in report["trials"] if r["mode"] == mode and r["engine"] == engine and r["round"]]
            wall = statistics.median(r["seconds"] for r in rows)
            peak = max(r["peak_kib"] for r in rows)
            print(mode, engine, f"median {wall:.4f}s, peak {peak/1024:.1f} MiB, {rows[0]['raw_bytes']} raw bytes")
    print("PASS all output sizes, hashes and native clocks")


if __name__ == "__main__":
    main()

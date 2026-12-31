#!/usr/bin/env python3
"""Linux CPU wall time, RSS and disk use for the same two raw HEVC outputs.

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
    if engine == "smear":
        indices = ",".join(map(str, selected)) if selected else "all"
        return [[EXTRACT, source, "pair", indices, "yuv", "native", threads, output]]
    groups = [(0, selected)]
    if engine == "ff-seek":
        groups = [(sec, [i % 24 for i in frames])
                  for sec, frames in itertools.groupby(selected, key=lambda i: i // 24)]
    jobs = []
    for k, (second, frames) in enumerate(groups):
        cmd = [FFMPEG, "-nostdin", "-v", "error", "-xerror", "-filter_threads", 1,
               "-hwaccel", "none", "-threads:v", threads]
        if second:
            cmd.extend(["-ss", second])
        cmd.extend(["-i", source])
        for ordinal, track in enumerate((0, 2)):
            cmd.extend(["-map", f"0:v:{ordinal}"])
            if frames:
                expr = "+".join(f"eq(n\\,{i})" for i in frames)
                cmd.extend(["-vf", "select=" + expr, "-frames:v", len(frames)])
            cmd.extend(["-fps_mode", "passthrough", "-c:v", "rawvideo", "-pix_fmt", "yuv420p",
                        "-threads:v", 1, "-f", "rawvideo", output / f"track-{track}-{k}.yuv"])
        jobs.append(cmd)
    return jobs


def measure(jobs, native, log):
    usage = []
    with log.open("wb") as out:
        start = time.perf_counter()
        for cmd in jobs:
            with subprocess.Popen(cmd, env=NATIVE if native else None, stdout=out) as child:
                _, status, stats = os.wait4(child.pid, 0)
                child.returncode = os.waitstatus_to_exitcode(status)
                if child.returncode:
                    raise subprocess.CalledProcessError(child.returncode, cmd)
                usage.append(stats)
        wall = time.perf_counter() - start
    return dict(seconds=wall, peak_kib=max(u.ru_maxrss for u in usage),
                cpu_seconds=sum(u.ru_utime + u.ru_stime for u in usage),
                read_blocks=sum(u.ru_inblock for u in usage), written_blocks=sum(u.ru_oublock for u in usage))


def trial(options, engine, source, indices, reference, sample):
    with tempfile.TemporaryDirectory(dir=options.work) as folder:
        out = Path(folder)
        log = out / "clocks.csv"
        jobs = [list(map(str, job)) for job in commands(engine, source, options.threads, indices, out)]
        result = measure(jobs, engine == "smear", log)
        expected = indices or list(range(options.seconds * 24))
        w, h = map(int, options.size.split("x"))
        if engine == "smear":
            with log.open() as f:
                rows = list(csv.reader(f))
            assert [tuple(map(int, r)) for r in rows[1:]] == [
                (i, k, i * 1000, 24000, w, h, 8) for i in expected for k in (0, 2)]
        digest, picked = [], []
        for k in (0, 2):
            files = sorted(out.glob(f"track-{k}*.yuv"))
            assert len(files) == len(jobs)
            assert sum(p.stat().st_size for p in files) == w * h * 3 // 2 * len(expected)
            digest.append(hashes(files))
            if sample:
                # Derive sparse reference bytes from the full decode too.
                stride = w * h * 3 // 2
                subset = hashlib.sha256()
                with files[0].open("rb") as f:
                    for i in sample:
                        f.seek(i * stride)
                        subset.update(f.read(stride))
                picked.append(subset.hexdigest())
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
    parser.add_argument("--threads", type=int, default=3, help="decoder threads per track")
    parser.add_argument("--trials", type=int, default=6)
    args = parser.parse_args()
    assert args.seconds >= 3 and args.trials >= 1 and FFMPEG
    args.work.mkdir(parents=True)
    source = args.work / "dual.mp4"
    start = time.perf_counter()
    generate(source, args.size, args.seconds, args.preset)
    setup = time.perf_counter() - start
    sparse = [sec * 24 + i for sec in (0, args.seconds // 2, args.seconds - 1) for i in (1, 5)]
    report = dict(options=vars(args), setup_seconds=setup, input_bytes=source.stat().st_size,
                  source_sha256=hashes([source]), binary_sha256=hashes([EXTRACT]), sparse=sparse,
                  platform=platform.platform(), ffmpeg=run(FFMPEG, "-version").stdout.decode().splitlines()[0],
                  cpu=next(line.split(":")[1].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
                           if line.startswith("model name")), affinity=sorted(os.sched_getaffinity(0)), trials=[])
    print(f"Setup {setup:.3f}s, {source.stat().st_size} input bytes, sparse indices {sparse}")
    picked = None
    for mode, indices in (("dense", []), ("sparse", sparse)):
        engines = ["ff-select", "smear", "ff-seek"] if indices else ["ff-decode", "smear"]
        reference = picked
        # Warm each engine. Reverse every other round and rotate through
        # all three starting positions in the sparse case.
        for cycle in range(args.trials + 1):
            shift = ((cycle - 1) // 2) % 3 if cycle and indices else 0
            order = engines[shift:] + engines[:shift]
            if cycle % 2:
                order.reverse()
            for engine in order:
                row = trial(args, engine, source, indices, reference, sparse if not reference else [])
                if row["picked"]:
                    picked = row["picked"]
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

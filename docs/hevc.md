# An HEVC decoder in Blood: `bbhevc`

## Limitations

Always with a message and exit status 1:

- 4:0:0, 4:2:2 and 4:4:4; more than 10 bits; pictures with more than 35,651,584 samples (level 6.2).
- Streams with several layers: scalable, multiview and 3D video. Also their base layer, which this decoder could show.
- The tools of the range extensions and of the screen content extensions.
- **Streams that name only profiles 4 and above, even if they use nothing of them.** The rule for this work was that every stream outside the three profiles is refused. Two streams of the suite (GENERAL_8b_420 and GENERAL_10b_420) and files from x265 with `keyint=1` fall under it, although their pictures came out right when the check was left out. To accept them, remove the line with `foreign > 0` in `libs/hevc/params.blood`.
- Damaged streams, from the first damaged picture on; pictures that refer to missing ones.

Pictures of interlaced video are decoded as they are in the stream, one field after the other.

## Usage

```
blood build hevc.cli.main -o bbhevc
bbhevc decode IN.mp4 [--frames N] [--keyframes] [--threads N] -o OUT      (- is the standard output)
```

IN is an MP4 or MOV file, of which the edit list is respected, or a stream with start codes. With 8 bits the output is yuv420p, with 10 bits yuv420p10le, cropped as the stream says. When either luma or chroma has more than 8 bits, both take two bytes a sample and keep their own depth.

Other packages get pictures one after the other from `hevc.Video.next`; the head of `libs/hevc/decoder.blood` shows how. The output never depends on the number of threads.

## Indexed extraction

For hardware HEVC decoding on macOS, see
[VideoToolbox and Metal](hevc-apple.md). Both paths use the same timing
checks and sparse selection rules. The default is CPU decoding.

Use [`hevc.extract`](../libs/hevc/extract.blood) with **one or two absolute
track indices** in file order. Resolve a zero-based video ordinal with
`hevc.video_track(movie, ordinal)`. This counts all video codecs and skips
nonvideo tracks. The call fails on a missing track or a different codec.
In an HEVC/AAC/HEVC file the two ordinals resolve to 0 and 2. No remux or
external program is involved. A pair stays in encoded track order, without
guessing which side faces forward.

### Colour metadata

When converting a decoded frame, read the sequence parameter set for
**that track**. `hevc.Sequence.read` accepts an unescaped SPS including
the two-byte unit header. The returned sequence exposes the following
HEVC Annex E fields without altering the decoded samples.

| Field | Meaning when present | Default when absent |
| --- | --- | --- |
| `full_range` | Full or video range | `.None`, implying video range |
| `primaries`, `transfer` | Colour primaries and transfer characteristics | 2, unspecified |
| `matrix` | Matrix coefficients, e.g. 1 for BT.709 | `.None` |
| `chroma_location` | Top and bottom field sample locations, in that order | `.None` |

Check `signal_complete` before using these values. It is false if a
malformed VUI prevented the decoder from reading the fields above.
The decoder still accepts some old encoder output with incomplete
display information. An absent VUI is valid and yields the defaults.
The sequence describes the bitstream only. Check any MOV colour tags
separately. Keep the matrix independent of the range and picture size.

### Read selected pairs

This caller borrows an open input and two output descriptors. It writes
native YUV to each output and prints the clock of each picture on stdout.
Run it under `std.sys.Host` and `std.tasks.PoolTasks`. Pass e.g. `[0, 7, 91]`
for three display indices, or `[]` for every displayed picture.

```blood
fn read_pair(fd: std.os.Fd, outputs: [std.os.Fd], wanted: [u64]) needs { std.sys.Fs, std.sys.Stdio, std.tasks.Tasks } fails { std.sys.IoError, mp4.Bad, hevc.Bad } {
    let movie = mp4.Movie.read(fd)?
    let map = std.sys.Fs.mmap_ro_fd(fd)?
    defer std.ReadMap.close(move map) ?? ()
    let tracks = [hevc.video_track(movie, 0)?, hevc.video_track(movie, 1)?]
    let buf = std.bytes.Bytes.new()
    hevc.extract(movie, map.view_of(), tracks, wanted, 3) { clocks, pictures =>
        for k in 0..clocks.len() {
            let c = clocks[k]
            std.sys.Stdio.write_out(std.bytes.of_str("${c.track},${c.index},${c.pts},${c.timescale}\n"))?
            buf.clear()
            pictures[k].write(mut buf)
            std.sys.Fs.write_all(outputs[k], buf)?
        }
    }?
}
```

- Each `Clock` gives the absolute `track`, zero-based display `index`, signed
  `pts` and `timescale`. The time base is `1/timescale` seconds. Keep these
  integers. `a.same_time(b)` compares different time bases exactly.
- Display indices must increase strictly. Edits are visited in order. A
  leading empty edit preserves the delay. If an edit cuts through a picture,
  the next whole picture starts at the edit boundary. If no preceding
  picture covers the interval, the gap is real. The API preserves even a
  one-tick offset in that case, including when FFmpeg rebases the first
  sample to zero. Non-unit edit rates are rejected.
- Before decoding a pair, the complete timelines must match in count and
  time, including unrequested indices. Duplicate or backwards times, an
  incomplete track, a partial composition offset table, an out-of-range
  request and a missing decoded picture fail with `hevc.Bad`. A later
  decoding or output error can follow earlier callbacks. Discard partial
  output on error.
- A sparse run begins at the preceding sync sample in display order. This
  keeps leading B pictures that need references from before a CRA. Runs
  overlap or join in decode order and stop after the furthest needed packet.
  The decoder verifies each random access picture. With no sync table in
  an ordinary MP4, decoding starts at the beginning.
- Both decoders share the movie headers and one read-only file mapping.
  The mapping covers the whole compressed input. File-backed pages can
  raise reported RSS during a long decode until the OS reclaims them.
  Preparing a sparse request still walks the sample tables to validate
  both clocks. Index metadata grows with the length of the movie. Each
  track is limited to `mp4.MOST` packets and the same number of displayed
  pictures after edits (currently 1,500,000 each).
- Memory for decoded pictures depends on frame size, reference pictures
  and the decoder queue. The thread count (1 to 64) is **per track**.
  One runs inline. With more, both crews can work concurrently throughout
  a seek. Each decoder aims to keep `2 * threads + 1` jobs in flight,
  plus its reorder buffer. Start with 1 to 3 threads per lens for large
  pictures.
- The callback borrows the frames until it returns. `Frame.write` appends
  to a buffer. `pieces` and `write_piece` allow smaller writes. The
  [complete caller](../dropin/extract/main.blood) writes native YUV for
  both tracks concurrently when using more than one thread per track.
  It reuses the drop-in scaler and encoder. On macOS, with more than one
  thread and an explicit output size, the two lenses convert concurrently
  and the caller writes the results in track order.

For sequential decoding, `Units.of_track(move movie, track, keys_only)`
selects an absolute track using the container's own edit plan. The older
`Units.of` and `bbhevc decode` still default to the first HEVC video.
`Units.of_parts` accepts explicit MP4 packet windows for the selected track.
These are lower-level operations. Use `extract` for the display index and
clock checks.

### Runnable caller

```sh
mkdir -p build
blood build dropin --release -o build/smear
blood build dropin.extract.main --release -o build/smear-extract
mkdir -p build/pair build/preview build/one
build/smear-extract dual.mp4 pair 0,7,91 yuv native 3 build/pair > build/clocks.csv
build/smear-extract dual.mp4 pair 0,7,91 stack 384x384 3 build/preview
build/smear-extract dual.mp4 1 7 png 384x384 2 build/one
```

The arguments are `[--hwaccel none|auto|videotoolbox] INPUT N|pair all|I,J,... FORMAT native|WxH THREADS DIRECTORY`.
`N` is a video ordinal. `pair` selects ordinals 0 and 1. Create an empty
directory first. The example checks both output names before creating
a pair and refuses existing files. Its CSV on stdout reports
`index,track,pts,timescale,width,height,depth` for the **source** frames
after writing all selected tracks for that index. Only `auto` can retry
on the CPU and only before the first output callback. The caller never
runs an external decoder.
Discard partial output if an I/O or decoding error interrupts a run.

| Format | Files and layout |
| --- | --- |
| `yuv` | `track-K.yuv`, planar Y, U, V in display order. Use `native` for the original samples. |
| `crc32` | `track-K.crc32`, one unsigned decimal CRC32 per native YUV frame. |
| `rgb24`, `gray` | `track-K.rgb24` or `track-K.gray`, packed 8-bit samples. |
| `png` | `track-K-I.png`, one PNG per selected track and display index. |
| `stack` | `stack.rgba`, each pair is W by 2H, first lens above second, RGBA8 with opaque alpha. |
| `metal` | Bind both Metal planes and report the clocks without writing pixels. Requires `--hwaccel videotoolbox` and `native`. |

Here `K` is an absolute track index and `I` a display index. Size applies to
each lens separately. Native stacks need equal dimensions. Scaled planar
YUV needs even output dimensions. Native `yuv` and `crc32` use original
decoded samples. Converted outputs also require a stable `hvc1` or
`hev1` format accepted by the drop-in picture converter, with even
dimensions, square pixels, no rotation, 8-bit or limited-range 10-bit
samples and a supported colour matrix. The converter can reject custom
scaling lists, extra sample-entry boxes or SEI in the HEVC configuration.
There is no Dolby Vision processing, multiview layer decoding, calibration
or inferred left/right order.

### Verification

Use Blood 0.0.25 and separate FFmpeg and ffprobe binaries on PATH. The
synthetic check makes two distinct x265 streams around an AAC stream,
including open GOPs and B pictures. It compares decoded bytes and integer
timestamps, checks scaled pixel differences separately and exercises
intact fallback. Cases include unequal dimensions and key intervals,
different time bases, variable frame durations, negative composition
offsets and fragmented MP4. On repeated edits FFmpeg can lose references
when jumping back into an open GOP. That case uses the explicit edit clocks
and frames from a complete FFmpeg decode of the unedited source.
Native subprocesses receive only `PATH=/nonexistent` and
`SMEAR_SAY=1`. See also the [CLI subset](dropin.md#select-one-hevc-track).

```sh
blood test libs/hevc --release
blood test dropin --release
blood test libs/mp4
python3 -B dropin/tools/test_hevc_extract.py
# Optional local, zero-start, constant-rate 8-bit pair, including X5 INSV
python3 -B dropin/tools/check_hevc_pair.py --full "$CAMERA"
```

The local check compares sparse YUV bytes, first-frame RGB and gray,
384x384 PNG pixels and the order and alpha of stacked RGBA output.
With `--full` it compares the frame count, time base,
every display timestamp and each raw frame's CRC32 against an independent
FFmpeg decode. It reads the source in place and removes temporary outputs.

### CPU benchmark

Run from the repository root on Linux or macOS with the release binaries above.
Choose fresh directories on the same filesystem. The larger run writes
4,246,732,800 raw bytes per dense trial. Only one trial's output is kept
at a time. The generated input and `results.json` remain for inspection.

```sh
python3 -Bu dropin/tools/bench_hevc_extract.py --work build/bench-1024 --size 1024x1024 --seconds 12 --threads 3 --trials 6
python3 -Bu dropin/tools/bench_hevc_extract.py --work build/bench-3840 --size 3840x3840 --seconds 4 --threads 3 --trials 6
```

The generator uses FFmpeg's `testsrc2` at 24 fps and a mirrored, inverted
second stream with interleaved AAC. It encodes x265 ultrafast, 8-bit 4:2:0,
open GOP, four B pictures and a 24-frame key interval. Setup is timed
separately. Both programs decode on the CPU with three decoder threads per
track and write both native YUV streams to files. The example also writes
its CSV. Its coordinator and a second writer handle a pair. FFmpeg uses
one filter thread and one rawvideo thread per output, plus demux and
output workers. Total process thread counts can differ. Neither path
needs an intermediate remux.

Dense requests every frame. Sparse requests offsets 1 and 5 in the first,
middle and last whole seconds. Deep uses offsets 17 and 23 in the same
groups, including pictures just before the next open GOP. FFmpeg runs
each selection as one sequential `select` and as three serial input seeks
with relative selections and an input duration limit. The latter writes
one pair of files per group. Their hashes are checked in order without
concatenating files on disk. Each sparse result must also match bytes
picked directly from the dense reference.

Round zero warms each path. Timed rounds reverse the order on alternate
runs and rotate the starting position. End-to-end wall time includes process
launch, input setup, decoding, writes and exit. Seeks include all three
processes. Peak RSS is the maximum for any one process from `wait4`. File
sizes, allocated bytes, block I/O, CPU time, exact commands and SHA-256
hashes are recorded. The timed region excludes hashing, validating clocks
and deleting outputs. This measures warm-cache writes without an explicit
disk flush. It does not measure cold storage or camera throughput.

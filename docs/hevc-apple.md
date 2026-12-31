# Indexed HEVC decoding with VideoToolbox

Use the optional [`hevc.apple` package](../libs/hevc/apple/) for one or two
HEVC tracks in an MP4, MOV or compatible INSV file. The same
[display indices, timestamps and edit lists](hevc.md#indexed-extraction)
apply on the CPU and the Mac. Each selected track gets its own hardware
decoder. No intermediate movie or FFmpeg process is involved.

## Run on a Mac

Use Blood 0.0.25 and a macOS SDK with VideoToolbox, Core Video and Metal.
This build needs no compiled shaders. The examples use new output
directories and an input with at least 92 frames per track.

```sh
mkdir -p build
blood build dropin.extract.main --release -o build/smear-extract
out=$(mktemp -d build/pair.XXXXXXXX)
env -i PATH=/nonexistent SMEAR_SAY=1 build/smear-extract --hwaccel videotoolbox \
    dual.mp4 pair 0,7,91 yuv native 3 "$out" > "$out/clocks.csv"
build/smear-extract --hwaccel videotoolbox dual.mp4 1 7 png 384x384 3 "$out"
SMEAR_SAY=1 build/smear-extract --hwaccel videotoolbox dual.mp4 pair all metal native 3 "$out"
```

The leading option belongs to [`smear-extract`](hevc.md#runnable-caller).
The separate FFmpeg-compatible `smear` command still forwards FFmpeg's
`-hwaccel` intact.

- `none` is the default. It uses the portable Blood decoder.
- `videotoolbox` [requires a hardware decoder](https://developer.apple.com/documentation/videotoolbox/kvtvideodecoderspecification_requirehardwareacceleratedvideodecoder)
  and checks [what VideoToolbox used](https://developer.apple.com/documentation/videotoolbox/kvtdecompressionpropertykey_usinghardwareacceleratedvideodecoder)
  on every new session. `SMEAR_SAY=1` reports the first verified frame on
  each track, including sample range. Hardware refusal is an error.
- `auto` tries the hardware decoder. A refusal before the first callback
  permits a CPU retry for the entire request. After the first callback
  an error stops the run. Discard partial output. This rule also applies
  to a pair with just one unsupported track.

`metal` exercises both plane bindings and emits only the source clocks.
It requires explicit hardware mode and native size. For the other formats,
Smear downloads the requested pictures. Planar packing, scaling, colour
conversion, stacking and PNG encoding run on the CPU. The thread argument
controls CPU decoding. Values above one allow concurrent native planar
writes. On macOS they also let two workers convert a pair for
an explicit `WxH` output. Each worker uses its own full input and output
buffers, even when the size equals or exceeds the source dimensions.
The writer keeps the original track order. Use one worker to share a
single conversion buffer across the lenses. Native YUV and CRC32 output
only need 1 MiB of packing space per worker. VideoToolbox schedules
its own decoder work.

## Consume surfaces in Blood

Add `hevc.apple` with `allow_ffi: true`, plus `hevc` and `mp4`, as in the
[example package](../dropin/extract/package.blood). Provide
`hevc.apple.Native` at the program root. Borrow the same parsed movie and
read-only mapped bytes used by `hevc.extract`.

```blood
fn textures(movie: mp4.Movie, data: [u8], indices: [u64])
    needs { hevc.apple.Native } fails { hevc.Bad } {
    let tracks = [hevc.video_track(movie, 0)?, hevc.video_track(movie, 1)?]
    let cache = hevc.apple.TextureCache.new()?
    defer cache.close()
    hevc.apple.extract(movie, data, tracks, indices) { clocks, images =>
        for k in 0..clocks.len() {
            let y = cache.plane(images[k], 0)?
            defer y.close()
            let uv = cache.plane(images[k], 1)?
            defer uv.close()
            // Use both handles with clocks[k].index, .pts and .timescale.
            if y.metal() == 0 || uv.metal() == 0 {
                fail hevc.Bad { why: "missing texture" }
            }
        }
    }?
}
```

The callback borrows each `Frame`. Its `pixel_buffer()` is a borrowed
`CVPixelBufferRef` represented as a native integer handle. Call `retain()`
to keep a frame beyond the callback. Call `close()` on the retained frame
after use. The [retention example](../libs/hevc/apple/tools/retain.blood)
reads the first pair after closing both decoders and the input.

The cache uses the default Metal device. Binding a plane takes an
exclusive borrow of the cache. Use a separate cache per concurrent
producer. Core Video [automatically flushes unused entries](https://developer.apple.com/documentation/corevideo/cvmetaltexturecacheflush%28_%3A_%3A%29).
Call `cache.flush()` to release unused entries under memory pressure.
Each `Texture` keeps its pixel
buffer and Core Video texture alive. `metal()` borrows the underlying
`id<MTLTexture>`. For asynchronous GPU work, move both textures into a
bounded queue and close them **after the command buffer completes**.
The example closes the views immediately because it only checks the
handles. No plane lock or CPU copy is needed to bind the textures.

| Plane | 8-bit | 10-bit | Size |
| --- | --- | --- | --- |
| 0, Y | R8Unorm | R16Unorm | width × height |
| 1, CbCr | RG8Unorm | RG16Unorm | width/2 × height/2 |

10-bit samples occupy the high bits of the 16-bit words. Sample range
is given by `Frame.full_range`. The views preserve the coded values.
For CPU work, `frame.planar(mut bytes)` overwrites a reusable `Vec<u8>`
with tightly packed Y, Cb, Cr. Pass `true` as a second argument for
luma alone. The 10-bit planar output uses low bits, little endian.
`frame.chunks(mut scratch) { bytes => ... }?` streams the same samples in
Y, Cb, Cr order with up to 1 MiB of reusable `Vec<u8>` storage. The
surface stays locked for the entire call. Consume each slice before
returning. The [extractor](../dropin/extract/main.blood) shows how to
write a file or update CRC32 incrementally.

## Limits

- Require a single stable `hvc1` or `hev1` sample entry, one VPS, SPS and
  PPS in `hvcC`, one complete picture per packet, and an even 8-bit or
  10-bit 4:2:0 picture starting at the top left. Identical in-band
  parameter sets are accepted. Conflicting container and bitstream
  range flags, mismatched picture and sequence parameter sets, changing
  settings and unsupported profiles fail. An absent HEVC range flag
  implies video range. A contradictory full-range `nclx` flag fails.
- A hardware session must supply the exact sample format and dimensions
  in two IOSurface-backed planes. Devices and sandbox permissions vary.
  A damaged stream can also be concealed by the system decoder.
- Both lanes submit work before waiting. Each copies compressed samples
  for async ownership, normally six at a time. To reduce the number of
  large surfaces held during dense extraction, replace the example call
  with `hevc.apple.extract_batched(movie, map.view_of(), tracks, indices, 3)`
  and keep the same callback. The last argument sets the usual number
  of submissions per track between waits, from 1 through 6. A smaller
  batch can mean more waits. During a seek a lane with
  no pending output can extend its batch until it has issued 24 packets,
  submitted a requested picture or reached 8 MiB of compressed data.
  Each lane has 24 output slots. The decoder checks each picture's media
  PTS before delivery on the edited movie clock. A forward jump to an IDR
  picture reuses the drained session. Other jumps start fresh sessions.
  Preparing a request still walks both sample tables. File mappings,
  decoder reference pictures and surfaces held by the caller are
  additional to the output slots.

## Reproduce the checks

Run on a Mac with hardware access, FFmpeg with libx265 and ffprobe.
Build the extractor above. Native commands inside the tests have no
FFmpeg or ffprobe on their PATH.

```sh
blood build dropin --release -o build/smear
blood build hevc.apple.tools.main --release -o build/hevc-retain
blood test libs/hevc/apple --release
cc -std=c11 -O3 -Wall -Wextra -Werror libs/hevc/apple/tools/test_planes.c -o build/test-planes
build/test-planes
xcrun clang -std=gnu11 -O3 -Wall -Wextra -fobjc-arc libs/hevc/apple/tools/test_metal.m \
    -framework Foundation -framework VideoToolbox -framework CoreFoundation \
    -framework CoreVideo -framework CoreMedia -framework Metal -framework IOSurface -o build/test-metal
build/test-metal
python3 -Bu dropin/tools/test_hevc_extract.py --videotoolbox
# Optional local constant-rate, zero-start 8-bit camera pair
python3 -Bu dropin/tools/check_hevc_pair.py --videotoolbox --full "$CAMERA"
python3 -Bu dropin/tools/bench_hevc_extract.py --videotoolbox --work build/bench-apple \
    --size 3840x3840 --seconds 4 --threads 3 --trials 4
```

The [CPU benchmark protocol](hevc.md#cpu-benchmark) also applies to
hardware YUV runs. FFmpeg uses one input decoder thread per track for
hardware to reduce frame buffering. `--threads` sets the CPU decoder
thread count for both programs. FFmpeg must supply `videotoolbox_vld` frames to
`hwdownload` on both tracks. Its sparse selection precedes download.
`smear-metal` only binds textures and checks clocks, so report it
separately from file output. macOS process RSS from `wait4` excludes
some driver and system allocations. It cannot measure total GPU memory.

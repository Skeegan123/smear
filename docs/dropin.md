# FFmpeg-compatible CLI

The [smear CLI](../README.md#install) accepts FFmpeg arguments. It inspects
the requested operation, input streams, options and output container. If a
command needs FFmpeg, smear passes the full command to that executable.
It can still process supported inputs without FFmpeg installed.

## Check the route

```sh
SMEAR_SAY=1 smear -i film.mkv -c copy film.mp4
```

Look for `done by smear` or `ffmpeg does it` on standard error. The latter
includes a reason for the handoff. Diagnostics stay separate from media on
standard output. `-smear_say` also enables routing diagnostics.

| Setting | Effect |
| --- | --- |
| `SMEAR_USE=best` | Use the [default rules](../dropin/rules.blood). |
| `SMEAR_USE=ours` | Prefer native implementations, including optional encoders. Unsupported combinations can still go to FFmpeg. |
| `SMEAR_USE=ffmpeg` | Send the command to FFmpeg. |
| `SMEAR_FFMPEG=/path/to/ffmpeg` | Select a specific fallback executable. |
| `SMEAR_FFPROBE=/path/to/ffprobe` | Select the fallback for [smear-probe](ffprobe.md). |

The default policy prefers FFmpeg for some encodes, including MP3 and Opus.
Encoder names select compatible options. Different encoders can produce
different files and quality at the same settings.

## Select one HEVC track

For a local MP4 or MOV with several video tracks, give a single explicit
video ordinal for one rawvideo output or one PNG output (including a sequence).
The first two video streams are `0:v:0` and `0:v:1`. In a file ordered
HEVC, AAC, HEVC, those are absolute tracks 0 and 2. Other video codecs count
toward the ordinal. The selected track must itself be supported HEVC.

```sh
SMEAR_SAY=1 smear -v error -i dual.mp4 -map 0:v:0 -f rawvideo first.yuv
SMEAR_SAY=1 smear -v error -i dual.mov -map 0:v:1 -frames:v 1 -vf scale=384:384 second.png
SMEAR_SAY=1 smear -v error -ss 2 -i dual.mp4 -map 0:v:1 -frames:v 1 -pix_fmt rgb24 -f rawvideo second.rgb
```

Omit `-pix_fmt` to keep the native YUV samples, including their range and
depth. `rgb24`, `gray` and `rgba` use the existing picture converter.
For full-range `yuvj420p`, requesting `yuv420p` asks for a range conversion
and can route to FFmpeg. Scaled pixels can differ by rounding and filtering.

The normal single-video defaults still apply. On multi-video input, implicit
selection, `-map 0:v`, several maps, other stream specifiers and unsupported
filters still take the fallback route. Existing timing checks apply too,
including uneven frame times without a rate filter, later starts and ambiguous
input seeks around open groups of pictures. Use the [HEVC library and
example](hevc.md#indexed-extraction) for exact display indices, original
clocks, paired output or vertically stacked previews.

## HTTPS on Linux

The Linux archive includes `smear-tls`. For a source build, install the
OpenSSL 3 development headers and place both executables in the same directory.

```sh
mkdir -p build
blood build dropin --release -o build/smear
blood build dropin.tls.main --release -o build/smear-tls
```

If the helper is unavailable, FFmpeg handles HTTPS inputs.

## Use a different executable name

The archive installer supports `--link-ffmpeg` and `--link-ffprobe`. It
leaves existing commands in place. To isolate the change to one application,
see the [yt-dlp example](yt-dlp.md).

For more examples, see [everyday commands](everyday.md) or run
`smear --skill` to print the [agent skill](../.agents/skills/smear/SKILL.md).

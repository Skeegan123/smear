// NV12 / P010 to tightly packed planar 4:2:0. The input pitches describe
// bytes, not samples. The output has no plane padding. macOS is little-endian.
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <string.h>

static inline void bbvt_planes(uint8_t *restrict out, const uint8_t *y, size_t sy,
                               const uint8_t *uv, size_t sc, size_t w, size_t h, bool deep) {
    const size_t n = w * h;
    if (!deep) {
        if (sy == w) memcpy(out, y, n);
        else for (size_t j = 0; j < h; ++j) memcpy(out + j*w, y + j*sy, w);
        if (!uv) return;
        uint8_t *cb = out + n, *cr = cb + n/4;
        for (size_t j = 0; j < h/2; ++j) {
            const uint8_t *p = uv + j*sc;
            for (size_t i = 0; i < w/2; ++i) {
                cb[i] = p[2*i];
                cr[i] = p[2*i+1];
            }
            cb += w/2;
            cr += w/2;
        }
    } else {
        uint16_t *dst = (uint16_t *)out;
        for (size_t j = 0; j < h; ++j) {
            const uint16_t *p = (const uint16_t *)(y + j*sy);
            for (size_t i = 0; i < w; ++i) dst[j*w+i] = p[i] >> 6;
        }
        if (!uv) return;
        uint16_t *cb = dst + n, *cr = cb + n/4;
        for (size_t j = 0; j < h/2; ++j) {
            const uint16_t *p = (const uint16_t *)(uv + j*sc);
            for (size_t i = 0; i < w/2; ++i) {
                cb[i] = p[2*i] >> 6;
                cr[i] = p[2*i+1] >> 6;
            }
            cb += w/2;
            cr += w/2;
        }
    }
}

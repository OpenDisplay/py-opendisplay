/* Reads cases from stdin, one per line:
 *   scheme bits plane white width height split scan invert pack row part_width part_stride
 * Prints per line: "<layout_rc> <geometry_rc> <total_bytes> <hex of the walked plane or ->"
 * Uses Firmware_Unified's own od_color.c (frame layout check, geometry, walker). */
#include <stdio.h>
#include <string.h>
#include "od_color.h"

static uint8_t code_at(uint32_t x, uint32_t y, uint32_t plane, uint8_t bits)
{
  return (uint8_t)(((x * 7u + y * 13u + plane * 5u) ^ (x >> 2)) & ((1u << bits) - 1u));
}

typedef struct { uint8_t buf[65536]; uint32_t n; int overflow; } sink_t;
static sink_t sink;

static int sink_write(void *ctx, uint16_t y, uint8_t part, const uint8_t *p, uint16_t n)
{
  sink_t *s = (sink_t *)ctx;
  (void)y; (void)part;
  if (s->n + n > sizeof s->buf) { s->overflow = 1; return -1; }
  memcpy(s->buf + s->n, p, n);
  s->n += n;
  return 0;
}

int main(void)
{
  unsigned scheme, bits, plane, white, w, h, split, scan, inv, pack, row, pw, ps;
  while (scanf("%u %u %u %u %u %u %u %u %u %u %u %u %u", &scheme, &bits, &plane, &white, &w, &h,
               &split, &scan, &inv, &pack, &row, &pw, &ps) == 13) {
    struct DisplayConfig d;
    od_color_frame_layout_t L;
    od_color_geometry_t g;
    od_frame_walk_t wk;
    static uint8_t scratch[8192];
    static uint8_t rowbuf[4096];
    uint16_t y, x0, x1;
    int rc1, rc2, ok = 1;
    uint32_t x, i;

    memset(&d, 0, sizeof d);
    d.pixel_width = (uint16_t)w; d.pixel_height = (uint16_t)h; d.color_scheme = (uint8_t)scheme;
    d.frame_split = (uint8_t)split; d.frame_scan = (uint8_t)scan; d.plane_invert = (uint8_t)inv;
    d.pixel_pack = (uint8_t)pack; d.row_order = (uint8_t)row;
    d.part_width = (uint16_t)pw; d.part_stride = (uint16_t)ps;
    rc1 = od_color_frame_layout(&d, (uint8_t)scheme, &L);
    rc2 = od_color_display_geometry(&d, (uint8_t)scheme, &g);
    printf("%d %d %u ", rc1, rc2, rc2 == 0 ? (unsigned)g.total_bytes : 0u);
    if (rc1 != 0) { printf("-\n"); continue; }
    memset(&sink, 0, sizeof sink);
    if (!od_frame_walk_init(&wk, &L, (uint16_t)w, (uint16_t)h, (uint8_t)white,
                            ((inv >> plane) & 1u) != 0u, scratch, sizeof scratch)) {
      printf("INITFAIL\n");
      continue;
    }
    while (od_frame_walk_next(&wk, &y, &x0, &x1)) {
      memset(rowbuf, 0, sizeof rowbuf);
      for (x = 0; x < w; x++) {
        const uint8_t v = code_at(x, y, plane, (uint8_t)bits);
        const uint32_t bit = x * bits;
        rowbuf[bit / 8u] |= (uint8_t)(v << (8u - bits - (bit % 8u)));
      }
      ok = ok && od_frame_walk_emit(&wk, rowbuf, sink_write, &sink);
    }
    ok = ok && od_frame_walk_finish(&wk, sink_write, &sink);
    if (!ok || sink.overflow) { printf("WALKFAIL\n"); continue; }
    for (i = 0; i < sink.n; i++) printf("%02x", sink.buf[i]);
    printf("\n");
  }
  return 0;
}

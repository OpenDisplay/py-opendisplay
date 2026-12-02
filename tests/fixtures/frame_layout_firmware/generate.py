"""Generate vectors.json: frame layouts on odd panel widths, as Firmware_Unified lays them out.

The cases run through the firmware's own code: ``harness.c`` is compiled against
``shared/core/od_color.c`` of a Firmware_Unified checkout and reports, per case, whether
``od_color_frame_layout`` accepts the layout, the frame size ``od_color_display_geometry``
computes, and the bytes the frame walker emits. py-opendisplay must refuse what the firmware
refuses and pack the same bytes for what it accepts (tests/unit/test_frame_layout_firmware.py).

Usage (needs a C compiler)::

    python tests/fixtures/frame_layout_firmware/generate.py ~/path/to/Firmware_Unified [ref]

``ref`` defaults to ``upstream/main``; fetch first, since local branches go stale. The committed
vectors are from Firmware_Unified PR #156 (124265b), the firmware that meets the standard:
``git fetch upstream pull/156/head:pr156``, then pass ``pr156``.
"""

from __future__ import annotations

import io
import itertools
import json
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent

# scheme -> (bits per code, planes); the standard schemes of opendisplay_protocol.h § 11.6
SCHEMES = {0: (1, 1), 1: (1, 2), 2: (1, 2), 3: (2, 1), 4: (4, 1), 5: (1, 2), 6: (4, 1)}
WIDTHS = [1, 3, 6, 10, 13]
HEIGHTS = [2]
ROW_ORDER_HEIGHTS = [2, 3]  # an odd height matters only to FOLD and INTERLEAVE
# (label, frame_split, frame_scan, pixel_pack, row_order, part_width, part_stride); the part
# fields may name the panel width as "w" or "w/2+1".
LAYOUTS = [
    ("linear", 0, 0, 0, 0, 0, 0),
    ("mirror_x", 0, 2, 0, 0, 0, 0),
    ("mirror_y", 0, 4, 0, 0, 0, 0),
    ("lsb_first", 0, 8, 0, 0, 0, 0),
    ("mirror_xy_lsb", 0, 14, 0, 0, 0, 0),
    ("column_major", 0, 1, 0, 0, 0, 0),
    ("column_major_mirror_x", 0, 3, 0, 0, 0, 0),
    ("fold", 0, 0, 0, 1, 0, 0),
    ("interleave", 0, 0, 0, 2, 0, 0),
    ("nibble", 0, 0, 1, 0, 0, 0),
    ("nibble_fold", 0, 0, 1, 1, 0, 0),
    ("nibble_column_major", 0, 1, 1, 0, 0, 0),
    ("nibble_interleave", 0, 0, 1, 2, 0, 0),
    ("halves", 1, 0, 0, 0, 0, 0),
    ("halves_wide", 1, 0, 0, 0, "w/2+1", 0),
    ("halves_overlap", 1, 2, 0, 1, 8, 4),
    ("halves_stride_past_edge", 1, 0, 0, 0, 8, "w"),
]


def _part(value: int | str, width: int) -> int:
    return {"w": width, "w/2+1": width // 2 + 1}.get(value, value) if isinstance(value, str) else value


def cases() -> list[dict[str, int | str]]:
    """Every case, plane 1 of a two-plane scheme with that plane inverted."""
    out: list[dict[str, int | str]] = []
    for (scheme, (bits, planes)), width, layout in itertools.product(SCHEMES.items(), WIDTHS, LAYOUTS):
        label, split, scan, pack, row, part_width, part_stride = layout
        for height, plane in itertools.product(ROW_ORDER_HEIGHTS if row else HEIGHTS, range(planes)):
            out.append(
                {
                    "label": f"s{scheme}_{width}x{height}_{label}" + (f"_plane{plane}" if planes > 1 else ""),
                    "scheme": scheme,
                    "bits": bits,
                    "plane": plane,
                    "white": 1,
                    "width": width,
                    "height": height,
                    "frame_split": split,
                    "frame_scan": scan,
                    "plane_invert": 1 << plane if plane else 0,
                    "pixel_pack": pack,
                    "row_order": row,
                    "part_width": _part(part_width, width),
                    "part_stride": _part(part_stride, width),
                }
            )
    return out


_FIELDS = (
    "scheme bits plane white width height frame_split frame_scan plane_invert pixel_pack row_order "
    "part_width part_stride"
).split()


def main(checkout: Path, ref: str) -> None:
    commit = subprocess.run(
        ["git", "-C", str(checkout), "rev-parse", "--short", ref], capture_output=True, text=True, check=True
    ).stdout.strip()
    archive = subprocess.run(["git", "-C", str(checkout), "archive", ref, "shared"], capture_output=True, check=True)
    with tempfile.TemporaryDirectory() as tmp:
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
            tar.extractall(tmp, filter="data")
        binary = Path(tmp) / "harness"
        subprocess.run(
            [
                "cc", "-std=c99", "-O1", "-Wall", "-Werror",
                f"-I{tmp}/shared/core", f"-I{tmp}/shared/protocol",
                "-o", str(binary), str(HERE / "harness.c"), f"{tmp}/shared/core/od_color.c",
            ],
            check=True,
        )  # fmt: skip
        all_cases = cases()
        text = "".join(" ".join(str(c[f]) for f in _FIELDS) + "\n" for c in all_cases)
        lines = subprocess.run(
            [str(binary)], input=text, capture_output=True, text=True, check=True
        ).stdout.splitlines()
    for case, line in zip(all_cases, lines, strict=True):
        layout_rc, _geometry_rc, total, data = line.split(" ")
        if data in ("INITFAIL", "WALKFAIL"):
            raise SystemExit(f"{case['label']}: the firmware walker failed ({data})")
        accepted = layout_rc == "0"
        case["firmware"] = "accepts" if accepted else "refuses"
        if accepted:
            case["frame_bytes"] = int(total)  # every plane of the frame
            case["hex"] = data  # this plane
    comment = (
        f"GENERATED by generate.py from Firmware_Unified {commit} shared/core/od_color.c "
        "(od_color_frame_layout, od_color_display_geometry, the frame walker) -- do not edit. "
        "Raster: code(x, y, plane) = ((x*7 + y*13 + plane*5) ^ (x >> 2)) & (2**bits - 1). "
        "Each case is a row of the fields; frame_bytes and hex are null where the firmware refuses."
    )
    fields = ["label", *_FIELDS, "firmware", "frame_bytes", "hex"]
    rows = [[c.get(f) for f in fields] for c in all_cases]
    out = HERE / "vectors.json"
    out.write_text(
        "{\n"
        f'  "_comment": {json.dumps(comment)},\n'
        f'  "fields": {json.dumps(fields)},\n'
        '  "cases": [\n' + ",\n".join("    " + json.dumps(r, separators=(",", ":")) for r in rows) + "\n  ]\n}\n"
    )
    accepted = sum(c["firmware"] == "accepts" for c in all_cases)
    print(f"{out}: {len(all_cases)} cases, {accepted} accepted by the firmware ({commit})")


if __name__ == "__main__":
    main(Path(sys.argv[1]).expanduser(), sys.argv[2] if len(sys.argv) > 2 else "upstream/main")

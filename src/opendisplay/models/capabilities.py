"""Device capabilities model."""

from __future__ import annotations

from dataclasses import dataclass

from .enums import ColorScheme
from .frame_layout import IDENTITY, FrameLayout


@dataclass
class DeviceCapabilities:
    """Minimal device information needed for image upload."""

    width: int
    height: int
    color_scheme: ColorScheme
    rotation: int = 0
    # BWRY palette-index -> panel code, from display 0's 0xB1 code_map; None = identity.
    # Firmware 3.0 stores code_map and does not apply it, so the host sends panel codes.
    bwry_codes: tuple[int, int, int, int] | None = None
    # GRAY4 level (0 black .. 3 white) -> panel code, from the same code_map when the 0xB1 sets
    # panel_flags bit 2 (GRAY4_MAP); None = the built-in per-panel table.
    gray4_codes: tuple[int, int, int, int] | None = None
    # Display 0's frame layout (0x20, protocol structs 2.5); the default packs row-major.
    frame_layout: FrameLayout = IDENTITY

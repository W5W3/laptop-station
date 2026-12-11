"""The laptop's boot menu file (tftproot/pxelinux.cfg/default), shared by setup.py and the app.

There is no menu: the laptop boots straight into the station. The only choice is the screen mode (see SCREEN_MODES), which the app
writes before each boot (a VESA graphics mode is needed to play DVDs on the laptop's own screen).
"""
from pathlib import Path

import re

# Standard VESA mode numbers the kernel understands as vga=... (16-bit colour). A laptop's BIOS offers only the ones
# its chip and panel support, and panels with other sizes (1280x800, 1400x1050, 1440x900...) use numbers the
# BIOS maker chose. "Choose on laptop" (vga=ask) makes the kernel list every mode the BIOS really has, on the
# laptop's screen; the app then remembers the picked one as e.g. "1400x1050 (0x345)" for the following starts.
ASK = "Choose on laptop"
SCREEN_MODES = {"Off": None, "640x480": "0x311", "800x600": "0x314", "1024x768": "0x317",
                "1280x1024": "0x31A", "1600x1200": "0x31E", ASK: "ask"}
DEFAULT_SCREEN = "1024x768"
_LEARNED = re.compile(r"^\d{3,4}x\d{3,4}(x\d{1,2})? \((0x[0-9A-Fa-f]{3})\)$")


def learned_name(width: int, height: int, bpp: int, vid_mode: int) -> str:
    """The setting name for a mode picked on the laptop: '1400x1050 (0x345)'."""
    return f"{width}x{height}{'' if bpp == 16 else f'x{bpp}'} (0x{vid_mode:03X})"


def vga_option(screen: str):
    """The vga= value for a screen setting, or None for the text screen (also for anything unrecognised)."""
    if screen in SCREEN_MODES:
        return SCREEN_MODES[screen]
    m = _LEARNED.match(screen or "")
    if m and 0x200 <= int(m.group(2), 16) <= 0x7FF:     # the kernel's range for VESA BIOS modes
        return m.group(2)
    return None

# quiet      fewer boot messages
# base       don't look for saved Tiny Core packages on local disks
# norestore  don't look for a saved home folder on local disks
# noswap     never use a swap partition on the laptop's disk (it may belong to another OS)
APPEND = "quiet base norestore noswap"


def pxe_config(screen: str = DEFAULT_SCREEN) -> str:
    vga = vga_option(screen)
    append = APPEND + (f" vga={vga}" if vga else "")
    return ("# Laptop Station: written by setup.py and by the app before each boot. No menu, no timeout.\n"
            "DEFAULT station\n"
            "PROMPT 0\n"
            "TIMEOUT 0\n"
            "LABEL station\n"
            "  KERNEL tc/vmlinuz\n"
            "  INITRD tc/core-lite.gz,tc/station.gz\n"
            f"  APPEND {append}\n")


def write_pxe_config(tftproot: Path, screen: str = DEFAULT_SCREEN) -> bool:
    """Write the file if it changed. Returns True when it was (re)written."""
    p = Path(tftproot) / "pxelinux.cfg" / "default"
    text = pxe_config(screen)
    if p.exists() and p.read_text(encoding="ascii", errors="replace") == text:
        return False
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="ascii", newline="\n")
    return True

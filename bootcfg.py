"""The laptop's boot menu file (tftproot/pxelinux.cfg/default), shared by setup.py and the app.

There is no menu: the laptop boots straight into the station. The only choice is the screen mode, which the app
writes before each boot (a VESA graphics mode is needed to play DVDs on the laptop's own screen).
"""
from pathlib import Path

# VESA mode numbers the kernel understands as vga=... (16-bit colour; supported by nearly every 2000s video BIOS)
SCREEN_MODES = {"Off": None, "640x480": "0x311", "800x600": "0x314", "1024x768": "0x317"}
DEFAULT_SCREEN = "1024x768"

# quiet      fewer boot messages
# base       don't look for saved Tiny Core packages on local disks
# norestore  don't look for a saved home folder on local disks
# noswap     never use a swap partition on the laptop's disk (it may belong to another OS)
APPEND = "quiet base norestore noswap"


def pxe_config(screen: str = DEFAULT_SCREEN) -> str:
    vga = SCREEN_MODES.get(screen)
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

"""Disc and floppy image helpers for Laptop Station (PC side, no laptop needed).

- build_iso(): ISO 9660 level 1 (8.3 names, read by every CD player/OS) + Joliet (long names for Windows).
- Image sources (ISO, or BIN/CUE with one MODE1 data track) streamed as 2048-byte sectors.
- fat12_image(): a blank, formatted 1.44 MB / 720 KB DOS floppy.
"""
import hashlib, os, re, struct, random, sys
from pathlib import Path

_VENDOR = Path(__file__).resolve().parent / "vendor"          # bundled pycdlib (pip install --target vendor pycdlib)
if _VENDOR.is_dir() and str(_VENDOR) not in sys.path:
    sys.path.insert(0, str(_VENDOR))

SECTOR = 2048
CD80_SECTORS = 359847           # 80-minute CD-R, about 702 MB
CD74_SECTORS = 333000           # 74-minute CD-R, about 650 MB
MAX_DEPTH = 7                   # ISO 9660 directory depth limit

try:
    import pycdlib
except ImportError:              # the app shows how to install it
    pycdlib = None


def mb(nbytes):
    return nbytes / 2**20


def sectors_for(nbytes):
    return -(-nbytes // SECTOR)


# ------------------------------------------------------------------------------------------- ISO building
def _dchars(s, n):
    s = re.sub(r"[^A-Z0-9_]", "_", s.upper())
    s = re.sub(r"_+", "_", s).strip("_")
    return s[:n]


def joliet_name(name, limit=64):
    name = re.sub(r'[*/:;?\\\x00-\x1f]', "_", name)
    name = "".join(c if ord(c) <= 0xFFFF else "_" for c in name).strip() or "_"
    if len(name) > limit:
        stem, ext = os.path.splitext(name)
        ext = ext[:10]
        name = stem[:limit - len(ext)].rstrip() + ext
    return name


class _Dir:
    def __init__(self, iso, jol):
        self.iso, self.jol = iso, jol          # paths on the disc ("" = root)
        self.short, self.long = set(), set()   # names used inside it (upper-cased)
        self.kids = {}                         # display name -> _Dir

    def unique_long(self, name):
        name = joliet_name(name)
        cand, k = name, 2
        while cand.upper() in self.long:
            stem, ext = os.path.splitext(name)
            cand = joliet_name(f"{stem} ({k}){ext}")
            k += 1
        self.long.add(cand.upper())
        return cand

    def unique_short(self, base, ext, dirname=False):
        base = base or ("DIR" if dirname else "FILE")
        cand, k = base, 1
        key = lambda b: b + ("" if dirname else "." + ext)
        while key(cand) in self.short:
            suf = f"~{k}"
            cand = base[:8 - len(suf)] + suf
            k += 1
        self.short.add(key(cand))
        return cand


def plan_iso(entries):
    """entries: [(tuple_of_path_parts_on_disc, local_file_path)].
    Returns (dirs, files): dirs = [(iso_path, joliet_path)], files = [(iso_path, joliet_path, local, size)]."""
    root = _Dir("", "")
    dirs, files = [], []
    for parts, local in entries:
        if len(parts) - 1 > MAX_DEPTH:
            raise ValueError(f"Folders on a CD can only be {MAX_DEPTH} levels deep:\n" + "/".join(parts))
        d = root
        for name in parts[:-1]:
            if name not in d.kids:
                long = d.unique_long(name)
                short = d.unique_short(_dchars(name, 8), "", dirname=True)
                kid = _Dir(f"{d.iso}/{short}", f"{d.jol}/{long}")
                d.kids[name] = kid
                dirs.append((kid.iso, kid.jol))
            d = d.kids[name]
        stem, ext = os.path.splitext(parts[-1])
        e = _dchars(ext[1:], 3)
        short = d.unique_short(_dchars(stem, 8), e)
        long = d.unique_long(parts[-1])
        size = os.path.getsize(local)
        files.append((f"{d.iso}/{short}.{e};1", f"{d.jol}/{long}", str(local), size))
    return dirs, files


def estimate_sectors(entries):
    """Close upper estimate of the ISO size, for the capacity bar."""
    n, dirs = 0, set()
    for parts, local in entries:
        n += sectors_for(os.path.getsize(local))
        for k in range(1, len(parts)):
            dirs.add(parts[:k])
    return n + 2 * len(dirs) + len(entries) // 20 + 40


def volume_label(label):
    """ISO 9660 allows 32 characters (A-Z 0-9 _), Joliet (what Windows shows) only 16; one label serves both."""
    return _dchars(label, 16).strip("_") or "CDROM"


def build_iso(entries, out_path, label, progress=None):
    """Write an ISO image. progress(done_bytes, total_bytes) is called while writing."""
    if pycdlib is None:
        raise RuntimeError("The pycdlib library is missing. Install it with:  pip install --user pycdlib")
    dirs, files = plan_iso(entries)
    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=1, joliet=3, vol_ident=volume_label(label),
            app_ident_str="LAPTOP STATION", sys_ident="WIN32")
    try:
        for ip, jp in dirs:
            iso.add_directory(ip, joliet_path=jp)
        for ip, jp, local, _ in files:
            iso.add_file(local, iso_path=ip, joliet_path=jp)
        cb = (lambda done, total, _o: progress(done, total)) if progress else None
        iso.write(str(out_path), progress_cb=cb)
    finally:
        iso.close()
    return os.path.getsize(out_path)


# ------------------------------------------------------------------------------------------- image sources
class ImageSource:
    """A disc image to burn: .iso (plain 2048-byte sectors) or .bin/.cue with one MODE1/2352 data track."""

    def __init__(self, path):
        self.path = Path(path)
        self.kind, self.data_file, self.raw, self.offset = "ISO", self.path, SECTOR, 0
        self.notes = []
        ext = self.path.suffix.lower()
        if ext == ".cue":
            self._from_cue()
        elif ext == ".bin":
            cue = self.path.with_suffix(".cue")
            if cue.exists():
                self.path = cue
                self._from_cue()
            else:
                self._guess_bin()
        size = self.data_file.stat().st_size
        self.sectors = -(-size // self.raw)
        self.label, self.is_iso9660, self.bootable = self._inspect()

    def _from_cue(self):
        text = self.path.read_text(errors="replace")
        files = re.findall(r'^\s*FILE\s+"?(.+?)"?\s+(\w+)\s*$', text, re.M | re.I)
        tracks = re.findall(r"^\s*TRACK\s+(\d+)\s+(\S+)", text, re.M | re.I)
        if len(files) != 1 or not tracks:
            raise ValueError("This .cue sheet has several files or no tracks. Only single-file images can be burned.")
        self.data_file = self.path.parent / files[0][0]
        if not self.data_file.exists():
            raise ValueError(f"The .cue sheet points to {files[0][0]}, which is not next to it.")
        mode = tracks[0][1].upper()
        self.kind = "BIN/CUE"
        if mode == "MODE1/2048":
            self.raw = SECTOR
        elif mode == "MODE1/2352":
            self.raw, self.offset = 2352, 16
        else:
            raise ValueError(f"Track 1 is {mode}. Only MODE1 data images can be burned here\n"
                             "(MODE2 images are mostly PlayStation discs, which need a raw burner).")
        if len(tracks) > 1:
            self.notes.append(f"This image also has {len(tracks) - 1} audio track(s) (game music). "
                              "Only the data track will be burned, so the game may run without music.")

    def _guess_bin(self):
        with open(self.data_file, "rb") as fh:
            head = fh.read(16)
        if head[:12] == b"\x00" + b"\xff" * 10 + b"\x00":       # raw CD sync pattern
            self.kind, self.raw, self.offset = "BIN", 2352, 16
            if len(head) > 15 and head[15] == 2:
                raise ValueError("This .bin is a MODE2 image (usually PlayStation); it can't be burned here.")

    def read_sector_at(self, fh, n):
        fh.seek(n * self.raw + self.offset)
        return fh.read(SECTOR)

    def _inspect(self):
        try:
            with open(self.data_file, "rb") as fh:
                pvd = self.read_sector_at(fh, 16)
                brvd = self.read_sector_at(fh, 17)
        except OSError:
            return "", False, False
        ok = pvd[1:6] == b"CD001"
        label = pvd[40:72].decode("ascii", "replace").strip() if ok else ""
        boot = brvd[1:6] == b"CD001" and b"EL TORITO" in brvd[7:39]
        return label, ok, boot

    @property
    def nbytes(self):
        return self.sectors * SECTOR

    def chunks(self, size=256 * 1024):
        """Yields exactly self.sectors * 2048 bytes."""
        with open(self.data_file, "rb") as fh:
            if self.raw == SECTOR:
                left = self.nbytes
                while left > 0:
                    want = min(size, left)
                    b = fh.read(want)
                    if len(b) < want:                       # last partial sector: pad with zeros
                        b += b"\0" * (want - len(b))
                    left -= want
                    yield b
            else:
                per = max(1, size // SECTOR)
                for start in range(0, self.sectors, per):
                    raw = fh.read(per * self.raw)
                    out = bytearray()
                    for k in range(min(per, self.sectors - start)):
                        s = raw[k * self.raw + self.offset: k * self.raw + self.offset + SECTOR]
                        out += s + b"\0" * (SECTOR - len(s))
                    yield bytes(out)


def md5_of(chunks):
    h = hashlib.md5()
    for c in chunks:
        h.update(c)
    return h.hexdigest()


# ------------------------------------------------------------------------------------------- floppies
FLOPPY = {   # size_kb: (total sectors, sectors/track, sectors/cluster, root entries, media byte, sectors/FAT)
    1440: (2880, 18, 1, 224, 0xF0, 9),
    720: (1440, 9, 2, 112, 0xF9, 3),
}

_BOOT_MSG = b"\r\nNot a boot disk. Remove it and press any key.\r\n\0"
# x86: print the message at 0x7C59 with INT 10h, wait for a key (INT 16h), reboot (INT 19h)
_BOOT_CODE = bytes.fromhex("31C08ED8BE597C" "AC08C07409B40EBB0700CD10EBF2" "31C0CD16CD19")


def fat_label(label):
    label = re.sub(r'[^A-Z0-9 !#$%&\'()\-@^_`{}~]', "_", (label or "").upper())[:11]
    return label.strip() and label.ljust(11)


def fat12_image(size_kb=1440, label=""):
    """A freshly formatted, empty DOS floppy image (bytes)."""
    total, spt, spc, rootent, media, spf = FLOPPY[size_kb]
    img = bytearray(total * 512)
    lab = fat_label(label)
    bs = bytearray(512)
    bs[0:3] = b"\xEB\x3C\x90"
    bs[3:11] = b"MSDOS5.0"
    struct.pack_into("<HBHBHHBHHHII", bs, 11, 512, spc, 1, 2, rootent, total, media, spf, spt, 2, 0, 0)
    struct.pack_into("<BBBI", bs, 36, 0, 0, 0x29, random.getrandbits(32))
    bs[43:54] = (lab or "NO NAME    ").encode()
    bs[54:62] = b"FAT12   "
    bs[62:62 + len(_BOOT_CODE)] = _BOOT_CODE
    msg_at = 62 + len(_BOOT_CODE)
    assert msg_at == 0x59
    bs[msg_at:msg_at + len(_BOOT_MSG)] = _BOOT_MSG
    bs[510:512] = b"\x55\xAA"
    img[0:512] = bs
    for f in range(2):
        at = (1 + f * spf) * 512
        img[at:at + 3] = bytes([media, 0xFF, 0xFF])
    if lab:
        at = (1 + 2 * spf) * 512
        img[at:at + 11] = lab.encode()
        img[at + 11] = 0x08                     # volume label attribute
    return bytes(img)


def fat12_system_sectors(size_kb=1440):
    """Sectors a quick format rewrites: boot sector + both FATs + root directory."""
    total, spt, spc, rootent, media, spf = FLOPPY[size_kb]
    return 1 + 2 * spf + rootent * 32 // 512


def fat_safe_name(name):
    """A name the laptop's FAT driver will store correctly (Latin-1, no reserved characters)."""
    name = "".join(c if ord(c) < 256 else "_" for c in name)
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip().rstrip(". ")
    if len(name) > 100:                         # tar (USTAR) name limit
        stem, ext = os.path.splitext(name)
        name = stem[:100 - len(ext[:10])] + ext[:10]
    return name or "file"

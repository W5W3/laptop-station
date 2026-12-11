"""Laptop Station setup: download, verify and build everything the laptop boots from.  Python 3.8+, standard library.

    python tools/setup.py            (Windows: py tools\\setup.py)
    python tools/setup.py --no-dvd   (skip the DVD player and sound drivers, ~22 MB less to download)
    python tools/setup.py --full-core (keep every kernel driver; use it if the laptop's network card isn't found)

What it makes (all of it is ignored by git; run it again any time, downloads are cached in cache/):
  keys/        SSH keys made on this computer: the app's login key and the laptop's host key
  tftproot/    what the PXE server hands out
    pxelinux.0, ldlinux.c32         network boot loader (syslinux 6.03)
    pxelinux.cfg/default            boots straight into the station, no menu
    tc/vmlinuz                      Tiny Core Linux kernel (32-bit)
    tc/core-lite.gz                 Tiny Core's base system minus drivers and libraries the station never uses
    tc/station.gz                   the station's laptop scripts + keys (a few KB)
    <NN>.x/x86/tcz/                 the only Tiny Core packages the laptop may load, each on first use
    play/ffmpeg.gz                  a self-contained 32-bit FFmpeg, fetched by the laptop only while a DVD plays
"""
import argparse, gzip, hashlib, io, os, re, shutil, struct, subprocess, sys, tarfile, time, urllib.request, zipfile
import base64
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import bootcfg  # noqa: E402

CACHE = ROOT / "cache"
TFTP = ROOT / "tftproot"
KEYS = ROOT / "keys"
LAPTOP = ROOT / "laptop"
LAPTOP_IP = "192.168.50.2"

TC_SERIES = "17.x"                                   # Tiny Core release series (32-bit x86 build)
TC_BASE = f"http://tinycorelinux.net/{TC_SERIES}/x86"
SYSLINUX_URL = "https://cdn.kernel.org/pub/linux/utils/boot/syslinux/syslinux-6.03.zip"
SYSLINUX_SHA256 = "16e61397b9c2d7e347bb09fd92af2bd635ee9063a8676a68dadbf5fc3aa088d9"
FFMPEG_URL = "https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-i686-static.tar.xz"

# The packages the laptop may load, and why. Each one is self-contained (checked: every library its programs
# need is already in Tiny Core's base system), so the mirror gets no dependency lists except for the sound drivers.
PACKAGES = {
    "dropbear.tcz":   "SSH server, loaded at boot (~150 KB); the app talks to the laptop through it",
    "cdparanoia.tcz": "audio CD ripping, loaded the first time you read or rip a music CD",
    "cdrtools.tcz":   "cdrecord for burning/erasing CDs, loaded the first time you burn or check a blank disc",
}
DVD_PACKAGES = {
    "alsa-modules-{kver}.tcz":   "sound card drivers, loaded the first time a DVD plays",
    "input-joystick-{kver}.tcz": "gameport driver a few old sound cards need (dependency of the sound drivers)",
}
DEPS = {"alsa-modules-{kver}.tcz": ["input-joystick-{kver}.tcz"]}

# ---- kernel drivers dropped from Tiny Core's core.gz (paths under lib/modules/<kver>/kernel/)
# Kept: every 10/100/1000 network card a 1995-2015 PC or laptop is likely to have, USB network adapters,
# disk/CD/floppy/USB drivers, and the file systems the station uses (vfat, iso9660, squashfs).
KEEP_NIC_VENDORS = {"3com", "8390", "adaptec", "agere", "alteon", "amd", "atheros", "broadcom", "dec", "dlink",
                    "dnet.ko.gz", "fealnx.ko.gz", "fujitsu", "intel", "jme.ko.gz", "marvell", "micrel", "myricom",
                    "natsemi", "nvidia", "packetengines", "rdc", "realtek", "sis", "smsc", "sun", "via", "xircom",
                    "silan", "toshiba"}
DROP_INTEL = ("ice", "i40e", "iavf", "ixgbe", "ixgbevf", "igc", "idpf", "fm10k", "igbvf", "libeth", "libie")
DROP_BROADCOM = ("bnx2x", "bnxt", "bcmsysport", "genet", "asp2")
DROP_PREFIXES = (
    "drivers/net/hyperv", "drivers/net/vmxnet3", "drivers/net/wireguard", "drivers/net/bonding", "drivers/net/team",
    "drivers/net/dsa", "drivers/net/wwan", "drivers/net/ipvlan", "drivers/net/netdevsim", "drivers/net/can",
    "drivers/net/xen-netback", "drivers/net/macsec", "drivers/net/vxlan", "drivers/net/geneve",
    "drivers/platform/chrome", "drivers/platform/surface", "drivers/platform/mellanox", "drivers/thunderbolt",
    "drivers/ufs", "drivers/hv", "drivers/bus/mhi", "drivers/misc/mei", "drivers/misc/vmw_vmci",
    "drivers/crypto/intel", "drivers/infiniband", "drivers/net/ethernet/mellanox",
    "net/vmw_vsock", "net/dsa", "net/sunrpc", "net/9p", "net/ceph",
    "fs/smb", "fs/f2fs", "fs/ntfs3", "fs/exfat", "fs/nfs", "fs/nfsd", "fs/lockd", "fs/netfs", "fs/ceph", "fs/9p",
    "fs/overlayfs", "fs/gfs2", "fs/ocfs2", "fs/nilfs2", "fs/xfs", "fs/btrfs", "fs/jfs",
)


def say(msg):
    print(msg, flush=True)


# ------------------------------------------------------------------------------------------------ downloads
def fetch(url, dest: Path, quiet=False):
    """Download url to dest (cached). Returns dest."""
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    if not quiet:
        say(f"  downloading {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "laptop-station-setup"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as r, open(part, "wb") as fh:
                shutil.copyfileobj(r, fh, 1 << 20)
            break
        except OSError as e:
            if attempt == 2:
                part.unlink(missing_ok=True)
                raise SystemExit(f"Download failed: {url}\n  {e}")
            time.sleep(3)
    os.replace(part, dest)
    return dest


def digest(path: Path, algo):
    h = hashlib.new(algo)
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch_md5(url, dest: Path):
    """Download url + its published .md5.txt and check them against each other."""
    md5file = fetch(url + ".md5.txt", dest.with_name(dest.name + ".md5.txt"), quiet=True)
    want = md5file.read_text().split()[0].lower()
    fetch(url, dest)
    got = digest(dest, "md5")
    if got != want:
        dest.unlink()
        md5file.unlink()
        raise SystemExit(f"Checksum mismatch for {dest.name} (expected {want}, got {got}); run setup again.")
    return dest


# ------------------------------------------------------------------------------------------------ cpio (newc)
def cpio_read(data: bytes):
    """-> list of [name, header-fields(13 ints), body]."""
    out, i = [], 0
    while i < len(data):
        if data[i:i + 6] not in (b"070701", b"070702"):
            raise SystemExit("core.gz: unexpected archive format")
        f = [int(data[i + 6 + 8 * k:i + 14 + 8 * k], 16) for k in range(13)]
        ns, fs = f[11], f[6]
        name = data[i + 110:i + 110 + ns - 1].decode("utf-8", "surrogateescape")
        i += 110 + ns
        i += -i % 4
        body = data[i:i + fs]
        i += fs
        i += -i % 4
        if name == "TRAILER!!!":
            break
        out.append([name, f, body])
    return out


def cpio_write(entries) -> bytes:
    buf = io.BytesIO()
    for name, f, body in entries + [["TRAILER!!!", [0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0], b""]]:
        nb = name.encode("utf-8", "surrogateescape") + b"\0"
        f = list(f)
        f[6], f[11] = len(body), len(nb)
        buf.write(b"070701" + "".join(f"{v:08X}" for v in f).encode() + nb)
        buf.write(b"\0" * (-(110 + len(nb)) % 4))
        buf.write(body)
        buf.write(b"\0" * (-len(body) % 4))
    return buf.getvalue()


def elf_needed(d: bytes):
    if d[:4] != b"\x7fELF" or d[4] != 1:
        return []
    shoff = struct.unpack_from("<I", d, 0x20)[0]
    es, n = struct.unpack_from("<HH", d, 0x2E)
    if not shoff:
        return []
    secs = [struct.unpack_from("<IIIIIIIIII", d, shoff + k * es) for k in range(n)]
    out = []
    for s in secs:
        if s[1] != 6:                         # SHT_DYNAMIC
            continue
        st = secs[s[6]]
        for off in range(s[4], s[4] + s[5], 8):
            tag, val = struct.unpack_from("<iI", d, off)
            if tag == 0:
                break
            if tag == 1:                      # DT_NEEDED
                a = st[4] + val
                out.append(d[a:d.index(b"\0", a)].decode())
    return out


def slim_core(src: Path, dest: Path):
    """core.gz minus unneeded kernel drivers and unused libraries. Returns (kver, before, after) uncompressed bytes."""
    entries = cpio_read(gzip.decompress(src.read_bytes()))
    names = {e[0]: e for e in entries}
    kver = next(n.split("/")[2] for n in names if n.startswith("lib/modules/") and n.count("/") >= 3)
    mroot = f"lib/modules/{kver}/"
    before = sum(len(e[2]) for e in entries)

    def dropped(rel):                         # rel = path under lib/modules/<kver>/
        if not rel.startswith("kernel/"):
            return False
        p = rel[len("kernel/"):]
        if p.startswith("drivers/net/ethernet/"):
            parts = p.split("/")
            if parts[3] not in KEEP_NIC_VENDORS:
                return True
            if parts[3] == "intel" and len(parts) > 5 and parts[4] in DROP_INTEL:
                return True
            if parts[3] == "broadcom" and len(parts) > 5 and parts[4] in DROP_BROADCOM:
                return True
            return False
        return p.startswith(DROP_PREFIXES)

    # module dependencies: never drop something a kept module needs
    dep_text = names[mroot + "modules.dep"][2].decode()
    deps = {}
    for line in dep_text.splitlines():
        if ":" in line:
            m, _, rest = line.partition(":")
            deps[m.strip()] = rest.split()
    mods = {n[len(mroot):] for n in names if n.startswith(mroot) and n.endswith((".ko", ".ko.gz", ".ko.xz"))}
    drop = {m for m in mods if dropped(m)}
    changed = True
    while changed:
        changed = False
        for m in mods - drop:
            for d in deps.get(m, []):
                if d in drop:
                    drop.discard(d)
                    changed = True

    def modname(rel):
        b = rel.rsplit("/", 1)[-1]
        return re.sub(r"\.ko(\.gz|\.xz)?$", "", b).replace("-", "_")
    dropnames = {modname(m) for m in drop}

    # libraries no program in the base system (or any package the station loads) links against
    needed = set()
    for n, f, body in entries:
        if f[1] & 0o170000 == 0o100000 and body[:4] == b"\x7fELF":
            needed.update(elf_needed(body))
    droplibs = set()
    for n, f, body in entries:
        base = n.rsplit("/", 1)[-1]
        if base.startswith("libstdc++.so") and "libstdc++.so.6" not in needed:
            droplibs.add(n)

    out = []
    for e in entries:
        n = e[0]
        if n in droplibs or (n.startswith(mroot) and n[len(mroot):] in drop):
            continue
        if n == mroot + "modules.dep":
            e = [n, e[1], "".join(l + "\n" for l in dep_text.splitlines()
                                  if l.partition(":")[0].strip() not in drop).encode()]
        elif n == mroot + "modules.order":
            e = [n, e[1], "".join(l + "\n" for l in e[2].decode().splitlines() if l.strip() not in drop).encode()]
        elif n == mroot + "modules.alias":
            keep = [l for l in e[2].decode().splitlines() if not (l.startswith("alias ") and l.split()[-1] in dropnames)]
            e = [n, e[1], "".join(l + "\n" for l in keep).encode()]
        out.append(e)
    after = sum(len(e[2]) for e in out)
    dest.write_bytes(gzip.compress(cpio_write(out), 9))
    return kver, before, after, len(drop), sorted(droplibs)


# ------------------------------------------------------------------------------------------------ keys
def keygen(path: Path, comment: str):
    if path.exists():
        return
    exe = shutil.which("ssh-keygen")
    if not exe and os.name == "nt":
        cand = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/OpenSSH/ssh-keygen.exe"
        exe = str(cand) if cand.exists() else None
    if not exe:
        raise SystemExit("ssh-keygen was not found. Windows: Settings > System > Optional features > OpenSSH Client. "
                         "Linux: install openssh-clients.")
    subprocess.run([exe, "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", str(path)], check=True)


def lock_down(path: Path):
    """OpenSSH refuses private keys other accounts can read."""
    if os.name != "nt":
        os.chmod(path, 0o600)
        return
    user = os.environ.get("USERNAME", "")
    subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"], check=True,
                   stdout=subprocess.DEVNULL)


def _ssh_string(buf, i):
    n = struct.unpack_from(">I", buf, i)[0]
    return buf[i + 4:i + 4 + n], i + 4 + n


def dropbear_key(openssh_private: bytes) -> bytes:
    """Unencrypted OpenSSH ed25519 private key -> Dropbear's key file format (same key)."""
    b64 = b"".join(l for l in openssh_private.splitlines() if l and not l.startswith(b"-----"))
    blob = base64.b64decode(b64)
    magic = b"openssh-key-v1\0"
    if not blob.startswith(magic):
        raise ValueError("not an OpenSSH private key")
    i = len(magic)
    cipher, i = _ssh_string(blob, i)
    _kdf, i = _ssh_string(blob, i)
    _kdfopt, i = _ssh_string(blob, i)
    if cipher != b"none":
        raise ValueError("the host key must not have a passphrase")
    nkeys = struct.unpack_from(">I", blob, i)[0]
    i += 4
    for _ in range(nkeys):
        _pub, i = _ssh_string(blob, i)
    priv, _ = _ssh_string(blob, i)
    j = 8                                                  # two check integers
    ktype, j = _ssh_string(priv, j)
    pub, j = _ssh_string(priv, j)
    sec, j = _ssh_string(priv, j)                          # 32-byte seed + 32-byte public key
    if ktype != b"ssh-ed25519" or len(sec) != 64 or sec[32:] != pub:
        raise ValueError("unexpected key layout")
    t = b"ssh-ed25519"
    return struct.pack(">I", len(t)) + t + struct.pack(">I", 64) + sec


def make_keys():
    KEYS.mkdir(exist_ok=True)
    client, host = KEYS / "client_ed25519", KEYS / "laptop_host_ed25519"
    keygen(client, "laptop-station-pc")
    keygen(host, "laptop-station-host")
    lock_down(client)
    host_pub = host.with_suffix(".pub").read_text().split()
    (KEYS / "known_hosts").write_text(f"{LAPTOP_IP} {host_pub[0]} {host_pub[1]}\n")
    return client, host


# ------------------------------------------------------------------------------------------------ station.gz
def lf(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def build_station(client: Path, host: Path):
    now = int(time.time())
    ino = [1000]

    def entry(name, mode, body=b""):
        ino[0] += 1
        return [name, [ino[0], mode, 0, 0, 2 if mode & 0o040000 else 1, now, len(body), 0, 0, 0, 0, 0, 0], body]
    e = [   # no "opt" entry: core.gz already made /opt (root:staff 2775), keep its owner/mode
        entry("opt/bootlocal.sh", 0o100775, lf((LAPTOP / "bootlocal.sh").read_bytes())),
        entry("opt/station", 0o040755),
        entry("opt/station/init.sh", 0o100755, lf((LAPTOP / "init.sh").read_bytes())),
        entry("opt/station/agent", 0o100755, lf((LAPTOP / "agent").read_bytes())),
        entry("opt/station/authorized_keys", 0o100644, lf(client.with_suffix(".pub").read_bytes())),
        entry("opt/station/dropbear_ed25519_host_key", 0o100600, dropbear_key(host.read_bytes())),
        entry("opt/station/ssh_host_ed25519_key", 0o100600, lf(host.read_bytes())),
    ]
    out = TFTP / "tc" / "station.gz"
    out.write_bytes(gzip.compress(cpio_write(e), 9))
    return out


# ------------------------------------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser(description="Download and build the Laptop Station boot files.")
    ap.add_argument("--no-dvd", action="store_true", help="skip the DVD player and sound drivers")
    ap.add_argument("--full-core", action="store_true", help="keep every kernel driver in Tiny Core's base system")
    ap.add_argument("--screen", default=bootcfg.DEFAULT_SCREEN, choices=list(bootcfg.SCREEN_MODES),
                    help="laptop screen mode at boot (the app can change it later)")
    a = ap.parse_args()

    say("1/6 Tiny Core Linux (kernel + base system)")
    dist = f"{TC_BASE}/release/distribution_files"
    vmlinuz = fetch_md5(f"{dist}/vmlinuz", CACHE / "tinycore" / "vmlinuz")
    core = fetch_md5(f"{dist}/core.gz", CACHE / "tinycore" / "core.gz")
    (TFTP / "tc").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(vmlinuz, TFTP / "tc" / "vmlinuz")

    say("2/6 Trimming the base system")
    if a.full_core:
        entries = cpio_read(gzip.decompress(core.read_bytes()))
        kver = next(e[0].split("/")[2] for e in entries if e[0].startswith("lib/modules/") and e[0].count("/") >= 3)
        shutil.copyfile(core, TFTP / "tc" / "core-lite.gz")
        say("  kept as is (--full-core)")
    else:
        kver, before, after, ndrop, libs = slim_core(core, TFTP / "tc" / "core-lite.gz")
        say(f"  {ndrop} unneeded kernel drivers and {len(libs)} unused library files removed: "
            f"{before / 2**20:.1f} MB -> {after / 2**20:.1f} MB in the laptop's RAM")
    say(f"  kernel {kver}")

    say("3/6 Network boot loader (syslinux 6.03)")
    sz = fetch(SYSLINUX_URL, CACHE / "syslinux-6.03.zip")
    if digest(sz, "sha256") != SYSLINUX_SHA256:
        sz.unlink()
        raise SystemExit("syslinux-6.03.zip checksum mismatch; run setup again.")
    with zipfile.ZipFile(sz) as z:
        (TFTP / "pxelinux.0").write_bytes(z.read("bios/core/pxelinux.0"))
        (TFTP / "ldlinux.c32").write_bytes(z.read("bios/com32/elflink/ldlinux/ldlinux.c32"))
    bootcfg.write_pxe_config(TFTP, a.screen)

    say("4/6 Tiny Core packages for the laptop")
    major = TC_SERIES.split(".")[0]
    mirror = TFTP / f"{major}.x" / "x86" / "tcz"
    if mirror.exists():
        shutil.rmtree(mirror)                 # rebuilt from the cache, so it holds exactly the list below
    mirror.mkdir(parents=True)
    wanted = dict(PACKAGES)
    if not a.no_dvd:
        wanted.update({k.format(kver=kver): v for k, v in DVD_PACKAGES.items()})
    for name, why in wanted.items():
        src = fetch_md5(f"{TC_BASE}/tcz/{name}", CACHE / "tcz" / name)
        shutil.copyfile(src, mirror / name)
        shutil.copyfile(src.with_name(name + ".md5.txt"), mirror / (name + ".md5.txt"))
        say(f"  {name:38s} {src.stat().st_size / 1024:7.0f} KB  {why}")
    for k, v in DEPS.items():
        k = k.format(kver=kver)
        if (mirror / k).exists():
            (mirror / (k + ".dep")).write_text("".join(x.format(kver=kver) + "\n" for x in v), newline="\n")

    say("5/6 DVD player (static 32-bit FFmpeg)")
    play = TFTP / "play"
    if a.no_dvd:
        shutil.rmtree(play, ignore_errors=True)
        say("  skipped (--no-dvd)")
    else:
        md5 = fetch(FFMPEG_URL + ".md5", CACHE / "ffmpeg-i686-static.tar.xz.md5", quiet=True).read_text().split()[0]
        tx = fetch(FFMPEG_URL, CACHE / "ffmpeg-i686-static.tar.xz")
        if digest(tx, "md5") != md5:
            tx.unlink()
            (CACHE / "ffmpeg-i686-static.tar.xz.md5").unlink()
            raise SystemExit("FFmpeg download checksum mismatch; run setup again.")
        play.mkdir(parents=True, exist_ok=True)
        with tarfile.open(tx, "r:xz") as t:
            m = next(m for m in t.getmembers() if m.name.endswith("/ffmpeg") and m.isfile())
            data = t.extractfile(m).read()
            ver = m.name.split("/")[0]
            lic = next((x for x in t.getmembers() if x.name.endswith("/GPLv3.txt")), None)
            if lic:
                (play / "GPLv3.txt").write_bytes(t.extractfile(lic).read())
        (play / "ffmpeg.gz").write_bytes(gzip.compress(data, 6))
        (play / "VERSION.txt").write_text(f"{ver}\nfrom {FFMPEG_URL}\n")
        say(f"  {ver}: {len(data) / 2**20:.0f} MB (in the laptop's RAM only while a DVD plays)")

    say("6/6 SSH keys + the laptop scripts")
    client, host = make_keys()
    out = build_station(client, host)
    say(f"  {out.relative_to(ROOT)} ({out.stat().st_size} bytes)")
    say("\nDone. Start the app: " + ("double-click laptop_station.pyw (windows\\install.ps1 adds shortcuts)"
                                     if os.name == "nt" else "bash linux/install.sh (adds a menu entry)"))


if __name__ == "__main__":
    main()

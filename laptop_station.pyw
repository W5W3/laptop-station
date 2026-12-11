"""Laptop Station (lite): one window that runs an old diskless laptop as a CD/DVD and floppy station.

Session: netd.py sets up the cable port + serves DHCP/TFTP/HTTP -> the laptop network-boots Tiny Core Linux
(core-lite.gz + station.gz, no menu) -> the app talks to it over SSH (192.168.50.2, key login).
Rip CD -> FLAC (MusicBrainz names); data CD/DVD -> .iso.  DVD -> .iso / .vob, or play it on the laptop's screen.
Burn CD -> audio CD, MP3 CD (one folder per album), data CD (any files), disc image (.iso / .bin+.cue).
Floppy -> Sony Mavica photos, plus any-floppy tools (copy to/from, images, format, erase).
Windows: needs Administrator for the network changes and relaunches itself through UAC.
Linux: the network helper asks for your password once per session (pkexec).
"""
import base64, ctypes, hashlib, io, json, os, queue, re, shutil, socket, struct, subprocess, sys, tarfile, tempfile
import threading, time, traceback, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, simpledialog

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bootcfg, discs, dvd   # noqa: E402

APP = "Laptop Station"
HERE = Path(__file__).resolve().parent
PROJ = HERE
TFTP = PROJ / "tftproot"
KEYS = HERE / "keys"
LOGFILE = HERE / "station.log"
SETTINGS = HERE / "settings.json"
NETSTATE = HERE / "netd-state.json"          # what the network helper changed (so a crash can be undone)
LAPTOP_IP = "192.168.50.2"
IS_WIN = os.name == "nt"
NOWIN = 0x08000000 if IS_WIN else 0  # CREATE_NO_WINDOW (Windows only)
IN_CONTAINER = os.path.exists("/run/.containerenv") or os.path.exists("/.dockerenv")   # Linux: inside distrobox
CD_MAX_SEC = 79 * 60 + 57
WAV_BPS = 176400                     # CD audio bytes per second
AUDIO_EXT = (".flac", ".mp3", ".wav", ".m4a", ".aac", ".ogg", ".opus", ".wma", ".aif", ".aiff", ".ape", ".wv")
AUDIO_TYPES = [("Audio", " ".join("*" + e for e in AUDIO_EXT)), ("All files", "*.*")]
SPEEDS = ["Auto", "4x", "8x", "10x", "16x", "24x", "32x"]
BITRATES = ["320", "256", "224", "192", "160", "128"]
FLOPPY_BYTES = {1440: 1474560, 720: 737280}
# MusicBrainz answers 503 to user agents without a URL/contact; this is generic, no personal details.
UA = "LaptopStation/1.0 ( https://musicbrainz.org/doc/MusicBrainz_API )"


# ----------------------------------------------------------------------------------------------- helpers
def ensure_admin():
    if not IS_WIN:              # Linux: only the network helper needs root; it asks via pkexec
        return
    if ctypes.windll.shell32.IsUserAnAdmin():
        return
    exe = sys.executable
    pyw = Path(exe).with_name("pythonw.exe")
    if pyw.exists():
        exe = str(pyw)
    ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, f'"{Path(__file__).resolve()}"', str(HERE), 1)
    sys.exit(0)


def desktop() -> Path:
    if not IS_WIN:
        try:
            d = subprocess.run(["xdg-user-dir", "DESKTOP"], capture_output=True, text=True).stdout.strip()
            if d and Path(d).is_dir() and Path(d) != Path.home():
                return Path(d)
        except OSError:
            pass
        return Path.home() / "Desktop"
    buf = ctypes.create_unicode_buffer(260)
    ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, buf)   # CSIDL_DESKTOPDIRECTORY
    return Path(buf.value or Path.home() / "Desktop")


def open_path(p):
    if IS_WIN:
        os.startfile(p)
    else:
        cmd = (["distrobox-host-exec"] if IN_CONTAINER else []) + ["xdg-open", str(p)]
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def ethernet_ports():
    """Wired network ports as (name, link_up): real hardware incl. USB adapters; no Wi-Fi, bridges, VPNs."""
    if IS_WIN:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                            "Get-NetAdapter -Physical | Where-Object { $_.PhysicalMediaType -eq '802.3' } | "
                            "ForEach-Object { $_.Name + '|' + $_.Status }"],
                           capture_output=True, text=True, creationflags=NOWIN, errors="replace")
        return [(n, st.strip() == "Up") for n, _, st in (l.partition("|") for l in r.stdout.splitlines()) if n.strip()]
    out = []
    for d in sorted(Path("/sys/class/net").iterdir()) if Path("/sys/class/net").is_dir() else []:
        try:
            if (d / "wireless").exists() or not (d / "device").exists() or (d / "type").read_text().strip() != "1":
                continue
        except OSError:
            continue
        try:
            carrier = (d / "carrier").read_text().strip() == "1"    # unreadable while the port is down
        except OSError:
            carrier = False
        out.append((d.name, carrier))
    return out


def find_tool(name):
    p = shutil.which(name)
    if p:
        return p
    la = Path(os.environ.get("LOCALAPPDATA", ""))
    cands = [la / "Microsoft/WinGet/Links" / f"{name}.exe"]
    cands += sorted(la.glob(f"Microsoft/WinGet/Packages/Gyan.FFmpeg*/*/bin/{name}.exe"))
    for c in cands:
        if c.exists():
            return str(c)
    return None


_WIN_SSH = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/OpenSSH/ssh.exe"
if IS_WIN:
    SSH = str(_WIN_SSH) if _WIN_SSH.exists() else (shutil.which("ssh") or "ssh")   # Windows OpenSSH, not Git's
else:
    SSH = shutil.which("ssh") or "/usr/bin/ssh"
FFMPEG = find_tool("ffmpeg")
FFPROBE = find_tool("ffprobe")


def fmt_time(sec):
    sec = int(round(sec))
    if sec >= 3600:
        return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"
    return f"{sec // 60}:{sec % 60:02d}"


def fmt_mb(nbytes):
    return f"{nbytes / 2**20:,.0f} MB"


def safe_name(s, fallback="Unknown"):
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", s or "").strip().rstrip(". ")
    return s[:120] or fallback


def unique_path(p: Path) -> Path:
    if not p.exists():
        return p
    k = 2
    while True:
        cand = p.with_name(f"{p.stem} ({k}){p.suffix}")
        if not cand.exists():
            return cand
        k += 1


def tagnum(s):
    m = re.match(r"\s*(\d+)", s or "")
    return int(m[1]) if m else 0


class Cancelled(Exception):
    pass


def ssh_cmd(remote):
    kh = str(KEYS / "known_hosts").replace("\\", "/")
    return [SSH, "-i", str(KEYS / "client_ed25519"), "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={kh}", "-o", "ConnectTimeout=6", "-o", "ServerAliveInterval=5",
            "-o", "ServerAliveCountMax=12", "-o", "LogLevel=ERROR", f"tc@{LAPTOP_IP}",
            "sudo /opt/station/agent " + remote]


def drain(stream, sink):
    def run():
        try:
            sink.append(stream.read())
        except Exception:
            pass
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def load_settings():
    try:
        return json.loads(SETTINGS.read_text(encoding="utf-8"))
    except Exception:
        return {}


# ----------------------------------------------------------------------------------------------- CD / MusicBrainz
def parse_toc(text):
    tracks = []
    for line in text.splitlines():
        m = re.match(r"^\s*(\d+)\.\s+(\d+)\s+\[[^\]]*\]\s+(\d+)\s+\[", line)
        if m:
            tracks.append({"n": int(m[1]), "sectors": int(m[2]), "begin": int(m[3])})
    return tracks


def mb_discid(tracks):
    first, last = tracks[0]["n"], tracks[-1]["n"]
    leadout = tracks[-1]["begin"] + tracks[-1]["sectors"] + 150
    offs = [0] * 100
    offs[0] = leadout
    for t in tracks:
        if 1 <= t["n"] <= 99:
            offs[t["n"]] = t["begin"] + 150
    s = f"{first:02X}{last:02X}" + "".join(f"{o:08X}" for o in offs)
    did = base64.b64encode(hashlib.sha1(s.encode()).digest()).decode()
    did = did.replace("+", ".").replace("/", "_").replace("=", "-")
    toc = "+".join(map(str, [first, last, leadout] + [t["begin"] + 150 for t in tracks]))
    return did, toc


def credit(ac):
    return "".join(c.get("name", "") + c.get("joinphrase", "") for c in ac or [])


def mb_lookup(tracks):
    did, toc = mb_discid(tracks)
    url = (f"https://musicbrainz.org/ws/2/discid/{did}?toc={toc}"
           "&inc=artist-credits+recordings&fmt=json")
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    for attempt in range(4):                       # 503 = MusicBrainz rate limit: back off and retry
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.load(r)
            break
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return did, []
            if e.code != 503 or attempt == 3:
                raise
            time.sleep(2 * (attempt + 1))
    out = []
    for rel in data.get("releases", []):
        media = rel.get("media", [])
        pick = None
        for m in media:
            if any(d.get("id") == did for d in m.get("discs", [])):
                pick = m
                break
        if not pick:
            pick = next((m for m in media if len(m.get("tracks", [])) == len(tracks)), None)
        if not pick or not pick.get("tracks"):
            continue
        album = rel.get("title", "")
        if len(media) > 1:
            album += f" (Disc {pick.get('position', 1)})"
        artist = credit(rel.get("artist-credit"))
        names = [(t.get("title", ""), credit(t.get("artist-credit")) or artist) for t in pick["tracks"]]
        date = rel.get("date", "")
        out.append({"label": f"{artist} - {album}  [{date or '?'} {rel.get('country', '')}]".strip(),
                    "artist": artist, "album": album, "year": date[:4], "tracks": names, "mbid": rel.get("id")})
    return did, out


def fetch_cover(mbid, dest: Path):
    try:
        req = urllib.request.Request(f"https://coverartarchive.org/release/{mbid}/front-500",
                                     headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=20) as r:
            data = r.read()
        if data[:3] == b"\xff\xd8\xff":
            dest.write_bytes(data)
            return True
    except Exception:
        pass
    return False


def probe_full(path):
    r = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration:format_tags:stream_tags",
                        "-of", "json", str(path)], capture_output=True, text=True, creationflags=NOWIN,
                       encoding="utf-8", errors="replace")
    data = json.loads(r.stdout or "{}")
    fmt = data.get("format", {})
    tags = {}
    for s in data.get("streams", []):              # Opus/Ogg keep their tags on the stream
        tags.update({k.lower(): v for k, v in (s.get("tags") or {}).items()})
    tags.update({k.lower(): v for k, v in (fmt.get("tags") or {}).items()})
    return {"path": str(path), "dur": float(fmt.get("duration") or 0),
            "title": tags.get("title") or Path(path).stem, "artist": tags.get("artist", ""),
            "album": tags.get("album", ""), "album_artist": tags.get("album_artist") or tags.get("albumartist", ""),
            "track": tagnum(tags.get("track") or tags.get("tracknumber")),
            "disc": tagnum(tags.get("disc") or tags.get("discnumber")),
            "year": (tags.get("date") or tags.get("year") or "")[:4]}


def probe(path):
    p = probe_full(path)
    return p["dur"], p["title"], p["artist"]


def find_cover(folder: Path):
    for n in ("folder.jpg", "cover.jpg", "front.jpg", "Folder.jpg", "Cover.jpg"):
        if (folder / n).exists():
            return folder / n
    return None


# ----------------------------------------------------------------------------------------------- network helper
def helper_cmd(args):
    """Command line for netd.py: Windows = this (elevated) Python; Linux = root through pkexec."""
    helper = str(HERE / "netd.py")
    if IS_WIN:
        py = Path(sys.executable)
        if py.name.lower() == "pythonw.exe" and py.with_name("python.exe").exists():
            py = py.with_name("python.exe")     # needs stdin/stdout pipes; started without a window anyway
        return [str(py), "-u", helper] + args
    cmd = ["pkexec", "/usr/bin/python3", helper] + args
    if IN_CONTAINER:                             # the GUI runs in distrobox; the network belongs to the host
        cmd = ["distrobox-host-exec"] + cmd
    return cmd


class NetHelper:
    """Runs netd.py (Windows: as Administrator like this app; Linux: as root, one password prompt per session).
    It sets up the cable port and serves DHCP/TFTP/HTTP until we send 'stop' or this app exits (its stdin closes),
    then puts the network back."""

    def __init__(self, log):
        self.log = log
        self.p = None
        self.leases = queue.Queue()
        self.ready = threading.Event()
        self.error = None

    def running(self):
        return self.p is not None and self.p.poll() is None

    def start(self, iface, speed100, check):
        if self.running():
            return
        args = ["--iface", iface, "--root", str(TFTP), "--state", str(NETSTATE)]
        if speed100:
            args.append("--speed100")
        self.ready.clear()
        self.error = None
        self.log("Starting the network helper" + ("" if IS_WIN else " (asks for your password)") + "...")
        self.p = subprocess.Popen(helper_cmd(args), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True, bufsize=1, errors="replace", creationflags=NOWIN)
        threading.Thread(target=self._read, daemon=True).start()
        while not self.ready.is_set():
            if self.p.poll() is not None:
                time.sleep(0.3)
                if not IS_WIN and self.p.returncode in (126, 127) and not self.error:
                    raise RuntimeError("The password prompt was cancelled (or pkexec is missing), so the cable "
                                       "network can't be set up.")
                raise RuntimeError(self.error or f"The network helper stopped (exit {self.p.returncode}). See the Log tab.")
            try:
                check()
            except Cancelled:
                self.stop()
                raise
            time.sleep(0.2)

    @staticmethod
    def restore_leftovers(log):
        """A session that was killed (power cut, crash) left the network changed: put it back."""
        if not NETSTATE.exists():
            return
        log("Undoing network changes left by a session that did not finish...")
        r = subprocess.run(helper_cmd(["--restore", "--state", str(NETSTATE)]), capture_output=True, text=True,
                           creationflags=NOWIN, errors="replace")
        for line in r.stdout.splitlines():
            log("[net] " + line.partition(" ")[2] if line.startswith("LOG ") else "[net] " + line)

    def _read(self):
        for line in self.p.stdout:
            line = line.rstrip("\n")
            kind, _, rest = line.partition(" ")
            if kind == "LOG":
                self.log(f"[net] {rest}")
            elif kind == "READY":
                self.ready.set()
            elif kind == "LEASE":
                self.leases.put(rest.split())
            elif kind == "ERROR":
                self.error = rest
                self.log(f"[net] ERROR {rest}")
            elif kind == "STOPPED":
                self.log("[net] stopped, network restored")
            elif line.strip():
                self.log(f"[net] {line}")

    def stop(self, wait=20):
        if not self.running():
            return
        try:
            self.p.stdin.write("stop\n")
            self.p.stdin.flush()
            self.p.stdin.close()
        except OSError:
            pass
        try:
            self.p.wait(wait)
        except subprocess.TimeoutExpired:
            self.p.terminate()


# ----------------------------------------------------------------------------------------------- the app
class App:
    def __init__(self, root):
        self.root = root
        self.q = queue.Queue()
        self.busy = False
        self.cancel = threading.Event()
        self.procs = []
        self.session = False
        self.laptop_up = False
        self.mem_kb = 0
        self.tracks = []
        self.releases = []
        self.cfg = load_settings()
        pd = self.cfg.get("photo_dir", "")
        if pd and (IS_WIN != (":\\" in pd) or not Path(pd).parent.exists()):   # settings copied from the other OS
            self.cfg.pop("photo_dir")
        self.net = NetHelper(self.log)
        self.rip_dir = desktop() / "CD Rips"
        self.iso_dir = desktop() / "CD Images"
        self.dvd = dvd.DvdTab(self, ssh_cmd, desktop() / "DVD Rips", list(bootcfg.SCREEN_MODES))
        self.mix = []      # audio CD: dicts path, dur, title, artist
        self.albums = []   # MP3 CD: dicts name, artist, tracks[probe_full dicts]
        self.data = []     # data CD: dicts path, name, size, sectors, files, kind
        self.image = None  # discs.ImageSource
        self.actions = []  # buttons that need the laptop (disabled while busy)
        self.build_ui()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(100, self.pump)
        self.log(f"{APP} started. ffmpeg: {FFMPEG or 'NOT FOUND'}  pycdlib: {'ok' if discs.pycdlib else 'NOT FOUND'}")
        if not (TFTP / "pxelinux.0").exists() or not (KEYS / "client_ed25519").exists():
            self.instruct("First run: open a terminal in this folder and run  python tools/setup.py  (downloads the "
                          "laptop's system, ~25 MB), then restart the app.")
        else:
            self.instruct("Click 'Start laptop' to set up the cable network and boot the laptop.")
        if NETSTATE.exists():
            threading.Thread(target=NetHelper.restore_leftovers, args=(self.log,), daemon=True).start()

    def act(self, parent, text, cmd, **pack):
        b = ttk.Button(parent, text=text, command=cmd)
        self.actions.append(b)
        return b

    # ---- UI construction
    def build_ui(self):
        r = self.root
        r.title(APP)
        r.geometry("1000x740")
        r.minsize(860, 620)
        top = ttk.Frame(r, padding=8)
        top.pack(fill="x")
        self.b_start = self.act(top, "Start laptop", self.start_session)
        self.b_reboot = self.act(top, "Reboot laptop (swap drive)", self.reboot_laptop)
        self.b_stop = self.act(top, "Shut down + restore network", self.end_session)
        self.b_cancel = ttk.Button(top, text="Cancel", command=self.do_cancel, state="disabled")
        for b in (self.b_start, self.b_reboot, self.b_stop, self.b_cancel):
            b.pack(side="left", padx=(0, 6))
        self.status = ttk.Label(top, text="Laptop: offline", foreground="#a00")
        self.status.pack(side="right")
        ports = ethernet_ports()
        names = [p for p, _ in ports]
        saved = self.cfg.get("iface")
        pick = saved if saved in names else next((p for p, c in ports if c), names[0] if names else "")
        self.v_iface = tk.StringVar(value=pick)
        self.v_speed100 = tk.BooleanVar(value=self.cfg.get("speed100", True))
        ttk.Checkbutton(top, text="Force 100 Mbps", variable=self.v_speed100).pack(side="right", padx=(0, 16))
        ttk.Combobox(top, textvariable=self.v_iface, values=names, width=14).pack(side="right", padx=(4, 8))
        ttk.Label(top, text="Cable port:").pack(side="right")
        self.instr = ttk.Label(r, text="", font=("Segoe UI", 11, "bold"), padding=(8, 0), wraplength=960)
        self.instr.pack(fill="x")
        self.info = ttk.Label(r, text="", padding=(8, 2))
        self.info.pack(fill="x")

        nb = ttk.Notebook(r)
        nb.pack(fill="both", expand=True, padx=8, pady=6)
        self.nb = nb
        nb.add(self.build_rip(nb), text="  Rip / copy CD  ")
        nb.add(self.dvd.build(nb), text="  DVD  ")
        nb.add(self.build_burn(nb), text="  Burn CD  ")
        nb.add(self.build_floppy(nb), text="  Floppy  ")
        nb.add(self.build_log(nb), text="  Log  ")

        bot = ttk.Frame(r, padding=(8, 0, 8, 8))
        bot.pack(fill="x")
        self.pbar = ttk.Progressbar(bot, maximum=1000)
        self.pbar.pack(fill="x")
        self.plabel = ttk.Label(bot, text="")
        self.plabel.pack(fill="x")

    def build_rip(self, nb):
        f = ttk.Frame(nb, padding=8)
        row = ttk.Frame(f)
        row.pack(fill="x")
        self.b_read = self.act(row, "Read CD", self.read_cd)
        self.b_read.pack(side="left")
        self.act(row, "Eject", lambda: self.simple("eject", "Ejecting")).pack(side="left", padx=6)
        ttk.Label(row, text="Album match:").pack(side="left", padx=(12, 4))
        self.rel_box = ttk.Combobox(row, state="readonly", width=60)
        self.rel_box.pack(side="left", fill="x", expand=True)
        self.rel_box.bind("<<ComboboxSelected>>", lambda e: self.apply_release(self.rel_box.current()))

        meta = ttk.Frame(f)
        meta.pack(fill="x", pady=6)
        self.v_artist, self.v_album, self.v_year = tk.StringVar(), tk.StringVar(), tk.StringVar()
        for lbl, var, w in (("Album artist", self.v_artist, 30), ("Album", self.v_album, 36), ("Year", self.v_year, 6)):
            ttk.Label(meta, text=lbl).pack(side="left")
            ttk.Entry(meta, textvariable=var, width=w).pack(side="left", padx=(4, 12))

        cols = ("rip", "n", "title", "artist", "len")
        tv = ttk.Treeview(f, columns=cols, show="headings", selectmode="browse")
        for c, t, w, s in (("rip", "Rip", 40, False), ("n", "#", 36, False), ("title", "Title (double-click to edit)", 360, True),
                           ("artist", "Artist", 200, True), ("len", "Length", 60, False)):
            tv.heading(c, text=t)
            tv.column(c, width=w, stretch=s, anchor="w" if s else "center")
        tv.pack(fill="both", expand=True)
        tv.bind("<Button-1>", self.rip_click)
        tv.bind("<Double-1>", self.rip_edit)
        self.rip_tv = tv

        row2 = ttk.Frame(f)
        row2.pack(fill="x", pady=(6, 0))
        self.b_rip = self.act(row2, "Rip ticked tracks to FLAC", self.rip)
        self.b_rip.pack(side="left")
        ttk.Button(row2, text="Tick all / none", command=self.rip_toggle_all).pack(side="left", padx=6)
        ttk.Button(row2, text="Open CD Rips folder", command=lambda: self.open_dir(self.rip_dir)).pack(side="right")

        row3 = ttk.Frame(f)
        row3.pack(fill="x", pady=(10, 0))
        self.act(row3, "Save data CD/DVD as .iso image...", self.save_cd_iso).pack(side="left")
        ttk.Label(row3, foreground="#555", text="Backs up a game, software or Windows CD as one file (Desktop\\CD Images); "
                                                "burn it again later from Burn CD > Disc image.").pack(side="left", padx=8)
        return f

    # ---- Burn tab
    def build_burn(self, nb):
        f = ttk.Frame(nb, padding=8)
        top = ttk.Frame(f)
        top.pack(fill="x")
        ttk.Label(top, text="What to burn:", font=("Segoe UI", 10, "bold")).pack(side="left", padx=(0, 8))
        self.v_mode = tk.StringVar(value=self.cfg.get("burn_mode", "audio"))
        for val, txt in (("audio", "Audio CD"), ("mp3", "MP3 CD (album folders)"), ("data", "Data CD (files)"),
                         ("image", "Disc image (.iso / .bin)")):
            ttk.Radiobutton(top, text=txt, value=val, variable=self.v_mode, command=self.burn_mode_changed).pack(side="left", padx=4)
        self.mode_hint = ttk.Label(f, foreground="#555", wraplength=940, justify="left")
        self.mode_hint.pack(fill="x", pady=(4, 4))

        body = ttk.Frame(f)
        body.pack(fill="both", expand=True)
        self.mode_frames = {"audio": self.build_audio(body), "mp3": self.build_mp3(body),
                            "data": self.build_data(body), "image": self.build_image(body)}

        opts = ttk.Frame(f)
        opts.pack(fill="x", pady=(6, 0))
        ttk.Label(opts, text="Speed").pack(side="left")
        self.v_speed = tk.StringVar(value=self.cfg.get("speed", "Auto"))
        ttk.Combobox(opts, textvariable=self.v_speed, values=SPEEDS, state="readonly", width=6).pack(side="left", padx=(4, 12))
        self.v_dummy = tk.BooleanVar(value=False)
        self.v_verify = tk.BooleanVar(value=self.cfg.get("verify", True))
        self.v_erase = tk.BooleanVar(value=False)
        ttk.Checkbutton(opts, text="Test run (laser off)", variable=self.v_dummy).pack(side="left", padx=(0, 10))
        self.cb_verify = ttk.Checkbutton(opts, text="Check the disc after burning", variable=self.v_verify)
        self.cb_verify.pack(side="left", padx=(0, 10))
        ttk.Checkbutton(opts, text="Erase a used CD-RW without asking", variable=self.v_erase).pack(side="left")

        acts = ttk.Frame(f)
        acts.pack(fill="x", pady=(6, 0))
        self.b_burn = self.act(acts, "Burn", self.burn)
        self.b_burn.pack(side="left", ipadx=10)
        self.b_saveiso = self.act(acts, "Save as .iso file instead...", self.burn_to_iso)
        self.b_saveiso.pack(side="left", padx=6)
        self.act(acts, "Eject", lambda: self.simple("eject", "Ejecting")).pack(side="right")
        self.act(acts, "Erase CD-RW...", self.erase_rw).pack(side="right", padx=6)
        self.act(acts, "What's in the drive?", self.disc_info_button).pack(side="right")
        self.burn_mode_changed()
        return f

    def burn_mode_changed(self):
        mode = self.v_mode.get()
        for k, fr in self.mode_frames.items():
            if k == mode:
                fr.pack(fill="both", expand=True)
            else:
                fr.pack_forget()
        hints = {
            "audio": "A normal music CD: plays in every CD player and car stereo. Up to 80 minutes / 99 songs. "
                     "Any audio file works (FLAC, MP3, Opus, M4A, WAV...).",
            "mp3": "MP3 files, one folder per album, for MP3-capable players such as the Panasonic SL-SV573J "
                   "(hold skip to change album; Album mode + repeat loops one album). About 5 hours at 320 kbps, "
                   "8 hours at 192 kbps. FLAC/Opus/etc. are converted to MP3 automatically; your files are not changed.",
            "data": "Any files and folders, like a big USB stick that can't be changed later. Opens on Windows 95 and up, "
                    "Mac and Linux. Up to about 700 MB.",
            "image": "Burns a disc image exactly as it is: Windows XP setup CDs (stay bootable), game and software CDs, "
                     "Linux live/rescue CDs. .iso files, or .bin/.cue with a data track.",
        }
        self.mode_hint["text"] = hints[mode]
        self.b_burn["text"] = {"audio": "Burn audio CD", "mp3": "Burn MP3 CD", "data": "Burn data CD",
                               "image": "Burn image to CD"}[mode]
        if mode in ("mp3", "data"):
            self.b_saveiso.pack(side="left", padx=6, after=self.b_burn)
        else:
            self.b_saveiso.pack_forget()
        self.cb_verify.configure(state="disabled" if mode == "audio" else "normal")

    def tree(self, parent, cols, tree_col=None, height=10, select="extended"):
        box = ttk.Frame(parent)
        tv = ttk.Treeview(box, columns=[c[0] for c in cols], show="tree headings" if tree_col else "headings",
                          selectmode=select, height=height)
        if tree_col:
            tv.heading("#0", text=tree_col[0])
            tv.column("#0", width=tree_col[1], stretch=True)
        for c, t, w, s in cols:
            tv.heading(c, text=t)
            tv.column(c, width=w, stretch=s, anchor="w" if s else "center")
        sb = ttk.Scrollbar(box, command=tv.yview)
        tv.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        tv.pack(fill="both", expand=True)
        box.pack(fill="both", expand=True, pady=6)
        return tv

    def build_audio(self, body):
        f = ttk.Frame(body)
        row = ttk.Frame(f)
        row.pack(fill="x")
        ttk.Button(row, text="Add songs...", command=self.mix_add).pack(side="left")
        for t, fn in (("Move up", lambda: self.mix_move(-1)), ("Move down", lambda: self.mix_move(1)),
                      ("Remove", self.mix_remove), ("Clear", self.mix_clear)):
            ttk.Button(row, text=t, command=fn).pack(side="left", padx=(6, 0))
        self.mix_tv = self.tree(f, (("n", "#", 36, False), ("title", "Title", 340, True), ("artist", "Artist", 220, True),
                                    ("len", "Length", 60, False)))
        self.mix_total = ttk.Label(f, text="")
        self.mix_total.pack(fill="x")
        self.mix_refresh()
        return f

    def build_mp3(self, body):
        f = ttk.Frame(body)
        row = ttk.Frame(f)
        row.pack(fill="x")
        ttk.Button(row, text="Add songs...", command=self.mp3_add_files).pack(side="left")
        ttk.Button(row, text="Add album folder...", command=self.mp3_add_folder).pack(side="left", padx=(6, 0))
        ttk.Button(row, text="New empty album", command=self.mp3_new_album).pack(side="left", padx=(6, 0))
        for t, fn in (("Move up", lambda: self.mp3_move(-1)), ("Move down", lambda: self.mp3_move(1)),
                      ("Remove", self.mp3_remove), ("Clear", self.mp3_clear)):
            ttk.Button(row, text=t, command=fn).pack(side="left", padx=(6, 0))
        self.mp3_tv = self.tree(f, (("len", "Length", 70, False), ("src", "Source file", 300, True)),
                                tree_col=("Album folder / song   (double-click to rename)", 420))
        self.mp3_tv.bind("<Double-1>", self.mp3_rename)
        row2 = ttk.Frame(f)
        row2.pack(fill="x")
        ttk.Label(row2, text="Move selected songs to album:").pack(side="left")
        self.mp3_target = ttk.Combobox(row2, state="readonly", width=40)
        self.mp3_target.pack(side="left", padx=4)
        ttk.Button(row2, text="Move", command=self.mp3_move_to).pack(side="left")
        row3 = ttk.Frame(f)
        row3.pack(fill="x", pady=(6, 0))
        ttk.Label(row3, text="MP3 quality").pack(side="left")
        self.v_kbps = tk.StringVar(value=self.cfg.get("mp3_kbps", "320"))
        cb = ttk.Combobox(row3, textvariable=self.v_kbps, values=BITRATES, state="readonly", width=5)
        cb.pack(side="left", padx=4)
        cb.bind("<<ComboboxSelected>>", lambda e: self.mp3_refresh())
        ttk.Label(row3, text="kbps").pack(side="left", padx=(0, 12))
        ttk.Label(row3, text="Folder names").pack(side="left")
        self.v_mp3_style = tk.StringVar(value=self.cfg.get("mp3_style", "01 - Album"))
        ttk.Combobox(row3, textvariable=self.v_mp3_style, values=["01 - Album", "01 - Artist - Album"],
                     state="readonly", width=18).pack(side="left", padx=(4, 12))
        self.v_mp3_cover = tk.BooleanVar(value=self.cfg.get("mp3_cover", False))
        ttk.Checkbutton(row3, text="Embed cover art (some old players dislike it)", variable=self.v_mp3_cover).pack(side="left")
        ttk.Label(row3, text="Disc name").pack(side="left", padx=(12, 4))
        self.v_mp3_label = tk.StringVar(value=self.cfg.get("mp3_label", "MP3 CD"))
        ttk.Entry(row3, textvariable=self.v_mp3_label, width=17).pack(side="left")
        self.mp3_label_shown = ttk.Label(row3, foreground="#555")
        self.mp3_label_shown.pack(side="left", padx=4)
        self.v_mp3_label.trace_add("write", lambda *_: self.mp3_label_shown.configure(
            text="-> " + discs.volume_label(self.v_mp3_label.get())))
        self.mp3_label_shown["text"] = "-> " + discs.volume_label(self.v_mp3_label.get())
        self.mp3_total = ttk.Label(f, text="", padding=(0, 4))
        self.mp3_total.pack(fill="x")
        self.mp3_refresh()
        return f

    def build_data(self, body):
        f = ttk.Frame(body)
        row = ttk.Frame(f)
        row.pack(fill="x")
        ttk.Button(row, text="Add files...", command=self.data_add_files).pack(side="left")
        ttk.Button(row, text="Add a folder...", command=self.data_add_folder).pack(side="left", padx=(6, 0))
        ttk.Button(row, text="Remove", command=self.data_remove).pack(side="left", padx=(6, 0))
        ttk.Button(row, text="Clear", command=self.data_clear).pack(side="left", padx=(6, 0))
        ttk.Label(row, text="Disc name").pack(side="left", padx=(20, 4))
        self.v_data_label = tk.StringVar(value="DATA")
        ttk.Entry(row, textvariable=self.v_data_label, width=20).pack(side="left")
        self.data_tv = self.tree(f, (("kind", "Type", 120, False), ("size", "Size", 90, False), ("src", "From", 380, True)),
                                 tree_col=("Name on the CD   (double-click to rename)", 300))
        self.data_tv.bind("<Double-1>", self.data_rename)
        self.data_total = ttk.Label(f, text="")
        self.data_total.pack(fill="x")
        self.data_refresh()
        return f

    def build_image(self, body):
        f = ttk.Frame(body)
        row = ttk.Frame(f)
        row.pack(fill="x", pady=(4, 8))
        ttk.Button(row, text="Choose image file...", command=self.image_choose).pack(side="left")
        ttk.Button(row, text="Open CD Images folder", command=lambda: self.open_dir(self.iso_dir)).pack(side="left", padx=6)
        self.image_info = ttk.Label(f, text="No image chosen.", justify="left", font=("Segoe UI", 10), wraplength=920)
        self.image_info.pack(fill="x", anchor="w")
        ttk.Label(f, foreground="#555", justify="left", wraplength=920, text=(
            "\nTips\n"
            "- Bootable installer discs (e.g. an old Windows CD) stay bootable when burned from their .iso.\n"
            "- Copy-protected game discs (SafeDisc, SecuROM, StarForce) usually refuse to run from a burned copy: "
            "the protection is in deliberate disc errors that an image doesn't keep.\n"
            "- .bin/.cue images with audio tracks lose the music here (only the data track is burned). "
            "PlayStation (MODE2) images aren't supported.\n"
            "- Back up your own discs with Rip / copy CD > Save data CD/DVD as .iso image.")).pack(fill="x", anchor="w")
        return f

    # ---- Floppy tab
    def build_floppy(self, nb):
        f = ttk.Frame(nb, padding=10)
        c = self.cfg
        mav = ttk.LabelFrame(f, text="  Mavica photos  ", padding=10)
        mav.pack(fill="x")
        ttk.Label(mav, justify="left", wraplength=920, text=(
            "The floppy drive must be connected (laptops with one shared drive bay: swap it with the laptop OFF using 'Reboot laptop (swap drive)'). "
            "Insert a Mavica disk and click Copy floppy. The floppy is read-only while copying, so the originals are safe; "
            "file dates are kept. Read errors: try again, then use 'Save disk image (damaged disk)'.")).pack(fill="x")
        row = ttk.Frame(mav)
        row.pack(fill="x", pady=(10, 4))
        self.photo_dir = Path(c.get("photo_dir") or desktop() / "Mavica Photos")
        ttk.Label(row, text="Disk number:").pack(side="left")
        self.v_disk = tk.IntVar(value=self.next_disk_number())
        ttk.Spinbox(row, from_=1, to=999, textvariable=self.v_disk, width=5).pack(side="left", padx=(4, 16))
        self.b_copyfd = self.act(row, "Copy floppy", self.copy_floppy)
        self.b_copyfd.pack(side="left", ipadx=16, ipady=4)
        self.act(row, "Save disk image (damaged disk)", self.image_floppy_mavica).pack(side="left", padx=6)
        ttk.Button(row, text="Open photos folder", command=lambda: self.open_dir(self.photo_dir)).pack(side="right")

        row = ttk.Frame(mav)
        row.pack(fill="x", pady=4)
        ttk.Label(row, text="Save to:").pack(side="left")
        self.v_photo_dir = tk.StringVar(value=str(self.photo_dir))
        ttk.Entry(row, textvariable=self.v_photo_dir, width=60, state="readonly").pack(side="left", padx=4, fill="x", expand=True)
        ttk.Button(row, text="Change...", command=self.pick_photo_dir).pack(side="left")

        row = ttk.Frame(mav)
        row.pack(fill="x", pady=4)
        ttk.Label(row, text="Folder for each disk:").pack(side="left")
        self.v_fd_naming = tk.StringVar(value=c.get("fd_naming", "Disk 01"))
        ttk.Combobox(row, textvariable=self.v_fd_naming, state="readonly", width=24,
                     values=["Disk 01", "Disk 01 - 2003-06-14", "2003-06-14 (date of photos)"]).pack(side="left", padx=(4, 16))
        ttk.Label(row, text="Copy:").pack(side="left")
        self.v_fd_filter = tk.StringVar(value=c.get("fd_filter", "Everything"))
        ttk.Combobox(row, textvariable=self.v_fd_filter, state="readonly", width=24,
                     values=["Everything", "Photos and videos", "Photos only (.jpg)"]).pack(side="left", padx=4)

        row = ttk.Frame(mav)
        row.pack(fill="x", pady=4)
        self.v_fd_rename = tk.BooleanVar(value=c.get("fd_rename", False))
        self.v_fd_autoinc = tk.BooleanVar(value=c.get("fd_autoinc", True))
        self.v_fd_open = tk.BooleanVar(value=c.get("fd_open", False))
        self.v_fd_erase = tk.BooleanVar(value=c.get("fd_erase", False))
        for txt, var in (("Rename photos by date taken (2003-06-14 15.42.07.jpg)", self.v_fd_rename),
                         ("Count the disk number up", self.v_fd_autoinc),
                         ("Open the folder afterwards", self.v_fd_open),
                         ("Offer to erase the floppy after copying", self.v_fd_erase)):
            ttk.Checkbutton(row, text=txt, variable=var).pack(side="left", padx=(0, 14))
        self.fd_result = ttk.Label(mav, text="", font=("Segoe UI", 10, "bold"))
        self.fd_result.pack(fill="x", pady=(6, 0))

        anyf = ttk.LabelFrame(f, text="  Any floppy  ", padding=10)
        anyf.pack(fill="x", pady=(12, 0))
        row = ttk.Frame(anyf)
        row.pack(fill="x")
        self.act(row, "What's on it?", self.floppy_list).pack(side="left")
        self.act(row, "Copy files to a folder...", self.floppy_copy_any).pack(side="left", padx=(6, 0))
        self.act(row, "Put files onto the floppy...", self.floppy_put).pack(side="left", padx=(6, 0))
        self.act(row, "Erase all files", self.floppy_erase).pack(side="left", padx=(6, 0))

        row = ttk.Frame(anyf)
        row.pack(fill="x", pady=(10, 0))
        ttk.Label(row, text="Disk type:").pack(side="left")
        self.v_fd_size = tk.StringVar(value="1.44 MB (HD)")
        ttk.Combobox(row, textvariable=self.v_fd_size, values=["1.44 MB (HD)", "720 KB (DD)"], state="readonly",
                     width=13).pack(side="left", padx=(4, 12))
        self.act(row, "Save disk image (.img)...", self.floppy_save_image).pack(side="left")
        self.act(row, "Write disk image to floppy...", self.floppy_write_image).pack(side="left", padx=(6, 0))

        row = ttk.Frame(anyf)
        row.pack(fill="x", pady=(10, 0))
        self.act(row, "Format...", self.floppy_format).pack(side="left")
        ttk.Label(row, text="Name:").pack(side="left", padx=(10, 4))
        self.v_fd_label = tk.StringVar()
        ttk.Entry(row, textvariable=self.v_fd_label, width=13).pack(side="left")
        self.v_fd_lowlevel = tk.BooleanVar(value=False)
        ttk.Checkbutton(row, text="Full (low-level) format: for new, unformatted or troublesome disks; ~2 min",
                        variable=self.v_fd_lowlevel).pack(side="left", padx=10)
        ttk.Label(anyf, foreground="#555", justify="left", wraplength=920, text=(
            "Disk images (.img/.ima) are exact copies of a whole floppy, e.g. DOS/Windows 98 boot disks, BIOS updates "
            "and HP ROMPaq disks. Writing one erases the floppy. The write-protect tab must be closed to write, format or erase."
        )).pack(fill="x", pady=(10, 0))
        return f

    def build_log(self, nb):
        f = ttk.Frame(nb)
        self.logtxt = tk.Text(f, wrap="word", font=("Consolas", 9))
        sb = ttk.Scrollbar(f, command=self.logtxt.yview)
        self.logtxt.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.logtxt.pack(fill="both", expand=True)
        return f

    # ---- thread plumbing
    def post(self, fn, *a):
        self.q.put((fn, a))

    def pump(self):
        try:
            while True:
                fn, a = self.q.get_nowait()
                fn(*a)
        except queue.Empty:
            pass
        self.root.after(80, self.pump)

    def log(self, msg):
        line = time.strftime("%H:%M:%S ") + str(msg).rstrip()
        try:
            with open(LOGFILE, "a", encoding="utf-8") as fh:
                fh.write(time.strftime("%Y-%m-%d ") + line + "\n")
        except OSError:
            pass
        self.post(self._log, line)

    def _log(self, line):
        self.logtxt.insert("end", line + "\n")
        self.logtxt.see("end")

    def instruct(self, msg):
        self.post(self.instr.configure, {"text": msg})

    def progress(self, frac, text=None):
        def f():
            self.pbar["value"] = max(0, min(1000, int(frac * 1000)))
            if text is not None:
                self.plabel["text"] = text
        self.post(f)

    def ui(self, fn, *a, **kw):
        """Run fn on the UI thread (dialogs) from a worker and return its result."""
        ev, res = threading.Event(), {}

        def f():
            try:
                res["v"] = fn(*a, **kw)
            finally:
                ev.set()
        self.post(f)
        ev.wait()
        return res.get("v")

    def ask(self, kind, title, msg):
        return self.ui(getattr(messagebox, kind), title, msg, parent=self.root)

    def check(self):
        if self.cancel.is_set():
            raise Cancelled()

    def sleep(self, sec):
        end = time.time() + sec
        while time.time() < end:
            self.check()
            time.sleep(0.25)

    def task(self, name, fn, *args, after=None):
        if self.busy:
            messagebox.showinfo(APP, "Something is already running. Wait for it, or click Cancel.", parent=self.root)
            return
        self.busy = True
        self.cancel.clear()
        for b in self.actions:
            b.configure(state="disabled")
        self.b_cancel.configure(state="normal")

        def run():
            ok = False
            try:
                fn(*args)
                ok = True
            except Cancelled:
                self.log(f"{name}: cancelled")
                self.progress(0, "Cancelled")
            except Exception as e:
                self.log(f"{name} FAILED: {e}\n{traceback.format_exc()}")
                self.progress(0, f"{name} failed")
                self.post(messagebox.showerror, APP, f"{name} failed:\n\n{e}")
            finally:
                for p in self.procs:
                    try:
                        p.kill()
                    except Exception:
                        pass
                self.procs.clear()
                self.post(self._done, after if ok else None)
        threading.Thread(target=run, daemon=True).start()

    def _done(self, after):
        self.busy = False
        for b in self.actions:
            b.configure(state="normal")
        self.b_cancel.configure(state="disabled")
        if after:
            after()

    def do_cancel(self):
        self.cancel.set()
        for p in list(self.procs):
            try:
                p.kill()
            except Exception:
                pass

    def popen(self, cmd, **kw):
        p = subprocess.Popen(cmd, creationflags=NOWIN, **kw)
        self.procs.append(p)
        return p

    # ---- laptop commands
    def agent(self, cmd, timeout=60):
        r = subprocess.run(ssh_cmd(cmd), capture_output=True, text=True, creationflags=NOWIN,
                           timeout=timeout, errors="replace")
        return r.returncode, r.stdout, r.stderr

    def agent_wait(self, cmd, label=None, frac=0.5):
        """Long agent command: cancellable, no timeout. Returns rc, stdout, stderr (text)."""
        p = self.popen(ssh_cmd(cmd), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out, err = [], []
        t1, t2 = drain(p.stdout, out), drain(p.stderr, err)
        start = time.time()
        while p.poll() is None:
            self.check()
            if label:
                self.progress(frac, f"{label}... {fmt_time(time.time() - start)}")
            time.sleep(0.3)
        t1.join(2)
        t2.join(2)
        self.check()
        dec = lambda parts: b"".join(parts).decode(errors="replace")
        return p.returncode, dec(out), dec(err)

    def port_open(self, timeout=2):
        try:
            with socket.create_connection((LAPTOP_IP, 22), timeout=timeout):
                return True
        except OSError:
            return False

    def refresh_status(self):
        rc, out, err = self.agent("status", timeout=30)
        if rc != 0:
            raise RuntimeError(f"laptop not answering: {err.strip()[:300]}")
        st = dict(l.split("=", 1) for l in out.split() if "=" in l)
        self.mem_kb = int(st.get("memavail_kb", 0))
        total = int(st.get("memtotal_kb", 0))
        fits = max(0, self.mem_kb * 1024 - 48 * 2**20) / WAV_BPS
        screen = st.get("screen", "none")
        if st.get("panel") and st["panel"] != screen:
            screen = f"{'text only' if screen == 'none' else screen}, panel {st['panel']}"
        txt = (f"Laptop RAM: {total // 1024} MB, {self.mem_kb // 1024} MB free (audio CDs up to {fmt_time(min(fits, CD_MAX_SEC))})"
               f"   |   Disc drive: {'yes' if st.get('cd') == '1' else 'no'}   |   Floppy: {'yes' if st.get('floppy') == '1' else 'no'}"
               f"   |   Screen: {'text only' if screen == 'none' else screen}")
        self.post(self.info.configure, {"text": txt})
        self.post(self.status.configure, {"text": "Laptop: READY", "foreground": "#070"})
        self.log(f"laptop: {total // 1024} MB RAM, {self.mem_kb // 1024} MB free; packages in RAM: {st.get('loaded') or 'none'}")
        self.laptop_up = True
        self.learn_screen_mode(st)
        self.post(self.mix_refresh)
        return st

    def learn_screen_mode(self, st):
        """After a start with 'Choose on laptop': remember the mode picked there, for the following starts."""
        if st.get("vgaask") != "1" or self.cfg.get("screen") != bootcfg.ASK or getattr(self, "_asked_once", False):
            return
        self._asked_once = True
        try:
            vid = int(st.get("vidmode", "0"), 16)
        except ValueError:
            vid = 0
        size = st.get("screen", "none")
        if 0x200 <= vid <= 0x7FF and "x" in size:
            w, h = (int(n) for n in size.split("x")[:2])
            name = bootcfg.learned_name(w, h, int(st.get("bpp", 16) or 16), vid)
            self.log(f"Laptop screen: you picked {size} (VESA mode {vid:#x}). It is now the screen mode for the next starts.")
            self.post(self.dvd.remember_screen, name)
        else:
            self.log("Laptop screen: no graphics mode was picked on the laptop, so it is in text mode. "
                     "'Choose on laptop' will show the list again at the next start.")
        if st.get("panel"):
            self.log(f"Laptop panel's own resolution (from its EDID): {st['panel']}. That mode gives the sharpest picture.")

    # ---- session
    def start_session(self):
        self.task("Start laptop", self._start)

    def _start(self):
        if not (TFTP / "pxelinux.0").exists():
            raise RuntimeError("The laptop's boot files are missing. Run  python tools/setup.py  in the app's folder first.")
        self.session = True
        self.progress(0.02, "Preparing the cable network...")
        self.instruct("Setting up the PC's wired port for the laptop...")
        self.net_up()
        if self.port_open(1.5):
            try:
                self.refresh_status()
                self.instruct("The laptop is already running Laptop Station. Ready.")
                self.progress(1, "Ready")
                return
            except Exception:
                pass
        self._boot()

    def net_up(self):
        iface = self.v_iface.get().strip()
        if not iface:
            raise RuntimeError("No wired network port found. Plug in the Ethernet cable (or a USB Ethernet adapter) "
                               "and pick it under 'Cable port'.")
        self.cfg["iface"], self.cfg["speed100"] = iface, self.v_speed100.get()
        self.save_settings()
        self.net.start(iface, self.v_speed100.get(), self.check)

    def apply_screen_mode(self):
        """The boot file decides the laptop's screen mode; it is read at the laptop's next start."""
        if bootcfg.write_pxe_config(TFTP, self.cfg.get("screen", bootcfg.DEFAULT_SCREEN)):
            self.log(f"Laptop screen mode for the next start: {self.cfg.get('screen')}")

    def _boot(self):
        self.post(self.status.configure, {"text": "Laptop: booting", "foreground": "#a60"})
        self.laptop_up = False
        self.apply_screen_mode()
        if not self.net.running():
            self.net_up()
        while not self.net.leases.empty():               # forget leases from earlier boots
            self.net.leases.get_nowait()
        self.instruct("Power on the laptop and start network boot (on many laptops: F12 at the start-up logo).")
        self.progress(0.1, "Waiting for the laptop's network card (start network boot on the laptop)...")
        deadline = time.time() + 600
        while True:
            self.check()
            if not self.net.running():
                raise RuntimeError("The network helper stopped. See the Log tab, then click Start laptop again.")
            try:
                mac, ip, client = self.net.leases.get(timeout=1)
            except queue.Empty:
                if time.time() > deadline:
                    raise RuntimeError("The laptop never asked for an address. Start network boot on the laptop, "
                                       "then click Start again.")
                continue
            self.log(f"Laptop seen at {ip} ({mac}, {client})")
            break
        self.instruct("Laptop found. Loading Tiny Core over the cable...")
        self.progress(0.45, "Laptop is loading the boot files...")
        self.sleep(20)

    def _wait_station(self):
        self.progress(0.6, "Waiting for Tiny Core to finish booting...")
        deadline = time.time() + 300
        while not self.port_open():
            self.check()
            if time.time() > deadline:
                raise RuntimeError("Tiny Core booted but the station service did not come up. On the laptop, run: cat /tmp/station.log")
            time.sleep(2)
        self.progress(0.8, "Laptop online. Loading tools...")
        deadline = time.time() + 180
        while True:
            self.check()
            try:
                st = self.refresh_status()
                if st.get("ready") == "1":
                    break
            except Exception as e:
                self.log(f"status: {e}")
            if time.time() > deadline:
                raise RuntimeError("Laptop answered but did not finish setup. See the Log tab.")
            time.sleep(3)
        self.instruct("Ready. Use the tabs below.")
        self.progress(1, "Laptop ready")

    def reboot_laptop(self):
        self.task("Reboot laptop", self._reboot)

    def _reboot(self):
        if self.port_open(1.5):
            self.agent("poweroff", timeout=15)
            self.log("Laptop shutting down")
        self.post(self.status.configure, {"text": "Laptop: off", "foreground": "#a00"})
        self.laptop_up = False
        self.instruct("Wait until the laptop is fully OFF, swap the drive in its bay if you want, then answer the question.")
        if not self.ask("askokcancel", APP, "Is the laptop switched off and the drive you want in its drive bay?\n\n"
                                            "Click OK, then power it on and start network boot when told to."):
            raise Cancelled()
        self.session = True
        self._boot()

    def end_session(self):
        self.task("Shut down", self._end)

    def _end(self):
        self.progress(0.1, "Shutting down the laptop...")
        if self.port_open(1.5):
            self.agent("poweroff", timeout=15)
            self.log("Laptop shutting down")
        self.laptop_up = False
        self.post(self.status.configure, {"text": "Laptop: off", "foreground": "#a00"})
        self.progress(0.4, "Restoring the PC's network...")
        self.net.stop()
        self.session = False
        self.instruct("Done. The network is back to normal (plug the cable back into the wall if you use it).")
        self.progress(1, "Network restored")

    def simple(self, cmd, label):
        def f():
            self.progress(0.5, label + "...")
            rc, out, err = self.agent(cmd)
            if rc != 0:
                raise RuntimeError((err or out).strip()[:400])
            self.progress(1, label + ": done")
        self.task(label, f)

    # ---- Rip
    def read_cd(self):
        self.task("Read CD", self._read_cd)

    def _read_cd(self):
        self.progress(0.2, "Reading the disc's table of contents...")
        rc, out, err = self.agent("toc", timeout=90)
        tracks = parse_toc(out)
        if not tracks:
            raise RuntimeError("No audio CD found in the laptop's drive.\n"
                               "(For a data CD, use 'Save data CD as .iso image'.)\n\n" + (out + err).strip()[-400:])
        self.log(f"CD: {len(tracks)} tracks")
        self.progress(0.6, "Looking up the album on MusicBrainz...")
        releases = []
        try:
            did, releases = mb_lookup(tracks)
            self.log(f"MusicBrainz disc ID {did}: {len(releases)} match(es)")
        except Exception as e:
            self.log(f"MusicBrainz lookup failed: {e}")
        self.post(self.fill_tracks, tracks, releases)
        self.progress(1, f"{len(tracks)} tracks" + ("" if releases else " (album not found online; type the names in)"))

    def fill_tracks(self, tracks, releases):
        self.tracks = [dict(t, title=f"Track {t['n']:02d}", artist="", rip=True) for t in tracks]
        self.releases = releases
        self.rel_box["values"] = [r["label"] for r in releases] or ["(no online match)"]
        self.rel_box.current(0)
        if releases:
            self.apply_release(0)
        else:
            self.v_artist.set("Unknown Artist")
            self.v_album.set(time.strftime("CD %Y-%m-%d %H%M"))
            self.v_year.set("")
            self.rip_redraw()

    def apply_release(self, i):
        if not (0 <= i < len(self.releases)):
            return
        rel = self.releases[i]
        self.v_artist.set(rel["artist"])
        self.v_album.set(rel["album"])
        self.v_year.set(rel["year"])
        for t, (title, artist) in zip(self.tracks, rel["tracks"]):
            t["title"], t["artist"] = title, artist
        self.rip_redraw()

    def rip_redraw(self):
        tv = self.rip_tv
        tv.delete(*tv.get_children())
        for i, t in enumerate(self.tracks):
            tv.insert("", "end", iid=str(i), values=("✔" if t["rip"] else "", t["n"], t["title"], t["artist"],
                                                     fmt_time(t["sectors"] / 75)))

    def rip_click(self, e):
        if self.rip_tv.identify_column(e.x) == "#1":
            iid = self.rip_tv.identify_row(e.y)
            if iid:
                t = self.tracks[int(iid)]
                t["rip"] = not t["rip"]
                self.rip_tv.set(iid, "rip", "✔" if t["rip"] else "")

    def rip_toggle_all(self):
        val = not all(t["rip"] for t in self.tracks)
        for t in self.tracks:
            t["rip"] = val
        self.rip_redraw()

    def rip_edit(self, e):
        tv = self.rip_tv
        col, iid = tv.identify_column(e.x), tv.identify_row(e.y)
        if col not in ("#3", "#4") or not iid:
            return
        key = "title" if col == "#3" else "artist"
        x, y, w, h = tv.bbox(iid, col)
        ent = ttk.Entry(tv)
        ent.insert(0, self.tracks[int(iid)][key])
        ent.select_range(0, "end")
        ent.place(x=x, y=y, width=w, height=h)
        ent.focus_set()

        def save(_=None):
            self.tracks[int(iid)][key] = ent.get()
            tv.set(iid, key, ent.get())
            ent.destroy()
        ent.bind("<Return>", save)
        ent.bind("<FocusOut>", save)
        ent.bind("<Escape>", lambda _: ent.destroy())

    def rip(self):
        if not FFMPEG:
            messagebox.showerror(APP, "ffmpeg was not found. Install it with:  winget install Gyan.FFmpeg", parent=self.root)
            return
        sel = [dict(t) for t in self.tracks if t["rip"]]
        if not sel:
            messagebox.showinfo(APP, "Read a CD and tick at least one track first.", parent=self.root)
            return
        artist = self.v_artist.get().strip() or "Unknown Artist"
        album = self.v_album.get().strip() or "Unknown Album"
        year = self.v_year.get().strip()
        rel = self.releases[self.rel_box.current()] if self.releases and self.rel_box.current() >= 0 else None
        self.task("Rip CD", self._rip, sel, artist, album, year, len(self.tracks), rel)

    def _rip(self, sel, artist, album, year, total, rel):
        out_dir = self.rip_dir / safe_name(artist) / safe_name(album)
        out_dir.mkdir(parents=True, exist_ok=True)
        cover = out_dir / "folder.jpg"
        if rel and rel.get("mbid") and not cover.exists():
            if fetch_cover(rel["mbid"], cover):
                self.log("Cover art saved")
        all_bytes = sum(t["sectors"] * 2352 for t in sel)
        done_bytes = 0
        for k, t in enumerate(sel, 1):
            self.check()
            name = f"{t['n']:02d} - {safe_name(t['title'], 'Track')}.flac"
            final, part = out_dir / name, out_dir / (name + ".part")
            expected = t["sectors"] * 2352
            cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "wav", "-i", "pipe:0"]
            if cover.exists():
                cmd += ["-i", str(cover), "-map", "0:a", "-map", "1:v", "-c:v", "copy", "-disposition:v", "attached_pic",
                        "-metadata:s:v", "comment=Cover (front)"]
            cmd += ["-c:a", "flac", "-compression_level", "8",
                    "-metadata", f"title={t['title']}", "-metadata", f"artist={t['artist'] or artist}",
                    "-metadata", f"album={album}", "-metadata", f"album_artist={artist}",
                    "-metadata", f"track={t['n']}/{total}"]
            if year:
                cmd += ["-metadata", f"date={year}"]
            cmd += ["-f", "flac", "-y", str(part)]
            self.log(f"Ripping track {t['n']}: {t['title']}")
            ff = self.popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
            sp = self.popen(ssh_cmd(f"rip {t['n']}"), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            ff_err, sp_err = [], []
            t1, t2 = drain(ff.stderr, ff_err), drain(sp.stderr, sp_err)
            got = 0
            start = shown = time.time()
            try:
                while True:
                    chunk = sp.stdout.read(65536)
                    if not chunk:
                        break
                    ff.stdin.write(chunk)
                    got += len(chunk)
                    if time.time() - shown > 0.3:
                        shown = time.time()
                        speed = got / WAV_BPS / max(0.1, time.time() - start)
                        self.progress((done_bytes + got) / all_bytes,
                                      f"Track {k}/{len(sel)}: {t['title']}  {min(100, got * 100 // expected)}%  ({speed:.1f}x)")
                    self.check()
            finally:
                try:
                    ff.stdin.close()
                except OSError:
                    pass
            rc_sp, rc_ff = sp.wait(), ff.wait()
            t1.join(2)
            t2.join(2)
            if rc_sp != 0 or rc_ff != 0 or got < expected * 0.99:
                part.unlink(missing_ok=True)
                self.check()
                raise RuntimeError(f"Track {t['n']} failed (laptop rc={rc_sp}, ffmpeg rc={rc_ff}, {got}/{expected} bytes).\n"
                                   + b"".join(sp_err + ff_err).decode(errors="replace")[-500:])
            os.replace(part, final)
            done_bytes += expected
            self.log(f"  saved {final}")
        self.agent("eject", timeout=30)
        self.progress(1, f"Ripped {len(sel)} track(s) to {out_dir}")
        self.instruct(f"Rip finished: {out_dir}")

    # ---- data CD -> .iso
    def save_cd_iso(self):
        self.task("Save disc as .iso", self.save_disc_iso, self.iso_dir)

    def save_disc_iso(self, folder: Path):
        """The whole data CD/DVD, sector by sector, into one .iso file on the PC (runs inside a task)."""
        self.progress(0.05, "Reading the disc...")
        rc, out, err = self.agent("capacity", timeout=90)
        m = re.search(r"capacity=(\d+)", out)
        cap = int(m[1]) if m else 0
        p = self.popen(ssh_cmd("sector 16"), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        pvd = p.stdout.read(2048)
        p.wait()
        if pvd[1:6] == b"CD001":                     # ISO 9660 volume descriptor: label + exact size
            label = pvd[40:72].decode("ascii", "replace").strip()
            sectors = struct.unpack_from("<I", pvd, 80)[0]
            if cap and sectors > cap:
                sectors = cap
        elif cap:                                    # UDF-only disc: take everything the drive reports
            label, sectors = "", cap
        else:
            raise RuntimeError("No data disc found in the laptop's drive.\n(Music CDs: use 'Read CD' and rip them instead.)\n\n"
                               + (out + err).strip()[-300:])
        dvdsize = sectors > 400000
        label = label or ("DVD" if dvdsize else "CD")
        folder.mkdir(parents=True, exist_ok=True)
        dest = self.ui(filedialog.asksaveasfilename, parent=self.root, title="Save the disc as an .iso image",
                       initialdir=str(folder), initialfile=safe_name(label, "Disc") + ".iso",
                       defaultextension=".iso", filetypes=[("Disc image", "*.iso")])
        if not dest:
            raise Cancelled()
        dest = Path(dest)
        part = dest.with_name(dest.name + ".part")
        total = sectors * 2048
        speed1x = 1385000 if dvdsize else 153600
        self.log(f"Saving disc '{label}' ({fmt_mb(total)}) to {dest}")
        p = self.popen(ssh_cmd(f"readiso {sectors}"), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        perr = []
        tdr = drain(p.stderr, perr)
        got, start = 0, time.time()
        try:
            with open(part, "wb") as fh:
                while True:
                    chunk = p.stdout.read(256 * 1024)
                    if not chunk:
                        break
                    fh.write(chunk)
                    got += len(chunk)
                    rate = got / max(0.1, time.time() - start)
                    self.progress(got / total, f"Reading the disc: {fmt_mb(got)} / {fmt_mb(total)}  "
                                               f"({rate / speed1x:.1f}x, about {fmt_time((total - got) / max(1, rate))} left)")
                    self.check()
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        rc = p.wait()
        tdr.join(2)
        errtext = b"".join(perr).decode(errors="replace")
        bad = len(re.findall(r"error", errtext, re.I))
        if got < total:
            part.unlink(missing_ok=True)
            raise RuntimeError(f"Only {fmt_mb(got)} of {fmt_mb(total)} could be read.\n{errtext[-300:]}")
        os.replace(part, dest)
        self.agent("eject", timeout=30)
        warn = f" WARNING: {bad} read error(s); those parts are blank in the image." if bad else ""
        self.log(f"Saved {dest}{warn}")
        self.progress(1, f"Saved {dest.name}")
        self.instruct(f"Disc saved as {dest}.{warn}")

    # ---- Audio mix
    def mix_add(self):
        if not FFPROBE:
            messagebox.showerror(APP, "ffprobe/ffmpeg was not found. Install it with:  winget install Gyan.FFmpeg", parent=self.root)
            return
        files = filedialog.askopenfilenames(parent=self.root, title="Add songs to the audio CD",
                                            initialdir=str(self.rip_dir if self.rip_dir.exists() else desktop()),
                                            filetypes=AUDIO_TYPES)
        for f in files:
            try:
                dur, title, artist = probe(f)
            except Exception as e:
                self.log(f"Can't read {f}: {e}")
                continue
            if dur <= 0:
                self.log(f"Skipped (no audio): {f}")
                continue
            self.mix.append({"path": f, "dur": dur, "title": title, "artist": artist})
        self.mix_refresh()

    def mix_refresh(self, select=()):
        tv = self.mix_tv
        tv.delete(*tv.get_children())
        for i, m in enumerate(self.mix):
            tv.insert("", "end", iid=str(i), values=(i + 1, m["title"], m["artist"], fmt_time(m["dur"])))
        for i in select:
            tv.selection_add(str(i))
        total = sum(m["dur"] + 2 for m in self.mix)          # +2 s gap per track
        txt = f"{len(self.mix)} songs, {fmt_time(total)} of {fmt_time(CD_MAX_SEC)} (80-min CD-R)"
        if self.mem_kb:
            fits = max(0, self.mem_kb * 1024 - 48 * 2**20) / WAV_BPS
            txt += f"   |   laptop memory holds up to {fmt_time(min(fits, CD_MAX_SEC))}"
        if total > CD_MAX_SEC:
            txt += "   <-- TOO LONG (an MP3 CD holds much more)"
        self.mix_total["text"] = txt

    def mix_move(self, d):
        sel = sorted(int(i) for i in self.mix_tv.selection())
        if not sel:
            return
        if (d < 0 and sel[0] == 0) or (d > 0 and sel[-1] == len(self.mix) - 1):
            return
        for i in (sel if d < 0 else reversed(sel)):
            self.mix[i], self.mix[i + d] = self.mix[i + d], self.mix[i]
        self.mix_refresh([i + d for i in sel])

    def mix_remove(self):
        for i in sorted((int(i) for i in self.mix_tv.selection()), reverse=True):
            del self.mix[i]
        self.mix_refresh()

    def mix_clear(self):
        self.mix.clear()
        self.mix_refresh()

    # ---- MP3 albums
    def album_display(self, al):
        if self.v_mp3_style.get().startswith("01 - Artist") and al["artist"]:
            return f"{al['artist']} - {al['name']}"
        return al["name"]

    def mp3_probe(self, files):
        if not FFPROBE:
            messagebox.showerror(APP, "ffprobe/ffmpeg was not found. Install it with:  winget install Gyan.FFmpeg", parent=self.root)
            return []
        self.root.config(cursor="watch")
        self.root.update()
        out = []
        try:
            for f in files:
                try:
                    p = probe_full(f)
                except Exception as e:
                    self.log(f"Can't read {f}: {e}")
                    continue
                if p["dur"] > 0:
                    out.append(p)
                else:
                    self.log(f"Skipped (no audio): {f}")
        finally:
            self.root.config(cursor="")
        return out

    def mp3_group(self, songs, folder_of=None):
        """Add songs to albums: by subfolder (folder_of: path -> subfolder name), else by album tag.
        Tag albums come first, oldest first; subfolder albums after them, by name."""
        folder_of = folder_of or {}
        groups = {}
        for s in songs:
            name = folder_of.get(s["path"]) or s["album"] or f"Untagged ({Path(s['path']).parent.name})"
            groups.setdefault(name, []).append(s)

        def order(item):
            name, items = item
            if any(folder_of.get(s["path"]) for s in items):
                return (1, name.lower())
            return (0, min(s["year"] or "9999" for s in items))
        for name, items in sorted(groups.items(), key=order):
            items.sort(key=lambda s: (s["year"] or "9999", s["album"].lower(), s["disc"], s["track"] or 999,
                                      Path(s["path"]).name.lower()))
            al = next((a for a in self.albums if a["name"].lower() == name.lower()), None)
            if not al:
                artists = {s["album_artist"] or s["artist"] for s in items} - {""}
                al = {"name": name, "artist": artists.pop() if len(artists) == 1 else "", "tracks": []}
                self.albums.append(al)
            have = {t["path"] for t in al["tracks"]}
            al["tracks"] += [s for s in items if s["path"] not in have]
        self.mp3_refresh()

    def mp3_add_files(self):
        files = filedialog.askopenfilenames(parent=self.root, title="Add songs (they are grouped into albums by their tags)",
                                            initialdir=str(Path.home() / "Music"), filetypes=AUDIO_TYPES)
        if files:
            self.mp3_group(self.mp3_probe(files))

    def mp3_add_folder(self):
        d = filedialog.askdirectory(parent=self.root, title="Choose an album folder (or a folder of album folders)",
                                    initialdir=str(self.rip_dir if self.rip_dir.exists() else Path.home() / "Music"))
        if not d:
            return
        files = sorted(p for p in Path(d).rglob("*") if p.suffix.lower() in AUDIO_EXT and p.is_file())
        if not files:
            messagebox.showinfo(APP, "No audio files in that folder.", parent=self.root)
            return
        # songs loose in the chosen folder are grouped by their album tag; songs in a subfolder become an album
        # named after their own folder (so "CD Rips\Artist\Album" gives "Album", "SpotiFLAC\Instrumentals" gives "Instrumentals")
        folder_of = {str(p): p.parent.name for p in files if p.parent != Path(d)}
        self.mp3_group(self.mp3_probe(files), folder_of)

    def mp3_new_album(self):
        name = simpledialog.askstring(APP, "Name of the new album folder:", parent=self.root)
        if name and name.strip():
            self.albums.append({"name": name.strip(), "artist": "", "tracks": []})
            self.mp3_refresh()

    def mp3_sel(self):
        albums, tracks = set(), []
        for iid in self.mp3_tv.selection():
            m = re.fullmatch(r"a(\d+)(?:t(\d+))?", iid)
            if not m:
                continue
            if m[2] is None:
                albums.add(int(m[1]))
            else:
                tracks.append((int(m[1]), int(m[2])))
        return albums, tracks

    def mp3_refresh(self, select=()):
        tv = self.mp3_tv
        tv.delete(*tv.get_children())
        for i, al in enumerate(self.albums):
            dur = sum(t["dur"] for t in al["tracks"])
            aid = f"a{i}"
            tv.insert("", "end", iid=aid, open=True, text=f"{i + 1:02d} - {self.album_display(al)}",
                      values=(fmt_time(dur), f"{len(al['tracks'])} songs"))
            for j, t in enumerate(al["tracks"]):
                tv.insert(aid, "end", iid=f"a{i}t{j}", text=f"{j + 1:02d} - {t['title']}",
                          values=(fmt_time(t["dur"]), Path(t["path"]).name))
        for iid in select:
            if tv.exists(iid):
                tv.selection_add(iid)
        self.mp3_target["values"] = [f"{i + 1:02d} - {al['name']}" for i, al in enumerate(self.albums)]
        kbps = int(self.v_kbps.get())
        songs = [t for al in self.albums for t in al["tracks"]]
        dur = sum(t["dur"] for t in songs)
        est = sum(t["dur"] * kbps * 125 + 4096 for t in songs)
        cap = discs.CD80_SECTORS * discs.SECTOR
        room = max(0, cap - est) / (kbps * 125) / 60
        txt = (f"{len(self.albums)} albums, {len(songs)} songs, {fmt_time(dur)}  -  about {fmt_mb(est)} of {fmt_mb(cap)} "
               f"({est * 100 // cap}%)  -  room for about {room:.0f} more minutes at {kbps} kbps")
        if est > cap:
            txt = f"TOO BIG: about {fmt_mb(est)} of {fmt_mb(cap)}. Pick a lower MP3 quality or remove songs."
        self.mp3_total["text"] = txt

    def mp3_move(self, d):
        albums, tracks = self.mp3_sel()
        if albums:
            sel = sorted(albums)
            if (d < 0 and sel[0] == 0) or (d > 0 and sel[-1] == len(self.albums) - 1):
                return
            for i in (sel if d < 0 else reversed(sel)):
                self.albums[i], self.albums[i + d] = self.albums[i + d], self.albums[i]
            self.mp3_refresh([f"a{i + d}" for i in sel])
        elif tracks:
            if len({a for a, _ in tracks}) != 1:
                return
            a = tracks[0][0]
            tl = self.albums[a]["tracks"]
            sel = sorted(t for _, t in tracks)
            if (d < 0 and sel[0] == 0) or (d > 0 and sel[-1] == len(tl) - 1):
                return
            for i in (sel if d < 0 else reversed(sel)):
                tl[i], tl[i + d] = tl[i + d], tl[i]
            self.mp3_refresh([f"a{a}t{i + d}" for i in sel])

    def mp3_remove(self):
        albums, tracks = self.mp3_sel()
        for a, t in sorted(tracks, reverse=True):
            if a not in albums:
                del self.albums[a]["tracks"][t]
        for a in sorted(albums, reverse=True):
            del self.albums[a]
        self.mp3_refresh()

    def mp3_clear(self):
        self.albums.clear()
        self.mp3_refresh()

    def mp3_move_to(self):
        k = self.mp3_target.current()
        albums, tracks = self.mp3_sel()
        if k < 0 or not tracks:
            messagebox.showinfo(APP, "Select some songs in the list and choose the album to move them to.", parent=self.root)
            return
        target = self.albums[k]
        moving = [self.albums[a]["tracks"][t] for a, t in sorted(tracks)]
        for a, t in sorted(tracks, reverse=True):
            del self.albums[a]["tracks"][t]
        target["tracks"] += moving
        n = len(target["tracks"])
        self.mp3_refresh([f"a{k}t{j}" for j in range(n - len(moving), n)])

    def mp3_rename(self, e):
        iid = self.mp3_tv.identify_row(e.y)
        m = re.fullmatch(r"a(\d+)(?:t(\d+))?", iid or "")
        if not m:
            return
        al = self.albums[int(m[1])]
        if m[2] is None:
            name = simpledialog.askstring(APP, "Album folder name:", initialvalue=al["name"], parent=self.root)
            if name and name.strip():
                al["name"] = name.strip()
                artist = simpledialog.askstring(APP, "Album artist (blank = none):", initialvalue=al["artist"], parent=self.root)
                if artist is not None:
                    al["artist"] = artist.strip()
        else:
            t = al["tracks"][int(m[2])]
            name = simpledialog.askstring(APP, "Song title:", initialvalue=t["title"], parent=self.root)
            if name and name.strip():
                t["title"] = name.strip()
        self.mp3_refresh([iid])
        return "break"

    # ---- Data CD
    def data_add(self, path: Path):
        if path.is_dir():
            files = [p for p in path.rglob("*") if p.is_file()]
            size = sum(p.stat().st_size for p in files)
            sectors = sum(discs.sectors_for(p.stat().st_size) for p in files)
            item = {"path": str(path), "name": path.name, "size": size, "sectors": sectors, "files": len(files),
                    "kind": f"Folder ({len(files)} files)"}
        else:
            size = path.stat().st_size
            item = {"path": str(path), "name": path.name, "size": size, "sectors": discs.sectors_for(size), "files": 1,
                    "kind": "File"}
        self.data.append(item)

    def data_add_files(self):
        files = filedialog.askopenfilenames(parent=self.root, title="Add files to the data CD", initialdir=str(desktop()))
        for f in files:
            self.data_add(Path(f))
        self.data_refresh()

    def data_add_folder(self):
        d = filedialog.askdirectory(parent=self.root, title="Add a folder (it goes on the CD with everything inside it)",
                                    initialdir=str(desktop()))
        if d:
            self.root.config(cursor="watch")
            self.root.update()
            try:
                self.data_add(Path(d))
            finally:
                self.root.config(cursor="")
            self.data_refresh()

    def data_refresh(self):
        tv = self.data_tv
        tv.delete(*tv.get_children())
        for i, it in enumerate(self.data):
            tv.insert("", "end", iid=str(i), text=it["name"], values=(it["kind"], fmt_mb(it["size"]), it["path"]))
        sectors = sum(it["sectors"] for it in self.data) + sum(it["files"] for it in self.data) // 20 + 40
        cap = discs.CD80_SECTORS
        txt = (f"{len(self.data)} items, {sum(it['files'] for it in self.data)} files  -  about {fmt_mb(sectors * 2048)} "
               f"of {fmt_mb(cap * 2048)} ({sectors * 100 // cap}%)")
        if sectors > cap:
            txt += "   <-- TOO BIG for one CD"
        self.data_total["text"] = txt

    def data_remove(self):
        for i in sorted((int(i) for i in self.data_tv.selection()), reverse=True):
            del self.data[i]
        self.data_refresh()

    def data_clear(self):
        self.data.clear()
        self.data_refresh()

    def data_rename(self, e):
        iid = self.data_tv.identify_row(e.y)
        if not iid:
            return
        it = self.data[int(iid)]
        name = simpledialog.askstring(APP, "Name on the CD:", initialvalue=it["name"], parent=self.root)
        if name and name.strip():
            it["name"] = safe_name(name.strip())
            self.data_refresh()
        return "break"

    def data_entries(self, items):
        entries = []
        for it in items:
            p = Path(it["path"])
            if p.is_file():
                entries.append(((it["name"],), p))
            else:
                for f in sorted(x for x in p.rglob("*") if x.is_file()):
                    entries.append(((it["name"],) + f.relative_to(p).parts, f))
        return entries

    # ---- Disc image
    def image_choose(self):
        f = filedialog.askopenfilename(parent=self.root, title="Choose a disc image",
                                       initialdir=str(self.iso_dir if self.iso_dir.exists() else desktop()),
                                       filetypes=[("Disc images", "*.iso *.cue *.bin"), ("All files", "*.*")])
        if not f:
            return
        try:
            src = discs.ImageSource(f)
        except Exception as e:
            messagebox.showerror(APP, f"Can't use this image:\n\n{e}", parent=self.root)
            return
        self.image = src
        lines = [f"File:  {src.path}", f"Type:  {src.kind}    Size:  {fmt_mb(src.nbytes)} ({src.sectors:,} sectors)"
                 + ("    <-- TOO BIG for an 80-minute CD-R" if src.sectors > discs.CD80_SECTORS else "")]
        if src.is_iso9660:
            lines.append(f"Disc name:  {src.label or '(none)'}    Bootable:  {'yes' if src.bootable else 'no'}")
        else:
            lines.append("WARNING: no ISO 9660 file system found; this may not be a CD image (or it is a Mac/UDF-only image).")
        lines += src.notes
        self.image_info["text"] = "\n".join(lines)

    # ---- burning: common
    def burn_opts(self):
        sp = self.v_speed.get()
        return {"dummy": self.v_dummy.get(), "speed": 0 if sp == "Auto" else int(sp.rstrip("x")),
                "verify": self.v_verify.get(), "erase": self.v_erase.get()}

    @staticmethod
    def opt_args(opts):
        return (" dummy" if opts["dummy"] else "") + (f" speed={opts['speed']}" if opts["speed"] else "")

    def disc_info(self):
        rc, out, err = self.agent("discinfo", timeout=90)
        text = out + err
        d = {"raw": text}
        d["nodisc"] = bool(re.search(r"medium not present|no disk|no media|cannot load media", text, re.I))
        m = re.search(r"Mounted media type:\s*(.+)", text)
        d["media"] = m[1].strip() if m else ""
        m = re.search(r"disk status:\s*(\w+)", text, re.I)
        d["status"] = m[1].lower() if m else None
        d["erasable"] = bool(re.search(r"Disk Is erasable", text)) or d["media"].upper().endswith("RW")
        m = re.search(r"Remaining writable size:\s*(\d+)", text)
        d["remaining"] = int(m[1]) if m else None
        return d

    def disc_info_button(self):
        def f():
            self.progress(0.5, "Asking the drive...")
            d = self.disc_info()
            self.log("[discinfo]\n" + d["raw"].strip()[-1500:])
            if d["nodisc"]:
                msg = "No disc in the drive."
            else:
                st = {"empty": "blank", "incomplete": "partly written (open)", "complete": "written and closed"}
                msg = f"Disc: {d['media'] or 'unknown type'}\nStatus: {st.get(d['status'], d['status'] or 'unknown')}"
                if d["remaining"]:
                    r = d["remaining"]
                    msg += f"\nRoom: {fmt_mb(r * 2048)} of data, or {fmt_time(r / 75)} of audio"
                if d["erasable"] and d["status"] not in (None, "empty"):
                    msg += "\n\nIt's a CD-RW: 'Erase CD-RW' makes it blank again."
                elif d["status"] == "complete":
                    msg += "\n\nCD-Rs can only be written once."
            self.progress(1, "Disc checked")
            self.ui(messagebox.showinfo, APP, msg, parent=self.root)
        self.task("Disc info", f)

    def erase_rw(self):
        ans = messagebox.askyesnocancel(APP, "Erase the CD-RW in the laptop's drive?\n\n"
                                             "Yes = quick erase (about a minute)\nNo = full erase (10-20 minutes; "
                                             "use if a quick-erased disc gives trouble)", parent=self.root)
        if ans is None:
            return
        self.task("Erase CD-RW", self._blank, "fast" if ans else "all")

    def _blank(self, mode="fast"):
        self.log(f"Erasing CD-RW ({mode})")
        rc, out, err = self.agent_wait(f"blank {mode}", label="Erasing the CD-RW")
        self.log("[cdrecord] " + (out + err).strip()[-800:])
        if rc != 0:
            raise RuntimeError("Erasing failed. Is it a CD-RW? (CD-Rs can't be erased.) See the Log tab.")
        self.progress(1, "CD-RW erased")

    def prepare_disc(self, need_sectors, opts, what="data"):
        st = self.refresh_status()
        if st.get("cd") != "1":
            raise RuntimeError("The laptop has no CD drive right now (is the floppy drive in the drive bay?).")
        self.progress(0.01, "Checking the disc in the drive...")
        d = self.disc_info()
        if d["nodisc"]:
            raise RuntimeError("No disc in the laptop's CD drive. Put in a blank CD-R and try again.")
        if d["status"] not in (None, "empty"):
            if d["erasable"]:
                if not (opts["erase"] or self.ask("askyesno", APP, "The disc in the drive is a CD-RW with something on it.\n\n"
                                                                   "Erase it (quick, about a minute) and then burn?")):
                    raise Cancelled()
                self._blank("fast")
                d = self.disc_info()
            else:
                raise RuntimeError(f"The CD-R in the drive has already been written ({d['status']}). "
                                   "CD-Rs can only be written once; put in a blank one.")
        cap = d["remaining"] or discs.CD80_SECTORS
        if need_sectors > cap:
            have = fmt_time(cap / 75) if what == "audio" else fmt_mb(cap * 2048)
            need = fmt_time(need_sectors / 75) if what == "audio" else fmt_mb(need_sectors * 2048)
            raise RuntimeError(f"It doesn't fit: it needs {need}, the disc holds {have}.")
        if d["media"]:
            self.log(f"Disc: {d['media']}, {d['status']}, room {d['remaining']} sectors")

    def cdrecord_output(self, p, ntracks, lo, hi):
        """Show cdrecord's progress (lo..hi of the progress bar). Returns when cdrecord exits."""
        buf, last = b"", ""
        while True:
            ch = p.stdout.read(1)
            if not ch:
                break
            if ch not in (b"\r", b"\n"):
                buf += ch
                continue
            line = buf.decode(errors="replace").strip()
            buf = b""
            if not line:
                continue
            m = re.match(r"Track\s+(\d+):\s+(\d+)\s+of\s+(\d+)\s+MB written", line)
            if m:
                tno, a, b = int(m[1]), int(m[2]), max(1, int(m[3]))
                frac = ((tno - 1) + a / b) / ntracks
                what = f"track {tno}/{ntracks}" if ntracks > 1 else "disc"
                self.progress(lo + (hi - lo) * frac,
                              f"Burning {what}: {a}/{b} MB   {line[line.find('['):] if '[' in line else ''}")
                continue
            if line != last:
                self.log(f"[cdrecord] {line}")
                last = line
                if "Fixating" in line:
                    self.progress(hi, "Finishing the disc (fixating)...")
                elif "starting real write" in line.lower() or "Last chance" in line:
                    self.progress(lo, "Starting to burn...")
        return p.wait()

    def burn_stream(self, chunks, sectors, opts, lo=0.05):
        """Stream an ISO image to the laptop's burner (nothing is stored on the laptop)."""
        self.prepare_disc(sectors, opts)
        self.log(f"Burning {fmt_mb(sectors * 2048)} data" + (" (TEST RUN, laser off)" if opts["dummy"] else ""))
        p = self.popen(ssh_cmd(f"burndata {sectors}s" + self.opt_args(opts)),
                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        res = {}
        reader = threading.Thread(target=lambda: res.update(rc=self.cdrecord_output(p, 1, lo, 0.9)), daemon=True)
        reader.start()
        h = hashlib.md5()
        sent = 0
        try:
            for c in chunks:
                self.check()
                p.stdin.write(c)
                h.update(c)
                sent += len(c)
            p.stdin.close()
        except (BrokenPipeError, OSError):
            pass                                    # cdrecord stopped early; its exit code tells why
        reader.join()
        self.check()
        rc = res.get("rc", p.wait())
        if rc != 0 or sent < sectors * 2048:
            raise RuntimeError(f"cdrecord reported an error (exit {rc}). See the Log tab.\n"
                               "A CD-R that failed part-way can't be reused.")
        if opts["dummy"]:
            self.progress(1, "Test run finished OK")
            self.instruct("Test run OK: the drive accepted everything. Untick 'Test run' to burn for real.")
            return
        if opts["verify"]:
            self.verify(sectors, h.hexdigest())
        self.agent("eject", timeout=30)
        self.progress(1, "CD burned")
        self.instruct("CD burned" + (" and checked: it matches perfectly." if opts["verify"] else ".") + " Ejected.")

    def verify(self, sectors, md5):
        for attempt in (1, 2):
            self.progress(0.92, "Checking the disc (reading it all back)...")
            rc, out, err = self.agent_wait(f"verify {sectors}", label="Checking the disc (reading it back)", frac=0.95)
            got = (out.split() or [""])[0]
            if got == md5:
                self.log(f"Verify OK ({md5})")
                return
            self.log(f"Verify attempt {attempt}: disc md5 {got or '?'} vs sent {md5}. {err.strip()[-200:]}")
            if attempt == 1:
                self.agent("eject", timeout=30)
                if not self.ask("askokcancel", APP, "To check the new disc the drive has to reload it.\n\n"
                                                    "Push the tray back in, wait about 10 seconds, then click OK."):
                    self.log("Verify skipped")
                    return
                self.sleep(3)
        raise RuntimeError("Check FAILED: what's on the disc doesn't match what was sent.\n"
                           "Try another blank, a lower speed (8x or 16x), or a different brand of CD-R.")

    # ---- burning: per mode
    def burn(self):
        mode = self.v_mode.get()
        opts = self.burn_opts()
        if mode == "audio":
            self.burn_audio(opts)
        elif mode == "mp3":
            self.burn_mp3(opts, None)
        elif mode == "data":
            self.burn_data(opts, None)
        else:
            if not self.image:
                messagebox.showinfo(APP, "Choose an image file first.", parent=self.root)
                return
            src = self.image
            if src.sectors > discs.CD80_SECTORS:
                messagebox.showerror(APP, f"This image is {fmt_mb(src.nbytes)}; a CD-R holds about 700 MB "
                                          "(it's probably a DVD image).", parent=self.root)
                return
            if not messagebox.askokcancel(APP, f"Burn {src.path.name} ({fmt_mb(src.nbytes)})"
                                          f"{' as a TEST RUN' if opts['dummy'] else ''}?\n\nPut a blank CD-R in the laptop first.",
                                          parent=self.root):
                return
            self.task("Burn image", lambda: self.burn_stream(src.chunks(), src.sectors, opts))

    def burn_to_iso(self):
        mode = self.v_mode.get()
        label = self.v_mp3_label.get() if mode == "mp3" else self.v_data_label.get()
        self.iso_dir.mkdir(parents=True, exist_ok=True)
        dest = filedialog.asksaveasfilename(parent=self.root, title="Save the disc as an .iso file",
                                            initialdir=str(self.iso_dir), initialfile=safe_name(label, "Disc") + ".iso",
                                            defaultextension=".iso", filetypes=[("Disc image", "*.iso")])
        if not dest:
            return
        (self.burn_mp3 if mode == "mp3" else self.burn_data)(self.burn_opts(), Path(dest))

    def burn_audio(self, opts):
        if not FFMPEG:
            messagebox.showerror(APP, "ffmpeg was not found. Install it with:  winget install Gyan.FFmpeg", parent=self.root)
            return
        if not self.mix:
            messagebox.showinfo(APP, "Add some songs first.", parent=self.root)
            return
        if len(self.mix) > 99:
            messagebox.showerror(APP, "An audio CD holds at most 99 tracks.", parent=self.root)
            return
        total = sum(m["dur"] + 2 for m in self.mix)
        if total > CD_MAX_SEC:
            messagebox.showerror(APP, f"The mix is {fmt_time(total)}; an 80-minute CD-R holds {fmt_time(CD_MAX_SEC)}.\n\n"
                                      "Tip: an MP3 CD holds 5+ hours, if your player reads MP3 CDs.", parent=self.root)
            return
        if not messagebox.askokcancel(APP, f"Burn {len(self.mix)} songs ({fmt_time(total)})"
                                      f"{' as a TEST RUN (laser off)' if opts['dummy'] else ''}?\n\nPut a blank CD-R in the laptop's drive first.",
                                      parent=self.root):
            return
        self.task("Burn audio CD", self._burn_audio, [dict(m) for m in self.mix], opts)

    def _burn_audio(self, mix, opts):
        total = sum(m["dur"] + 2 for m in mix)
        self.prepare_disc(int(total * 75), opts, what="audio")
        work = Path(tempfile.gettempdir()) / "LaptopStation" / "burn"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        wavs = []
        for i, m in enumerate(mix, 1):
            self.check()
            self.progress(0.15 * (i - 1) / len(mix), f"Converting {i}/{len(mix)}: {m['title']}")
            out = work / f"{i:02d}.wav"
            r = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-i", m["path"], "-vn", "-map_metadata", "-1",
                                "-flags", "+bitexact", "-fflags", "+bitexact", "-ar", "44100", "-ac", "2", "-sample_fmt", "s16",
                                "-f", "wav", "-y", str(out)], capture_output=True, creationflags=NOWIN)
            if r.returncode != 0:
                raise RuntimeError(f"Could not convert {m['path']}:\n{r.stderr.decode(errors='replace')[-400:]}")
            wavs.append(out)
        need = sum(w.stat().st_size for w in wavs)
        room = self.mem_kb * 1024 - 48 * 2**20
        if need > room:
            raise RuntimeError(f"The mix needs {need // 2**20} MB but the laptop only has about {max(0, room) // 2**20} MB free.\n"
                               f"Remove about {fmt_time((need - room) / WAV_BPS)} of songs and try again.")
        rc, out, err = self.agent("burnclear")
        if rc != 0:
            raise RuntimeError(err or out)
        sent = 0
        for w in wavs:
            self.check()
            p = self.popen(ssh_cmd(f"put {w.name}"), stdin=subprocess.PIPE, stderr=subprocess.PIPE)
            perr = []
            tdr = drain(p.stderr, perr)
            with open(w, "rb") as fh:
                while True:
                    chunk = fh.read(256 * 1024)
                    if not chunk:
                        break
                    p.stdin.write(chunk)
                    sent += len(chunk)
                    self.progress(0.15 + 0.3 * sent / need, f"Sending to the laptop: {sent // 2**20} / {need // 2**20} MB")
                    self.check()
            p.stdin.close()
            if p.wait() != 0:
                tdr.join(2)
                raise RuntimeError(f"Sending {w.name} failed: {b''.join(perr).decode(errors='replace')[-300:]}")
        shutil.rmtree(work, ignore_errors=True)
        self.log("Burning audio CD" + (" (TEST RUN, laser off)" if opts["dummy"] else ""))
        p = self.popen(ssh_cmd("burn" + self.opt_args(opts)), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        rc = self.cdrecord_output(p, len(wavs), 0.45, 0.98)
        self.check()
        self.agent("burnclear")
        if rc != 0:
            raise RuntimeError(f"cdrecord reported an error (exit {rc}). See the Log tab. Is the disc a blank CD-R?")
        if opts["dummy"]:
            self.progress(1, "Test run finished OK")
            self.instruct("Test run OK. Untick 'Test run' to burn for real.")
            return
        self.agent("eject", timeout=30)
        self.progress(1, "CD burned")
        self.instruct("Audio CD burned and ejected.")

    def burn_mp3(self, opts, save_to):
        if not FFMPEG:
            messagebox.showerror(APP, "ffmpeg was not found. Install it with:  winget install Gyan.FFmpeg", parent=self.root)
            return
        albums = [dict(al, tracks=list(al["tracks"])) for al in self.albums if al["tracks"]]
        if not albums:
            messagebox.showinfo(APP, "Add some songs first.", parent=self.root)
            return
        if len(albums) > 99:
            messagebox.showerror(APP, "Keep it to 99 albums or fewer (most players' limit).", parent=self.root)
            return
        names = [f"{i:02d} - {self.album_display(al)}" for i, al in enumerate(albums, 1)]
        kbps = int(self.v_kbps.get())
        settings = {"kbps": kbps, "cover": self.v_mp3_cover.get(), "label": self.v_mp3_label.get(), "names": names}
        if not save_to:
            n = sum(len(al["tracks"]) for al in albums)
            if not messagebox.askokcancel(APP, f"Make an MP3 CD with {len(albums)} album folders ({n} songs, {kbps} kbps)"
                                          f"{' as a TEST RUN' if opts['dummy'] else ''}?\n\nPut a blank CD-R in the laptop first. "
                                          "Converting takes a minute or two before burning starts.", parent=self.root):
                return
        self.task("MP3 CD", self._burn_mp3, albums, settings, opts, save_to)

    def _burn_mp3(self, albums, s, opts, save_to):
        work = Path(tempfile.gettempdir()) / "LaptopStation" / "mp3"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            jobs = []
            for ai, (al, dname) in enumerate(zip(albums, s["names"]), 1):
                width = 3 if len(al["tracks"]) > 99 else 2
                for ti, t in enumerate(al["tracks"], 1):
                    fname = f"{ti:0{width}d} - {safe_name(t['title'], 'Track')}.mp3"
                    out = work / f"{ai:02d}" / f"{ti:03d}.mp3"
                    out.parent.mkdir(exist_ok=True)
                    tags = {"title": t["title"], "artist": t["artist"] or al["artist"], "album": al["name"],
                            "album_artist": al["artist"], "track": f"{ti}/{len(al['tracks'])}", "date": t["year"]}
                    jobs.append((t["path"], out, tags, (safe_name(dname), fname)))
            done = [0]
            lock = threading.Lock()

            def encode(job):
                src, out, tags, _ = job
                if self.cancel.is_set():
                    return "cancelled"
                cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-i", src]
                cover = find_cover(Path(src).parent) if s["cover"] else None
                if cover:
                    cmd += ["-i", str(cover), "-map", "0:a:0", "-map", "1:v", "-c:v", "copy",
                            "-disposition:v", "attached_pic", "-metadata:s:v", "comment=Cover (front)"]
                else:
                    cmd += ["-map", "0:a:0"]
                cmd += ["-map_metadata", "-1", "-c:a", "libmp3lame", "-b:a", f"{s['kbps']}k", "-ar", "44100", "-ac", "2",
                        "-id3v2_version", "3", "-write_id3v1", "1"]
                for k, v in tags.items():
                    if v:
                        cmd += ["-metadata", f"{k}={v}"]
                cmd += ["-f", "mp3", "-y", str(out)]
                p = self.popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                err = p.communicate()[1]
                with lock:
                    done[0] += 1
                    self.progress(0.4 * done[0] / len(jobs), f"Converting to MP3: {done[0]} / {len(jobs)}")
                if p.returncode != 0:
                    return f"{Path(src).name}: {err.decode(errors='replace').strip()[-300:]}"
                return None

            self.log(f"Converting {len(jobs)} songs to MP3 at {s['kbps']} kbps")
            with ThreadPoolExecutor(max_workers=max(1, min(6, (os.cpu_count() or 2) - 1))) as pool:
                errors = [e for e in pool.map(encode, jobs) if e]
            self.check()
            if errors:
                raise RuntimeError("Some songs could not be converted:\n" + "\n".join(errors[:5]))
            entries = [(parts, out) for _, out, _, parts in jobs]
            self.make_iso_and_burn(entries, s["label"], opts, save_to, work, lo=0.4)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def burn_data(self, opts, save_to):
        if not self.data:
            messagebox.showinfo(APP, "Add some files or folders first.", parent=self.root)
            return
        if not save_to and not messagebox.askokcancel(APP, f"Burn {len(self.data)} item(s) to a data CD"
                                                      f"{' as a TEST RUN' if opts['dummy'] else ''}?\n\n"
                                                      "Put a blank CD-R in the laptop first.", parent=self.root):
            return
        items = [dict(it) for it in self.data]
        label = self.v_data_label.get()

        def run():
            work = Path(tempfile.gettempdir()) / "LaptopStation" / "data"
            shutil.rmtree(work, ignore_errors=True)
            work.mkdir(parents=True)
            try:
                self.progress(0.02, "Listing files...")
                self.make_iso_and_burn(self.data_entries(items), label, opts, save_to, work, lo=0.02)
            finally:
                shutil.rmtree(work, ignore_errors=True)
        self.task("Data CD", run)

    def make_iso_and_burn(self, entries, label, opts, save_to, work, lo):
        est = discs.estimate_sectors(entries)
        if est > discs.CD80_SECTORS:
            raise RuntimeError(f"That's about {fmt_mb(est * 2048)}; a CD-R holds about {fmt_mb(discs.CD80_SECTORS * 2048)}.")
        if not save_to:
            self.prepare_disc(est, opts)           # fail early (no disc / used CD-R) before building the image
        iso = Path(save_to) if save_to else work / "disc.iso"
        part = iso.with_name(iso.name + ".part")
        span = 0.15 if not save_to else 1 - lo

        def prog(d, t):
            self.check()
            self.progress(lo + span * d / max(1, t), f"Building the disc image: {fmt_mb(d)} / {fmt_mb(t)}")
        self.log(f"Building disc image ({len(entries)} files, label {discs.volume_label(label)})")
        try:
            discs.build_iso(entries, part, label, progress=prog)
            os.replace(part, iso)
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        if save_to:
            self.log(f"Saved {iso}")
            self.progress(1, f"Saved {iso.name}")
            self.instruct(f"Disc image saved: {iso}  (double-click it in Windows to look inside)")
            return
        src = discs.ImageSource(iso)
        self.burn_stream(src.chunks(), src.sectors, opts, lo=lo + span)

    # ---- Floppy: Mavica
    def next_disk_number(self):
        n = 1
        if self.photo_dir.exists():
            for p in self.photo_dir.iterdir():
                m = re.match(r"Disk (\d+)", p.name)
                if m:
                    n = max(n, int(m[1]) + 1)
        return n

    def pick_photo_dir(self):
        d = filedialog.askdirectory(parent=self.root, title="Where should the photos go?", initialdir=str(self.photo_dir))
        if d:
            self.photo_dir = Path(d)
            self.v_photo_dir.set(d)
            self.v_disk.set(self.next_disk_number())
            self.save_settings()

    def fd_kb(self):
        return 720 if self.v_fd_size.get().startswith("720") else 1440

    def copy_floppy(self):
        o = {"n": int(self.v_disk.get()), "naming": self.v_fd_naming.get(), "filter": self.v_fd_filter.get(),
             "rename": self.v_fd_rename.get(), "autoinc": self.v_fd_autoinc.get(), "open": self.v_fd_open.get(),
             "erase": self.v_fd_erase.get(), "base": self.photo_dir}
        self.save_settings()
        self.task("Copy floppy", self._copy_floppy, o)

    @staticmethod
    def fd_filter(kind):
        if kind.startswith("Photos only"):
            exts = (".jpg", ".jpeg")
        elif kind.startswith("Photos and"):
            exts = (".jpg", ".jpeg", ".mpg", ".mpeg", ".avi", ".mov", ".tif", ".tiff", ".bmp")
        else:
            return lambda name: True
        return lambda name: name.lower().endswith(exts)

    def floppy_extract(self, dest: Path, keep=lambda name: True, label="Reading floppy"):
        """Stream the floppy's files into dest. Existing files are never overwritten (renamed ' (2)')."""
        p = self.popen(ssh_cmd("floppy"), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        perr = []
        tdr = drain(p.stderr, perr)
        count, size, err = 0, 0, None
        try:
            with tarfile.open(fileobj=p.stdout, mode="r|") as tf:
                for m in tf:
                    self.check()
                    if m.isdir():
                        tf.extract(m, dest, filter="data")
                    elif m.isfile() and keep(m.name):
                        target = dest / m.name
                        if target.exists():
                            m.name = str(unique_path(target).relative_to(dest)).replace("\\", "/")
                        tf.extract(m, dest, filter="data")
                        count += 1
                        size += m.size
                        self.progress(min(0.95, 0.1 + size / 1474560), f"{label}: {count} files ({size // 1024} KB)")
        except tarfile.TarError as e:
            err = e
        rc = p.wait()
        tdr.join(2)
        msg = b"".join(perr).decode(errors="replace").strip()
        return count, size, rc == 0 and not err, msg or (str(err) if err else "")

    def _copy_floppy(self, o):
        n, base = o["n"], Path(o["base"])
        base.mkdir(parents=True, exist_ok=True)
        if o["naming"] == "Disk 01":
            final = base / f"Disk {n:02d}"
            if final.exists() and any(final.iterdir()):
                raise RuntimeError(f"{final} already has files. Change the disk number.")
        tmp = base / f".incoming disk {n:02d}"
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir()
        self.progress(0.1, f"Reading floppy (disk {n:02d})... this takes about a minute")
        try:
            count, size, ok, msg = self.floppy_extract(tmp, self.fd_filter(o["filter"]), f"Disk {n:02d}")
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        files = [f for f in tmp.rglob("*") if f.is_file()]
        if count == 0:
            shutil.rmtree(tmp, ignore_errors=True)
            raise RuntimeError(msg or "Nothing was copied (the disk is empty, or nothing matched the 'Copy' choice).")
        photos = [f for f in files if f.suffix.lower() in (".jpg", ".jpeg")]
        day = time.strftime("%Y-%m-%d", time.localtime(min(f.stat().st_mtime for f in (photos or files))))
        name = {"Disk 01": f"Disk {n:02d}", "Disk 01 - 2003-06-14": f"Disk {n:02d} - {day}"}.get(o["naming"], day)
        dest = base / name
        if dest.exists() and not any(dest.iterdir()):
            dest.rmdir()
        dest = unique_path(dest)
        tmp.rename(dest)
        if o["rename"]:
            for f in sorted(dest.rglob("*")):
                if f.is_file() and f.suffix.lower() in (".jpg", ".jpeg"):
                    stamp = time.strftime("%Y-%m-%d %H.%M.%S", time.localtime(f.stat().st_mtime))
                    f.rename(unique_path(f.with_name(stamp + ".jpg")))
        nphotos = len([f for f in dest.rglob("*") if f.suffix.lower() in (".jpg", ".jpeg")])
        warn = "" if ok else "  WARNING: some files could not be read. Try again or save a disk image."
        self.log(f"Floppy disk {n:02d}: {count} files ({nphotos} photos) -> {dest}{warn} {msg}")
        self.post(self.fd_result.configure, {"text": f"Disk {n:02d}: {nphotos} photos, {count} files in total -> {dest}{warn}"})
        if o["autoinc"]:
            self.post(self.v_disk.set, n + 1)
        if o["open"]:
            open_path(dest)
        if o["erase"] and ok and self.ask("askyesno", APP, f"Copied {count} files from disk {n:02d} without errors.\n\n"
                                                           "Erase the floppy now so the camera can use it again?"):
            rc, out, err = self.agent("floppyerase", timeout=120)
            if rc != 0:
                raise RuntimeError("Erasing failed: " + (err or out).strip()[-300:])
            self.log(f"Disk {n:02d} erased")
        self.progress(1, f"Disk {n:02d} copied. Insert the next disk.")

    def image_floppy_mavica(self):
        n = int(self.v_disk.get())
        self.photo_dir.mkdir(parents=True, exist_ok=True)
        dest = self.photo_dir / f"Disk {n:02d}.img"
        if dest.exists():
            messagebox.showerror(APP, f"{dest} already exists. Change the disk number.", parent=self.root)
            return
        self.task("Save disk image", self._image_floppy, dest, 1440)

    def _image_floppy(self, dest: Path, kb):
        total = FLOPPY_BYTES[kb]
        self.progress(0.02, "Imaging floppy (unreadable sectors are filled with zeros; can take several minutes)...")
        p = self.popen(ssh_cmd("floppyimg" + (" 720" if kb == 720 else "")), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        got = 0
        part = dest.with_name(dest.name + ".part")
        with open(part, "wb") as fh:
            while True:
                chunk = p.stdout.read(16384)
                if not chunk:
                    break
                fh.write(chunk)
                got += len(chunk)
                self.progress(got / total, f"Imaging: {got // 1024} / {total // 1024} KB")
                self.check()
        p.wait()
        if got == 0:
            part.unlink(missing_ok=True)
            raise RuntimeError("Nothing could be read. Is there a disk in the floppy drive?")
        os.replace(part, dest)
        if got < total:
            self.log(f"Image is short ({got} bytes); disk may be badly damaged")
        self.log(f"Saved {dest}. Open it with 7-Zip to pull out the files.")
        self.post(self.fd_result.configure, {"text": f"Image saved: {dest} (open it with 7-Zip)"})
        self.progress(1, "Disk image saved")

    # ---- Floppy: any disk
    def floppy_list(self):
        def f():
            self.progress(0.3, "Reading the floppy's directory...")
            rc, out, err = self.agent("floppyls", timeout=180)
            if rc != 0:
                raise RuntimeError((err or out).strip()[-300:])
            files, space = out.split("== space")[0], out.split("== space")[-1].split()
            lines = []
            for ln in files.splitlines():
                parts = ln.split(None, 8)
                if len(parts) == 9 and parts[0].startswith("-"):
                    lines.append(f"{int(parts[4]):>10,}  {parts[5]} {parts[6]} {parts[7]:>5}  {parts[8][2:]}")
            head = f"{len(lines)} files"
            if len(space) >= 4:
                head += f"   |   used {space[2]} KB, free {space[3]} KB of {space[1]} KB"
            self.progress(1, head)
            self.post(self.show_text, "What's on the floppy", head + "\n\n" + ("\n".join(lines) or "(empty)"))
        self.task("List floppy", f)

    def show_text(self, title, text):
        w = tk.Toplevel(self.root)
        w.title(title)
        w.geometry("640x420")
        t = tk.Text(w, wrap="none", font=("Consolas", 10))
        t.insert("1.0", text)
        t.configure(state="disabled")
        t.pack(fill="both", expand=True)

    def floppy_copy_any(self):
        d = filedialog.askdirectory(parent=self.root, title="Copy the floppy's files into which folder?", initialdir=str(desktop()))
        if not d:
            return

        def f():
            dest = Path(d)
            count, size, ok, msg = self.floppy_extract(dest, label="Copying")
            if count == 0:
                raise RuntimeError(msg or "The floppy is empty.")
            warn = "" if ok else "  WARNING: some files could not be read."
            self.log(f"Copied {count} files ({size // 1024} KB) to {dest}{warn}")
            self.post(self.fd_result.configure, {"text": f"Copied {count} files to {dest}{warn}"})
            self.progress(1, f"Copied {count} files")
        self.task("Copy floppy", f)

    def floppy_put(self):
        files = filedialog.askopenfilenames(parent=self.root, title="Files to put onto the floppy", initialdir=str(desktop()))
        if not files:
            return
        total = sum(Path(f).stat().st_size for f in files)
        if total > 1457664:
            messagebox.showerror(APP, f"That's {total // 1024} KB; a 1.44 MB floppy holds at most 1,423 KB.", parent=self.root)
            return

        def f():
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT, encoding="iso-8859-1") as tf:
                for src in files:
                    tf.add(src, arcname=discs.fat_safe_name(Path(src).name), recursive=False)
            data = buf.getvalue()
            self.progress(0.2, f"Writing {len(files)} file(s) to the floppy...")
            p = self.popen(ssh_cmd("floppyput"), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            out, err = p.communicate(data)
            self.check()
            if p.returncode != 0:
                raise RuntimeError(err.decode(errors="replace").strip()[-400:] or "Writing failed.")
            space = out.decode(errors="replace").split()
            free = f"; {space[3]} KB free" if len(space) >= 4 else ""
            self.log(f"Put {len(files)} file(s) onto the floppy{free}")
            self.post(self.fd_result.configure, {"text": f"{len(files)} file(s) written to the floppy{free}"})
            self.progress(1, "Files written")
        self.task("Put files on floppy", f)

    def floppy_erase(self):
        if not messagebox.askyesno(APP, "Delete EVERY file on the floppy in the laptop?", parent=self.root):
            return

        def f():
            self.progress(0.4, "Erasing...")
            rc, out, err = self.agent("floppyerase", timeout=120)
            if rc != 0:
                raise RuntimeError((err or out).strip()[-300:])
            self.progress(1, "Floppy erased")
            self.post(self.fd_result.configure, {"text": "Floppy erased (all files deleted)."})
        self.task("Erase floppy", f)

    def floppy_save_image(self):
        kb = self.fd_kb()
        dest = filedialog.asksaveasfilename(parent=self.root, title="Save the floppy as a disk image",
                                            initialdir=str(desktop()), initialfile="floppy.img", defaultextension=".img",
                                            filetypes=[("Floppy image", "*.img *.ima")])
        if dest:
            self.task("Save disk image", self._image_floppy, Path(dest), kb)

    def floppy_write_image(self):
        src = filedialog.askopenfilename(parent=self.root, title="Choose a floppy image to write",
                                         initialdir=str(desktop()),
                                         filetypes=[("Floppy images", "*.img *.ima *.flp *.vfd *.dsk"), ("All files", "*.*")])
        if not src:
            return
        size = Path(src).stat().st_size
        kb = {v: k for k, v in FLOPPY_BYTES.items()}.get(size)
        if not kb:
            messagebox.showerror(APP, f"That file is {size:,} bytes. Only 1.44 MB (1,474,560) and 720 KB (737,280) "
                                      "floppy images can be written.", parent=self.root)
            return
        if not messagebox.askyesno(APP, f"Write {Path(src).name} ({kb} KB) to the floppy?\n\n"
                                        "EVERYTHING on the floppy will be replaced.", parent=self.root):
            return
        self.task("Write disk image", self._write_floppy, Path(src).read_bytes(), kb, "Writing the image")

    def _write_floppy(self, data, kb, label):
        p = self.popen(ssh_cmd("floppywrite" + (" 720" if kb == 720 else "")), stdin=subprocess.PIPE,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        perr = []
        tdr = drain(p.stderr, perr)
        sent = 0
        try:
            for i in range(0, len(data), 9216):
                self.check()
                p.stdin.write(data[i:i + 9216])
                sent += 9216
                self.progress(min(1, sent / len(data)) * 0.9, f"{label}: {min(sent, len(data)) // 1024} / {len(data) // 1024} KB")
            p.stdin.close()
        except (BrokenPipeError, OSError):
            pass
        rc = p.wait()
        tdr.join(2)
        if rc != 0:
            raise RuntimeError(b"".join(perr).decode(errors="replace").strip()[-300:] or "Writing to the floppy failed.")
        self.progress(1, f"{label}: done")

    def floppy_format(self):
        kb, label, low = self.fd_kb(), self.v_fd_label.get().strip(), self.v_fd_lowlevel.get()
        if not messagebox.askyesno(APP, f"Format the floppy as {('1.44 MB' if kb == 1440 else '720 KB')} DOS"
                                        f"{' (full low-level format)' if low else ''}?\n\nEVERYTHING on it will be erased.",
                                   parent=self.root):
            return

        def f():
            if low:
                self.log("Low-level formatting the floppy")
                rc, out, err = self.agent_wait("fdformat" + (" 720" if kb == 720 else ""), label="Low-level formatting")
                self.log("[fdformat] " + (out + err).strip()[-500:])
                if rc != 0:
                    raise RuntimeError("Low-level format failed (write-protected? wrong disk type?).\n" + (out + err).strip()[-300:])
            img = discs.fat12_image(kb, label)
            self._write_floppy(img[:discs.fat12_system_sectors(kb) * 512], kb, "Formatting")
            self.log(f"Floppy formatted ({kb} KB, name '{label or 'NO NAME'}')")
            self.post(self.fd_result.configure, {"text": f"Floppy formatted ({kb} KB). It's empty and ready to use."})
        self.task("Format floppy", f)

    # ---- misc
    def open_dir(self, d: Path):
        d.mkdir(parents=True, exist_ok=True)
        open_path(d)

    def save_settings(self):
        c = dict(self.cfg)
        c.update({"photo_dir": str(self.photo_dir), "fd_naming": self.v_fd_naming.get(), "fd_filter": self.v_fd_filter.get(),
             "fd_rename": self.v_fd_rename.get(), "fd_autoinc": self.v_fd_autoinc.get(), "fd_open": self.v_fd_open.get(),
             "fd_erase": self.v_fd_erase.get(), "mp3_kbps": self.v_kbps.get(), "mp3_style": self.v_mp3_style.get(),
             "mp3_cover": self.v_mp3_cover.get(), "speed": self.v_speed.get(), "verify": self.v_verify.get(),
             "burn_mode": self.v_mode.get(), "mp3_label": self.v_mp3_label.get()})
        c.update(iface=self.v_iface.get(), speed100=self.v_speed100.get())
        c.update(self.dvd.settings())
        self.cfg = c
        try:
            SETTINGS.write_text(json.dumps(c, indent=1), encoding="utf-8")
        except OSError:
            pass

    def on_close(self):
        if self.busy:
            if messagebox.askyesno(APP, "Something is still running. Cancel it?\n\n"
                                        "(Close the window again once it has stopped.)", parent=self.root):
                self.do_cancel()
            return
        self.save_settings()
        if self.session:
            q = ("Shut down the laptop before quitting?\n\n"
                 "Yes = shut down the laptop    No = leave it running\n(The PC's network is put back to normal either way.)")
            ans = messagebox.askyesnocancel(APP, q, parent=self.root)
            if ans is None:
                return
            if ans:
                self.task("Shut down", self._end, after=self.root.destroy)
                return
        self.net.stop()
        self.root.destroy()


def main():
    ensure_admin()
    if not IS_WIN:                  # ssh refuses a private key others can read (e.g. after copying from a USB stick)
        for k in (KEYS / "client_ed25519",):
            try:
                os.chmod(k, 0o600)
            except OSError:
                pass
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista" if IS_WIN else "clam")
    except tk.TclError:
        pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()

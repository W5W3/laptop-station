"""DVD tab for Laptop Station: list a video DVD's titles, save the disc (.iso) or one title (.vob) on the PC,
and play a title on the laptop's own screen and speakers with the PC as the remote control.

Only discs without copy protection (home videos, camcorder and burned DVDs, data DVDs). Commercial movie DVDs are
scrambled with CSS; this tab detects that and stops instead of producing an unplayable copy.
The app object passed in provides: root, cfg, act(), task(), agent(), popen(), progress(), log(), instruct(),
check(), ui(), save_settings(), save_disc_iso(folder) and apply_screen_mode().
"""
import os, re, shutil, struct, subprocess, threading, time
from pathlib import Path
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

VOLUMES = ["50%", "75%", "100%", "150%", "200%"]
SKIP = 30                       # seconds for the back/forward buttons


def bcd(b):
    return (b >> 4) * 10 + (b & 0x0F)


def ifo_aspect(data: bytes):
    """VTS_nn_0.IFO -> "169" (widescreen) or "43", from the title set's video attributes."""
    if len(data) > 0x201 and data.startswith(b"DVDVIDEO-VTS") and (data[0x200] >> 2) & 3 == 3:
        return "169"
    return "43"


def ifo_titles(data: bytes):
    """VTS_nn_0.IFO -> (seconds, chapters) of its longest program chain (= the main video of that title set)."""
    if len(data) < 0x100 or not data.startswith(b"DVDVIDEO-VTS"):
        return 0, 0
    try:
        base = struct.unpack_from(">I", data, 0xCC)[0] * 2048
        n = struct.unpack_from(">H", data, base)[0]
        best = (0, 0)
        for k in range(min(n, 999)):
            off = base + struct.unpack_from(">I", data, base + 8 + 8 * k + 4)[0]
            chapters = data[off + 2]
            h, m, s = bcd(data[off + 4]), bcd(data[off + 5]), bcd(data[off + 6])
            sec = h * 3600 + m * 60 + s
            if sec > best[0]:
                best = (sec, chapters)
        return best
    except (struct.error, IndexError):
        return 0, 0


def scrambled(sectors: bytes) -> bool:
    """True if any 2048-byte MPEG pack has its CSS scrambling bits set (the same test libdvdcss uses)."""
    for i in range(0, len(sectors) - 2047, 2048):
        s = sectors[i:i + 2048]
        if s[:4] == b"\x00\x00\x01\xba" and s[0x14] & 0x30:
            return True
    return False


def fmt_len(sec):
    sec = int(sec)
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60}:{sec % 60:02d}"


class DvdTab:
    def __init__(self, app, ssh_cmd, out_dir: Path, screen_modes):
        self.app = app
        self.ssh_cmd = ssh_cmd
        self.out_dir = out_dir
        self.titles = []                    # dicts: vts "01", files [(name, size)], size, sec, chapters
        self.label = ""
        self.playing = None                 # vts being played
        self.pos = 0
        self.paused = False
        self.base = 0                       # where the player started (it counts its position from there)
        self.poll_lock = threading.Lock()
        self.streamer = None                # player process when watching on this PC
        self.screen_modes = list(screen_modes)

    # ---- UI
    def build(self, nb):
        a = self.app
        f = ttk.Frame(nb, padding=8)
        row = ttk.Frame(f)
        row.pack(fill="x")
        a.act(row, "Read DVD", self.read).pack(side="left")
        a.act(row, "Eject", self.eject).pack(side="left", padx=6)
        self.info = ttk.Label(row, text="Put a DVD in the laptop's drive and click Read DVD.")
        self.info.pack(side="left", padx=10)

        cols = ("vts", "len", "ch", "size")
        tv = ttk.Treeview(f, columns=cols, show="headings", selectmode="browse", height=8)
        for c, t, w in (("vts", "Title", 260), ("len", "Length", 90), ("ch", "Chapters", 80), ("size", "Size", 100)):
            tv.heading(c, text=t)
            tv.column(c, width=w, anchor="w" if c == "vts" else "center", stretch=c == "vts")
        tv.pack(fill="both", expand=True, pady=6)
        self.tv = tv

        row2 = ttk.Frame(f)
        row2.pack(fill="x")
        a.act(row2, "Save whole disc as .iso...", self.save_iso).pack(side="left")
        a.act(row2, "Save selected title as .vob...", self.save_vob).pack(side="left", padx=6)
        ttk.Button(row2, text="Open DVD Rips folder", command=self.open_dir).pack(side="right")
        row3 = ttk.Frame(f)
        row3.pack(fill="x", pady=(6, 0))
        a.act(row3, "Watch selected title on this PC", self.stream).pack(side="left")
        ttk.Label(row3, text="starting at minute").pack(side="left", padx=(8, 4))
        self.v_start = tk.StringVar(value="0")
        ttk.Spinbox(row3, from_=0, to=600, textvariable=self.v_start, width=5).pack(side="left")
        ttk.Label(row3, foreground="#555", text="(streams from the laptop's drive over the cable; "
                                                "close the player window to stop)").pack(side="left", padx=8)

        pf = ttk.LabelFrame(f, text=" Play on the laptop's screen (the PC is the remote) ", padding=8)
        pf.pack(fill="x", pady=(10, 0))
        prow = ttk.Frame(pf)
        prow.pack(fill="x")
        self.b_play = a.act(prow, "Play", self.play)
        self.b_play.pack(side="left")
        self.b_pause = ttk.Button(prow, text="Pause", command=self.pause, state="disabled")
        self.b_back = ttk.Button(prow, text=f"<< {SKIP} s", command=lambda: self.seek(-SKIP), state="disabled")
        self.b_fwd = ttk.Button(prow, text=f"{SKIP} s >>", command=lambda: self.seek(SKIP), state="disabled")
        self.b_stop = ttk.Button(prow, text="Stop", command=self.stop, state="disabled")
        for b in (self.b_pause, self.b_back, self.b_fwd, self.b_stop):
            b.pack(side="left", padx=(6, 0))
        self.v_deint = tk.BooleanVar(value=a.cfg.get("dvd_deint", True))
        ttk.Checkbutton(prow, text="Smooth motion (deinterlace; turn off if it stutters)",
                        variable=self.v_deint).pack(side="left", padx=(16, 0))
        ttk.Label(prow, text="Volume").pack(side="left", padx=(12, 4))
        self.v_vol = tk.StringVar(value=a.cfg.get("dvd_vol", "100%"))
        ttk.Combobox(prow, textvariable=self.v_vol, values=VOLUMES, width=6, state="readonly").pack(side="left")
        self.pos_lbl = ttk.Label(pf, text="Not playing.")
        self.pos_lbl.pack(fill="x", pady=(6, 0))

        srow = ttk.Frame(pf)
        srow.pack(fill="x", pady=(6, 0))
        ttk.Label(srow, text="Laptop screen mode:").pack(side="left")
        saved = a.cfg.get("screen", "1024x768")
        if saved not in self.screen_modes:                 # a mode picked on the laptop, e.g. "1400x1050 (0x345)"
            self.screen_modes.insert(-1, saved)
        self.v_screen = tk.StringVar(value=saved)
        self.screen_cb = cb = ttk.Combobox(srow, textvariable=self.v_screen, values=self.screen_modes, width=18,
                                           state="readonly")
        cb.pack(side="left", padx=4)
        cb.bind("<<ComboboxSelected>>", lambda e: self.screen_changed())
        ttk.Label(srow, foreground="#555", wraplength=620, justify="left",
                  text="Used from the laptop's next start. 'Off' keeps the plain text screen (DVDs can then only be "
                       "saved, not played). A mode the laptop doesn't have makes it ask on its screen. "
                       "'Choose on laptop' lists every mode its BIOS offers (press Enter at the prompt, then type "
                       "the mode's number); the app remembers the one you pick.").pack(side="left", padx=6)

        ttk.Label(f, foreground="#555", wraplength=940, justify="left",
                  text="Works with DVDs that have no copy protection: home videos, camcorder discs, DVDs you burned, "
                       "data DVDs. Commercial movie DVDs are scrambled (CSS); the station detects that and stops. "
                       "The player (~50 MB) is loaded into the laptop's RAM only while a title plays.").pack(fill="x", pady=(8, 0))
        return f

    def screen_changed(self):
        self.app.cfg["screen"] = self.v_screen.get()
        self.app.save_settings()
        try:
            self.app.apply_screen_mode()
        except Exception as e:
            self.app.log(f"screen mode: {e}")

    def remember_screen(self, name):
        """Select a mode picked on the laptop (main thread). Earlier picks stay in the list."""
        if name not in self.screen_modes:
            self.screen_modes.insert(-1, name)
            self.screen_cb.configure(values=self.screen_modes)
        self.v_screen.set(name)
        self.screen_changed()

    def settings(self):
        return {"dvd_deint": self.v_deint.get(), "dvd_vol": self.v_vol.get(), "screen": self.v_screen.get()}

    def open_dir(self):
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.app.open_dir(self.out_dir)

    def selected(self):
        sel = self.tv.selection()
        if not sel:
            if not self.titles:
                messagebox.showinfo("DVD", "Click Read DVD first.", parent=self.app.root)
                return None
            return self.titles[0]
        return next(t for t in self.titles if t["vts"] == sel[0])

    # ---- reading the disc
    def read(self):
        self.app.task("Read DVD", self._read)

    def _read(self):
        a = self.app
        a.progress(0.1, "Reading the DVD...")
        rc, out, err = a.agent("dvdlist", timeout=120)
        if rc != 0:
            raise RuntimeError((err or out).strip()[-400:] or "No DVD found.")
        files = {}
        for line in out.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1].isdigit():
                files[parts[0].upper()] = int(parts[1])
        sets = sorted({m[1] for n in files if (m := re.match(r"VTS_(\d\d)_0\.IFO$", n))})
        titles = []
        for i, vts in enumerate(sets):
            a.check()
            a.progress(0.2 + 0.7 * i / max(1, len(sets)), f"Reading title {int(vts)}...")
            p = a.popen(self.ssh_cmd(f"dvdfile VTS_{vts}_0.IFO"), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            data = p.stdout.read(4 * 2**20)
            p.wait()
            sec, ch = ifo_titles(data)
            vobs = sorted((n, s) for n, s in files.items() if re.match(rf"VTS_{vts}_[1-9]\.VOB$", n))
            size = sum(s for _, s in vobs)
            if size:
                titles.append({"vts": vts, "files": vobs, "size": size, "sec": sec, "chapters": ch,
                               "ar": ifo_aspect(data)})
        if not titles:
            raise RuntimeError("No video titles found on this DVD.")
        main = max(titles, key=lambda t: (t["sec"], t["size"]))
        self.label = self.volume_label() or "DVD"
        self.titles = titles
        a.post(self.fill, main["vts"])
        a.log(f"DVD '{self.label}': " + ", ".join(f"title {int(t['vts'])} {fmt_len(t['sec'])}" for t in titles))
        a.progress(1, "DVD read")

    def volume_label(self):
        try:
            p = self.app.popen(self.ssh_cmd("sector 16"), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            pvd = p.stdout.read(2048)
            p.wait()
            if pvd[1:6] == b"CD001":
                return pvd[40:72].decode("ascii", "replace").strip()
        except Exception:
            pass
        return ""

    def fill(self, main_vts):
        self.tv.delete(*self.tv.get_children())
        for t in self.titles:
            name = f"Title {int(t['vts'])}" + ("   (main video)" if t["vts"] == main_vts else "")
            name += "   16:9" if t.get("ar") == "169" else "   4:3"
            self.tv.insert("", "end", iid=t["vts"], values=(name, fmt_len(t["sec"]) if t["sec"] else "?",
                                                            t["chapters"] or "", f"{t['size'] / 2**20:,.0f} MB"))
        self.tv.selection_set(main_vts)
        self.tv.see(main_vts)
        total = sum(t["size"] for t in self.titles)
        self.info["text"] = f"'{self.label}': {len(self.titles)} title(s), {total / 2**30:.2f} GB of video"

    def eject(self):
        def f():
            self.app.agent("eject", timeout=60)
            self.playing = None
            self.app.post(self.play_buttons, False)
            self.titles = []
            self.app.post(lambda: self.tv.delete(*self.tv.get_children()))
        self.app.task("Eject", f)

    def check_protection(self, t):
        p = self.app.popen(self.ssh_cmd(f"dvdprobe {t['vts']}"), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        data = p.stdout.read()
        err = p.stderr.read().decode(errors="replace")
        rc = p.wait()
        if rc != 0 and not data:
            if t["size"] < 2048 * 2112:          # title too short to probe that far in: let it through
                return
            raise RuntimeError("The laptop could not read the video on this DVD. It is most likely a commercial DVD "
                               "with CSS copy protection, which the station does not support.\n\n" + err.strip()[-200:])
        if scrambled(data):
            raise RuntimeError("This DVD is copy-protected (CSS scrambling), like most commercial movie DVDs. "
                               "The station only reads and plays DVDs without copy protection.")

    # ---- saving
    def save_iso(self):
        def f():
            if self.titles:
                self.check_protection(max(self.titles, key=lambda t: t["size"]))
            self.app.save_disc_iso(self.out_dir)
        self.app.task("Save DVD as .iso", f)

    def save_vob(self):
        t = self.selected()
        if t:
            self.app.task("Save DVD title", self._save_vob, t)

    def _save_vob(self, t):
        a = self.app
        self.check_protection(t)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", f"{self.label} - Title {int(t['vts'])}").strip()
        dest = a.ui(filedialog.asksaveasfilename, parent=a.root, title="Save the title as a .vob video file",
                    initialdir=str(self.out_dir), initialfile=name + ".vob", defaultextension=".vob",
                    filetypes=[("DVD video", "*.vob"), ("MPEG video", "*.mpg")])
        if not dest:
            return
        dest = Path(dest)
        part = dest.with_name(dest.name + ".part")
        total = t["size"]
        a.log(f"Saving title {int(t['vts'])} ({total / 2**20:,.0f} MB) to {dest}")
        p = a.popen(self.ssh_cmd(f"dvdcat {t['vts']}"), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        got, start = 0, time.time()
        try:
            with open(part, "wb") as fh:
                while True:
                    chunk = p.stdout.read(512 * 1024)
                    if not chunk:
                        break
                    fh.write(chunk)
                    got += len(chunk)
                    rate = got / max(0.1, time.time() - start)
                    left = (total - got) / max(1, rate)
                    a.progress(got / total, f"Reading the DVD: {got / 2**20:,.0f} / {total / 2**20:,.0f} MB "
                                            f"({rate / 1385000:.1f}x, about {fmt_len(left)} left)")
                    a.check()
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        rc = p.wait()
        err = p.stderr.read().decode(errors="replace")
        if got < total:
            part.unlink(missing_ok=True)
            raise RuntimeError(f"Only {got / 2**20:,.0f} of {total / 2**20:,.0f} MB could be read.\n{err[-300:]}")
        os.replace(part, dest)
        a.progress(1, f"Saved {dest.name}")
        a.instruct(f"Title saved as {dest} (plays in VLC and most video players).")

    # ---- watching on this PC (the laptop's drive streams the title over the cable)
    @staticmethod
    def find_player():
        """ffplay (comes with FFmpeg) or VLC: either can play a DVD video stream from a pipe."""
        cands = [shutil.which("ffplay")]
        ff = shutil.which("ffmpeg")
        if ff:
            cands.append(str(Path(ff).with_name("ffplay" + Path(ff).suffix)))
        la = Path(os.environ.get("LOCALAPPDATA", ""))
        cands += [str(p) for p in sorted(la.glob("Microsoft/WinGet/Packages/Gyan.FFmpeg*/*/bin/ffplay.exe"))]
        cands += [str(la / "Microsoft/WinGet/Links/ffplay.exe")]
        for c in cands:
            if c and Path(c).exists():
                return "ffplay", c
        for c in [shutil.which("vlc"), r"C:\Program Files\VideoLAN\VLC\vlc.exe",
                  r"C:\Program Files (x86)\VideoLAN\VLC\vlc.exe"]:
            if c and Path(c).exists():
                return "vlc", c
        return None, None

    def stream(self):
        t = self.selected()
        if not t:
            return
        kind, exe = self.find_player()
        if not exe:
            messagebox.showerror("DVD", "No video player found on this PC. Install FFmpeg (it includes ffplay), "
                                        "e.g. winget install Gyan.FFmpeg, or VLC.", parent=self.app.root)
            return
        try:
            start = max(0, int(float(self.v_start.get() or 0) * 60))
        except ValueError:
            start = 0
        self.app.task("Stream DVD", self._stream, t, start, kind, exe)

    def _stream(self, t, start, kind, exe):
        a = self.app
        self.check_protection(t)
        if self.streamer and self.streamer.poll() is None:
            self.streamer.kill()
        skip = int(start / t["sec"] * t["size"] / 2048) if t["sec"] and start else 0
        remote = f"dvdcat {t['vts']} skip={skip}"
        title = f"{self.label} - Title {int(t['vts'])}" + (f" (from {fmt_len(start)})" if start else "")
        if kind == "ffplay":
            cmd = [exe, "-hide_banner", "-loglevel", "error", "-autoexit", "-window_title", title]
            if self.v_deint.get():
                cmd += ["-vf", "yadif=0:-1:1"]
            cmd += ["-i", "pipe:0"]
        else:
            cmd = [exe, "--meta-title", title, "--play-and-exit", "-"]
        ssh = subprocess.Popen(self.ssh_cmd(remote), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               creationflags=0x08000000 if os.name == "nt" else 0)
        player = subprocess.Popen(cmd, stdin=ssh.stdout)
        ssh.stdout.close()                       # the player owns the pipe now
        self.streamer = player
        a.log(f"Streaming title {int(t['vts'])} to this PC with {kind}")
        a.progress(1, "Streaming to this PC: close the player window to stop")
        a.instruct("The title plays in a window on this PC. Close that window to stop (the laptop stops reading).")

        def watch():
            player.wait()
            if ssh.poll() is None:
                ssh.kill()
        threading.Thread(target=watch, daemon=True).start()

    # ---- playing on the laptop
    def play_args(self, t, start):
        vol = int(self.v_vol.get().rstrip("%") or 100)
        return (f"dvdplay {t['vts']} ss={max(0, int(start))} ar={t.get('ar', '43')}" +
                (" deint" if self.v_deint.get() else "") +
                (f" vol={vol}" if vol != 100 else ""))

    def play(self):
        t = self.selected()
        if not t:
            return
        self.app.cfg.update(self.settings())
        self.app.save_settings()
        self.app.task("Play DVD", self._play, t, 0)

    def _play(self, t, start):
        a = self.app
        self.check_protection(t)
        a.progress(0.3, "Starting the player on the laptop (the first time it loads ~50 MB from the PC)...")
        rc, out, err = a.agent(self.play_args(t, start), timeout=180)
        if rc != 0:
            raise RuntimeError((err or out).strip()[-500:] or f"the player did not start (exit {rc})")
        self.playing, self.pos, self.base, self.paused = t, start, start, False
        a.post(self.play_buttons, True)
        a.progress(1, f"Playing title {int(t['vts'])} on the laptop")
        a.instruct("Playing on the laptop. Use Pause / Stop here; Stop also frees the laptop's RAM again.")
        threading.Thread(target=self.poll, daemon=True).start()

    def play_buttons(self, on):
        for b in (self.b_pause, self.b_back, self.b_fwd, self.b_stop):
            b.configure(state="normal" if on else "disabled")
        self.b_pause.configure(text="Pause")
        if not on:
            self.pos_lbl["text"] = "Not playing."

    def poll(self):
        """Every few seconds: where is the player? (Rare on purpose: each check costs the laptop some CPU.)"""
        t = self.playing
        while self.playing is t and t is not None:
            time.sleep(4)
            if self.playing is not t or not self.poll_lock.acquire(blocking=False):
                continue
            try:
                rc, out, _ = self.app.agent("dvdstatus", timeout=20)
            except Exception:
                rc, out = 1, ""
            finally:
                self.poll_lock.release()
            if self.playing is not t:
                break
            st = dict(x.split("=", 1) for x in out.split() if "=" in x and not x.startswith("err="))
            if rc == 0 and st.get("playing") == "0":
                errs = [l[4:] for l in out.splitlines() if l.startswith("err=")]
                self.playing = None
                self.app.post(self.play_buttons, False)
                if errs:
                    self.app.log("player: " + " | ".join(errs))
                self.app.post(self.pos_lbl.configure, {"text": "Finished." if not errs else "The player stopped (see Log)."})
                break
            if rc == 0:
                self.pos = self.base + int(st.get("pos", "0"))
                total = t["sec"]
                txt = f"Title {int(t['vts'])}: {fmt_len(self.pos)}" + (f" / {fmt_len(total)}" if total else "")
                self.app.post(self.pos_lbl.configure, {"text": txt + ("   (paused)" if st.get("paused") == "1" else "")})

    def pause(self):
        def f():
            self.app.agent("dvdpause", timeout=20)
            self.paused = not self.paused
            self.app.post(self.b_pause.configure, {"text": "Resume" if self.paused else "Pause"})
        self.app.task("Pause", f)

    def seek(self, delta):
        t = self.playing
        if not t:
            return
        target = max(0, self.pos + delta)
        if t["sec"]:
            target = min(target, max(0, t["sec"] - 5))

        def f():
            with self.poll_lock:
                self.app.agent("dvdstop keep", timeout=30)
                rc, out, err = self.app.agent(self.play_args(t, target), timeout=60)
                if rc != 0:
                    self.playing = None
                    self.app.post(self.play_buttons, False)
                    raise RuntimeError((err or out).strip()[-400:])
                self.base = self.pos = target
                self.paused = False
                self.app.post(self.b_pause.configure, {"text": "Pause"})
        self.app.task("Skip", f)

    def stop(self):
        def f():
            self.playing = None
            self.base = 0
            with self.poll_lock:
                self.app.agent("dvdstop", timeout=30)
            self.app.post(self.play_buttons, False)
            self.app.progress(1, "Stopped; the player was removed from the laptop's RAM")
        self.app.task("Stop", f)

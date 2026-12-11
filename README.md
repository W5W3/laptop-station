# Laptop Station

Turn an old laptop **with no hard drive** into a CD/DVD and floppy station for your main computer, over a single
Ethernet cable. The old laptop boots Linux from your computer over the network and runs it entirely in RAM. Your
computer's app then uses the laptop's drives:

- **Music CDs**: rip to FLAC with track names from MusicBrainz and cover art.
- **Data CDs/DVDs**: save the whole disc as an `.iso` file.
- **Video DVDs** (no copy protection only): save a title as a `.vob` file, watch it on your computer, or play it
  on the laptop's own screen with your computer as the remote control.
- **Burn CDs**: audio CDs, MP3 CDs (one folder per album, for old MP3 CD players), data CDs, `.iso` and
  `.bin`/`.cue` images. CD-RW erase and read-back verify are included.
- **Floppies**: copy photos off Sony Mavica floppies, and copy, image, write, format or erase any DOS floppy.

Nothing is ever written to the laptop's own disk. It doesn't even need one.

It runs on **Windows 10/11** and **Linux** (made on Bazzite/Fedora; other distributions should work).

```
 your computer (Windows or Linux)                         old laptop (no disk needed)
 ┌───────────────────────────────┐   Ethernet cable    ┌────────────────────────────────┐
 │ laptop_station.pyw  (the app) │◄──────────────────►│ Tiny Core Linux, all in RAM    │
 │ netd.py  DHCP + TFTP + HTTP   │   192.168.50.1/.2   │ Dropbear SSH + station agent   │
 │ tftproot/ boot files+packages │                     │ CD/DVD drive, floppy, screen   │
 └───────────────────────────────┘                     └────────────────────────────────┘
```

## Contents
- [Quick start](#quick-start)
- [How it works](#how-it-works)
- [What it does to the computer running it](#what-it-does-to-the-computer-running-it)
- [Old-hardware compatibility](#old-hardware-compatibility)
- [RAM use on the laptop](#ram-use-on-the-laptop)
- [DVDs](#dvds)
- [Troubleshooting](#troubleshooting)
- [Repository layout](#repository-layout)
- [Status](#status)
- [Licenses](#licenses)

## Quick start

You need an Ethernet cable from your computer's wired port (a USB Ethernet adapter works too) straight to the old
laptop. Don't use a router or switch in between.

### Windows
1. Install **Python 3.8+** (python.org, or `winget install Python.Python.3.12`) and **FFmpeg**
   (`winget install Gyan.FFmpeg`, used for ripping and music CDs). The OpenSSH client is built into Windows 10/11.
2. Download this repository and run this in its folder:
   `powershell -ExecutionPolicy Bypass -File windows\install.ps1`
   It checks the requirements, runs `tools\setup.py` (about 25 MB of downloads) and adds Start menu and desktop
   shortcuts.
3. Start **Laptop Station** and accept the Administrator prompt.

### Linux
1. Run `bash linux/install.sh` in the repository folder. It runs `tools/setup.py`, uses your system's Python,
   tkinter and FFmpeg if they are installed, or otherwise sets up a small Fedora distrobox with them. It then adds a
   menu entry.
2. Start **Laptop Station**. It asks for your password once per session, through pkexec, to configure the cable
   port.

### Every session
1. Pick the **Cable port** and click **Start laptop**.
2. Power on the old laptop and choose network boot. On many laptops that's F12 at the logo; on others, enable
   "network boot" or "PXE" in the BIOS setup first.
3. About a minute later the status shows **Laptop: READY**. Use the tabs.
4. When you're done, click **Shut down + restore network**. Quitting the app does this too.

## How it works

1. **Network setup.** `netd.py` runs as Administrator (Windows) or root (Linux). It gives the chosen port the fixed
   address `192.168.50.1/24`, opens the firewall for itself on that port only, and serves:
   - **DHCP**: addresses .100–.119, plus the boot file name. It answers **only on that port**. On Windows it
     listens on the port's own address. On Linux it is bound to the network device.
   - **TFTP**: the boot loader, the kernel and the base system.
   - **HTTP**: Tiny Core packages and the DVD player, fetched by the laptop.
2. **Boot.** The laptop's network card (PXE) gets an address and loads syslinux's `pxelinux.0`. That loads
   `pxelinux.cfg/default`, which has **no menu**: it boots straight into the Tiny Core Linux kernel with two archives,
   `core-lite.gz` and `station.gz`.
3. **Laptop side.** Tiny Core unpacks into RAM and runs `/opt/station/init.sh` (from `station.gz`). It gives itself
   the fixed address `192.168.50.2`, loads the **Dropbear** SSH server (156 KB) from your computer, and starts it.
   Logins are allowed only with the key that `setup.py` made on your computer: no passwords and no root logins.
4. **Work.** The app runs `ssh tc@192.168.50.2 sudo /opt/station/agent <command>` for everything, for example
   `rip 3`, `readiso 359847`, `burndata 300000s`, `dvdplay 01` or `floppy`. Data is streamed through SSH: rips go
   straight into files on your computer, and burns stream from your computer straight into `cdrecord`. Audio CDs are
   the exception and are staged in the laptop's RAM first, because they need several separate tracks.
5. **On-demand tools.** `agent` loads a Tiny Core package from your computer the first time a command needs it:
   `cdparanoia` for ripping, `cdrtools` for burning, and the sound drivers plus FFmpeg for DVD playback. Anything
   never used is never loaded.
6. **End.** The laptop powers off and `netd.py` undoes every network change.

Before changing anything, `netd.py` writes what it is about to change to `netd-state.json`. If a session ends
without cleaning up (crash, power cut), the next start of the app or of `netd.py` puts the network back first.

## What it does to the computer running it

**Only during a session, and fully undone afterwards:**

| | Windows | Linux |
|---|---|---|
| Address of the chosen wired port | set to `192.168.50.1/24` (no gateway), also saved in the adapter's registry settings so it holds while the cable link is down; afterwards back to DHCP, or to your previous fixed address | `ip addr add`; NetworkManager is told to leave the port alone for the session |
| Firewall | inbound rules for this Python only, on that port only, group **LaptopStation**: UDP 67, UDP 69 + 1024-65535 (TFTP), TCP 80 | the port moves to firewalld's `trusted` zone at runtime (never permanently) |
| "Force 100 Mbps" (optional) | the adapter's own settings: speed/duplex 100 Full, Energy-Efficient Ethernet and "green"/power-saving off, but only those the adapter has; the old values are restored | `ethtool` 100 Mbps full duplex; autonegotiation back on afterwards |
| Programs running | `netd.py` (DHCP 67, TFTP 69, HTTP 80 on 192.168.50.1 only) | the same, as root through pkexec |

The app itself needs **Administrator on Windows** because changing a network adapter's address and the firewall
needs it. On Linux the app runs as your user and only `netd.py` runs as root.

**Your other connections** (Wi-Fi, other ports) are not touched. Internet keeps working over them during a
session. The servers never answer on any other port, so it is safe to run on a shared or work network. Only use a
**direct cable**, though: plugged into a router or switch, the DHCP server would hand out addresses to every device
on it.

**Permanent footprint:**
- Files only in the repository folder: downloads in `cache/`, boot files in `tftproot/`, your SSH keys in `keys/`,
  and `settings.json` and `station.log`. Output goes to folders on your Desktop: `CD Rips`, `CD Images`,
  `DVD Rips` and `Mavica Photos`.
- `windows\install.ps1` adds two shortcuts. `linux/install.sh` adds a `.desktop` menu entry and possibly the
  `laptop-station` distrobox.
- No services, drivers or scheduled tasks, and no registry changes besides the session's adapter settings above.

**To uninstall:** delete the folder and the shortcuts. On Linux also run `distrobox rm laptop-station` if the
installer created it. If the app ever crashed mid-session and you deleted the folder before restarting it,
check the wired port's settings: set it back to "Automatic (DHCP)" and delete the firewall rule group
`LaptopStation`.

## Old-hardware compatibility

**The laptop (or old desktop) needs:**

| | Needs | Notes |
|---|---|---|
| CPU | 32-bit x86, i686 class: Pentium Pro/II/III/4/M, Athlon or later | Tiny Core 17 x86. 64-bit CPUs work too and run the 32-bit system. |
| RAM | **128 MB** for CD/floppy work, **256 MB+** for audio CDs and DVDs | The system uses about 12 MB plus the kernel. An audio CD is staged in RAM (up to about 700 MB of WAV), so the RAM sets how long an audio CD can be. DVD playback needs about 90 MB free. |
| Boot | **PXE network boot** in the BIOS (most 1999+ laptops with built-in Ethernet) | No PXE? Boot an iPXE floppy, CD or USB stick ([ipxe.org](https://ipxe.org)) on the laptop; it chain-loads the same way. |
| Network card | Most 10/100/1000 chips of the era are kept in `core-lite.gz`: Intel e100/e1000/e1000e, Broadcom tg3/b44, Realtek 8139/8169, 3Com, VIA Rhine, nVidia forcedeth, Marvell, SiS, AMD PCnet, DEC Tulip, Atheros, plus USB Ethernet adapters | If yours isn't found, run `tools/setup.py --full-core` (keeps every driver Tiny Core has, about 8 MB more RAM). |
| Link | Some 2000s network cards don't link with a modern gigabit port | Tick **Force 100 Mbps** (on by default). A normal cable works; gigabit ports cross over automatically. |
| CD/DVD drive | IDE/SATA (ATAPI) internal or bay drives; USB CD/DVD drives too | Burning needs a CD writer; DVD *reading* works with DVD-ROM or combo drives. DVD burning is not supported. |
| Floppy | The built-in floppy controller (`/dev/fd0`), including drive-bay floppies | USB floppy drives are not supported by the floppy tools. |
| Screen (DVD playback only) | A VESA 2.0 video BIOS with the chosen mode: 1024x768, 800x600 or 640x480 at 16-bit colour | Practically every video chip from about 1998 on. If the mode is missing, the kernel waits 30 s at boot and continues in text mode; pick a smaller mode or "Off". |
| Sound (DVD playback only) | Any sound chip Linux supports. AC'97 (Intel/VIA/SiS/nForce), ES1371, CS46xx and most others are in Tiny Core's `alsa-modules` | Played through the old OSS interface (`/dev/dsp`), so no sound server is needed. |
| CPU for DVD playback | Roughly a 1 GHz Pentium III/M or better (estimate) | Video is decoded in software and drawn straight to the screen, with no X server. If it stutters, untick "Smooth motion" (deinterlacing) or pick a smaller screen mode. |

**The computer running the app:** Windows 10/11 or Linux, Python 3.8+ with tkinter, the OpenSSH client
(`ssh`, `ssh-keygen`), FFmpeg (rip/burn music only), and a wired Ethernet port or USB adapter. Linux also needs
`pkexec` and `ip`. NetworkManager, firewalld and ethtool are used when present.

## RAM use on the laptop

Everything the laptop runs lives in its RAM, so the lite build loads only what is required:

| Loaded | When | Compressed in RAM |
|---|---|---|
| Linux kernel | boot | 6 MB file |
| `core-lite.gz`: Tiny Core's base system without about 140 drivers for server, virtual-machine and modern hardware, and without the unused C++ library | boot | **11.6 MB** unpacked (stock `core.gz`: 19.4 MB) |
| `station.gz` (scripts + keys) | boot | 7 KB |
| `dropbear.tcz` (SSH) | boot | 156 KB (the OpenSSH + OpenSSL + gcc_libs it replaces: 6.6 MB) |
| `cdparanoia.tcz` | first rip | 60 KB |
| `cdrtools.tcz` | first burn / erase / blank-disc check | 1.4 MB |
| `alsa-modules` + `input-joystick` (sound drivers) | first DVD play | 2.4 MB, kept until shutdown |
| `ffmpeg` (static 32-bit build) | while a DVD plays | about 50 MB, **deleted again when you press Stop** |

At rest after booting that's about **12 MB**, against about 27 MB for a stock Tiny Core with OpenSSH and the CD
tools loaded at boot. Packages stay squashfs-compressed in RAM and are mounted, never unpacked.

The packages are listed in `tools/setup.py`. Each was checked to be self-contained: every library its programs
link to is already in the base system, so the mirror carries no extra dependencies.

## DVDs

- **Supported:** DVDs **without copy protection**: home videos, camcorder discs, DVDs you burned, and data DVDs.
- **Not supported:** commercial movie DVDs scrambled with **CSS**. Before saving or playing a title, the station
  reads a few sectors and checks the scrambling flag, the same test `libdvdcss` uses. If the flag is set it stops with
  a message, instead of producing an unreadable copy. It never tries to decrypt anything.
- **Watch selected title on this PC** streams the title from the laptop's drive over the cable into **ffplay**
  (part of FFmpeg) or **VLC** on your computer, optionally starting at a given minute. Nothing is stored; close the
  player window to stop. A DVD needs only about 1.4 MB/s, a fraction of the cable's speed.
- **Save whole disc as .iso** copies every sector, menus included. **Save selected title as .vob** joins that
  title's VOB files into one video file that plays in VLC and most players.
- **Play** mounts the disc and streams the title set's VOB files into FFmpeg. FFmpeg draws on the Linux framebuffer
  (`/dev/fb0`, set up by the `vga=` boot option for the chosen screen mode) and plays sound on `/dev/dsp`. There are
  no DVD menus: you pick the title in the app, where the main video is marked. The controls are Pause, ±30 s and
  Stop. Stop also deletes the player from the laptop's RAM.
- The **Laptop screen mode** setting on the DVD tab takes effect at the laptop's next start, because it is a
  kernel boot option. The list has the standard VESA modes (640x480 to 1600x1200, 16-bit colour), but a laptop's
  BIOS offers only some of them, and panels such as 1280x800 or 1400x1050 use mode numbers that its maker chose.
  **Choose on laptop** boots with `vga=ask`: at the prompt on the laptop's screen press **Enter**, and the kernel
  lists every mode the video BIOS has; type the number of the one you want. The app reads back the mode the kernel
  set, and saves it as e.g. `1400x1050 (0x345)` for later starts. If the BIOS reports the panel's EDID, the
  status line and the Log tab also show the panel's own resolution. A mode the laptop doesn't have makes the kernel
  ask in the same way.

## Troubleshooting

- **The laptop never asks for an address.** Check that PXE/network boot is enabled in its BIOS, the cable goes
  straight between the two machines, and **Force 100 Mbps** is ticked. The Log tab shows every DHCP/TFTP request.
- **"Can't use the DHCP port (67)" / web port (80).** Another DHCP/PXE server (Internet Connection Sharing, a VM
  network, another PXE tool) or a web server is using that port. Stop it for the session.
- **It boots but the station never becomes ready.** On the laptop's screen, log in as `tc` (already logged in on
  the first console) and run `cat /tmp/station.log`.
- **Network card not found** (no `192.168.50.2`): run `tools/setup.py --full-core`.
- **The DVD stutters.** Untick "Smooth motion", or choose a smaller screen mode and restart the laptop.
- **"not enough free RAM to play".** Close other jobs: a finished audio-CD burn frees its RAM, or restart the
  laptop.

## Repository layout

```
laptop_station.pyw   the app (tkinter): sessions, CD rip/burn, floppy tools, settings
dvd.py               the DVD tab
discs.py             ISO 9660/Joliet image builder, disc image reader, FAT12 floppy images (uses vendor/pycdlib)
netd.py              network helper: port setup + DHCP/TFTP/HTTP + undo (Windows and Linux)
bootcfg.py           writes tftproot/pxelinux.cfg/default (no menu; screen mode)
laptop/              runs on the laptop: init.sh (boot), agent (every command), bootlocal.sh
tools/setup.py       downloads + checksums Tiny Core, syslinux, packages, FFmpeg; trims core.gz; makes keys
windows/install.ps1  Windows: checks, setup, shortcuts
linux/install.sh     Linux: checks, setup, optional distrobox, menu entry
vendor/pycdlib/      pycdlib 1.23.0 (LGPL-2.1), bundled because it is pure Python
```
Created by `setup.py` and ignored by git: `cache/`, `tftproot/`, `keys/`. If you edit anything in `laptop/`,
run `python tools/setup.py` again to rebuild `station.gz`; downloads are cached.

## Status

Built for, and first used with, a Compaq Evo N620c (Pentium M, 2003) and a Windows 11 desktop, then made general.
The CD rip/burn and floppy features come from an earlier version of this tool. That version had the same agent
commands but used OpenSSH, the stock `core.gz` and a third-party PXE server, and its CD ripping was confirmed on the
real laptop. **This lite build** (Dropbear, trimmed base system, on-demand packages, the pure-Python network
helper on Windows, and DVD support) has been tested piece by piece on the PC side: downloads and checksums, the
`core.gz` trimming and module dependencies, the DHCP/TFTP/HTTP servers on loopback, the IFO and CSS parsing, and
the app's UI. Besides the ISO burn option, it **has not yet been run end to end on real hardware**, and DVD playback has not been tried on a real
disc yet. Reports and fixes are welcome.

## Licenses

The code in this repository: MIT (see `LICENSE`). Bundled: `vendor/pycdlib` (LGPL-2.1, license in that folder).
Downloaded by `setup.py`, not stored in the repository, each under its own license:
[Tiny Core Linux](http://tinycorelinux.net) and its packages (Linux kernel GPL-2.0, BusyBox GPL-2.0, Dropbear MIT,
cdrtools CDDL/GPL, cdparanoia GPL), [syslinux](https://wiki.syslinux.org) 6.03 (GPL-2.0), and the static FFmpeg
build from [johnvansickle.com/ffmpeg](https://johnvansickle.com/ffmpeg/) (GPL-3.0; its license file is kept next to
it in `tftproot/play/`). MusicBrainz and the Cover Art Archive are queried for CD names and covers.

#!/usr/bin/env python3
"""Laptop Station network helper (Windows and Linux; Python standard library only).

For one session it:
  - gives the chosen wired port 192.168.50.1/24 (Linux: NetworkManager leaves the port alone meanwhile)
  - opens the firewall for this helper on that port only (Windows Firewall rule group "LaptopStation",
    or firewalld's "trusted" zone at runtime on Linux)
  - optional: forces 100 Mbps full duplex (some 2000s network cards won't link with a modern gigabit port)
  - serves DHCP (pool .100-.119 with the PXE boot file), TFTP and HTTP from tftproot, ONLY on that port
and undoes all of it when "stop" arrives on stdin, stdin closes (the app quit or crashed), or SIGTERM.
What it changed is written to a state file first, so `--restore` can undo a session that was killed.

Runs as Administrator (Windows: the app is already elevated) or root (Linux: started through pkexec).
stdout protocol (one line each): LOG <text> | READY | LEASE <mac> <ip> <client> | ERROR <text> | STOPPED
Usage: netd.py --iface NAME --root PATH/tftproot --state PATH [--speed100]      netd.py --restore --state PATH
"""
import argparse, functools, http.server, json, os, select, shutil, signal, socket, struct, subprocess, sys
import threading, time
from pathlib import Path

SERVER_IP = "192.168.50.1"
NETMASK = "255.255.255.0"
POOL = [f"192.168.50.{i}" for i in range(100, 120)]
LEASE_SEC = 86400
BOOTFILE = "pxelinux.0"
IS_WIN = os.name == "nt"
NOWIN = 0x08000000 if IS_WIN else 0
SO_BINDTODEVICE = getattr(socket, "SO_BINDTODEVICE", 25)
FW_GROUP = "LaptopStation"

_out_lock = threading.Lock()


def emit(*parts):
    with _out_lock:
        sys.stdout.write(" ".join(str(p) for p in parts) + "\n")
        sys.stdout.flush()


def log(msg):
    emit("LOG", msg)


def run(cmd, check=False):
    r = subprocess.run(cmd, capture_output=True, text=True, creationflags=NOWIN, errors="replace")
    if r.returncode != 0:
        msg = f"{' '.join(cmd)[:120]} -> {(r.stderr or r.stdout).strip()[:300]}"
        if check:
            raise RuntimeError(msg)
        log("note: " + msg)
    return r


def ps(script, check=False):
    """Run a PowerShell script (Windows)."""
    return run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
               check=check)


def psq(s):
    """Quote a value for PowerShell (single-quoted string)."""
    return "'" + str(s).replace("'", "''") + "'"


def is_admin():
    if IS_WIN:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    return os.geteuid() == 0


def reuse(s):
    """Linux: allow a quick restart. Windows: claim the port exclusively (its SO_REUSEADDR would let two
    servers share a port silently)."""
    if IS_WIN:
        s.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_EXCLUSIVEADDRUSE", -5), 1)
    else:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)


class HttpServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = not IS_WIN

    def server_bind(self):
        if IS_WIN:
            self.socket.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_EXCLUSIVEADDRUSE", -5), 1)
        super().server_bind()


def addr_present():
    """Is 192.168.50.1 usable right now? (Windows drops it while the cable link is down.)"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.bind((SERVER_IP, 0))
        return True
    except OSError:
        return False
    finally:
        s.close()


# ------------------------------------------------------------------------------------------------ network setup
class LinuxNet:
    def __init__(self, iface, speed100):
        self.iface, self.speed100 = iface, speed100
        self.state = {"os": "linux", "iface": iface, "nm_managed": False, "fw_zone": None, "fw_used": False,
                      "speed100": False}

    def up(self, save):
        st = self.state
        if not Path(f"/sys/class/net/{self.iface}").exists():
            raise RuntimeError(f"There is no network port called {self.iface}.")
        if shutil.which("nmcli"):
            r = run(["nmcli", "-t", "-f", "DEVICE,STATE", "device"])
            for line in r.stdout.splitlines():
                dev, _, state = line.partition(":")
                if dev == self.iface and state != "unmanaged":
                    st["nm_managed"] = True
        if shutil.which("firewall-cmd") and run(["firewall-cmd", "--state"]).returncode == 0:
            r = run(["firewall-cmd", f"--get-zone-of-interface={self.iface}"])
            st["fw_zone"] = r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None
            st["fw_used"] = True
        st["speed100"] = bool(self.speed100 and shutil.which("ethtool"))
        save(st)                                              # before changing anything
        if st["nm_managed"]:
            run(["nmcli", "device", "set", self.iface, "managed", "no"])
            log(f"NetworkManager: leaving {self.iface} alone for this session")
        run(["ip", "link", "set", self.iface, "up"], check=True)
        run(["ip", "-4", "addr", "flush", "dev", self.iface])
        run(["ip", "addr", "add", f"{SERVER_IP}/24", "dev", self.iface], check=True)
        log(f"{self.iface} = {SERVER_IP}/24")
        if self.speed100:
            if st["speed100"]:
                run(["ethtool", "-s", self.iface, "speed", "100", "duplex", "full", "autoneg", "off"])
                log("link forced to 100 Mbps full duplex")
            else:
                log("ethtool not found: link speed left on automatic")
        if st["fw_used"]:
            run(["firewall-cmd", "--zone=trusted", f"--change-interface={self.iface}"], check=True)
            log(f"firewalld: {self.iface} in zone 'trusted' until the session ends (was: {st['fw_zone'] or 'none'})")
        else:
            log("firewalld not running: no firewall changes needed")

    @staticmethod
    def down(st):
        iface = st["iface"]
        if st.get("fw_used"):
            if st.get("fw_zone") and st["fw_zone"] != "trusted":
                run(["firewall-cmd", f"--zone={st['fw_zone']}", f"--change-interface={iface}"])
            elif not st.get("fw_zone"):
                run(["firewall-cmd", "--zone=trusted", f"--remove-interface={iface}"])
            log("firewalld restored")
        if st.get("speed100"):
            run(["ethtool", "-s", iface, "autoneg", "on"])
        run(["ip", "addr", "del", f"{SERVER_IP}/24", "dev", iface])
        if st.get("nm_managed"):
            run(["nmcli", "device", "set", iface, "managed", "yes"])
            log("NetworkManager manages the port again")
        log("network restored")


class WinNet:
    """Windows: static address (also while the cable link is down), firewall rules for this helper only,
    optional link tweaks. Everything is recorded first so it can be put back exactly."""

    def __init__(self, iface, speed100):
        self.iface, self.speed100 = iface, speed100
        self.state = {"os": "windows", "iface": iface}

    def query(self):
        a = psq(self.iface)
        script = f"""
$ErrorActionPreference = 'Stop'
$ad = Get-NetAdapter -Name {a}
$ipi = Get-NetIPInterface -InterfaceAlias {a} -AddressFamily IPv4
$ips = @(Get-NetIPAddress -InterfaceAlias {a} -AddressFamily IPv4 -ErrorAction SilentlyContinue |
         Where-Object {{ $_.PrefixOrigin -eq 'Manual' }} | ForEach-Object {{ "$($_.IPAddress)/$($_.PrefixLength)" }})
$gw = @(Get-NetRoute -InterfaceAlias {a} -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue |
        ForEach-Object {{ $_.NextHop }})
$dns = @((Get-DnsClientServerAddress -InterfaceAlias {a} -AddressFamily IPv4).ServerAddresses)
$adv = @{{}}
foreach ($k in '*SpeedDuplex','*EEE','EnableGreenEthernet','EEELinkAdvertisement','PowerSavingMode') {{
  $p = Get-NetAdapterAdvancedProperty -Name {a} -RegistryKeyword $k -ErrorAction SilentlyContinue
  if ($p) {{ $adv[$k] = [string]($p.RegistryValue | Select-Object -First 1) }}
}}
[pscustomobject]@{{ guid = [string]$ad.InterfaceGuid; dhcp = [string]$ipi.Dhcp; ips = $ips; gw = $gw; dns = $dns;
                   adv = $adv }} | ConvertTo-Json -Depth 4 -Compress
"""
        r = ps(script, check=True)
        return json.loads(r.stdout)

    def up(self, save):
        q = self.query()
        st = self.state
        def lst(v):
            return [v] if isinstance(v, str) else list(v or [])
        st.update(guid=q["guid"], dhcp=q["dhcp"] == "Enabled", ips=lst(q.get("ips")), gw=lst(q.get("gw")),
                  dns=lst(q.get("dns")), adv=q.get("adv") or {}, speed100=bool(self.speed100), fw=True,
                  python=sys.executable)
        save(st)                                              # before changing anything
        a = psq(self.iface)
        key = f"HKLM:\\SYSTEM\\CurrentControlSet\\Services\\Tcpip\\Parameters\\Interfaces\\{st['guid']}"
        ps(f"""
netsh interface ipv4 set address name={a} source=static address={SERVER_IP} mask={NETMASK} | Out-Null
# netsh alone doesn't stick while the link is down (the laptop's card only links once it starts network boot),
# so the saved settings are written too.
Set-ItemProperty {psq(key)} -Name EnableDHCP -Value 0 -Type DWord
Set-ItemProperty {psq(key)} -Name IPAddress -Value @('{SERVER_IP}') -Type MultiString
Set-ItemProperty {psq(key)} -Name SubnetMask -Value @('{NETMASK}') -Type MultiString
Set-ItemProperty {psq(key)} -Name DefaultGateway -Value @() -Type MultiString
Set-NetIPInterface -InterfaceAlias {a} -AddressFamily IPv4 -Dhcp Disabled -PolicyStore PersistentStore -ErrorAction SilentlyContinue
Set-NetIPInterface -InterfaceAlias {a} -AddressFamily IPv4 -Dhcp Disabled -PolicyStore ActiveStore -ErrorAction SilentlyContinue
Get-NetIPAddress -InterfaceAlias {a} -AddressFamily IPv4 -ErrorAction SilentlyContinue |
  Where-Object {{ $_.IPAddress -like '169.254.*' }} | Remove-NetIPAddress -Confirm:$false -ErrorAction SilentlyContinue
""", check=True)
        log(f"{self.iface} = {SERVER_IP}/24 (was: {'automatic (DHCP)' if st['dhcp'] else ', '.join(st['ips']) or 'none'})")
        exe = psq(sys.executable)
        ps(f"""
Get-NetFirewallRule -Group '{FW_GROUP}' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
$c = @{{ Group = '{FW_GROUP}'; Direction = 'Inbound'; Action = 'Allow'; Program = {exe}; InterfaceAlias = {a}; Profile = 'Any' }}
New-NetFirewallRule @c -DisplayName 'Laptop Station DHCP (UDP 67)' -Protocol UDP -LocalPort 67 | Out-Null
New-NetFirewallRule @c -DisplayName 'Laptop Station TFTP (UDP 69 + transfer ports)' -Protocol UDP -LocalPort 69,1024-65535 | Out-Null
New-NetFirewallRule @c -DisplayName 'Laptop Station HTTP packages (TCP 80)' -Protocol TCP -LocalPort 80 | Out-Null
""", check=True)
        log(f"firewall: this helper may answer on {self.iface} only (rule group '{FW_GROUP}')")
        if self.speed100:
            want = {"*SpeedDuplex": "4", "*EEE": "0", "EnableGreenEthernet": "0", "EEELinkAdvertisement": "0",
                    "PowerSavingMode": "0"}
            done = []
            for k, v in want.items():
                if k in st["adv"]:
                    r = ps(f"Set-NetAdapterAdvancedProperty -Name {a} -RegistryKeyword {psq(k)} -RegistryValue {psq(v)}")
                    if r.returncode == 0:
                        done.append(k.strip("*"))
            log("link: 100 Mbps full duplex, power saving off (" + (", ".join(done) or "not supported by this adapter") + ")")

    @staticmethod
    def down(st):
        a = psq(st["iface"])
        ps(f"Get-NetFirewallRule -Group '{FW_GROUP}' -ErrorAction SilentlyContinue | Remove-NetFirewallRule")
        log("firewall rules removed")
        if st.get("speed100"):
            for k, v in (st.get("adv") or {}).items():
                ps(f"Set-NetAdapterAdvancedProperty -Name {a} -RegistryKeyword {psq(k)} -RegistryValue {psq(v)}")
            log("adapter link settings restored")
        key = f"HKLM:\\SYSTEM\\CurrentControlSet\\Services\\Tcpip\\Parameters\\Interfaces\\{st.get('guid', '')}"
        if st.get("dhcp", True):
            ps(f"""
netsh interface ipv4 set address name={a} source=dhcp | Out-Null
netsh interface ipv4 set dnsservers name={a} source=dhcp | Out-Null
Set-ItemProperty {psq(key)} -Name EnableDHCP -Value 1 -Type DWord -ErrorAction SilentlyContinue
""")
            log(f"{st['iface']}: automatic address (DHCP) again")
        else:
            ip, _, plen = (st.get("ips") or [""])[0].partition("/")
            if ip:
                mask = socket.inet_ntoa(struct.pack("!I", (0xFFFFFFFF << (32 - int(plen or 24))) & 0xFFFFFFFF))
                gw = (st.get("gw") or [""])[0]
                cmd = f"netsh interface ipv4 set address name={a} source=static address={ip} mask={mask}"
                if gw:
                    cmd += f" gateway={gw}"
                ps(cmd + " | Out-Null")
                if st.get("dns"):
                    ps(f"Set-DnsClientServerAddress -InterfaceAlias {a} -ServerAddresses " +
                       ",".join(psq(d) for d in st["dns"]))
                log(f"{st['iface']}: fixed address {ip} again")
        log("network restored")


# ------------------------------------------------------------------------------------------------ DHCP
def dhcp_options(data):
    opts, i = {}, 0
    while i < len(data):
        code = data[i]
        if code == 255:
            break
        if code == 0:
            i += 1
            continue
        if i + 1 >= len(data):
            break
        ln = data[i + 1]
        opts[code] = data[i + 2:i + 2 + ln]
        i += 2 + ln
    return opts


class Dhcp:
    def __init__(self, iface):
        self.iface = iface
        self.leases = {}              # mac -> ip
        self.sock = None

    def open(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        reuse(s)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        try:
            if IS_WIN:
                s.bind((SERVER_IP, 67))           # Windows delivers the port's broadcasts to its own address
            else:
                s.setsockopt(socket.SOL_SOCKET, SO_BINDTODEVICE, self.iface.encode() + b"\0")
                s.bind(("", 67))
        except OSError as e:
            s.close()
            raise RuntimeError(f"Can't use the DHCP port (67): {e}. Is another DHCP/PXE server running?")
        self.sock = s

    def close(self):
        if self.sock:
            self.sock.close()
            self.sock = None

    def ip_for(self, mac, wanted=None):
        if mac in self.leases:
            return self.leases[mac]
        used = set(self.leases.values())
        if wanted in POOL and wanted not in used:
            ip = wanted
        else:
            free = [ip for ip in POOL if ip not in used]
            if not free:                 # 20 addresses for one laptop: recycle the oldest
                old = next(iter(self.leases))
                ip = self.leases.pop(old)
            else:
                ip = free[0]
        self.leases[mac] = ip
        return ip

    def reply(self, req, msgtype, yiaddr):
        xid, flags, ciaddr, chaddr = req[4:8], req[10:12], req[12:16], req[28:44]
        pkt = bytearray(240)
        pkt[0:4] = bytes([2, req[1], req[2], 0])
        pkt[4:8] = xid
        pkt[10:12] = flags
        pkt[16:20] = socket.inet_aton(yiaddr)
        pkt[20:24] = socket.inet_aton(SERVER_IP)              # "next server" = us, whatever else the PC has
        pkt[28:44] = chaddr
        pkt[108:108 + len(BOOTFILE)] = BOOTFILE.encode()
        pkt[236:240] = b"\x63\x82\x53\x63"
        out = [(53, bytes([msgtype])), (54, socket.inet_aton(SERVER_IP))]
        if msgtype != 6:
            out += [(51, struct.pack("!I", LEASE_SEC)), (58, struct.pack("!I", LEASE_SEC // 2)),
                    (59, struct.pack("!I", LEASE_SEC * 7 // 8)), (1, socket.inet_aton(NETMASK)),
                    (28, socket.inet_aton("192.168.50.255")), (66, SERVER_IP.encode()), (67, BOOTFILE.encode())]
        for code, val in out:
            pkt += bytes([code, len(val)]) + val
        pkt += b"\xff"
        pkt += b"\0" * max(0, 300 - len(pkt))
        if ciaddr != b"\0\0\0\0" and not (flags[0] & 0x80) and msgtype != 6:
            dest = socket.inet_ntoa(ciaddr)
        else:
            dest = "255.255.255.255"
        self.sock.sendto(bytes(pkt), (dest, 68))

    def poll(self):
        data, _ = self.sock.recvfrom(2048)
        self.handle(data)

    def handle(self, data):
        if len(data) < 240 or data[0] != 1 or data[236:240] != b"\x63\x82\x53\x63":
            return
        o = dhcp_options(data[240:])
        mtype = o.get(53, b"\0")[0]
        mac = ":".join(f"{b:02x}" for b in data[28:28 + min(data[2], 16)])
        client = (o.get(60, b"") or o.get(12, b"")).decode("ascii", "replace")[:40] or "?"
        wanted = socket.inet_ntoa(o[50]) if len(o.get(50, b"")) == 4 else None
        if mtype == 1:                                            # DISCOVER
            ip = self.ip_for(mac, wanted)
            self.reply(data, 2, ip)
            log(f"dhcp: offer {ip} to {mac} ({client})")
        elif mtype == 3:                                          # REQUEST
            sid = o.get(54)
            if sid and sid != socket.inet_aton(SERVER_IP):
                return                                            # the client picked another server
            ip = self.ip_for(mac, wanted)
            asked = wanted or (socket.inet_ntoa(data[12:16]) if data[12:16] != b"\0\0\0\0" else ip)
            if asked != ip:
                self.reply(data, 6, "0.0.0.0")                    # NAK: wrong address, start over
                log(f"dhcp: nak {mac} asked {asked}")
                return
            self.reply(data, 5, ip)
            log(f"dhcp: ack {ip} to {mac} ({client})")
            emit("LEASE", mac, ip, client.replace(" ", "_"))
        elif mtype == 7:                                          # RELEASE
            self.leases.pop(mac, None)


# ------------------------------------------------------------------------------------------------ TFTP
class Tftp:
    def __init__(self, root: Path, stop):
        self.root, self.stop = root.resolve(), stop
        self.sock = None

    def open(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        reuse(s)
        try:
            s.bind((SERVER_IP, 69))
        except OSError as e:
            s.close()
            raise RuntimeError(f"Can't use the TFTP port (69): {e}")
        self.sock = s

    def close(self):
        if self.sock:
            self.sock.close()
            self.sock = None

    def poll(self):
        data, addr = self.sock.recvfrom(2048)
        if len(data) > 2 and struct.unpack("!H", data[:2])[0] == 1:          # RRQ
            threading.Thread(target=self.transfer, args=(data, addr), daemon=True).start()

    @staticmethod
    def error(sock, addr, code, msg):
        sock.sendto(struct.pack("!HH", 5, code) + msg.encode() + b"\0", addr)

    def resolve(self, name):
        name = name.replace("\\", "/").lstrip("/")
        p = (self.root / name).resolve()
        if p != self.root and self.root not in p.parents:
            return None
        return p if p.is_file() else None

    def transfer(self, data, addr):
        parts = data[2:].split(b"\0")
        if len(parts) < 2:
            return
        name = parts[0].decode("latin-1")
        opts = {parts[i].decode("latin-1").lower(): parts[i + 1].decode("latin-1")
                for i in range(2, len(parts) - 1, 2) if parts[i]}
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.bind((SERVER_IP, 0))
            path = self.resolve(name)
            if not path:
                self.error(s, addr, 1, "File not found")
                return
            size = path.stat().st_size
            blksize, timeout = 512, 1.0
            oack = {}
            if "blksize" in opts:
                try:
                    blksize = max(8, min(1468, int(opts["blksize"])))
                    oack["blksize"] = str(blksize)
                except ValueError:
                    pass
            if "tsize" in opts:
                oack["tsize"] = str(size)
            if "timeout" in opts:
                try:
                    timeout = max(1, min(30, int(opts["timeout"])))
                    oack["timeout"] = str(timeout)
                except ValueError:
                    pass
            if oack:
                pkt = struct.pack("!H", 6) + b"".join(k.encode() + b"\0" + v.encode() + b"\0" for k, v in oack.items())
                if not self.send_wait(s, addr, pkt, 0, timeout):
                    return
            with open(path, "rb") as fh:
                block = 1
                while not self.stop.is_set():
                    chunk = fh.read(blksize)
                    if not self.send_wait(s, addr, struct.pack("!HH", 3, block & 0xFFFF) + chunk, block & 0xFFFF, timeout):
                        return
                    if len(chunk) < blksize:
                        break
                    block += 1
            if size > 1_000_000 or name.endswith((".0", ".cfg")) or "/" not in name:
                log(f"tftp: sent {name} ({size // 1024} KB)")
        except Exception as e:
            log(f"tftp: {name}: {e}")
        finally:
            s.close()

    @staticmethod
    def send_wait(s, addr, pkt, want, timeout):
        """Send pkt and wait for ACK `want` (resending a few times). False = client gave up / error."""
        for _ in range(6):
            s.sendto(pkt, addr)
            end = time.time() + timeout
            while time.time() < end:
                r, _, _ = select.select([s], [], [], max(0.01, end - time.time()))
                if not r:
                    break
                resp, frm = s.recvfrom(2048)
                if frm != addr or len(resp) < 4:
                    continue
                op, num = struct.unpack("!HH", resp[:4])
                if op == 5:
                    return False                  # client aborted (pxelinux does this after a tsize probe)
                if op == 4 and num == want:
                    return True
        return False


# ------------------------------------------------------------------------------------------------ HTTP
class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def log_request(self, code="-", size="-"):
        if str(code) != "200":
            log(f"http: {self.requestline} -> {code}")
        elif self.path.endswith((".tcz", ".gz")):
            log(f"http: {self.path}")

    def list_directory(self, path):              # files only by exact name, no folder listings
        self.send_error(404)
        return None


class Servers:
    """DHCP + TFTP + HTTP on 192.168.50.1. Windows removes that address whenever the cable link drops (laptop
    off or rebooting), so the servers are (re)opened each time it comes back."""

    def __init__(self, iface, root: Path, stop):
        self.stop = stop
        self.root = root
        self.dhcp = Dhcp(iface)
        self.tftp = Tftp(root, stop)
        self.httpd = None
        self.up = False

    def open(self):
        self.dhcp.open()
        try:
            self.tftp.open()
            handler = functools.partial(QuietHandler, directory=str(self.root))
            try:
                self.httpd = HttpServer((SERVER_IP, 80), handler)
            except OSError as e:
                raise RuntimeError(f"Can't use the web port (80): {e}. Is another web server running?")
            threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        except Exception:
            self.close()
            raise
        self.up = True

    def close(self):
        self.up = False
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None
        self.dhcp.close()
        self.tftp.close()

    def run(self):
        waiting_logged = False
        last_check = 0
        while not self.stop.is_set():
            if time.time() - last_check > 1.5:
                last_check = time.time()
                present = addr_present()
                if present and not self.up:
                    self.open()
                    log(f"serving DHCP {POOL[0]}-{POOL[-1]}, TFTP and HTTP on {SERVER_IP}")
                    waiting_logged = False
                elif not present and self.up:
                    self.close()
                    log("cable link down (laptop off or restarting); waiting for it")
                elif not present and not waiting_logged:
                    log("waiting for the cable link (it comes up when the laptop starts network boot)")
                    waiting_logged = True
            if not self.up:
                self.stop.wait(0.5)
                continue
            socks = [s for s in (self.dhcp.sock, self.tftp.sock) if s]
            try:
                r, _, _ = select.select(socks, [], [], 0.5)
            except OSError:
                continue
            for s in r:
                try:
                    (self.dhcp if s is self.dhcp.sock else self.tftp).poll()
                except OSError:
                    pass                                   # link went away mid-packet; next check reopens
                except Exception as e:
                    log(f"server: {e}")
        self.close()


# ------------------------------------------------------------------------------------------------ main
def restore(state_path: Path):
    try:
        st = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        log("nothing to restore")
        return
    (WinNet if st.get("os") == "windows" else LinuxNet).down(st)
    state_path.unlink(missing_ok=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--iface")
    ap.add_argument("--root")
    ap.add_argument("--state", required=True)
    ap.add_argument("--speed100", action="store_true")
    ap.add_argument("--restore", action="store_true", help="undo a session that ended without cleaning up")
    a = ap.parse_args()
    if not is_admin():
        emit("ERROR", "the network helper needs Administrator (Windows) or root (Linux)")
        return 2
    state_path = Path(a.state)
    if a.restore:
        restore(state_path)
        emit("STOPPED")
        return 0
    if not a.iface or not a.root:
        emit("ERROR", "--iface and --root are required")
        return 2
    root = Path(a.root)
    if not (root / BOOTFILE).is_file():
        emit("ERROR", f"{root / BOOTFILE} is missing. Run tools/setup.py first.")
        return 2
    if state_path.exists():                                      # an earlier session died: put that back first
        log("undoing an earlier session that did not finish")
        restore(state_path)

    stop = threading.Event()

    def finish(*_):
        stop.set()
    for sig in (signal.SIGTERM, signal.SIGINT) + (() if IS_WIN else (signal.SIGHUP,)):
        signal.signal(sig, finish)

    def save(st):
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(st, indent=1), encoding="utf-8")

    net = (WinNet if IS_WIN else LinuxNet)(a.iface, a.speed100)
    changed = False
    rc = 0
    try:
        changed = True
        net.up(save)
        emit("READY")

        def watch_stdin():                         # "stop" or EOF (app closed/crashed) ends the session
            for line in sys.stdin:
                if line.strip() == "stop":
                    break
            stop.set()
        threading.Thread(target=watch_stdin, daemon=True).start()
        Servers(a.iface, root, stop).run()
    except Exception as e:
        emit("ERROR", str(e).replace("\n", " "))
        rc = 1
    finally:
        stop.set()
        if changed and state_path.exists():
            try:
                restore(state_path)
            except Exception as e:
                log(f"restore problem: {e}")
        emit("STOPPED")
    return rc


if __name__ == "__main__":
    sys.exit(main())

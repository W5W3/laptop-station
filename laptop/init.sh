#!/bin/sh
# Laptop Station boot setup (runs as root from /opt/bootlocal.sh; log: /tmp/station.log).
# 1. fixed address 192.168.50.2 on the cable  2. the SSH server (Dropbear, ~150 KB) from the PC  3. start it
# Nothing else is loaded here: CD, DVD and sound tools come from the PC the first time they are used.
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
S=/opt/station
echo "station init $(date)"

# --- network: a fixed alias so the PC always finds us, whether or not DHCP worked
i=0
while [ ! -e /sys/class/net/eth0 ] && [ $i -lt 60 ]; do sleep 1; i=$((i+1)); done
ifconfig eth0 up
ifconfig eth0:0 192.168.50.2 netmask 255.255.255.0 up
echo "eth0:0 = 192.168.50.2"

# --- packages come from the PC's web server (its folder tftproot), never from the internet
echo "http://192.168.50.1/" > /opt/tcemirror
n=0
until su tc -c "tce-load -wi dropbear"; do
  n=$((n+1)); [ $n -ge 10 ] && { echo "tce-load failed"; break; }
  echo "tce-load retry $n"; sleep 3
done

# --- SSH: baked host key, the PC's public key only, no passwords, no root logins
H=/home/tc
mkdir -p $H/.ssh /usr/local/etc/dropbear
cp $S/authorized_keys $H/.ssh/authorized_keys
chown -R tc:staff $H/.ssh
chmod go-w $H; chmod 700 $H/.ssh; chmod 600 $H/.ssh/authorized_keys
KEY=/usr/local/etc/dropbear/dropbear_ed25519_host_key
cp $S/dropbear_ed25519_host_key $KEY; chmod 600 $KEY
if /usr/local/sbin/dropbear -s -w -K 10 -p 22 -r $KEY; then
  echo "dropbear started"
else                                       # fall back to converting the OpenSSH copy of the same key
  echo "dropbear did not start with the baked key; converting the OpenSSH key"
  /usr/local/bin/dropbearconvert openssh dropbear $S/ssh_host_ed25519_key $KEY && \
    /usr/local/sbin/dropbear -s -w -K 10 -p 22 -r $KEY && echo "dropbear started"
fi

# --- drives
modprobe floppy 2>/dev/null
mkdir -p /mnt/floppy /mnt/disc /tmp/burn
chown tc:staff /tmp/burn

touch /tmp/station.ready
echo "station ready $(date)"

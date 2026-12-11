#!/bin/sh
# Laptop Station: replaces Tiny Core's empty /opt/bootlocal.sh (run in the background by bootsync.sh).
/opt/station/init.sh > /tmp/station.log 2>&1 &

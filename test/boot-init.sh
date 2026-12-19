#!/bin/sh
# /init of the throwaway test initramfs: report what a real ctr-init will depend on.
/bin/busybox --install -s /bin
mount -t proc proc /proc; mount -t sysfs sys /sys; mount -t devtmpfs dev /dev 2>/dev/null
sleep 8 # time to attach to the serial socket after "qm start"
echo "GUEST kernel=$(uname -r)"
echo "GUEST ip=$(ifconfig eth0 2>/dev/null | sed -n 's/.*inet addr:\([0-9.]*\).*/\1/p')"
grep -E "^(domain|nameserver)" /proc/net/pnp 2>/dev/null | sed "s/^/GUEST dhcp /"
echo "GUEST fwcfg=$(cat /sys/firmware/qemu_fw_cfg/by_name/opt/ctr/config/raw 2>/dev/null)"
for d in /sys/block/vd*; do echo "GUEST disk ${d##*/} sectors=$(cat "$d/size")"; done
echo "GUEST nic=$(ls /sys/class/net | grep -v lo | tr '\n' ' ')"
echo "GUEST fs=$(grep -owE 'erofs|overlay|ext4' /proc/filesystems | sort | tr '\n' ' ')"
if [ -e /dev/input/event0 ]; then
    echo "GUEST READY"
    timeout 60 dd if=/dev/input/event0 of=/dev/null bs=24 count=1 2>/dev/null && echo "GUEST powerkey received"
else
    echo "GUEST no power button input device"; echo "GUEST READY"; sleep 5
fi
echo "GUEST done"
poweroff -f

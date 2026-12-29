#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Reproducible single-package build. No network or root access required.
set -euo pipefail
cd "$(dirname "$0")"
umask 022
export LC_ALL=C TZ=UTC
export SOURCE_DATE_EPOCH=${SOURCE_DATE_EPOCH:-1797984000}
name=minisforum-ms03-it5571
version=$(sed -n 's/^MODULE_VERSION("\([0-9.]*\)");$/\1/p' driver/ms03_it5571.c)
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
revision=11
deb=${name}_${version}-${revision}_amd64.deb
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
root=$tmp/root
dk=$root/usr/src/$name-$version
doc=$root/usr/share/doc/$name
mkdir -p "$root"/{DEBIAN,etc/default,usr/bin,usr/lib/{systemd/system,minisforum-monitor}} "$dk" "$doc" dist

install -m644 driver/ms03_it5571.c "$dk/"
echo 'obj-m += ms03_it5571.o' > "$dk/Makefile"
cat > "$dk/dkms.conf" <<EOF
PACKAGE_NAME="$name"
PACKAGE_VERSION="$version"
BUILT_MODULE_NAME[0]="ms03_it5571"
DEST_MODULE_LOCATION[0]="/updates/dkms"
AUTOINSTALL="yes"
EOF
cat >> "$dk/dkms.conf" <<'EOF'
MAKE[0]="make -C ${kernel_source_dir} M=${dkms_tree}/${PACKAGE_NAME}/${PACKAGE_VERSION}/build modules"
EOF

install -m644 monitor/{monitor.py,smart.py,diskio.py,dashboard.html,favicon.svg} "$root/usr/lib/minisforum-monitor/"
base64 -d monitor/favicon.ico.gz.b64 | gzip -dc > "$root/usr/lib/minisforum-monitor/favicon.ico"
install -m644 packaging/*.service "$root/usr/lib/systemd/system/"
install -m755 packaging/ms03-sensors "$root/usr/bin/"
cat > "$root/usr/bin/minisforum-monitor" <<'EOF'
#!/bin/sh
exec /usr/bin/python3 -E -s -B /usr/lib/minisforum-monitor/monitor.py "$@"
EOF
chmod 755 "$root/usr/bin/minisforum-monitor"
cat > "$root/etc/default/minisforum-monitor" <<'EOF'
# Bind a single RFC 1918 IPv4 on the default route interface.
# To select the management network, set LAN_IP to its assigned IPv4 instead.
LAN_IP=auto
EOF
echo /etc/default/minisforum-monitor > "$root/DEBIAN/conffiles"

install -m644 README.md "$doc/"
cat > "$doc/copyright" <<'EOF'
Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: minisforum-ms03-it5571
Source: https://github.com/shenlijun/minisforum-ms03-it5571

Files: *
Copyright: 2026 shenlijun
           2026 SirRenix
License: GPL-2.0-only
Comment: Adapted from shenlijun/minisforum-it5571-monitor (b6f7290)
 and SirRenix/n5-fangov. Changes for MS-03 on 2026-12-23.

Files: driver/*
Copyright: ltdstudio and contributors of minisforum-n5-it5571
           2026 SirRenix
           2026 shenlijun
License: GPL-2.0-only
Comment: Derived from ltdstudio/minisforum-n5-it5571 at feb6d9a via
 SirRenix/minisforum-n5pro-fan-proxmox and
 shenlijun/minisforum-it5571-fan-proxmox at 7977614.

License: GPL-2.0-only
 This software is distributed without warranty under version 2 of the
 GNU General Public License. On Debian systems see
 /usr/share/common-licenses/GPL-2 for the full license.
EOF
cat > "$root/DEBIAN/preinst" <<'EOF'
#!/bin/sh
set -eu
case "$1" in
    install|upgrade)
        d=/sys/class/dmi/id
        if [ "$(cat "$d/sys_vendor" 2>/dev/null)" != "Micro Computer (HK) Tech Limited" ] ||
           [ "$(cat "$d/product_name" 2>/dev/null)" != MS-03 ] ||
           [ "$(cat "$d/board_name" 2>/dev/null)" != PTWSA ]; then
            echo "Requires a Minisforum MS-03 / PTWSA host. Check DMI vendor, product and board." >&2
            exit 1
        fi
        ;;
esac
EOF
cat > "$root/DEBIAN/postrm" <<'EOF'
#!/bin/sh
set -eu
if [ "$1" = remove ] && [ -d /run/systemd/system ]; then
    systemctl daemon-reload
fi
EOF
for script in postinst prerm; do
    sed "s/@VERSION@/$version/g" "packaging/$script" > "$root/DEBIAN/$script"
done
for script in preinst postinst prerm postrm; do
    sh -n "$root/DEBIAN/$script"
    chmod 755 "$root/DEBIAN/$script"
done
old='minisforum-it5571-dkms, minisforum-n5-it5571-dkms, minisforum-monitor'
cat > "$root/DEBIAN/control" <<EOF
Package: $name
Version: $version-$revision
Section: admin
Priority: optional
Architecture: amd64
Maintainer: shenlijun <shenlijun@users.noreply.github.com>
Homepage: https://github.com/shenlijun/$name
Installed-Size: $(du -ks --apparent-size "$root/usr" "$root/etc" | awk '{sum+=$1} END {print sum}')
Depends: dkms (>= 3.0), build-essential, libelf-dev, pahole, zstd, proxmox-default-headers | linux-headers-amd64, kmod, lm-sensors, python3 (>= 3.9), smartmontools (>= 7.2), systemd, iproute2
Conflicts: $old
Replaces: $old
Description: Minisforum MS-03 IT5571 read-only sensors and LAN dashboard
 PTWSA-only DKMS module, lm-sensors detection, hwmon and SMART collection
 and a read-only LAN HTTP dashboard. Fan regulation stays with firmware.
EOF
(
    cd "$root"
    find usr -type f -print0 | sort -z | xargs -0 md5sum > DEBIAN/md5sums
    find . -exec touch -h -d "@$SOURCE_DATE_EPOCH" {} +
)
dpkg-deb --root-owner-group -Zxz -z9 --threads-max=1 -b "$root" "dist/$deb"
(cd dist && sha256sum "$deb" > "$deb.sha256" && sha256sum -c "$deb.sha256")

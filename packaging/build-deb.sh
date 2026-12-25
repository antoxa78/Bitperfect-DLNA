#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PACKAGE="bitperfect-dlna"
ARCH="all"
VERSION="$(dpkg-parsechangelog -l debian/changelog -S Version)"
APP_VERSION="$(sed -n 's/^APP_VERSION = "\([^"]*\)"$/\1/p' bitperfect_dlna.py | head -n 1)"
if [[ -z "$VERSION" || -z "$APP_VERSION" || "$VERSION" != "$APP_VERSION" ]]; then
    echo "error: debian/changelog version '$VERSION' does not match APP_VERSION '$APP_VERSION'" >&2
    exit 1
fi

OUT_DIR="${OUT_DIR:-$ROOT/dist}"
OUTPUT="$OUT_DIR/${PACKAGE}_${VERSION}_${ARCH}.deb"
mkdir -p "$OUT_DIR"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

STAGE="$WORK/${PACKAGE}_${VERSION}_${ARCH}"
DEBIAN_DIR="$STAGE/DEBIAN"
APP_DIR="$STAGE/usr/lib/$PACKAGE"
DOC_DIR="$STAGE/usr/share/doc/$PACKAGE"

install -d -m 0755 \
    "$DEBIAN_DIR" \
    "$STAGE/usr/bin" \
    "$APP_DIR/icons" \
    "$STAGE/usr/share/applications" \
    "$STAGE/usr/share/icons" \
    "$STAGE/usr/share/man/man1" \
    "$DOC_DIR"

for file in bitperfect_dlna.py dlna_cast_file.py dlna_cast_state.py \
            dlna_pulse_cast.py; do
    install -m 0644 "$file" "$APP_DIR/$file"
done
cp -R icons/hicolor icons/tray "$APP_DIR/icons/"
chmod -R u=rwX,go=rX "$APP_DIR/icons"
for size_dir in icons/hicolor/*; do
    [[ -d "$size_dir/apps" ]] || continue
    size="${size_dir##*/}"
    install -d -m 0755 "$STAGE/usr/share/icons/hicolor/$size/apps"
    for icon_file in "$size_dir/apps/"*; do
        [[ -f "$icon_file" ]] || continue
        install -m 0644 "$icon_file" "$STAGE/usr/share/icons/hicolor/$size/apps/"
    done
done
install -m 0644 debian/bitperfect-dlna.desktop "$STAGE/usr/share/applications/"
install -m 0644 debian/bitperfect-dlna.1 "$STAGE/usr/share/man/man1/"
install -m 0644 debian/copyright "$DOC_DIR/copyright"
install -m 0644 README.md "$DOC_DIR/README.md"
gzip -9 -n -c debian/changelog > "$DOC_DIR/changelog.Debian.gz"
chmod 0644 "$DOC_DIR/changelog.Debian.gz"

make_wrapper() {
    local name="$1"
    local target="$2"
    cat > "$STAGE/usr/bin/$name" <<EOF
#!/bin/sh
exec /usr/bin/python3 /usr/lib/$PACKAGE/$target "\$@"
EOF
    chmod 0755 "$STAGE/usr/bin/$name"
}

make_wrapper "$PACKAGE" "bitperfect_dlna.py"
make_wrapper "$PACKAGE-cast-file" "dlna_cast_file.py"
make_wrapper "$PACKAGE-pulse-cast" "dlna_pulse_cast.py"

cat > "$DEBIAN_DIR/postinst" <<'EOF'
#!/bin/sh
set -e
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -q -t -f /usr/share/icons/hicolor >/dev/null 2>&1 || true
fi
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database -q /usr/share/applications >/dev/null 2>&1 || true
fi
exit 0
EOF
cp "$DEBIAN_DIR/postinst" "$DEBIAN_DIR/postrm"
chmod 0755 "$DEBIAN_DIR/postinst" "$DEBIAN_DIR/postrm"

INSTALLED_SIZE="$(du -sk "$STAGE/usr" | awk '{print $1}')"
MAINTAINER="$(sed -n 's/^Maintainer: //p' debian/control | head -n 1)"
CONTROL_STANZA="$(awk 'BEGIN { RS=""; ORS="\n\n" } /^Package:/ { print; exit }' debian/control)"
printf '%s\n' "$CONTROL_STANZA" | awk \
    -v version="$VERSION" \
    -v maintainer="$MAINTAINER" \
    -v size="$INSTALLED_SIZE" '
    /^Package:/ {
        print
        print "Version: " version
        print "Maintainer: " maintainer
        next
    }
    /^Description:/ && !inserted {
        print "Installed-Size: " size
        inserted = 1
    }
    { print }
' > "$DEBIAN_DIR/control"
chmod 0644 "$DEBIAN_DIR/control"

(
    cd "$STAGE"
    find usr -type f -print0 | sort -z | xargs -0 md5sum
) > "$DEBIAN_DIR/md5sums"
chmod 0644 "$DEBIAN_DIR/md5sums"

dpkg-deb --build --root-owner-group "$STAGE" "$OUTPUT" >/dev/null
echo "$OUTPUT"

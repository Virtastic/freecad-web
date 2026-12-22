#!/usr/bin/env bash
# SPDX-License-Identifier: LGPL-2.1-or-later
# Copyright (c) Virtastic
# Pack the web root of a built image as a tarball with a checksum.
#
#     bash tools/pack-web-root.sh <image> <tag> [outdir]
#     bash tools/pack-web-root.sh ghcr.io/virtastic/freecad-web:v1.0.9 v1.0.9 dist
#
# For people who serve freecad-web from their own web server (GitHub #28). The files in
# play-gui/ are not that: infra/Dockerfile patches FreeCAD.js, compiles the translations,
# writes the .gz/.br copies and stamps every ?v= URL. So this takes the files OUT of the
# image instead of repeating those steps, and the two cannot drift apart.
#
# Writes <outdir>/freecad-web-<tag>-webroot.tar.gz and the same name with .sha256. Inside:
#     html/         /usr/share/nginx/html, byte for byte
#     nginx.conf    the server config the image uses. The isolation headers in it are
#                   required, and so is Content-Encoding on the .gz and .br copies.
#
# The same image always gives the same tarball: order, owner and times are fixed.
set -euo pipefail

IMAGE="${1:?image to take the web root from}"
TAG="${2:?release tag, used in the file name}"
OUT="${3:-.}"

NAME="freecad-web-${TAG}-webroot.tar.gz"
WORK="$(mktemp -d)"
CID=""
cleanup() {
    [ -z "$CID" ] || docker rm "$CID" >/dev/null 2>&1 || true
    rm -rf "$WORK"
}
trap cleanup EXIT

mkdir -p "$OUT"
# Created, never started: only its files are wanted.
CID="$(docker create "$IMAGE")"
docker cp -q "$CID:/usr/share/nginx/html" "$WORK/html"
docker cp -q "$CID:/etc/nginx/conf.d/freecad.conf" "$WORK/nginx.conf"

# A tarball that is missing the engine or was never stamped is worse than none.
for f in freecad-gui.html FreeCAD.js FreeCAD.wasm FreeCAD.data FreeCAD.data.gz \
         gmsh.wasm ccx.wasm i18n/index.json am/fcweb_share.py LICENSE NOTICE; do
    [ -s "$WORK/html/$f" ] || { echo "!! $f is missing from $IMAGE" >&2; exit 1; }
done
stamp="$(md5sum "$WORK/html/FreeCAD.wasm" | cut -c1-12)"
grep -q "FreeCAD.wasm?v=$stamp" "$WORK/html/freecad-gui.html" \
    || { echo "!! freecad-gui.html is not stamped for this FreeCAD.wasm" >&2; exit 1; }

epoch="$(date -d "$(docker image inspect "$IMAGE" --format '{{.Created}}')" +%s)"
tar --sort=name --owner=0 --group=0 --numeric-owner --mtime="@$epoch" \
    -C "$WORK" -cf - html nginx.conf | gzip -n -6 > "$OUT/$NAME"
# Relative name, so `sha256sum -c` works wherever both files are downloaded to.
( cd "$OUT" && sha256sum "$NAME" > "$NAME.sha256" )
ls -l "$OUT/$NAME"
cat "$OUT/$NAME.sha256"

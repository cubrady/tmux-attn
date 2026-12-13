#!/bin/sh
# Rebuilds web/icons/vendor/mediabunny-<version>-convert.min.js: only the parts the upload page uses
# (MP4/MOV/WebM/MKV in, MP4 out, Conversion), tree-shaken out of the published npm package.
# mediabunny is MPL-2.0; the unmodified license text ships next to the bundle.
# Usage: sh contrib/vendor/mediabunny/build.sh [version]    (needs npm and bun)
set -eu
VERSION="${1:-1.66.7}"
HERE=$(cd "$(dirname "$0")" && pwd)
OUT="$HERE/../../../web/icons/vendor"
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
cd "$WORK"
npm pack "mediabunny@$VERSION" --silent >/dev/null
tar xzf "mediabunny-$VERSION.tgz"
cp "$HERE/entry.mjs" entry.mjs
bun build entry.mjs --minify --format=esm --target=browser --outfile=out.js >/dev/null
cp out.js "$OUT/mediabunny-$VERSION-convert.min.js"
cp package/LICENSE "$OUT/mediabunny.LICENSE.txt"
echo "wrote $OUT/mediabunny-$VERSION-convert.min.js ($(wc -c < out.js) bytes)"

#!/bin/sh
# Release users download one file, not a checkout. Keep .env adjacent and
# remove the source-only build stanza; never resolve operator variables here.
set -eu
source_dir=$(dirname "$0")/../compose
awk '
    /^# 新装可直接使用发行镜像/ { print "# 使用发行镜像，可选的 .env 文件放在本文件旁。"; next }
    /^    build:$/ { in_build=1; builds++; next }
    in_build && /^      / { next }
    { in_build=0 }
    /- path: \.\.\/\.\.\/\.env$/ { sub(/\.\.\/\.\.\/\.env$/, ".env"); files++ }
    { print }
    END { if (builds != 1 || files != 2) exit 1 }
' "$source_dir/compose.all-in-one.yml"

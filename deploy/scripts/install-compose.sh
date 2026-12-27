#!/bin/sh
# Fresh Linux installation only. Never update an existing Compose project here.
set -eu
umask 077
version=4.0.0
release="https://github.com/gnod-x/quark-vod/releases/download/v$version"
image="ghcr.io/gnod-x/quark-vod:$version"
directory=quark-vod
for tool in docker curl sha256sum; do
    command -v "$tool" >/dev/null || { echo "请先安装 $tool" >&2; exit 1; }
done
docker compose version >/dev/null
arch=$(docker version --format '{{.Server.Arch}}')
case "$arch" in
    amd64|arm64) ;;
    *) echo "此架构请从源码构建。" >&2; exit 1 ;;
esac
if [ -n "${COMPOSE_PROJECT_NAME:-}" ] || [ -n "${QUARK_VOD_IMAGE:-}" ] || [ -n "${QUARK_VOD_IMAGE_VERSION:-}" ]; then
    echo "请清除项目名和镜像覆盖项，或手动部署。" >&2
    exit 1
fi
for kind in container volume network; do
    case "$kind" in
        container) found=$(docker container ls -aq --filter "label=com.docker.compose.project=$directory") ;;
        *) found=$(docker "$kind" ls -q --filter "label=com.docker.compose.project=$directory") ;;
    esac
    if [ -n "$found" ]; then
        echo "检测到已有项目，请按升级说明操作。" >&2
        exit 1
    fi
done
mkdir "$directory" || { echo "请在没有 quark-vod 子目录的位置运行。" >&2; exit 1; }
cd "$directory"
fetch() {
    curl --proto '=https' --proto-redir '=https' -fsSL --retry 3 "$release/$1" -o "$1"
}
verified_download() {
    expected=$(awk -v name="$1" '$2 == name { print $1 }' SHA256SUMS)
    [ "${#expected}" -eq 64 ] || { echo "校验清单缺少 $1" >&2; exit 1; }
    fetch "$1"
    printf '%s  %s\n' "$expected" "$1" | sha256sum --check -
}
fetch SHA256SUMS
verified_download compose.all-in-one.yml
if ! docker pull "$image"; then
    echo "改从 GitHub Release 下载同版本 Docker 镜像。"
    archive="quark-vod-$version-linux-$arch.tar.gz"
    verified_download "$archive"
    docker load -i "$archive"
    docker image inspect "$image" >/dev/null
    rm -- "$archive"
fi
docker compose -f compose.all-in-one.yml up -d --no-build --wait
echo "请在服务器本机打开 http://127.0.0.1:8099/admin 完成初始化。配置与数据卷操作见 docs/quickstart.md。"

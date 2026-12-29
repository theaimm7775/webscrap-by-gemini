#!/usr/bin/env bash
# Puts the proxy engines into jniLibs: downloads sing-box (pinned SHA-256) and builds wireproxy from a
# pinned commit. Building wireproxy needs Go and the Android NDK.
set -euo pipefail
cd "$(dirname "$0")/.."
SINGBOX=1.14.4
WIREPROXY=v1.1.3
WIREPROXY_COMMIT=31a9a34498267d7fb8aeff05aba79d929b15eb39
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

get() { # url sha256 outfile
  curl -fsSL --retry 3 -o "$3" "$1"
  echo "$2  $3" | sha256sum -c -
}

abi="${1:-arm64-v8a}"
out="app/src/main/jniLibs/$abi"
mkdir -p "$out"
case "$abi" in
  arm64-v8a)
    get "https://github.com/SagerNet/sing-box/releases/download/v$SINGBOX/sing-box-$SINGBOX-android-arm64.tar.gz" \
        fb3a6c5197f4044f82c8fd75e01ce14c28b6abdd4c3df84bb987d41a962a320f "$tmp/sb.tgz"
    goarch=arm64 triple=aarch64-linux-android
    ;;
  x86_64)
    get "https://github.com/SagerNet/sing-box/releases/download/v$SINGBOX/sing-box-$SINGBOX-android-amd64.tar.gz" \
        e72a8eead1ace9ce84a4ed07dfbf364e87562b736463fc00967b845cf9b3b8ac "$tmp/sb.tgz"
    goarch=amd64 triple=x86_64-linux-android
    ;;
  *) echo "unknown ABI $abi" >&2; exit 1 ;;
esac
mkdir "$tmp/sb"
tar -xzf "$tmp/sb.tgz" -C "$tmp/sb"
install -m 755 "$(find "$tmp/sb" -type f -name sing-box | head -1)" "$out/libsingbox.so"

git clone -q --depth 1 --branch "$WIREPROXY" https://github.com/windtf/wireproxy "$tmp/wp"
test "$(git -C "$tmp/wp" rev-parse HEAD)" = "$WIREPROXY_COMMIT"
# wireproxy sandboxes itself with Landlock, whose system calls Android forbids to apps (the process
# dies with SIGSYS), so both sandbox functions return immediately.
main="$tmp/wp/cmd/wireproxy/main.go"
sed -i -E '/^func (lock|lockNetwork)\(.*\{$/a\\treturn' "$main"
test "$(grep -A1 -E '^func (lock|lockNetwork)\(' "$main" | grep -cP '^\treturn$')" = 2
ndk="${ANDROID_NDK_LATEST_HOME:-${ANDROID_NDK_HOME:?set ANDROID_NDK_HOME to the Android NDK}}"
CC="$ndk/toolchains/llvm/prebuilt/linux-x86_64/bin/${triple}24-clang" CGO_ENABLED=1 GOOS=android GOARCH="$goarch" \
  go -C "$tmp/wp" build -trimpath -ldflags "-s -w -X main.version=$WIREPROXY" -o "$PWD/$out/libwireproxy.so" ./cmd/wireproxy
ls -la "$out"

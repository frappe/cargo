#!/bin/bash
# Runs over SSH on one of a SeaweedFS cluster's machines. Arguments come from the environment.
set -euo pipefail

: "${SEAWEEDFS_VERSION:?SEAWEEDFS_VERSION is required}"
WEED="${WEED:-/usr/local/bin/weed}"

case "$(uname -m)" in
	x86_64) arch=amd64 ;;
	aarch64 | arm64) arch=arm64 ;;
	*) echo "SeaweedFS publishes no build for $(uname -m)" >&2; exit 1 ;;
esac

if ! id seaweedfs >/dev/null 2>&1; then
	useradd --system --no-create-home --shell /usr/sbin/nologin seaweedfs
fi
install -d -m 755 /etc/seaweedfs

# Only the open-source (Apache-2.0) releases on GitHub; the large_disk build lifts the 30 GB
# volume size limit.
url="https://github.com/seaweedfs/seaweedfs/releases/download/$SEAWEEDFS_VERSION/linux_${arch}_large_disk.tar.gz"

# `weed version` cannot tell an open-source build from any other, so Cargo records the release it
# installed and the binary it got. A rerun with both unchanged downloads nothing; a binary put
# there any other way is replaced.
release="/etc/seaweedfs/release"
installed="$(sha256sum "$WEED" 2>/dev/null | awk '{print $1}' || true)"
if [ "$(cat "$release" 2>/dev/null || true)" != "$url $installed" ]; then
	workdir="$(mktemp -d)"
	trap 'rm -rf "$workdir"' EXIT

	expected="$(curl -fsSL "$url.md5" | awk '{print $1}')"
	curl -fsSL -o "$workdir/weed.tar.gz" "$url"
	actual="$(md5sum "$workdir/weed.tar.gz" | awk '{print $1}')"
	if [ "$expected" != "$actual" ]; then
		echo "$url has md5 $actual, the release says $expected" >&2
		exit 1
	fi

	tar -xzf "$workdir/weed.tar.gz" -C "$workdir" weed
	install -m 755 "$workdir/weed" "$WEED"
	echo "$url $(sha256sum "$WEED" | awk '{print $1}')" > "$release"
fi

"$WEED" version

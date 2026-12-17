#!/bin/bash
# Runs over SSH on an ssd machine of a SeaweedFS cluster: the filers' metadata store.
set -euo pipefail

if ! dpkg -s mariadb-server >/dev/null 2>&1; then
	export DEBIAN_FRONTEND=noninteractive
	apt-get update -q
	apt-get install -y -q mariadb-server
fi

mariadb --version

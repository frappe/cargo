#!/bin/bash
# Runs over SSH on a gateway. Installs OpenResty in place of Caddy and nginx, reading its sites
# from /etc/openresty/conf.d and its Lua modules from /etc/openresty/lua.
set -euo pipefail

systemctl disable --now caddy 2> /dev/null || true
systemctl disable --now nginx 2> /dev/null || true

. /etc/os-release
architecture="$(dpkg --print-architecture)"
case "$architecture" in
	amd64) repository="http://openresty.org/package/$ID" ;;
	arm64) repository="http://openresty.org/package/arm64/$ID" ;;
	*) echo "OpenResty publishes no package for $architecture" >&2; exit 1 ;;
esac
case "$ID" in
	ubuntu) component="main" ;;
	debian) component="openresty" ;;
	*) echo "OpenResty publishes no package for $ID" >&2; exit 1 ;;
esac

apt-get update -y
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends curl gnupg ca-certificates
curl -fsSL https://openresty.org/package/pubkey.gpg | gpg --dearmor --yes -o /usr/share/keyrings/openresty.gpg
echo "deb [signed-by=/usr/share/keyrings/openresty.gpg] $repository $VERSION_CODENAME $component" \
	> /etc/apt/sources.list.d/openresty.list
apt-get update -y
DEBIAN_FRONTEND=noninteractive apt-get install -y openresty

install -d /etc/openresty/conf.d /etc/openresty/lua
cat > /usr/local/openresty/nginx/conf/nginx.conf <<'NGINX_CONF'
worker_processes auto;

events {
	worker_connections 4096;
}

http {
	include mime.types;
	default_type application/octet-stream;
	sendfile on;
	keepalive_timeout 65;
	include /etc/openresty/conf.d/*.conf;
}
NGINX_CONF

systemctl enable openresty
systemctl reload-or-restart openresty

#!/bin/bash
{#-
  Rendered per machine and run over SSH: places every unit and config file its services need,
  starts every unit, then prints "<unit> <state>" for each. A file is only rewritten when it
  differs, and only units whose files changed restart, so a rerun with nothing new does nothing.
#}
set -euo pipefail

{% if directories %}
install -d -o seaweedfs -g seaweedfs -m 750 {{ directories }}
{% endif %}

restart=()
write() { # <path> <mode> <unit>, base64 content on stdin
	local file
	file="$(mktemp)"
	base64 -d > "$file"
	if ! cmp -s "$file" "$1"; then
		install -D -m "$2" -o root -g seaweedfs "$file" "$1"
		restart+=("$3")
	fi
	rm -f "$file"
}
{% for file in files %}
write {{ file.path }} {{ file.mode }} {{ file.unit }} <<< {{ file.content }}
{%- endfor %}

# Every unit is tried and reported, so one that fails does not hide how the others are doing.
systemctl daemon-reload
systemctl enable --now {{ units }} || true
for unit in $(printf '%s\n' ${restart[@]+"${restart[@]}"} | sort -u); do
	systemctl restart "$unit" || true
done

for unit in {{ units }}; do
	echo "$unit $(systemctl is-active "$unit" || true)"
done

#!/bin/bash
# Runs over SSH on the MariaDB primary. Idempotent: the password is reset to the cluster's each run.
set -euo pipefail

: "${MARIADB_PASSWORD:?MARIADB_PASSWORD is required}"

# Debian's root logs in over the local socket, without a password.
mariadb <<SQL
CREATE DATABASE IF NOT EXISTS seaweedfs CHARACTER SET utf8mb4 COLLATE utf8mb4_bin;
CREATE USER IF NOT EXISTS 'seaweedfs'@'%' IDENTIFIED BY '${MARIADB_PASSWORD}';
ALTER USER 'seaweedfs'@'%' IDENTIFIED BY '${MARIADB_PASSWORD}';
GRANT ALL PRIVILEGES ON seaweedfs.* TO 'seaweedfs'@'%';
SQL

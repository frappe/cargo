#!/bin/bash
# Installs auditd and the Frappe Cloud audit rules. Cargo runs it as root over SSH in two places:
#   1. On each machine that Cargo manages (Garage nodes and the datum host), before their service installs.
#   2. At the start of each Pilot image build, so each VM that a user gets from a Cargo image has auditd.
# It is safe to run again: a second run only rewrites the rules file and loads it.
set -euo pipefail

# A new machine can still run unattended-upgrades, so apt waits up to 5 minutes for its lock.
if ! command -v auditctl > /dev/null; then
	apt-get -o DPkg::Lock::Timeout=300 update -qq
	DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 install -y -qq auditd
fi

cat > /etc/audit/rules.d/50-cargo.rules <<'RULES'
# Frappe Cloud audit rules. Search the events with: ausearch -k <key> -i
# The rules are not locked with -e 2, so they can change without a reboot.

# identity: changes to users and groups.
-w /etc/passwd -p wa -k identity
-w /etc/group -p wa -k identity
-w /etc/shadow -p wa -k identity
-w /etc/gshadow -p wa -k identity

# privilege, sshd: changes to who can use sudo, and to the SSH server settings.
-w /etc/sudoers -p wa -k privilege
-w /etc/sudoers.d -p wa -k privilege
-w /etc/ssh/sshd_config -p wa -k sshd
-w /etc/ssh/sshd_config.d -p wa -k sshd

# time: changes to the clock and the time zone.
-w /etc/localtime -p wa -k time
-a always,exit -F arch=b64 -S adjtimex,settimeofday,clock_settime -k time
-a always,exit -F arch=b32 -S adjtimex,settimeofday,clock_settime -k time

# network: changes to the hostname and the hosts file.
-w /etc/hosts -p wa -k network
-w /etc/hostname -p wa -k network
-a always,exit -F arch=b64 -S sethostname,setdomainname -k network
-a always,exit -F arch=b32 -S sethostname,setdomainname -k network

# apparmor, modules: changes to AppArmor profiles, and kernel modules that load or unload.
-w /etc/apparmor.d -p wa -k apparmor
-a always,exit -F arch=b64 -S init_module,finit_module,delete_module -k modules
-a always,exit -F arch=b32 -S init_module,finit_module,delete_module -k modules

# commands: each command that a logged-in user runs. System services have no login user, so they are not recorded.
# Services in a user's systemd session, such as the frappe bench on a Pilot VM, have one, so they are recorded.
-a always,exit -F arch=b64 -S execve -F auid!=unset -k commands
-a always,exit -F arch=b32 -S execve -F auid!=unset -k commands
RULES

systemctl enable --now auditd
augenrules --load

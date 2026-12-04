from cloudtoolkit.ssh.client import read_script


def auditd_script() -> str:
	"""Installs auditd with Cargo's audit rules. Cargo runs it on each machine it manages and in each Pilot image build."""
	return read_script("cargo", "conf", "auditd", "install.sh")

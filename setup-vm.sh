#!/usr/bin/env bash
# One-time hardening + Docker install for a fresh Ubuntu 24.04 server. Run: sudo bash setup-vm.sh
set -euo pipefail

echo "==> Updates and automatic security patches"
apt-get update -y
DEBIAN_FRONTEND=noninteractive apt-get upgrade -y
DEBIAN_FRONTEND=noninteractive apt-get install -y \
  unattended-upgrades ca-certificates ufw docker.io docker-compose-v2 docker-buildx
cat > /etc/apt/apt.conf.d/20auto-upgrades <<'CONF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
CONF
cat > /etc/apt/apt.conf.d/52auto-reboot <<'CONF'
Unattended-Upgrade::Automatic-Reboot "true";
Unattended-Upgrade::Automatic-Reboot-Time "04:00";
CONF

echo "==> 1 GB swap"
if ! swapon --show | grep -q /swapfile; then
  fallocate -l 1G /swapfile
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

echo "==> Firewall: SSH in only"
ufw default deny incoming
ufw default allow outgoing
ufw allow OpenSSH
ufw --force enable

echo "==> SSH: keys only"
if grep -qs . /root/.ssh/authorized_keys /home/*/.ssh/authorized_keys; then
  # 00- prefix: sshd keeps the first value it reads.
  cat > /etc/ssh/sshd_config.d/00-hardening.conf <<'CONF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin prohibit-password
CONF
  sshd -t
  systemctl reload ssh
else
  echo "!! No SSH key found; leaving password login on so you are not locked out." >&2
fi

systemctl enable --now docker
echo "Done."

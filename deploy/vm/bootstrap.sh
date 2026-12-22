#!/usr/bin/env bash
# Sets up pgsafe on an Ubuntu VM. Safe to run again, for example after an update.
set -euo pipefail

TARGET=/opt/pgsafe
SOURCE=$(cd "$(dirname "$0")" && pwd)

say() { printf '\n==> %s\n' "$*"; }
die() { printf '\n%s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "Run this with sudo."
. /etc/os-release
[ "$ID" = ubuntu ] || die "This script is written for Ubuntu, but this is $ID."

if docker compose version >/dev/null 2>&1; then
    say "Docker is already installed"
else
    say "Installing Docker"
    # A new VM may still be installing its own updates, so wait for the lock.
    apt="apt-get -y -q -o DPkg::Lock::Timeout=600"
    $apt update
    $apt install ca-certificates curl
    install -m 755 -d /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
    chmod 644 /etc/apt/keyrings/docker.asc
    cat > /etc/apt/sources.list.d/docker.sources <<SOURCES
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: $VERSION_CODENAME
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/docker.asc
SOURCES
    $apt update
    $apt install docker-ce docker-ce-cli containerd.io docker-compose-plugin
fi
systemctl enable --now docker

say "Copying files to $TARGET"
install -m 755 -d "$TARGET"
install -m 644 "$SOURCE/docker-compose.yml" "$TARGET/"
install -m 644 "$SOURCE/pgsafe.service" "$SOURCE/pgsafe.timer" /etc/systemd/system/
systemctl daemon-reload

# These two hold your settings, so they are never overwritten.
[ -e "$TARGET/pgsafe.yaml" ] || install -m 644 "$SOURCE/pgsafe.yaml" "$TARGET/"
[ -e "$TARGET/.env" ] || install -m 600 "$SOURCE/.env.example" "$TARGET/.env"
while grep -q '=GENERATE_ME$' "$TARGET/.env"; do
    sed -i "0,/=GENERATE_ME\$/s//=$(openssl rand -hex 24)/" "$TARGET/.env"
done

cd "$TARGET"
if grep -Hn YOUR_ .env pgsafe.yaml; then
    die "Fill in the values above in $TARGET, then run this script again."
fi

say "Starting the demo database"
docker compose --profile run pull
docker compose up --detach --wait postgres

say "Checking the config and the connection to R2"
docker compose run --rm --no-deps pgsafe list </dev/null

say "Enabling the timer"
systemctl enable --now pgsafe.timer
systemctl list-timers pgsafe.timer --no-pager
# docker build --build-arg QS=9.2.24 -t pve-microvm-test:9.2.24 - < test/Dockerfile
# Older versions need the other PVE packages pinned to match a node (apt preferences).
FROM debian:trixie
ARG QS=9.2.24
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl patch python3
RUN curl -fsSL https://enterprise.proxmox.com/debian/proxmox-archive-keyring-trixie.gpg -o /usr/share/keyrings/proxmox.gpg \
 && echo 'deb [signed-by=/usr/share/keyrings/proxmox.gpg] http://download.proxmox.com/debian/pve trixie pve-no-subscription' > /etc/apt/sources.list.d/pve.list \
 && apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends qemu-server=$QS pve-qemu-kvm

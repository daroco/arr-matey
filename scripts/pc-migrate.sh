#!/bin/bash
# Move the stack from the Synology NAS onto this Linux PC. NAS stays as NFS storage.
# Run ON THE PC:   sudo bash pc-migrate.sh prepare     (safe any time, changes nothing on the NAS)
#                  sudo bash pc-migrate.sh cutover     (ONLY after `sudo docker compose down` on the NAS)
#                  sudo bash pc-migrate.sh rollback    (stop here; then `docker compose up -d` on the NAS)
# Needs on the NAS first (DSM, once): Control Panel > File Services > NFS > enable,
# then Shared Folder > Edit > NFS Permissions on media, media2 and docker:
#   client = this PC's IP, Read/Write, Squash = No mapping, allow mounted subfolders.
set -eu
NAS=${NAS:-192.168.86.44}
REPO=/opt/acquisitions
APPDATA=/volume1/docker/appdata
IFACE=$(ip -o -4 route show default | awk '{print $5; exit}')
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }

mounts() {
  mkdir -p /volume1/media /volume2/media2 /mnt/nas-docker "$APPDATA"
  grep -q '# acquisitions-nfs' /etc/fstab || cat >> /etc/fstab <<FSTAB
$NAS:/volume1/media   /volume1/media   nfs  rw,hard,noatime,_netdev,nofail  0 0  # acquisitions-nfs
$NAS:/volume2/media2  /volume2/media2  nfs  rw,hard,noatime,_netdev,nofail  0 0  # acquisitions-nfs
$NAS:/volume1/docker  /mnt/nas-docker  nfs  ro,hard,noatime,_netdev,nofail,noauto  0 0  # acquisitions-nfs
FSTAB
  systemctl daemon-reload
  mountpoint -q /volume1/media  || mount /volume1/media
  mountpoint -q /volume2/media2 || mount /volume2/media2
  mountpoint -q /mnt/nas-docker || mount /mnt/nas-docker
  # Docker must not start containers before the media is there (they would see empty dirs).
  mkdir -p /etc/systemd/system/docker.service.d
  printf '[Unit]\nRequiresMountsFor=/volume1/media /volume2/media2\n' > /etc/systemd/system/docker.service.d/nas-mounts.conf
  systemctl daemon-reload
}

sync_data() {  # $1 = extra rsync flag(s)
  rsync -aH --numeric-ids --delete $1 --exclude 'romm/' --exclude 'pihole/' --exclude '*.log' --exclude '*.log.*' \
    /mnt/nas-docker/appdata/ "$APPDATA"/
  rsync -a --numeric-ids --delete --exclude '__pycache__' /mnt/nas-docker/acquisitions/ "$REPO"/
}

case "${1:-}" in
prepare)
  showmount -e "$NAS" >/dev/null || { echo "NFS is not enabled/exported on $NAS yet (see header)"; exit 1; }
  mounts
  ls /volume1/media/tv >/dev/null && ls /volume2/media2/movies >/dev/null && echo "media mounts OK"
  touch /volume1/media/downloads/.pc-write-test && rm /volume1/media/downloads/.pc-write-test && echo "write OK"
  echo "pre-copying app data while the NAS stack is still running (cutover re-syncs the changes)..."
  sync_data "" || true
  sed -i -e 's#^COMPOSE_FILE=.*#COMPOSE_FILE=compose.yaml:compose.nas.yml:compose.pc.yml#' \
         -e "s#^LAN_PARENT_IFACE=.*#LAN_PARENT_IFACE=$IFACE#" "$REPO/.env"
  cd "$REPO" && (docker compose pull -q --ignore-buildable || true) && docker compose build -q
  echo "PREPARED. app data: $(du -sh $APPDATA | cut -f1). Next: stop the stack on the NAS, then: sudo bash $REPO/scripts/pc-migrate.sh cutover"
  ;;
cutover)
  mounts
  if curl -s -m 5 -o /dev/null "http://$NAS:8096/System/Info/Public"; then
    echo "Jellyfin still answers on the NAS. Run there first:  cd /volume1/docker/acquisitions && sudo docker compose down"; exit 1; fi
  echo "final sync of app data (NAS stack is down, databases are quiet)..."
  sync_data ""
  sed -i -e 's#^COMPOSE_FILE=.*#COMPOSE_FILE=compose.yaml:compose.nas.yml:compose.pc.yml#' \
         -e "s#^LAN_PARENT_IFACE=.*#LAN_PARENT_IFACE=$IFACE#" "$REPO/.env"
  # NVENC on, with tone mapping; software stays the fallback inside Jellyfin itself.
  ENC="$APPDATA/jellyfin/encoding.xml"
  if [ -f "$ENC" ]; then
    sed -i -e 's#<HardwareAccelerationType>[^<]*<#<HardwareAccelerationType>nvenc<#' \
           -e 's#<EnableTonemapping>false<#<EnableTonemapping>true<#' "$ENC"
    grep -q '<string>hevc</string>' "$ENC" || sed -i 's#<HardwareDecodingCodecs>#<HardwareDecodingCodecs>\n    <string>hevc</string>\n    <string>mpeg2video</string>\n    <string>vp9</string>#' "$ENC"
  fi
  cd "$REPO" && docker compose up -d --build
  cat > /etc/cron.d/acquisitions <<'CRON'
# Scheduled jobs that DSM Task Scheduler ran on the NAS.
*/5 * * * *    root docker exec dashboard python scripts/ddns-update.py >/dev/null 2>&1
*/15 * * * *   root docker exec dashboard python scripts/rclone-sync.py >/dev/null 2>&1
*/30 * * * *   root docker exec dashboard python scripts/seedbox-cleanup.py >/dev/null 2>&1
CRON
  chmod 644 /etc/cron.d/acquisitions
  sleep 20; docker ps --format 'table {{.Names}}\t{{.Status}}'
  docker exec caddy ip route | head -1
  echo "CUTOVER DONE. Disable the three scheduled tasks in DSM Task Scheduler on the NAS."
  ;;
rollback)
  rm -f /etc/cron.d/acquisitions
  cd "$REPO" && docker compose down
  echo "Stopped here. On the NAS: cd /volume1/docker/acquisitions && sudo docker compose up -d"
  ;;
*) sed -n 2,9p "$0"; exit 1;;
esac

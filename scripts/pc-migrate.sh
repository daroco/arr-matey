#!/bin/bash
# Move the stack from the Synology NAS onto this Linux PC. NAS stays as NFS storage.
# Run ON THE PC:   sudo bash pc-migrate.sh prepare     (changes nothing on the NAS; refuses once the stack runs here)
#                  sudo bash pc-migrate.sh cutover     (ONLY after `sudo docker compose down` on the NAS)
#                  sudo bash pc-migrate.sh rollback    (stop here; then `docker compose up -d` on the NAS)
# Needs on the NAS first (DSM, once): Control Panel > File Services > NFS > enable,
# then Shared Folder > Edit > NFS Permissions on media, media2 and docker:
#   client = this PC's IP, Read/Write, Squash = No mapping, allow mounted subfolders.
set -eu
NAS=${NAS:-192.168.0.252}
REPO=/opt/acquisitions
APPDATA=/volume1/docker/appdata
IFACE=$(ip -o -4 route show default | awk '{print $5; exit}')
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }

mounts() {
  mkdir -p /volume1/media /volume1/roms /volume2/media2 /mnt/nas-docker "$APPDATA"
  grep -q '# acquisitions-nfs' /etc/fstab || cat >> /etc/fstab <<FSTAB
$NAS:/volume1/media   /volume1/media   nfs  rw,hard,noatime,_netdev,nofail  0 0  # acquisitions-nfs
$NAS:/volume2/media2  /volume2/media2  nfs  rw,hard,noatime,_netdev,nofail  0 0  # acquisitions-nfs
$NAS:/volume1/roms    /volume1/roms    nfs  rw,hard,noatime,_netdev,nofail  0 0  # acquisitions-nfs
$NAS:/volume1/docker  /mnt/nas-docker  nfs  ro,hard,noatime,_netdev,nofail,noauto  0 0  # acquisitions-nfs
FSTAB
  systemctl daemon-reload
  mountpoint -q /volume1/media  || mount /volume1/media
  mountpoint -q /volume2/media2 || mount /volume2/media2
  mountpoint -q /volume1/roms   || mount /volume1/roms
  mountpoint -q /mnt/nas-docker || mount /mnt/nas-docker
  # Docker must not start containers before the media is there (they would see empty dirs).
  mkdir -p /etc/systemd/system/docker.service.d
  printf '[Unit]\nRequiresMountsFor=/volume1/media /volume2/media2 /volume1/roms\n' > /etc/systemd/system/docker.service.d/nas-mounts.conf
  systemctl daemon-reload
}

refuse_if_live() {
  # sync_data replaces THIS host's app data and repo with the NAS's copy (rsync --delete).
  # Before the move that is the point. After it, the NAS copy is the stale one and this
  # would overwrite every live database, so both commands that sync stop here.
  if docker ps --format '{{.Names}}' 2>/dev/null | grep -qxE 'jellyfin|sonarr|radarr|jellyseerr|caddy'; then
    echo "The stack is already running on this host: refusing to copy the NAS's app data over it."
    echo "(To redo the migration from scratch, run '$0 rollback' first.)"
    exit 1
  fi
}

sync_data() {  # $1 = extra rsync flag(s)
  rsync -aH --numeric-ids --delete $1 --exclude 'pihole/' --exclude '*.log' --exclude '*.log.*' \
    /mnt/nas-docker/appdata/ "$APPDATA"/
  rsync -a --numeric-ids --delete --exclude '__pycache__' /mnt/nas-docker/acquisitions/ "$REPO"/
  # the NAS checkout may be behind; follow whatever branch it is on
  git -c safe.directory="$REPO" -C "$REPO" pull -q origin "$(git -c safe.directory="$REPO" -C "$REPO" rev-parse --abbrev-ref HEAD)"
}

fix_env() {  # RomM is wanted on this host (profile "romm"); Pi-hole is not, yet.
  sed -i -e 's#^COMPOSE_FILE=.*#COMPOSE_FILE=compose.yaml:compose.nas.yml:compose.pc.yml#'          -e "s#^LAN_PARENT_IFACE=.*#LAN_PARENT_IFACE=$IFACE#"          -e 's#^COMPOSE_PROFILES=.*#COMPOSE_PROFILES=romm#' "$REPO/.env"
}

restore_romm_db() {  # romm_db is a named volume on the NAS, so it travels as a dump
  DUMP=$(ls -t /mnt/nas-docker/romm-db-*.sql 2>/dev/null | head -1)
  [ -n "$DUMP" ] || { echo "no romm-db-*.sql dump on the NAS docker share; RomM starts empty and rescans"; return 0; }
  cd "$REPO"
  docker compose up -d romm-db
  PW=$(grep -E '^ROMM_DB_ROOT_PASSWORD=' .env | cut -d= -f2- | tr -d '
"')
  for i in $(seq 1 40); do docker exec romm-db mariadb -uroot -p"$PW" -e 'select 1' >/dev/null 2>&1 && break; sleep 3; done
  N=$(docker exec romm-db mariadb -uroot -p"$PW" -N -e "select count(*) from information_schema.tables where table_schema='romm'")
  if [ "$N" = 0 ]; then
    docker exec -i romm-db mariadb -uroot -p"$PW" romm < "$DUMP" && echo "RomM database restored from $DUMP"
  else
    echo "RomM database already has $N tables here; not restoring over it"
  fi
}

case "${1:-}" in
prepare)
  refuse_if_live
  showmount -e "$NAS" >/dev/null || { echo "NFS is not enabled/exported on $NAS yet (see header)"; exit 1; }
  mounts
  ls /volume1/media/tv >/dev/null && ls /volume2/media2/movies >/dev/null && echo "media mounts OK"
  touch /volume1/media/downloads/.pc-write-test && rm /volume1/media/downloads/.pc-write-test && echo "write OK"
  echo "pre-copying app data while the NAS stack is still running (cutover re-syncs the changes)..."
  sync_data "" || true
  fix_env
  cd "$REPO" && (docker compose pull -q --ignore-buildable || true) && docker compose build -q
  echo "PREPARED. app data: $(du -sh $APPDATA | cut -f1). Next: stop the stack on the NAS, then: sudo bash $REPO/scripts/pc-migrate.sh cutover"
  ;;
cutover)
  refuse_if_live
  mounts
  if curl -s -m 5 -o /dev/null "http://$NAS:8096/System/Info/Public"; then
    echo "Jellyfin still answers on the NAS. Run there first:  cd /volume1/docker/acquisitions && sudo docker compose down"; exit 1; fi
  echo "final sync of app data (NAS stack is down, databases are quiet)..."
  sync_data ""
  fix_env
  # NVENC on, with tone mapping; software stays the fallback inside Jellyfin itself.
  ENC="$APPDATA/jellyfin/encoding.xml"
  if [ -f "$ENC" ]; then
    sed -i -e 's#<HardwareAccelerationType>[^<]*<#<HardwareAccelerationType>nvenc<#' \
           -e 's#<EnableTonemapping>false<#<EnableTonemapping>true<#' "$ENC"
    grep -q '<string>hevc</string>' "$ENC" || sed -i 's#<HardwareDecodingCodecs>#<HardwareDecodingCodecs>\n    <string>hevc</string>\n    <string>mpeg2video</string>\n    <string>vp9</string>#' "$ENC"
  fi
  restore_romm_db
  cd "$REPO" && docker compose up -d --build
  cat > /etc/cron.d/acquisitions <<'CRON'
# Scheduled jobs that DSM Task Scheduler ran on the NAS.
*/5 * * * *    root docker exec dashboard python scripts/ddns-update.py >/dev/null 2>&1
*/15 * * * *   root flock -n /run/lock/acq-rclone-sync.lock docker exec dashboard python scripts/rclone-sync.py >/dev/null 2>&1
*/30 * * * *   root docker exec dashboard python scripts/seedbox-cleanup.py >/dev/null 2>&1
# Weekly image refresh, Mondays 09:30 UTC (the small hours in US time zones). Runs on the
# host, not in the dashboard container: it drives Docker. See scripts/update-images.py.
30 9 * * 1     root flock -n /run/lock/acq-update-images.lock python3 /opt/acquisitions/scripts/update-images.py >/dev/null 2>&1
# Nightly app-data backup to the NAS, 08:00 UTC (3-4 AM US Eastern). See scripts/appdata-backup.py.
0 8 * * *      root flock -n /run/lock/acq-appdata-backup.lock python3 /opt/acquisitions/scripts/appdata-backup.py >/dev/null 2>&1
# Monthly offline-Wikipedia (Kiwix) refresh, the 3rd at 10:00 UTC. Host-side; the script takes its own lock
# (a multi-hour download can outlast a month boundary). See scripts/kiwix-update.py.
0 10 3 * *     root python3 /opt/acquisitions/scripts/kiwix-update.py >/dev/null 2>&1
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

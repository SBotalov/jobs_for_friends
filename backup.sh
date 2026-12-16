#!/bin/sh
# Runs in the `backup` container: one dump a day, kept for 14 days. `sh backup.sh now` makes one at once.
set -eu
dump() {
  file=/backups/jobs-$1.dump
  pg_dump --format=custom --exclude-table-data=traffic_salt --file="$file.part" jobs
  pg_restore --list "$file.part" >/dev/null  # readable, or it doesn't count
  mv "$file.part" "$file"
  echo "backup written: $(basename "$file"), $(du -h "$file" | cut -f1)"
}
umask 077
if [ "${1:-}" = now ]; then dump "$(date -u +%Y-%m-%d-%H%M%S)"; exit; fi
while true; do
  today=$(date -u +%Y-%m-%d)
  if [ ! -f "/backups/jobs-$today.dump" ]; then
    dump "$today" || echo "BACKUP FAILED, trying again in an hour"
    find /backups -name 'jobs-*.dump' -mtime +14 -delete
  fi
  sleep 3600 & wait $!  # `wait` lets the container stop at once
done

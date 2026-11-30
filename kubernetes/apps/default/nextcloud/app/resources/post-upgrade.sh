#!/bin/sh
set -eu

log() {
  printf '[nextcloud-post-upgrade] %s\n' "$*" >&2
}

occ() {
  php /var/www/html/occ --no-interaction "$@"
}

cd /var/www/html
log "Starting: add missing database indices"
occ db:add-missing-indices
log "Completed: add missing database indices"
log "Starting: repair with expensive steps (mimetype migrations)"
occ maintenance:repair --include-expensive
log "Completed: repair with expensive steps (mimetype migrations)"

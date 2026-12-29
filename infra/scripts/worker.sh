#!/usr/bin/env bash
# Short-lived DigitalOcean worker for network-sims batch jobs. Runs on the control host.
#
#   worker.sh up [size] [image] [ttl_hours]   create worker, wait until ready (default ttl 4 h)
#   worker.sh extend [hours]      keep the worker alive until [hours] (default 4) from now
#   worker.sh ssh [cmd...]        ssh into worker (or run a command)
#   worker.sh sync                copy the repo copy on the control host (~/network-sims) to /work/network-sims on the worker
#   worker.sh tunnel [lport] [rport]  forward 127.0.0.1:lport on the control host to the worker's
#                                 127.0.0.1:rport (default 18080 -> 8080, the dev viewer); from a laptop:
#                                 ssh -t -L 8080:127.0.0.1:18080 <control-host> '~/network-sims/infra/scripts/worker.sh tunnel'
#   worker.sh status              show worker IP / state
#   worker.sh backup              copy the stack's state to the control host ($STATE_DIR): pg_dump of the
#                                 database + incremental rsync of the data volumes (results, maps, terrain cache)
#   worker.sh restore             put a backup into a fresh worker's stack (after up + compose up)
#   worker.sh down                back up (unless NO_BACKUP=1), then destroy the worker
#   worker.sh watchdog            destroy any network-sims droplet older than its TTL tag (for cron);
#                                 backs up this host's worker first
#
# Token: $DIGITALOCEAN_TOKEN, or the file ~/.config/network-sims/do_token (mode 600).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TF_DIR="$HERE/../digitalocean"
TOFU="${TOFU:-$(command -v tofu || echo "$HOME/bin/tofu")}"
KEY="${WORKER_KEY:-$HOME/.ssh/network_sims_worker}"
TOKEN_FILE="$HOME/.config/network-sims/do_token"
STATE_DIR="${STATE_DIR:-$HOME/network-sims-data/worker-state}"
# Compose volumes to keep (prefix deploy_). Not kept: pgdata (dumped instead), cache (tile cache), gui.
BACKUP_VOLUMES="${BACKUP_VOLUMES:-results nbout geostore out}"
BACKUP_WORK_DIRS="${BACKUP_WORK_DIRS:-survey/db rt}"   # under /work; raw inputs excluded
DEPLOY_DIR=/work/network-sims/deploy

if [[ -z "${DIGITALOCEAN_TOKEN:-}" && -r "$TOKEN_FILE" ]]; then
  DIGITALOCEAN_TOKEN="$(tr -d '[:space:]' < "$TOKEN_FILE")"
fi
: "${DIGITALOCEAN_TOKEN:?set DIGITALOCEAN_TOKEN or create $TOKEN_FILE}"
export DIGITALOCEAN_TOKEN

control_ip() {
  # DigitalOcean metadata service when the control host is a droplet; else override CONTROL_IP.
  echo "${CONTROL_IP:-$(curl -s --max-time 3 http://169.254.169.254/metadata/v1/interfaces/public/0/ipv4/address)}"
}

tf() { "$TOFU" -chdir="$TF_DIR" "$@"; }

worker_ip() { tf output -no-color -raw ipv4 2>/dev/null | grep -E '^[0-9.]+$' || true; }

ssh_worker() {
  ssh -i "$KEY" -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$HOME/.ssh/known_hosts_network_sims" \
      -o ConnectTimeout=10 "root@$(worker_ip)" "$@"
}

cmd_sync() {
  local src="${SYNC_SRC:-$HERE/../..}"
  rsync -az --delete --exclude .git --exclude .venv --exclude __pycache__ --exclude .terraform --exclude '*.tfstate*' --exclude .env \
    -e "ssh -i $KEY -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=$HOME/.ssh/known_hosts_network_sims" \
    "$src/" "root@$(worker_ip):/work/network-sims/"
}

cmd_up() {
  local size="${1:-s-1vcpu-1gb}" image="${2:-ubuntu-24-04-x64}" ttl="${3:-4}" ip
  ip="$(control_ip)"; [[ -n "$ip" ]] || { echo "cannot determine control host IP; set CONTROL_IP" >&2; exit 1; }
  tf init -input=false -upgrade >/dev/null
  tf apply -input=false -auto-approve \
     -var "size=$size" -var "image=$image" -var "ttl_hours=$ttl" -var "control_host_cidrs=[\"$ip/32\"]"
  echo "waiting for SSH and cloud-init on $(worker_ip) ..."
  for _ in $(seq 1 60); do
    if ssh_worker test -f /var/lib/network-sims-ready 2>/dev/null; then echo "worker ready: $(worker_ip)"; return 0; fi
    sleep 10
  done
  echo "worker not ready after 10 minutes" >&2; exit 1
}

rsync_worker() {
  rsync -a --info=stats1 -e "ssh -i $KEY -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=$HOME/.ssh/known_hosts_network_sims" "$@"
}

cmd_backup() {
  # Incremental: volumes and work dirs are mirrored without --delete (results are content-addressed; an
  # empty fresh worker can never wipe a backup). The database dump replaces the previous one (kept as
  # .prev). A worker that never ran the stack (e.g. only used for /work jobs) has no database: skipped.
  local ip; ip="$(worker_ip)"; [[ -n "$ip" ]] || { echo "no worker" >&2; return 1; }
  mkdir -p "$STATE_DIR/volumes" "$STATE_DIR/work"
  chmod 700 "$STATE_DIR"
  if [[ -n "$(ssh_worker "docker ps -q -f label=com.docker.compose.service=postgres" 2>/dev/null)" ]]; then
    ssh_worker "cd $DEPLOY_DIR && docker compose exec -T postgres pg_dump -Fc -U networksims networksims" > "$STATE_DIR/db.pgdump.part"
    [[ -s "$STATE_DIR/db.pgdump.part" ]] || { echo "empty database dump; backup aborted" >&2; rm -f "$STATE_DIR/db.pgdump.part"; return 1; }
    [[ -f "$STATE_DIR/db.pgdump" ]] && mv "$STATE_DIR/db.pgdump" "$STATE_DIR/db.pgdump.prev"
    mv "$STATE_DIR/db.pgdump.part" "$STATE_DIR/db.pgdump"
    for v in $BACKUP_VOLUMES; do
      mkdir -p "$STATE_DIR/volumes/$v"
      rsync_worker "root@$ip:/var/lib/docker/volumes/deploy_$v/_data/" "$STATE_DIR/volumes/$v/" | sed "s/^/$v: /" | grep -E "transferred|total size" || true
    done
  else
    echo "stack not running on the worker: database and volumes skipped (previous backup kept)"
  fi
  # Derived work data (not raw inputs, which stay on the control host): paths under /work.
  for d in $BACKUP_WORK_DIRS; do
    ssh_worker "test -d /work/$d" 2>/dev/null || continue
    mkdir -p "$STATE_DIR/work/$d"
    rsync_worker "root@$ip:/work/$d/" "$STATE_DIR/work/$d/" | sed "s|^|work/$d: |" | grep -E "transferred|total size" || true
  done
  date -u +%FT%TZ > "$STATE_DIR/backup-time"
  echo "backup in $STATE_DIR ($(du -sh "$STATE_DIR" | cut -f1))"
}

cmd_restore() {
  # Work dirs are copied back first (no stack needed). Database and volumes need the stack running on the
  # worker (compose up): stops the services that use the data, copies the volumes back, replaces the
  # database with the dump, restarts.
  local ip; ip="$(worker_ip)"; [[ -n "$ip" ]] || { echo "no worker" >&2; return 1; }
  for d in $BACKUP_WORK_DIRS; do
    [[ -d "$STATE_DIR/work/$d" ]] || continue
    ssh_worker "mkdir -p /work/$d && chmod 700 /work/${d%%/*}"
    rsync_worker "$STATE_DIR/work/$d/" "root@$ip:/work/$d/" | sed "s|^|work/$d: |" | grep -E "transferred|total size" || true
  done
  if [[ -z "$(ssh_worker "docker ps -q -f label=com.docker.compose.service=postgres" 2>/dev/null)" ]]; then
    echo "stack not running: work dirs restored, database and volumes not (start the stack and rerun)"; return 0
  fi
  [[ -s "$STATE_DIR/db.pgdump" ]] || { echo "no backup in $STATE_DIR" >&2; return 1; }
  ssh_worker "cd $DEPLOY_DIR && docker compose stop \$(docker compose config --services | grep -v '^postgres\$')"
  for v in $BACKUP_VOLUMES; do
    [[ -d "$STATE_DIR/volumes/$v" ]] || continue
    ssh_worker "docker volume create deploy_$v >/dev/null"
    # The control host's uid differs from the services' uid: give the files the owner of the fresh volume
    # (set by the service image), or 1000:1000 if the volume was never mounted.
    owner="$(ssh_worker "stat -c %u:%g /var/lib/docker/volumes/deploy_$v/_data")"
    [[ "$owner" == 0:0 ]] && owner=1000:1000
    rsync_worker --chown="$owner" "$STATE_DIR/volumes/$v/" "root@$ip:/var/lib/docker/volumes/deploy_$v/_data/" | sed "s/^/$v: /" | grep -E "transferred|total size" || true
  done
  ssh_worker "cd $DEPLOY_DIR && docker compose exec -T postgres pg_restore --clean --if-exists --no-owner -U networksims -d networksims" < "$STATE_DIR/db.pgdump"
  ssh_worker "cd $DEPLOY_DIR && docker compose up -d" 2>&1 | tail -3
  echo "restored backup of $(cat "$STATE_DIR/backup-time" 2>/dev/null || echo '?')"
}

destroy_stack() {
  # Droplet, firewall and SSH key of this host's worker, and its state; a droplet already gone is fine.
  local ip; ip="$(control_ip)"
  tf destroy -input=false -auto-approve -no-color -var "control_host_cidrs=[\"${ip:-0.0.0.0}/32\"]" < /dev/null
  rm -f "$HOME/.ssh/known_hosts_network_sims"
}

cmd_down() {
  [[ "${NO_BACKUP:-0}" == 1 ]] || cmd_backup || { echo "backup failed; destroy anyway with NO_BACKUP=1" >&2; exit 1; }
  destroy_stack
}

cmd_extend() {
  # Rolling window: keep the worker alive until <hours> (default 4) from now.
  # TTL tags count hours since creation, so the new TTL = age + hours; older TTL tags are removed.
  local hours="${1:-4}" id api="https://api.digitalocean.com/v2" auth
  auth="Authorization: Bearer $DIGITALOCEAN_TOKEN"
  id="$(tf output -no-color -raw droplet_id 2>/dev/null | grep -E '^[0-9]+$')" || { echo "no worker" >&2; exit 1; }
  read -r ttl old_tags < <(curl -s -H "$auth" "$api/droplets/$id" | python3 -c "
import json, sys, math, datetime as dt
d = json.load(sys.stdin)['droplet']
age = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(d['created_at'].replace('Z', '+00:00'))).total_seconds() / 3600
print(math.ceil(age) + $hours, ','.join(t for t in d['tags'] if t.startswith('network-sims-ttl-')))")
  local tag="network-sims-ttl-${ttl}h" body="{\"resources\":[{\"resource_id\":\"$id\",\"resource_type\":\"droplet\"}]}"
  curl -s -o /dev/null -X POST -H "$auth" -H "Content-Type: application/json" -d "{\"name\":\"$tag\"}" "$api/tags"
  curl -s -o /dev/null -X POST -H "$auth" -H "Content-Type: application/json" -d "$body" "$api/tags/$tag/resources"
  for t in ${old_tags//,/ }; do
    [[ "$t" == "$tag" ]] || curl -s -o /dev/null -X DELETE -H "$auth" -H "Content-Type: application/json" -d "$body" "$api/tags/$t/resources"
  done
  echo "worker $id: watchdog TTL now ${ttl}h since creation (~${hours}h from now)"
}

cmd_status() {
  local ip; ip="$(worker_ip)"
  if [[ -z "$ip" ]]; then echo "no worker in state"; else echo "worker: $ip"; fi
}

cmd_watchdog() {
  # Lists droplets tagged network-sims and deletes those older than their network-sims-ttl-<N>h tag. This
  # host's own worker is backed up first and destroyed with its firewall and key (state cleared); a droplet
  # of another host's state is only deleted. Afterwards, leftovers of this host's state whose droplet is
  # gone (deleted by hand or by another host's watchdog) are destroyed too.
  local own; own="$(tf output -no-color -raw droplet_id 2>/dev/null | grep -E '^[0-9]+$' || true)"
  curl -s -H "Authorization: Bearer $DIGITALOCEAN_TOKEN" \
       "https://api.digitalocean.com/v2/droplets?tag_name=network-sims&per_page=200" |
  python3 -c '
import json, sys, datetime as dt
now = dt.datetime.now(dt.timezone.utc)
for d in json.load(sys.stdin).get("droplets", []):
    ttl = max([int(t.split("-")[-1].rstrip("h")) for t in d["tags"] if t.startswith("network-sims-ttl-")] or [4])
    age = (now - dt.datetime.fromisoformat(d["created_at"].replace("Z", "+00:00"))).total_seconds() / 3600
    if age > ttl:
        print(d["id"], d["name"], f"{age:.1f}h>{ttl}h")
' | while read -r id name why; do
    echo "watchdog: deleting droplet $id ($name, $why)"
    if [[ -n "$own" && "$id" == "$own" ]]; then
      timeout 1800 "$0" backup < /dev/null || echo "watchdog: backup of $id failed"
      destroy_stack || { echo "watchdog: destroy failed, deleting the droplet only"
        curl -s -X DELETE -H "Authorization: Bearer $DIGITALOCEAN_TOKEN" "https://api.digitalocean.com/v2/droplets/$id"; }
    else
      curl -s -X DELETE -H "Authorization: Bearer $DIGITALOCEAN_TOKEN" "https://api.digitalocean.com/v2/droplets/$id" < /dev/null
    fi
  done
  own="$(tf output -no-color -raw droplet_id 2>/dev/null | grep -E '^[0-9]+$' || true)"
  if [[ -n "$own" ]] && [[ "$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $DIGITALOCEAN_TOKEN" \
        "https://api.digitalocean.com/v2/droplets/$own")" == 404 ]]; then
    echo "watchdog: droplet $own in state is gone; destroying its firewall and key"
    destroy_stack
  fi
}

case "${1:-}" in
  up)       shift; cmd_up "$@" ;;
  down)     cmd_down ;;
  ssh)      shift; ssh_worker "$@" ;;
  sync)     cmd_sync ;;
  backup)   cmd_backup ;;
  restore)  cmd_restore ;;
  tunnel)   shift; echo "forwarding 127.0.0.1:${1:-18080} -> worker 127.0.0.1:${2:-8080}; Ctrl-C to stop"
            ssh_worker -N -o ExitOnForwardFailure=yes -L "127.0.0.1:${1:-18080}:127.0.0.1:${2:-8080}" ;;
  status)   cmd_status ;;
  extend)   shift; cmd_extend "$@" ;;
  watchdog) cmd_watchdog ;;
  *) sed -n '2,17p' "$0"; exit 1 ;;
esac

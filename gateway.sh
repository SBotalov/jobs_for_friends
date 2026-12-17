#!/usr/bin/env bash
# Run as root. Lets this server's Traefik bring visitors from the internet to Jobs for friends.
#   bash gateway.sh         open the site at the SITE_HOST address in .env
#   bash gateway.sh close   take it off the internet again
#
# It starts one small container next to Traefik that passes connections on to the file .socket/web.sock, where the
# website asks visitors to sign in. It has no other access to this server, and Traefik and the other sites aren't touched.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
export DOCKER_HOST=unix:///var/run/docker.sock
name=jobsforfriends-gateway
image=alpine/socat:1.8.0.3

[[ $EUID -eq 0 ]] || { echo "Please run this as root." >&2; exit 1; }
if [[ ${1:-} == close ]]; then docker rm -f "$name" >/dev/null; echo "The site is off the internet."; exit; fi

host=$(sed -n 's/^SITE_HOST=//p' .env)
[[ $host =~ ^[a-z0-9-]+(\.[a-z0-9-]+)+$ ]] || { echo "SITE_HOST in .env isn't a web address: '$host'" >&2; exit 1; }
[[ -S .socket/web.sock ]] || { echo "The website isn't ready for visitors. Run ./dev password or ./dev telegram first." >&2; exit 1; }

traefik=$(docker ps --format '{{.ID}} {{.Image}}' | awk '$2 ~ /(^|\/)traefik(:|@|$)/ {print $1}')
[[ $(wc -w <<<"$traefik") -eq 1 ]] || { echo "Expected one running Traefik container, found: '$traefik'" >&2; exit 1; }
network=$(docker inspect -f '{{range $name, $_ := .NetworkSettings.Networks}}{{$name}} {{end}}' "$traefik" | awk '{print $1}')
resolver=$(docker inspect -f '{{json .Args}}' "$traefik" | grep -oiE 'certificatesresolvers\.[a-z0-9_-]+' | awk -F. 'NR == 1 {print $2}')
[[ -n $network && -n $resolver ]] || { echo "Couldn't read Traefik's network or certificate settings." >&2; exit 1; }

docker rm -f "$name" >/dev/null 2>&1 || true
docker run --detach --name "$name" --restart unless-stopped --network "$network" \
  --volume "$PWD/.socket:/socket:ro" \
  --user 65534:65534 --read-only --cap-drop ALL --security-opt no-new-privileges --memory 128m --pids-limit 500 \
  --label traefik.enable=true \
  --label "traefik.docker.network=$network" \
  --label "traefik.http.routers.jobsforfriends.rule=Host(\`$host\`)" \
  --label traefik.http.routers.jobsforfriends.entrypoints=websecure \
  --label "traefik.http.routers.jobsforfriends.tls.certresolver=$resolver" \
  --label traefik.http.services.jobsforfriends.loadbalancer.server.port=8000 \
  "$image" TCP-LISTEN:8000,fork,reuseaddr UNIX-CONNECT:/socket/web.sock >/dev/null

echo "Started. Waiting for the certificate..."
for _ in $(seq 45); do
  if curl -fsS -o /dev/null -m 5 "https://$host/login" 2>/dev/null; then
    echo "https://$host is open. ./dev password shows how your friends get in."
    exit
  fi
  sleep 2
done
echo "https://$host doesn't answer correctly yet. The site may still be getting its certificate." >&2
curl -sS -o /dev/null -m 5 "https://$host/login" || true
exit 1

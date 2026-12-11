#!/usr/bin/env bash
# Checks compose/prod/Caddyfile locally with Docker:
#
#   1. `caddy validate` accepts it.
#   2. A request from a peer outside trusted_proxies reaches the backend with
#      CF-Connecting-IP set to that peer's address, whatever the request sent.
#   3. A request from a trusted peer (the test network stands in for
#      Cloudflare) keeps the CF-Connecting-IP value it sent.
#
# The production file is never modified: the site address is swapped for :80
# in a copy passed to a throwaway container. Everything this script starts is
# named check-caddy-<pid>-* and removed on exit.
#
# Usage: scripts/check-caddy.sh
# If the test subnet clashes with a local network, pick another /24 prefix:
#   CHECK_CADDY_SUBNET_PREFIX=10.123.45 scripts/check-caddy.sh
set -euo pipefail

cd "$(dirname "$0")/.."

CADDYFILE=compose/prod/Caddyfile
CADDY_IMAGE=${CADDY_IMAGE:-caddy:2} # the image docker-compose.prod.yml runs
PYTHON_IMAGE=${PYTHON_IMAGE:-python:3-slim}
SUBNET_PREFIX=${CHECK_CADDY_SUBNET_PREFIX:-10.213.77}
SUBNET="$SUBNET_PREFIX.0/24"
CLIENT_IP="$SUBNET_PREFIX.50"
SITE="andres-ai-api.aduquehd.com"
FORGED_IP="203.0.113.7"

NAME="check-caddy-$$"
NET="$NAME-net"

cleanup() {
  docker rm -f -v "$NAME-backend" "$NAME-caddy" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "--- caddy validate $CADDYFILE"
if ! out=$(docker run --rm -i "$CADDY_IMAGE" caddy validate --adapter caddyfile --config /dev/stdin <"$CADDYFILE" 2>&1); then
  echo "$out"
  exit 1
fi
echo "ok: valid configuration"

prod_config=$(cat "$CADDYFILE")
local_config=${prod_config//"$SITE {"/":80 {"}
if [ "$local_config" = "$prod_config" ]; then
  echo "error: site block '$SITE {' not found in $CADDYFILE" >&2
  exit 1
fi
trusted_line=$(grep -E '^[[:space:]]*trusted_proxies static ' <<<"$local_config") || {
  echo "error: no 'trusted_proxies static' line in $CADDYFILE" >&2
  exit 1
}
trusted_config=${local_config//"$trusted_line"/"$trusted_line $SUBNET"}

# A backend that answers with the forwarding headers it received.
ECHO_BACKEND='
import json
from http.server import BaseHTTPRequestHandler, HTTPServer

class Echo(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({
            "cf": self.headers.get_all("CF-Connecting-IP"),
            "xff": self.headers.get_all("X-Forwarded-For"),
        }).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass

HTTPServer(("", 8000), Echo).serve_forever()
'

# A client that sends forged forwarding headers and checks what the backend saw.
CLIENT='
import json, os, sys, time, urllib.request

request = urllib.request.Request(os.environ["URL"], headers={
    "CF-Connecting-IP": os.environ["FORGED_IP"],
    "X-Forwarded-For": "203.0.113.8",
    "X-Real-IP": "203.0.113.9",
})
for _ in range(100):
    try:
        seen = json.load(urllib.request.urlopen(request, timeout=2))
        break
    except OSError:
        time.sleep(0.2)
else:
    sys.exit("caddy did not answer")
print("backend saw:", json.dumps(seen))
got, want = seen["cf"], [os.environ["WANT_CF"]]
if got != want:
    sys.exit(f"FAIL: CF-Connecting-IP was {got}, want {want}")
'

docker network create --subnet "$SUBNET" "$NET" >/dev/null
docker run -d --name "$NAME-backend" --network "$NET" --network-alias backend \
  "$PYTHON_IMAGE" python -c "$ECHO_BACKEND" >/dev/null

# run_case LABEL CADDYFILE_CONTENT WANT_CF
run_case() {
  echo "--- $1"
  docker rm -f -v "$NAME-caddy" >/dev/null 2>&1 || true
  docker run -d --name "$NAME-caddy" --network "$NET" -e CADDYFILE_CONTENT="$2" "$CADDY_IMAGE" \
    sh -c 'printf "%s\n" "$CADDYFILE_CONTENT" >/etc/caddy/Caddyfile &&
      exec caddy run --config /etc/caddy/Caddyfile --adapter caddyfile' >/dev/null
  docker run --rm --network "$NET" --ip "$CLIENT_IP" \
    -e URL="http://$NAME-caddy/" -e FORGED_IP="$FORGED_IP" -e WANT_CF="$3" \
    "$PYTHON_IMAGE" python -c "$CLIENT"
  echo "ok: CF-Connecting-IP was $3"
}

run_case "untrusted peer $CLIENT_IP sends CF-Connecting-IP: $FORGED_IP" "$local_config" "$CLIENT_IP"
run_case "trusted peer $CLIENT_IP (test subnet added to trusted_proxies)" "$trusted_config" "$FORGED_IP"

echo "--- all Caddy checks passed"

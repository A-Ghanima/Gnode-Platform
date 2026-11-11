#!/bin/sh
# Usage: ./test-client.sh [sni] [fingerprint]
# Starts a throwaway local Xray client, requests our public IP through the
# tunnel, then cleans up. Secrets are read from local files, never printed.
SNI="${1:-spotify.com}"
FP="${2:-ios}"
IMG=ghcr.io/xtls/xray-core@sha256:9812e382e229e9ed63fd179bf1a4e3fe244c12ff3ae4fd8128745d79c87575ab
cd "$(dirname "$0")" || exit 1
UUID=$(cat uuid.txt)
PUB=$(awk '/^Password/ {print $3}' keys.txt)
SID=$(cat shortid.txt)
CFG=$(mktemp /tmp/xray-client.XXXXXX)
trap 'docker rm -f xray-test >/dev/null 2>&1; rm -f "$CFG"' EXIT
cat > "$CFG" <<JSON
{
  "log": { "loglevel": "warning" },
  "inbounds": [{ "listen": "127.0.0.1", "port": 1080, "protocol": "socks", "settings": { "udp": false } }],
  "outbounds": [{
    "protocol": "vless",
    "settings": { "vnext": [{ "address": "100.122.121.104", "port": 8443,
      "users": [{ "id": "$UUID", "encryption": "none", "flow": "xtls-rprx-vision" }] }] },
    "streamSettings": {
      "network": "tcp",
      "security": "reality",
      "realitySettings": { "serverName": "$SNI", "fingerprint": "$FP", "publicKey": "$PUB", "shortId": "$SID" }
    }
  }]
}
JSON
chown 65532:65532 "$CFG" && chmod 600 "$CFG"
docker run -d --rm --name xray-test --network host -v "$CFG:/etc/xray/config.json:ro" "$IMG" run -c /etc/xray/config.json >/dev/null
sleep 2
echo "SNI=$SNI fingerprint=$FP"
echo "Exit IP via tunnel: $(docker run --rm --network host curlimages/curl -s --max-time 10 --socks5-hostname 127.0.0.1:1080 https://api.ipify.org)"
docker logs xray-test --tail 3

#!/usr/bin/env bash
# server/setup_paper_server.sh
#
# Downloads Paper and writes a server.properties this repo's bot (and its
# live test suite, test/live/bot.live.test.ts) can actually talk to.
# Ported near-verbatim from the previous implementation -- this script was
# never mc-leaf-specific, it just stands up a vanilla-ish Paper server.
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p paper
cd paper

# Must match this repo's pinned mineflayer/minecraft-data version (see
# src/bot/connect.ts and package.json) -- a mismatched server version is a
# frequent, confusing source of "everything just times out" bug reports.
VERSION="1.21.4"
UA="mc-bot-spike/0.1 (deepak@infer.so)"

# NOTE: the v2 api.papermc.io API has been sunset by PaperMC in favor of the
# "Fill" API at fill.papermc.io, which requires a User-Agent header and
# returns builds newest-first.
BUILDS_JSON=$(curl -s -H "User-Agent: ${UA}" "https://fill.papermc.io/v3/projects/paper/versions/${VERSION}/builds")
JAR_NAME=$(echo "$BUILDS_JSON" | python3 -c "import json,sys; b=json.load(sys.stdin); print(b[0]['downloads']['server:default']['name'])")
JAR_URL=$(echo "$BUILDS_JSON" | python3 -c "import json,sys; b=json.load(sys.stdin); print(b[0]['downloads']['server:default']['url'])")

if [ ! -f "$JAR_NAME" ]; then
  curl -s -H "User-Agent: ${UA}" -o "$JAR_NAME" "$JAR_URL"
fi

echo "eula=true" > eula.txt
cat > server.properties <<EOF
online-mode=false
server-ip=127.0.0.1
server-port=25565
white-list=false
motd=mc-bot-dev
spawn-protection=0
enable-rcon=true
rcon.port=25575
rcon.password=test
EOF

# Disable the spark profiler plugin -- left enabled it has been observed to
# crash the JVM ~30-90s after startup.
mkdir -p config
cat > config/paper-global.yml <<EOF
_version: 29
spark:
  enable-immediately: false
  enabled: false
EOF

ln -sf "$JAR_NAME" paper.jar
echo "Run with: cd server/paper && java -Dpaper.disableSparkAutostart=true -jar paper.jar --nogui"

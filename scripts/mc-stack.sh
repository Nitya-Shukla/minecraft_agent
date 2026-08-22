#!/usr/bin/env bash
# Start / stop / inspect the Minecraft server and the Hermes agent.
#
#   ./scripts/mc-stack.sh start
#   ./scripts/mc-stack.sh stop
#   ./scripts/mc-stack.sh status
#   ./scripts/mc-stack.sh restart
#
# Two moving parts:
#   paper    Minecraft server   127.0.0.1:25565 (RCON 25575)
#   hermes   the agent (systemd) talks to Paper by spawning mc-bot itself
#
# mc-bot is NOT a third moving part here. Unlike the previous design, there
# is no standalone bot daemon to start or stop: Hermes spawns mc-bot
# directly as an MCP subprocess the moment it needs it (see
# docs/hermes.md's `mcp_servers` config and design spec section 3), and the
# bot's lifetime is exactly Hermes' subprocess lifetime. Starting Hermes
# below puts the bot in the world; stopping Hermes takes it back out.
# There is nothing left for this script to separately manage.
#
# Wiring up Hermes' own model/LLM connection is Hermes' own setup, not this
# repo's -- see docs/hermes.md. This script only owns what this repository
# is actually responsible for: the Minecraft server and the Hermes gateway
# process that talks to it.
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG_DIR="$HOME/.mc-bot/logs"
PAPER_DIR="$REPO/server/paper"
mkdir -p "$LOG_DIR"

green() { printf '\033[32m%s\033[0m\n' "$1"; }
red()   { printf '\033[31m%s\033[0m\n' "$1"; }
dim()   { printf '\033[2m%s\033[0m\n' "$1"; }

port_open() { (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }

# --- paper ------------------------------------------------------------------

paper_pid() { pgrep -f "paper.jar --nogui" | head -1; }

start_paper() {
  if [ -n "$(paper_pid)" ]; then dim "paper already running"; return; fi
  if [ ! -f "$PAPER_DIR/paper.jar" ]; then
    red "paper.jar missing — run ./server/setup_paper_server.sh first"
    return 1
  fi
  ( cd "$PAPER_DIR" && nohup java -Dpaper.disableSparkAutostart=true \
      -jar paper.jar --nogui >>"$LOG_DIR/paper.log" 2>&1 & )
  green "paper starting (log: $LOG_DIR/paper.log)"
}

stop_paper() {
  local pid; pid="$(paper_pid)"
  [ -z "$pid" ] && { dim "paper not running"; return; }
  # SIGTERM lets Paper save chunks; killing it hard risks world corruption.
  # Never escalate to SIGKILL here, even if the wait below times out.
  kill "$pid" 2>/dev/null
  for _ in $(seq 30); do [ -d "/proc/$pid" ] || break; sleep 1; done
  if [ -d "/proc/$pid" ]; then
    red "paper $pid has not stopped after 30s — leaving it alone rather than SIGKILL; check $LOG_DIR/paper.log"
    return 1
  fi
  green "paper stopped"
}

# --- hermes -----------------------------------------------------------------

start_hermes() {
  command -v hermes >/dev/null || { red "hermes not installed — see docs/hermes.md"; return 1; }
  hermes gateway start >/dev/null 2>&1 && green "hermes started" || red "hermes failed to start"
}

stop_hermes() {
  command -v hermes >/dev/null || return 0
  hermes gateway stop >/dev/null 2>&1 && green "hermes stopped (the bot has left the world)" || dim "hermes not running"
}

# --- commands ---------------------------------------------------------------

do_status() {
  printf '%-9s' "paper";  [ -n "$(paper_pid)" ] && green "UP   (25565)" || red "down"
  printf '%-9s' "hermes"; [ "$(systemctl --user is-active hermes-gateway.service 2>/dev/null)" = active ] \
                            && green "UP" || red "down"
}

case "${1:-status}" in
  start)
    start_paper
    # Paper must accept connections before Hermes tries to spawn the bot,
    # otherwise the very first mc-bot connection attempt fails and burns
    # its first reconnect backoff for nothing.
    for _ in $(seq 60); do port_open 25565 && break; sleep 1; done
    start_hermes
    echo; do_status
    ;;
  stop)
    stop_hermes
    stop_paper
    echo; do_status
    ;;
  restart) "$0" stop; sleep 2; "$0" start ;;
  status)  do_status ;;
  *) echo "usage: $0 {start|stop|restart|status}"; exit 1 ;;
esac

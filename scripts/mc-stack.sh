#!/usr/bin/env bash
# Start / stop / inspect the whole mc-agent stack.
#
#   ./scripts/mc-stack.sh start
#   ./scripts/mc-stack.sh stop
#   ./scripts/mc-stack.sh status
#   ./scripts/mc-stack.sh restart
#
# Four moving parts:
#   paper      Minecraft server        127.0.0.1:25565 (RCON 25575)
#   omniroute  LLM gateway             127.0.0.1:20128
#   hermes     the agent (systemd)     talks to both
#   leaf       the bot's connection    ~/.mc-agent/leaf.sock
#
# `leaf` normally starts itself: whichever client needs the bot first spawns
# the daemon. It is listed here so you can see and stop it.
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_DIR="${XDG_RUNTIME_DIR:-/tmp}/mc-stack"
LOG_DIR="$HOME/.mc-agent/logs"
LEAF_SOCKET="${MC_LEAF_SOCKET:-$HOME/.mc-agent/leaf.sock}"
PAPER_DIR="$REPO/server/paper"
mkdir -p "$RUN_DIR" "$LOG_DIR"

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
  kill "$pid" 2>/dev/null
  for _ in $(seq 30); do [ -d "/proc/$pid" ] || break; sleep 1; done
  green "paper stopped"
}

# --- omniroute --------------------------------------------------------------

start_omniroute() {
  if port_open 20128; then dim "omniroute already running"; return; fi
  command -v omniroute >/dev/null || { red "omniroute not installed — see docs/omniroute.md"; return 1; }
  nohup omniroute serve >>"$LOG_DIR/omniroute.log" 2>&1 &
  green "omniroute starting (log: $LOG_DIR/omniroute.log)"
}

stop_omniroute() {
  command -v omniroute >/dev/null || return 0
  if ! port_open 20128; then dim "omniroute not running"; return; fi
  omniroute stop >/dev/null 2>&1
  # The listening socket takes a moment to close after the process exits;
  # reporting status before then makes a successful stop look like a failure.
  for _ in $(seq 15); do port_open 20128 || break; sleep 1; done
  port_open 20128 && red "omniroute still holding 20128" || green "omniroute stopped"
}

# --- hermes -----------------------------------------------------------------

start_hermes() {
  command -v hermes >/dev/null || { red "hermes not installed — see docs/hermes.md"; return 1; }
  hermes gateway start >/dev/null 2>&1 && green "hermes started" || red "hermes failed to start"
}

stop_hermes() {
  command -v hermes >/dev/null || return 0
  hermes gateway stop >/dev/null 2>&1 && green "hermes stopped" || dim "hermes not running"
}

# --- leaf daemon ------------------------------------------------------------

leaf_pid() { pgrep -f "index.mjs --socket" | head -1; }

start_leaf() {
  if [ -n "$(leaf_pid)" ]; then dim "leaf already running"; return; fi
  ( cd "$REPO/mc-leaf" && nohup node index.mjs --socket "$LEAF_SOCKET" \
      >>"$LOG_DIR/leaf.log" 2>&1 & )
  green "leaf starting (log: $LOG_DIR/leaf.log)"
}

stop_leaf() {
  local pid; pid="$(leaf_pid)"
  [ -z "$pid" ] && { dim "leaf not running"; return; }
  kill "$pid" 2>/dev/null
  for _ in $(seq 10); do [ -d "/proc/$pid" ] || break; sleep 1; done
  # A wedged daemon never services SIGTERM: the handler runs on the event loop
  # it is stuck in. Escalate, or the corpse keeps holding the abstract-namespace
  # lock and every successor fails to bind against a socket nobody is serving.
  if [ -d "/proc/$pid" ]; then
    dim "leaf ignored SIGTERM (wedged?) — sending SIGKILL"
    kill -9 "$pid" 2>/dev/null
    for _ in $(seq 5); do [ -d "/proc/$pid" ] || break; sleep 1; done
  fi
  if [ -d "/proc/$pid" ]; then
    red "leaf $pid would not die — kill it by hand before restarting"
    return 1
  fi
  # Only now: while it was alive the pidfile was the one thing that could still
  # identify it for a kill, so removing it early strands the daemon unkillable.
  rm -f "$LEAF_SOCKET" "$LEAF_SOCKET.pid"
  green "leaf stopped (bot left the game)"
}

# --- commands ---------------------------------------------------------------

do_status() {
  printf '%-11s' "paper";     [ -n "$(paper_pid)" ] && green "UP   (25565)" || red "down"
  printf '%-11s' "omniroute"; port_open 20128       && green "UP   (20128)" || red "down"
  printf '%-11s' "hermes";    [ "$(systemctl --user is-active hermes-gateway.service 2>/dev/null)" = active ] \
                                && green "UP" || red "down"
  printf '%-11s' "leaf";      [ -n "$(leaf_pid)" ]  && green "UP   ($LEAF_SOCKET)" || dim "down (starts on demand)"
}

case "${1:-status}" in
  start)
    start_paper
    start_omniroute
    # Paper must accept connections before the bot tries to log in, otherwise
    # the daemon exits and the client backs off for a few seconds.
    for _ in $(seq 60); do port_open 25565 && break; sleep 1; done
    # OmniRoute must be answering before Hermes takes its first message, or
    # that first turn fails against a gateway that is still starting up.
    for _ in $(seq 30); do port_open 20128 && break; sleep 1; done
    start_hermes
    echo; do_status
    ;;
  stop)
    stop_hermes
    stop_leaf
    stop_omniroute
    stop_paper
    echo; do_status
    ;;
  restart) "$0" stop; sleep 2; "$0" start ;;
  status)  do_status ;;
  *) echo "usage: $0 {start|stop|restart|status}"; exit 1 ;;
esac

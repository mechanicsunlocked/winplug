#!/bin/bash
# Runs prove.sh with no person at the machine.  It answers the questions of
# prove.sh: it does the steps that a command can do (restart Windows through
# the watcher's command file, open the Windows session again) and it skips the
# steps that need a hand (clicks on the bar widget, pull the plug, the service
# program with a bike).  Run those later with prove.sh itself.
#
#   tools/proof/auto.sh 1e44:7151 sm-pce02
#
# Needs the watcher in Windows to run already (it then starts by itself after
# each Windows login).
set -u
here=$(cd "$(dirname "$0")" && pwd)
key=${1:?usage: auto.sh <vendor:product> [name]}
name=${2:-device}
share=${PROVE_SHARE:-$HOME/Windows}/winplug-proof
outtop=${PROVE_OUT:-$HOME/winplug-proof}
work=$(mktemp -d "${TMPDIR:-/tmp}/winplug-proof-auto.XXXXXX")
mkfifo "$work/in"
exec 3<>"$work/in"
touch "$work/marker"
mkdir -p "$outtop"

# AUTO_REPLUGS=3: the person only pulls the plug and puts it in again; the
# script sees both in sysfs and goes on.  The restart tests are skipped then.
replugs=${AUTO_REPLUGS:-0}
present() {
  local d
  for d in /sys/bus/usb/devices/*; do
    [[ -f $d/idVendor && $(cat "$d/idVendor" 2>/dev/null):$(cat "$d/idProduct" 2>/dev/null) == "${key,,}" ]] && return 0
  done
  return 1
}
hand() { # wanted state (0 = gone, 1 = there), text -> waits 15 minutes at most
  local want=$1 end=$((SECONDS + 900))
  notify-send -u critical "winplug test" "$2" 2>/dev/null
  while ((SECONDS < end)); do
    if present; then ((want)) && return 0; else ((want)) || return 0; fi
    sleep 0.2
  done
  return 1
}

PROVE_REPLUGS=$replugs "$here/prove.sh" "$key" "$name" <&3 &
run=$!
tl=
while [[ -z $tl ]] && kill -0 "$run" 2>/dev/null; do
  tl=$(find "$outtop" -maxdepth 2 -name timeline.log -newer "$work/marker" | head -n1)
  sleep 0.2
done
if [[ -n $tl ]]; then
  tail -n +1 -F --pid="$run" "$tl" 2>/dev/null | while read -r _ _ src tag rest; do
    [[ $src == ask && $rest != operator* ]] || continue
    case $tag in
      "[restart]")
        if ((replugs)); then echo s >&3; continue; fi
        echo restart >"$share/command.tmp"
        mv "$share/command.tmp" "$share/command.txt"
        echo >&3
        ;;
      "[unplug]") if hand 0 "Pull the plug of the dongle now."; then echo >&3; else echo q >&3; fi ;;
      "[plug]") if hand 1 "Put the plug in again now. ${rest%%.*}."; then echo >&3; else echo q >&3; fi ;;
      "[vmstop-ok]") if ((replugs)); then echo s >&3; else echo >&3; fi ;;
      "[reopen]")
        setsid -f winplug launch >/dev/null 2>&1 </dev/null
        echo >&3
        ;;
      "[note]") ;;
      "[watch]" | "[vmstart]") echo q >&3 ;; # a person must do this first
      *) echo s >&3 ;;                                  # needs a hand: skipped
    esac
  done
fi
wait "$run"
st=$?
exec 3>&-
rm -rf "$work"
exit "$st"

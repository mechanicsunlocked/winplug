#!/bin/bash
# Guided real-device test: a USB device goes into the Omarchy Windows VM and
# comes back, and two witnesses that are not winplug say what happened.
#
#   Linux kernel (sysfs)  which driver holds the device.  "usbfs" on all its
#                         interfaces means a user-space program (QEMU) has
#                         claimed it.
#   Windows itself        win-usb-watch.ps1 runs in the guest and writes what
#                         Plug and Play sees into the shared folder.
#
# winplug's own state goes into the timeline too, but no PASS depends on it.
#
#   tools/proof/prove.sh 1e44:7151 sm-pce02
#
#   PROVE_MANUAL=1    do not call winplug: the script tells you when to send
#                     the device and when to take it back, and you do it with
#                     the tool under test (Omarchy's own command, a hand-edited
#                     compose, ...).  The same witnesses judge.
#   PROVE_REPLUGS=3   number of unplug and replug rounds.
#   PROVE_OUT=dir     where the evidence goes (default: ~/winplug-proof).
#
# The raw logs hold USB serial numbers.  Read them before you publish them.
# No pipefail: several checks end a pipe early on purpose (grep -m1, head).
set -u
here=$(cd "$(dirname "$0")" && pwd)

key=${1:-}
name=${2:-device}
if [[ ! $key =~ ^[0-9a-fA-F]{4}:[0-9a-fA-F]{4}$ ]]; then
  echo "usage: prove.sh <vendor:product> [name]     ids: winplug list, or lsusb" >&2
  exit 2
fi
key=${key,,}
vid=${key%:*}
pid=${key#*:}
manual=${PROVE_MANUAL:-0}
replugs=${PROVE_REPLUGS:-3}
sysfs=${PROVE_SYSFS:-/sys/bus/usb/devices}
sharetop=${PROVE_SHARE:-$HOME/Windows}
share=$sharetop/winplug-proof
vmproc=${PROVE_VM_PROC:-windows} # dockur names its QEMU process "windows"
inhibit_cmd=${PROVE_INHIBIT_CMD:-systemd-inhibit}
out=${PROVE_OUT:-$HOME/winplug-proof}/$(date +%F_%H%M%S)_$name
snap=$share/windows-present.txt
wlog=$share/windows-usb.log
watch_hint='In Windows: press Win+R, type  \\host.lan\Data\winplug-proof\start-watch.cmd  and press Enter. A black window opens. Keep it open.'

failed=0
finished=0
complete=0
took=0
T0=0
pids=()

# ---------------------------------------------------------------- recording

log() { printf '%s %-7s %s\n' "$(date '+%F %T.%3N')" "$1" "$2" >>"$out/timeline.log"; }
stamp() {
  local l
  while IFS= read -r l; do log "$1" "${l%$'\r'}"; done
}
say() { printf '%s\n' "$*"; }
now_us() { echo "${EPOCHREALTIME/[.,]/}"; }
since() {
  local us=$(($(now_us) - $1))
  printf '%d.%d' $((us / 1000000)) $((us % 1000000 / 100000))
}

result() { # id verdict text
  printf '%s\t%s\t%s\n' "$1" "$2" "$3" >>"$out/results.tsv"
  log result "$1 $2 $3"
  printf '  %-4s %-4s %s\n' "$2" "$1" "$3"
  if [[ $2 == FAIL ]]; then failed=1; fi
}

ask() { # tag text -> 1 when the operator skips
  local a
  log ask "[$1] $2"
  printf '\n>>> %s\n    [Enter = done, s = skip this test, q = stop] ' "$2"
  IFS= read -r a || a=q
  case $a in
    q*) log ask "[$1] operator stopped the run"; finish; exit 1 ;;
    s*) log ask "[$1] operator skipped"; return 1 ;;
  esac
  log ask "[$1] operator: done"
  return 0
}

act() { # tag text winplug-arguments... -> 1 when skipped (manual mode only)
  local tag=$1 text=$2 o
  shift 2
  if ((manual)); then
    ask "$tag" "$text"
    return
  fi
  log act "[$tag] winplug $*"
  o=$(winplug "$@" 2>&1)
  log act "[$tag] -> ${o//$'\n'/ | }"
  say "    winplug $*: $o"
  return 0
}

# ---------------------------------------------------------------- witnesses

# One line for each USB device that is not a root hub.
usb_table() {
  local d v p i drv
  for d in "$sysfs"/*; do
    [[ -f $d/idVendor && -f $d/idProduct ]] || continue
    v=$(<"$d/idVendor")
    p=$(<"$d/idProduct")
    [[ $v == 1d6b ]] && continue
    drv=
    for i in "$d"/*:*; do
      [[ -d $i ]] || continue
      if [[ -e $i/driver ]]; then drv+=$(basename "$(readlink -f "$i/driver")"),; else drv+=none,; fi
    done
    printf '%s:%s bus=%s dev=%s port=%s drivers=%s\n' "$v" "$p" \
      "$(cat "$d/busnum")" "$(cat "$d/devnum")" "${d##*/}" "${drv%,}"
  done 2>/dev/null
}
host_line() {
  local t
  t=$(usb_table)
  grep -m1 "^$key " <<<"$t"
}
host_state() { # absent | vm | linux
  local l drv
  l=$(host_line) || { echo absent; return; }
  drv=${l##*drivers=}
  if [[ ,$drv, == *,usbfs,* && -z $(tr ',' '\n' <<<"$drv" | grep -v -x usbfs) ]]; then echo vm; else echo linux; fi
}
host_is() { [[ $(host_state) == "$1" ]]; }
host_not() { [[ $(host_state) != "$1" ]]; }

win_beat() { head -n1 "$snap" 2>/dev/null | tr -d '\r' | sed -n 's/.* beat=//p'; }
win_lines() { tail -n +2 "$snap" 2>/dev/null | tr -d '\r' | grep -a -i -F "VID_${vid}&PID_${pid}"; }
win_alive() { [[ $(cat "$out/.win_alive" 2>/dev/null) == 1 ]]; }
win_state() { # nowatcher | absent | ok | problem
  local l
  win_alive || { echo nowatcher; return; }
  l=$(win_lines) || { echo absent; return; }
  if grep -q ' err=0 ' <<<"$l"; then echo ok; else echo problem; fi
}
win_is() { [[ $(win_state) == "$1" ]]; }
win_starts() {
  local n
  n=$(grep -a -c ' START ' "$wlog" 2>/dev/null)
  echo "${n:-0}"
}
win_dels() {
  local n
  n=$(grep -a -i -c " DEL .*VID_${vid}&PID_${pid}" "$wlog" 2>/dev/null)
  echo "${n:-0}"
}
win_started_again() { (($(win_starts) > starts0)); }

vm_runs() { pgrep -x "$vmproc" >/dev/null; }
vm_off() { ! vm_runs; }

block_now() { "$inhibit_cmd" --list --no-pager --no-legend 2>/dev/null | awk '$NF == "block"' | grep sleep; }
new_block() { [[ -n $(block_now | grep -v -x -F -f "$out/.block0") ]]; }
no_new_block() { ! new_block; }
others() { usb_table | grep -v "^$key " | sort; }

wait_for() { # seconds what command... -> 0 when the command became true; sets $took
  local limit=$1 what=$2 t0
  shift 2
  t0=$(now_us)
  while :; do
    if "$@"; then
      took=$(since "$t0")
      log wait "$what: yes after ${took} s"
      return 0
    fi
    if ((($(now_us) - t0) / 1000000 >= limit)); then
      took=$(since "$t0")
      log wait "$what: NOT within ${limit} s"
      return 1
    fi
    sleep 0.2
  done
}

arrives() { # id text [seconds for Windows] ; clock starts at $T0
  local th
  if ! wait_for 30 "Linux: QEMU holds $key" host_is vm; then
    result "$1" FAIL "$2: after 30 s Linux shows: $(host_line || echo 'no such device')"
    return 1
  fi
  th=$(since "$T0")
  if ! wait_for "${3:-240}" "Windows: $key works" win_is ok; then
    result "$1" FAIL "$2: QEMU took the device after ${th} s, but Windows says: $(win_state)"
    return 1
  fi
  result "$1" PASS "$2: QEMU holds it after ${th} s, Windows has it with a driver after $(since "$T0") s ($(host_line | cut -d' ' -f2-3))"
}

leaves() { # id text
  local th
  if ! wait_for 30 "Linux: QEMU let go of $key" host_not vm; then
    result "$1" FAIL "$2: after 30 s QEMU still holds the device"
    return 1
  fi
  th=$(since "$T0")
  if ! wait_for 60 "Windows: $key gone" win_is absent; then
    result "$1" FAIL "$2: QEMU let go after ${th} s, but Windows says: $(win_state)"
    return 1
  fi
  result "$1" PASS "$2: QEMU let go after ${th} s, gone from Windows after $(since "$T0") s; Linux now: $(host_line | sed 's/.*drivers=/drivers=/')"
}

# ---------------------------------------------------------------- report

finish() {
  ((finished)) && return
  finished=1
  ((${#pids[@]})) && kill "${pids[@]}" 2>/dev/null
  cp -f "$wlog" "$out/windows-usb.log" 2>/dev/null
  rm -f "$out/.win_alive" "$out/.block0" "$out/.before"
  {
    echo "# USB passthrough test: $name ($key)"
    echo
    sed 's/^/- /' "$out/env.txt"
    guest=$(grep ' START ' "$out/windows-usb.log" 2>/dev/null | tail -n1 | tr -d '\r' | sed -n 's/.* os=\(.*\) build=\([0-9]*\).*/\1, build \2/p')
    [[ -n $guest ]] && echo "- windows guest: $guest"
    echo
    echo "| Test | Result | What the witnesses showed |"
    echo "|---|---|---|"
    awk -F'\t' '{ gsub(/\|/, "/", $3); printf "| %s | %s | %s |\n", $1, $2, $3 }' "$out/results.tsv" 2>/dev/null
    echo
    ((complete)) || echo "**This run stopped before its end.**"
    ((complete)) || echo
    echo "Witnesses: the Linux kernel (driver of the device in sysfs; \`usbfs\` = QEMU holds it) and Windows Plug and Play (a watcher script in the guest). T7 is the statement of the person at the machine."
    echo
    echo "Raw files beside this report: \`timeline.log\` (all sources, Linux clock), \`windows-usb.log\` (Windows clock), \`results.tsv\`. They hold USB serial numbers."
    echo
    echo "To add this device to the community list: paste this report into a new Device report at https://github.com/mechanicsunlocked/winplug/issues/new?template=device-report.yml and add the name and version of the service program."
  } >"$out/report.md"
  say
  if ((failed)); then
    say "RESULT: at least one test FAILED."
  elif ((complete)); then
    say "RESULT: no test failed."
  else
    say "RESULT: the run stopped before its end. It is no proof."
  fi
  say "Report: $out/report.md"
}

# ---------------------------------------------------------------- start

[[ -d $sharetop ]] || { echo "No shared folder $sharetop: is the Windows VM installed?" >&2; exit 1; }
mkdir -p "$out" "$share" || exit 1
# One run at a time: two runs take the device away from each other.
other=$(cat "$share/.lock" 2>/dev/null)
if [[ -n $other ]] && grep -q -a 'prove\.sh' "/proc/$other/cmdline" 2>/dev/null; then
  echo "A different prove.sh run is active on this machine (process $other). Stop it first." >&2
  exit 1
fi
echo $$ >"$share/.lock"
install -m 644 "$here/win-usb-watch.ps1" "$here/start-watch.cmd" "$share/" || exit 1
rm -f "$snap"
echo 0 >"$out/.win_alive"
trap 'finish' EXIT
trap 'exit 130' INT TERM

{
  echo "date: $(date '+%F %T %Z')"
  echo "omarchy: $(omarchy version 2>/dev/null | head -n1)"
  echo "kernel: $(uname -r)"
  echo "machine: $(cat /sys/class/dmi/id/product_family 2>/dev/null)"
  if ((manual)); then
    echo "tool under test: ${PROVE_TOOL:-not named} (actions done by hand)"
  else
    echo "tool under test: winplug $(jq -r .version "$here/../../manifest.json" 2>/dev/null), commit $(git -C "$here" rev-parse --short HEAD 2>/dev/null)"
  fi
  echo "device: $key ($name)"
} >"$out/env.txt"
say "Evidence goes to: $out"

# Background recorders.  Each one only reads.
udevadm monitor --kernel --subsystem-match=usb > >(grep --line-buffered '^KERNEL\[' | stamp udev) 2>/dev/null &
pids+=($!)
tail -n0 -F "$wlog" 2>/dev/null > >(stamp windows) &
pids+=($!)
(
  prev=
  while :; do
    cur=$(usb_table)
    if [[ $cur != "$prev" ]]; then
      diff <(echo "$prev") <(echo "$cur") | grep '^[<>]' | sed 's/^</was:/; s/^>/now:/' | stamp sysfs
      prev=$cur
    fi
    sleep 0.3
  done
) &
pids+=($!)
(
  last=
  lastchange=0
  state=
  while :; do
    b=$(win_beat)
    if [[ -n $b && $b != "$last" ]]; then
      last=$b
      lastchange=$SECONDS
    fi
    if [[ -n $last ]] && ((SECONDS - lastchange <= 4)); then s=1; else s=0; fi
    if [[ $s != "$state" ]]; then
      state=$s
      echo "$s" >"$out/.win_alive"
      if ((s)); then log watcher "Windows watcher is alive"; else log watcher "Windows watcher is silent"; fi
    fi
    sleep 1
  done
) &
pids+=($!)
(
  prev=
  while :; do
    cur=$(block_now | sed 's/  */ /g')
    if [[ $cur != "$prev" ]]; then
      log inhibit "sleep blocks now: ${cur:-none}"
      prev=$cur
    fi
    sleep 1
  done
) &
pids+=($!)
if ((!manual)) && command -v winplug >/dev/null; then
  (
    prev=
    while :; do
      cur=$(winplug list --json 2>/dev/null | jq -r '"vm=\(.vm.status) sleep_blocked=\(.vm.sleep_blocked) " + ([.devices[] | select(.assigned or .status != "available") | "\(.key)=\(.status)"] | join(" "))' 2>/dev/null)
      if [[ $cur != "$prev" ]]; then
        log winplug "${cur:-no answer from the helper}"
        prev=$cur
      fi
      sleep 1
    done
  ) &
  pids+=($!)
fi

# ---------------------------------------------------------------- P: before the test

say
say "== Before the test"
if ((!manual)); then
  if winplug doctor >"$out/doctor.txt" 2>&1; then
    result P0 PASS "winplug doctor has no fault"
  else
    result P0 FAIL "winplug doctor reports a fault (doctor.txt)"
  fi
fi

if ! vm_runs; then
  ask vmstart "Windows is not running. Start it and log in (bar icon, or: winplug launch)." || exit 1
fi
if wait_for 900 "the VM runs" vm_runs; then
  result P1 PASS "the Windows VM runs (QEMU process '$vmproc')"
else
  result P1 FAIL "no QEMU process '$vmproc' after 900 s"
  exit 1
fi

if ! wait_for 6 "the Windows watcher answers" win_alive; then
  ask watch "$watch_hint" || exit 1
fi
if wait_for 300 "the Windows watcher answers" win_alive; then
  result P2 PASS "the watcher in Windows writes into the shared folder"
else
  result P2 FAIL "no sign of the watcher in $share after 300 s"
  exit 1
fi

if host_is absent; then
  ask plug "Plug the device $key into this computer." || exit 1
  wait_for 120 "the device is plugged in" host_not absent
fi
if host_is vm; then
  act back "The device is in Windows already. Take it back to Linux now." remove "$key" || exit 1
  wait_for 30 "the device is back on Linux" host_not vm
fi
# Windows needs a moment to drop a device that was taken back just now.
if host_is linux && wait_for 60 "Windows does not have the device" win_is absent; then
  result P3 PASS "start state: on Linux ($(host_line | cut -d' ' -f2-)), not in Windows"
else
  result P3 FAIL "start state is wrong: Linux says '$(host_state)', Windows says '$(win_state)'"
  exit 1
fi
others >"$out/.before"
block_now >"$out/.block0"

# ---------------------------------------------------------------- T1: into Windows

say
say "== T1  Send the device to Windows (command)"
t1=0
T0=$(now_us)
if act send "Send the device $key to Windows now, with the tool under test." add "$key"; then
  ((manual)) && T0=$(now_us)
  arrives T1 "first send" && t1=1
else
  result T1 SKIP "not done"
fi

# ---------------------------------------------------------------- T2: sleep block

if ((t1)); then
  say
  say "== T2  Sleep is blocked while the device is in Windows"
  if wait_for 15 "a new sleep block is there" new_block; then
    result T2 PASS "new sleep block: $(block_now | grep -v -x -F -f "$out/.block0" | sed 's/  */ /g' | head -n1)"
  elif ((manual)); then
    result T2 INFO "the tool under test sets no sleep block"
  else
    result T2 FAIL "no new sleep block within 15 s"
  fi
fi

# ---------------------------------------------------------------- T3: the bar widget

if ((t1 && !manual)); then
  say
  say "== T3  Take it back and send it again with the bar widget"
  if ask back-bar "Open the USB icon in the bar and click the device under 'In Windows'. Confirm the question."; then
    T0=$(now_us)
    leaves T3a "back by a click"
    if ask send-bar "Now click the device under 'On this machine'."; then
      T0=$(now_us)
      arrives T3b "send by a click"
    else
      result T3b SKIP "not done"
    fi
  else
    result T3a SKIP "not done"
  fi
fi

# ---------------------------------------------------------------- T4: unplug and replug

if host_is vm; then
  say
  say "== T4  Unplug and replug while Windows runs ($replugs rounds, no click allowed)"
  for ((i = 1; i <= replugs; i++)); do
    before=$(host_line | cut -d' ' -f2-4)
    ask unplug "Round $i: pull the plug of the device now." || { result "T4.$i" SKIP "not done"; break; }
    if ! wait_for 60 "the device is unplugged" host_is absent; then
      result "T4.$i" FAIL "Linux still sees the device 60 s after the unplug"
      break
    fi
    dels0=$(win_dels)
    tpull=$(now_us)
    where="the same socket"
    ((i == replugs && replugs > 1)) && where="a DIFFERENT socket of the computer, if there is one"
    ask plug "Round $i: put the plug in again, into $where. Then touch nothing." || { result "T4.$i" SKIP "not done"; break; }
    wait_for 120 "the device is plugged in" host_not absent
    # Does Windows notice the pull, or only the replug?  Its log tells.
    if (($(win_dels) > dels0)); then
      gone="Windows dropped the device while the plug was out"
    else
      gone="Windows still listed the device when the plug went in again, $(since "$tpull") s after the pull"
    fi
    T0=$(now_us)
    arrives "T4.$i" "replug, no click ($gone; before: $before)" 120 || break
  done
fi

# ---------------------------------------------------------------- T5: Windows restart

if host_is vm; then
  say
  say "== T5  The device stays through a restart of Windows"
  starts0=$(win_starts)
  if ask restart "In Windows: Start, Power, Restart. Log in again, then start the watcher again. ($watch_hint) Do not send the device again."; then
    if wait_for 900 "the watcher started again" win_started_again; then
      T0=$(now_us)
      arrives T5 "after the Windows restart, no click" 180
    else
      result T5 FAIL "the watcher did not start again within 900 s"
    fi
  else
    result T5 SKIP "not done"
  fi
fi

# ---------------------------------------------------------------- T6: VM stop and start

if host_not absent; then
  say
  say "== T6  The device comes back after a full stop and start of the VM"
  starts0=$(win_starts)
  # In winplug mode the script stops Windows itself, so it asks first.
  if ((!manual)) && ! ask vmstop-ok "The next test stops Windows and starts it again. Close your work in Windows first."; then
    result T6 SKIP "not done"
  elif act vmstop "Stop the Windows VM fully now (for example: omarchy windows vm stop)." vm stop; then
    if wait_for 300 "the VM is off" vm_off; then
      result T6a INFO "VM off; Linux now shows: $(host_line | cut -d' ' -f2-)"
      act vmstart "Start the Windows VM again." vm start
      if ask reopen "Open Windows (bar icon, Open) and log in. Then start the watcher again. ($watch_hint) Do not send the device again."; then
        if wait_for 900 "the watcher started again" win_started_again; then
          T0=$(now_us)
          arrives T6 "after VM stop and start, no click" 180
        else
          result T6 FAIL "the watcher did not start again within 900 s"
        fi
      else
        result T6 SKIP "not done"
      fi
    else
      result T6 FAIL "the VM did not stop within 300 s"
    fi
  else
    result T6 SKIP "not done"
  fi
fi

# ---------------------------------------------------------------- T7: the real work

if host_is vm; then
  say
  say "== T7  The service program in Windows uses the device"
  if ask app "Do the real work now: start the service program in Windows, connect the bike or car, read its data. Make a screenshot of the result."; then
    log ask "[note] verdict and note"
    printf '    Did the program talk to the unit through the device? Type y or n, then a short note: '
    IFS= read -r note || note=
    case $note in
      y*) result T7 PASS "person at the machine: ${note#y}" ;;
      *) result T7 FAIL "person at the machine: ${note#n}" ;;
    esac
  else
    result T7 SKIP "not done"
  fi
fi

# ---------------------------------------------------------------- T8, T9: back to Linux

if host_is vm; then
  say
  say "== T8  Take the device back to Linux (command)"
  T0=$(now_us)
  if act back "Take the device $key back to Linux now, with the tool under test." remove "$key"; then
    ((manual)) && T0=$(now_us)
    leaves T8 "take back"
    say
    say "== T9  The sleep block ends (winplug: about 30 s after the last device left)"
    if wait_for 90 "the sleep block is gone" no_new_block; then
      result T9 PASS "sleep block gone $(since "$T0") s after the take-back"
    else
      result T9 FAIL "the sleep block is still there after 90 s: $(block_now | sed 's/  */ /g' | head -n1)"
    fi
  else
    result T8 SKIP "not done"
  fi
fi

# ---------------------------------------------------------------- T10: nothing else moved

say
say "== T10 No other USB device was touched"
if diff "$out/.before" <(others) >"$out/others.diff"; then
  result T10 PASS "all other USB devices have the same address and driver as before the test"
  rm -f "$out/others.diff"
else
  result T10 FAIL "other USB devices changed (others.diff)"
fi

complete=1
finish
exit "$failed"

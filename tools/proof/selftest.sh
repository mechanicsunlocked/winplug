#!/bin/bash
# Self-test of prove.sh without Windows and without a USB device.  A fake
# sysfs tree, a fake Windows watcher and a fake person at the machine play
#   1. a full good run: prove.sh must end with no FAIL;
#   2. a run where the device does not go back into Windows after a replug:
#      prove.sh must report FAIL at T4.1.
# A proof tool that cannot fail proves nothing; run 2 is the check of that.
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d "${TMPDIR:-/tmp}/winplug-proof-selftest.XXXXXX")
key=0403:6001
bad=0

cp /usr/bin/sleep "$work/fakewinvm"
mkdir -p "$work/drv/usbfs" "$work/drv/ftdi_sio" "$work/drv/uvcvideo" "$work/share/winplug-proof"
cat >"$work/fake-inhibit" <<EOF
#!/bin/bash
[[ -e $work/blocked ]] && echo "Winplug 0 root 1 systemd-inhibit sleep:idle:handle-lid-switch a device is in Windows block"
exit 0
EOF
chmod +x "$work/fake-inhibit"

devnum=5
set_dev() { # driver
  local d=$work/sys/3-1
  rm -rf "$d"
  mkdir -p "$d/3-1:1.0"
  echo 0403 >"$d/idVendor"
  echo 6001 >"$d/idProduct"
  echo 3 >"$d/busnum"
  echo "$devnum" >"$d/devnum"
  ln -s "$work/drv/$1" "$d/3-1:1.0/driver"
}
win_add() { echo 'USB\VID_0403&PID_6001\A5069RR4 err=0 drv=FTDIBUS name=USB Serial Converter' >"$work/win_devs"; }
win_del() { : >"$work/win_devs"; }
win_start() {
  echo "2026-01-01 00:00:00.000 START os=Fake Windows build=1 boot=x" >>"$work/share/winplug-proof/windows-usb.log"
  touch "$work/win_on"
}

# The fake VM is started from two shells; its process ids are kept in a file.
vm_start() {
  "$work/fakewinvm" 100000 &
  echo $! >>"$work/vmpids"
}
vm_stop() {
  local p
  while read -r p; do kill "$p" 2>/dev/null; done <"$work/vmpids"
  : >"$work/vmpids"
}

operator() { # plays the person: reads the questions from the timeline, acts, answers
  local d t src tag rest
  while read -r d t src tag rest; do
    [[ $src == ask && $rest != operator* ]] || continue
    case $tag in
      "[watch]") win_start ;;
      "[send]") set_dev usbfs; win_add; touch "$work/blocked" ;;
      "[back]") set_dev ftdi_sio; win_del; (sleep 2; rm -f "$work/blocked") & ;;
      "[unplug]") rm -rf "$work/sys/3-1"; win_del ;;
      "[plug]")
        devnum=$((devnum + 1))
        if ((bad)); then set_dev ftdi_sio; else set_dev usbfs; win_add; fi
        ;;
      "[restart]") rm -f "$work/win_on"; sleep 3; win_start ;;
      "[vmstop]") vm_stop; rm -f "$work/win_on"; win_del; set_dev ftdi_sio ;;
      "[vmstart]") vm_start ;;
      "[reopen]") set_dev usbfs; win_add; win_start ;;
      "[note]") echo "y fake bike read" >&3; continue ;;
    esac
    echo >&3
  done
}

run() { # name bad -> exit status of prove.sh
  bad=$2
  rm -rf "$work/sys" "$work/out" "$work/win_on" "$work/blocked" "$work/share/winplug-proof/"windows-*
  mkdir -p "$work/sys/3-4/3-4:1.0" "$work/out"
  echo 30c9 >"$work/sys/3-4/idVendor"; echo 0123 >"$work/sys/3-4/idProduct"
  echo 3 >"$work/sys/3-4/busnum"; echo 2 >"$work/sys/3-4/devnum"
  ln -s "$work/drv/uvcvideo" "$work/sys/3-4/3-4:1.0/driver"
  devnum=5
  set_dev ftdi_sio
  win_del
  : >"$work/vmpids"
  vm_start
  ( # the fake Windows watcher
    beat=0
    while :; do
      if [[ -e $work/win_on ]]; then
        beat=$((beat + 1))
        { echo "2026-01-01 00:00:00.000 beat=$beat"; cat "$work/win_devs"; } >"$work/share/winplug-proof/windows-present.txt"
      fi
      sleep 0.5
    done
  ) &
  local watcher=$! fifo=$work/fifo st
  rm -f "$fifo"
  mkfifo "$fifo"
  exec 3<>"$fifo"
  ( until compgen -G "$work/out/*/timeline.log" >/dev/null; do sleep 0.1; done
    exec tail -n +1 -F "$work"/out/*/timeline.log 2>/dev/null ) > >(operator) &
  local tailer=$!
  PROVE_MANUAL=1 PROVE_TOOL="self-test fake" PROVE_REPLUGS=2 PROVE_SYSFS=$work/sys PROVE_SHARE=$work/share \
    PROVE_VM_PROC=fakewinvm PROVE_INHIBIT_CMD=$work/fake-inhibit PROVE_OUT=$work/out \
    "$here/prove.sh" "$key" "$1" <&3 >"$work/$1.screen" 2>&1
  st=$?
  kill "$watcher" "$tailer" 2>/dev/null
  vm_stop
  exec 3>&-
  cp "$work"/out/*/results.tsv "$work/$1.results"
  cp "$work"/out/*/report.md "$work/$1.report.md"
  return "$st"
}

fail=0
check() { if "${@:2}"; then printf '  PASS  %s\n' "$1"; else printf '  FAIL  %s\n' "$1"; fail=1; fi; }
has() { grep -q -P "^$2\t$3\t" "$work/$1.results"; }
no_fail() { ! grep -q -P "\tFAIL\t" "$work/$1.results"; }

echo "Run 1: a good run"
run good 0
check "prove.sh ends with status 0" test $? -eq 0
check "no FAIL line" no_fail good
for t in P1 P2 P3 T1 T2 T4.1 T4.2 T5 T6 T7 T8 T9 T10; do check "$t is PASS" has good "$t" PASS; done

echo "Run 2: the device does not go back into Windows after a replug"
run bad 1
check "prove.sh ends with a status that is not 0" test $? -ne 0
check "T1 is PASS" has bad T1 PASS
check "T4.1 is FAIL" has bad T4.1 FAIL

echo
if ((fail)); then
  echo "SELF-TEST FAILED. Files kept in $work"
  exit 1
fi
echo "Self-test passed."
[[ -n ${KEEP:-} ]] && { echo "Files kept in $work"; exit 0; }
rm -rf "$work"

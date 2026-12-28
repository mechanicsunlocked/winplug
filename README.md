<p align="center"><img src="logo.svg" width="96" alt="Winplug"></p>

# Winplug

**Use your USB service tools in the Omarchy Windows VM. One click in the bar.**

You have a dongle, a car interface or a bike tool, and the program for it runs
only on Windows. Winplug puts that device into Omarchy's Windows VM with one
click, and gives it back to Linux with another. Windows sees the device as if
it were plugged into a real PC.

## What you get

- **One click.** Open the icon in the top bar and click the device. It is in
  Windows. Click again and it is back on Linux.
- **Unplug and replug as you like.** A device you sent to Windows goes there
  again by itself: after a replug, in another socket, after a Windows restart,
  after a reboot. It stays that way until you take it back.
- **Made for firmware updates.** While a device is in Windows the laptop does
  not go to sleep, a closed window does not shut Windows down, and a device
  that restarts in its update mode is followed into Windows without a click.
- **Windows without the password prompts.** Start, open and stop Windows from
  the bar. It can start at boot, so it is ready when the customer is.
- **Real USB.** It uses the VM's own USB passthrough. No extra software in
  Windows, no network tricks, no restart of the VM.

Built for Omarchy 4 and its Windows VM (`omarchy windows vm`).

## Does it work with my device?

| Device | Program | Result |
|---|---|---|
| Bosch eBike (system 2, Mini-USB) | Bosch DiagnosticTool 3 | Works: read-out and a full software update of display, drive unit and battery |
| Shimano SM-PCE02 | E-TUBE PROJECT | The device works in Windows. The program needs a [changed VM](#service-tools-that-refuse-a-virtual-machine) |
| Ross-Tech HEX-NET | VCDS | Works over USB |

The full list, with what was tested on which machine, is in
**[DEVICES.md](DEVICES.md)**. It is a community list: if you tried a device,
[add your result](#add-your-device-to-the-list). It takes five minutes, and
your AI agent can do most of it.

## Install

```bash
omarchy plugin add https://github.com/mechanicsunlocked/winplug.git --enable --yes
~/.config/omarchy/plugins/io.github.mechanicsunlocked.winplug/install.sh
sudo ~/.config/omarchy/plugins/io.github.mechanicsunlocked.winplug/system/install.sh
```

Then stop Windows and start it once, if it was running. After that, nothing
needs a restart again. Check that all is well:

```bash
winplug doctor
```

The first two lines add the bar icon, with no root. The third line installs a
small root service, because the VM lives in a root-owned container. More about
that, upgrades and removal: [Install in detail](#install-in-detail).

## Use

Click the icon. At the top is Windows itself: a power switch, an *Open* button
and a *Start Windows at boot* toggle. Below are two lists: **In Windows** and
**On this machine**.

| Do this | Get this |
|---|---|
| click a device on this machine | it goes to Windows |
| click a device in Windows | it comes back to Linux (it asks first if the device is in use) |
| `j` / `k`, `Enter` | keyboard: move, toggle |
| `x` | take the highlighted device back |
| `s` | open Windows (it starts first if it is off) |
| `p` | power: start Windows, or shut it down (it asks first) |
| `a` | start Windows at boot: on / off |

The icon lights up while a device is in Windows.

The same from a terminal:

```
winplug list              # what is plugged in and where it is
winplug add 1a86:7523     # or a list number, or part of the name
winplug remove ch341
winplug launch            # start Windows if needed, open it
winplug doctor            # check everything
```

## Good to know

- **Do not take a device back in the middle of a firmware update.** Winplug
  never does it by itself, and it asks before you do.
- **Hubs** are hidden. Plug the device in and send the device.
- **Two identical devices** (same vendor and product id) show as one entry.
- **Bluetooth** is not a feature yet. You can send the Bluetooth radio itself
  to Windows as a workaround.
- **Some service programs refuse to run in a virtual machine.** The device is
  fine, the program is not. See
  [Service tools that refuse a virtual machine](#service-tools-that-refuse-a-virtual-machine).

## Add your device to the list

1. Send the device to Windows and do your normal work with it.
2. Open a **[Device report](https://github.com/mechanicsunlocked/winplug/issues/new?template=device-report.yml)**
   and fill in the form: the device, its id from `winplug list`, the program,
   and what worked.

Want real proof in place of "it worked for me"? Run the guided test. It checks
each step with two witnesses that are not Winplug (the Linux kernel and
Windows itself) and writes a report you can paste into the form:

```bash
~/.config/omarchy/plugins/io.github.mechanicsunlocked.winplug/tools/proof/prove.sh 108c:0155 bosch
```

If an AI agent works on your machine, point it at this README. The
[reference part](#reference-for-ai-agents) tells it how to run the test and
prepare the report for you.

---

# More detail

Everything below is for when you want to know more. You do not need it to use
Winplug.

## Install in detail

The root service, `winplugd`, is the narrow bridge to the VM. The VM's QEMU
lives inside a root-owned container, and Omarchy keeps you out of the docker
group on purpose. The service accepts a handful of commands (list, send, take
back, check compose, start Windows, stop Windows, set autostart) from exactly
one user, and nothing else.

Add `--autostart` to the third install line to have Windows start at boot.

The service adds USB access to the VM's compose file. That only takes effect
at the next start of Windows, which is why a running Windows must be stopped
and started once after the install.

To upgrade, pull the new version and run the two installers again:

```bash
omarchy plugin update io.github.mechanicsunlocked.winplug
~/.config/omarchy/plugins/io.github.mechanicsunlocked.winplug/install.sh
sudo ~/.config/omarchy/plugins/io.github.mechanicsunlocked.winplug/system/install.sh
```

The helper restarts in the last step. The bar reconnects by itself, and a
running Windows and the devices in it are not touched. (If Windows is being
started or shut down at that moment, the installer waits for that first.)

To remove it:

```bash
~/.config/omarchy/plugins/io.github.mechanicsunlocked.winplug/uninstall.sh
sudo ~/.config/omarchy/plugins/io.github.mechanicsunlocked.winplug/system/uninstall.sh
omarchy plugin remove io.github.mechanicsunlocked.winplug
```

The root uninstall also takes the two USB lines back out of the compose file,
so the Windows VM is exactly what Omarchy wrote, and the user uninstall gives
the "Windows" app entry back to Omarchy's launcher.

## The popup in detail

A device that is in use in Windows asks before it comes back: *Take it back
from Windows?* opens on *Cancel*, like the shutdown question. Enter alone
never takes a device out of a flash and never shuts Windows down.

The row tells you where things stand: *In Windows*, *Sending…*, *Goes to
Windows when it starts*, *Not plugged in · still assigned*, or *Blocked ·
restart Windows once* (the VM was started before the install).

When a device arrives or leaves, the rows in the popup move. For a moment
after that, a mouse click on a row does nothing, so a click that was already
on its way cannot hit a different device than the one you aimed at.

Devices that are part of the machine (the Bluetooth radio, the camera, the
fingerprint reader) are listed too, and marked as such.

More keys: right-click a device in Windows to take it back, `r` asks the
helper for a fresh state.

More commands:

```
winplug status            # one line about Windows and the helper
winplug watch             # print every change as it happens
winplug vm start|stop     # without opening a window
winplug autostart on|off  # start Windows at boot
```

## Starting Windows

"Windows" in the app launcher, the button in the popup and `winplug launch`
all do the same thing: start Windows if it is off, wait until it really
answers, open the window. Close the window and Windows shuts down, unless
autostart is on, you passed `--keep-alive`, or a USB device is in Windows.
In that last case Windows keeps running and a notification says which device
holds it: a window closed by accident must not end a firmware flash. Take the
device back, or use the power switch, when you do want Windows off.

Only one window at a time. Windows allows one session per account, so opening
Windows again just brings the existing window to the front.

If Windows ends the session itself (a restart for updates, say), the launcher
waits for it to come back and reopens the window. It does not do that when
another remote desktop client took the session over or Windows refused the
connection. In those cases Windows is left running and you are told why; it
is never stopped behind your back or under somebody else.

**Autostart.** `winplug autostart on` starts Windows at boot, in the
background, and keeps it running when you close the window. Opening it is
then instant. Stop it from inside Windows or with `winplug vm stop`. Mind the
RAM: the VM takes what Omarchy configured for it the moment it starts.

Why Winplug starts Windows itself, and does not leave that to Omarchy's
launcher:

- Omarchy's launcher asks for your password for every start and every stop.
  Winplug's helper is root already. It runs Omarchy's own privileged entry
  point (`omarchy-windows-vm __priv up` and `down`) for you, with all of
  Omarchy's mount and compose checks intact. Omarchy's official alternative is
  "sudoless Docker", which puts you in the docker group (as good as root for
  anything that runs as you). Winplug's socket lets your processes start and
  stop the VM, and nothing more.
- Omarchy's launcher connects when the container logs "Windows started
  successfully". That line comes when the firmware hands over to the Windows
  boot manager, a good minute before Windows accepts a remote desktop
  connection. `winplug launch` waits for a real answer on the RDP port (an
  X.224 handshake, because Docker's port proxy accepts the TCP connection long
  before Windows does).

## Firmware updates and sleep

- **Sleep is blocked while a device is in Windows.** The laptop does not
  sleep, and closing the lid does not suspend it. A suspend cuts USB power,
  and a flash that loses power halfway can leave the part dead. The block ends
  30 seconds after the last device leaves Windows; `winplug status` says when
  it is on. Set `inhibit_sleep = false` in `/etc/winplug/winplug.conf` to turn
  it off.
- **A device that restarts as "another device" is followed.** Many parts
  restart into an update mode with a different vendor:product id. A Bosch
  eBike display, for example, leaves as `108c:0155` and comes back as
  `108c:0154` some 16 seconds later, and changes back when the flash is done.
  When a device leaves a socket while it is in Windows and a new id turns up
  on that same socket within 60 seconds, Winplug sends the new one to Windows
  at once and keeps it assigned, so both ids follow the device through every
  later update. Sleep stays blocked while Winplug waits. Keyboards, mice, USB
  sticks, cameras and the Bluetooth radio are never followed. Settings:
  `follow_port = false` turns it off, `follow_seconds` changes the time.
- **USB sticks** can go either way, but for a plain file exchange the
  `~/Windows` shared folder is simpler. Never have a USB drive attached while
  Windows Setup is still running.

## Service tools that refuse a virtual machine

Some dealer and service tools check the computer before they start and stop
when it looks like a virtual machine. The USB device can be fine in Windows
and the program still does not open. This is what we found with Shimano
E-TUBE PROJECT Professional V5 (5.5.1), December 2026:

| Guest | Result |
|---|---|
| Omarchy's standard VM, Windows 11 (build 26200) | Error 0xc0000142 at start. |
| Windows 10 LTSC, standard dockur hardware | Logo, then the program ends with no message and exit code 0. |
| Windows 10 LTSC, hardware settings below | Starts. |

A Process Monitor trace of the silent case shows the program's own loader
ending the process a few milliseconds after start, before the .NET runtime
loads. Nothing is missing in Windows; the program decides to stop. The wrong
clock, the RDP session and the CPU "hypervisor" flag alone were each ruled
out as the cause.

What made it start is a guest that shows the hardware of an ordinary
computer: a SATA disk with a normal model name, an Intel network card,
standard VGA, no virtio devices, vendor names in the firmware tables. These
are dockur/windows settings, in the `environment:` block of
`/var/lib/omarchy/windows/docker-compose.yml`:

```yaml
      VERSION: "win10x64-iot"        # or put your own ISO at ~/.windows/custom.iso
      DISK_TYPE: "sata"
      DISK_OPTIONS: "model=<a real disk model>,serial=<a serial>"
      ADAPTER: "e1000e"
      MAC: "<an address with an Intel prefix>"
      VGA: "std"
      RNG: "N"
      USB: "nec-usb-xhci,id=xhci"    # keep id=xhci: winplug attaches to bus xhci.0
      HPET: "Y"
      HV: "N"
      CPU_FLAGS: "-hypervisor,kvm=off"
      ARGUMENTS: "-rtc base=localtime,clock=host,driftfix=slew -smbios type=0,vendor=<vendor> -smbios type=1,manufacturer=<vendor>,product=<model> -smbios type=2,manufacturer=<vendor>,product=<model> -smbios type=3,manufacturer=<vendor> -machine x-oem-id=<6 chars>,x-oem-table-id=<8 chars>"
```

Things to know before you copy this:

- It needs a **fresh Windows install** on these settings. An installed guest
  does not boot after its disk type changes. Move `~/.windows/data.img` away
  first; the shared folder `~/Windows` is not touched.
- Omarchy's launcher accepts the extra lines (it checks the owner and mode of
  the file, the two mounts and `PROTECT`), and winplug's USB lines stay. But
  `omarchy windows vm install` writes a standard file again, and the settings
  are gone without a warning.
- `HV: "N"` turns off the Hyper-V helpers, so Windows runs slower. We have not
  tested which of the settings are really needed; this is the full set that
  worked.
- A wrong guest clock breaks sign-ins that use HTTPS (Bosch DiagnosticTool 3
  login failed with the guest nine hours fast). Check the time zone and use
  "Sync now" in the Windows time settings.
- The vendor does not support this setup. Nothing in the vendor's program is
  changed; only your own virtual machine is.

## How it works

Devices go to Windows through QEMU's own `usb-host` passthrough on the xHCI
controller: the same mechanism virt-manager uses when you add a "USB Host
Device". The device is detached from its Linux driver and handed to the guest
whole, with its real transfer timing. Winplug attaches and detaches devices
live through QEMU's monitor (`device_add` / `device_del`), reached through
the container's own mount namespace. No compose change, no container restart,
no `docker exec`.

The hard part is the replug. The simple setup (a `-device usb-host` line in
the VM's arguments, plus `devices: /dev/bus/usb` in the compose file) loses a
device for good when you unplug it while Windows runs: it does not come back
until Windows restarts. There are two causes, and Winplug handles both.

**The container cannot see the replugged device.** Docker's `devices:` copies
the device nodes that exist when the container starts. A replugged USB device
gets a new address, so a new node, and that node is not in the container.
Winplug bind-mounts `/dev/bus/usb` itself (the directory, so new nodes
appear) and adds a device-cgroup rule for USB character devices
(`c 189:* rmw`). Those are the only two lines it adds to Omarchy's compose
file, and it adds them again if `omarchy windows vm install` rewrites the
file.

**QEMU never sees the replugged device.** Matched by vendor and product id, a
`usb-host` device is looked up in libusb's device list, and inside the
container that list is filled once, when QEMU first touches USB. libusb hears
about later devices from udev, and no udev event reaches the container. So
QEMU keeps an empty device for the one that was unplugged and never opens the
new one. Winplug hands QEMU the device node itself
(`usb-host,hostdevice=/dev/bus/usb/003/009`), which needs no device list. It
watches udev on the host, and when an assigned device comes back at a new
address it replaces QEMU's empty device with the one that is plugged in now.
It only does that on evidence that QEMU's device is the old one; a device
that is in Windows is never taken out on a guess.

One more thing the helper does: Omarchy's launcher up to 4.0.4 requires
`~/Windows` to be mode `0700` exactly, but dockur sets an empty shared folder
to `2777`, and the second launch then fails with no message. `winplugd`
clears the bit whenever it sees it (`fix_home_modes = false` turns that off;
Omarchy 4.0.5 and later do it themselves). It does this as root inside your
home, so it never acts on a path name: it opens each folder once, refuses
symlinks, checks that the open folder is a directory you own, and changes the
mode through that open handle.

## Tests

```bash
python3 tools/test_winplugd.py    # the helper and the launcher, against fakes
tools/test-daemon.sh              # the helper against a fake QEMU monitor and a fake launcher, as a normal user
tools/test-reconnect.sh           # the popup's link to the helper across a stop, a crash and a restart (needs a Wayland session)
QT_QPA_PLATFORM=offscreen /usr/lib/qt6/bin/qmltestrunner -input tools/tst_clickguard.qml   # the popup's click guard
tools/proof/selftest.sh           # the real-device test tool itself: a good run must pass, a planted fault must fail
tools/proof/prove.sh <id> [name]  # the real-device test, with a real device and a running Windows
```

The fake monitor echoes like the real one: QEMU's monitor is a readline that
redraws the line after every byte it receives, escape sequences and all, so
a parser that expects a clean echo takes a successful `device_add` for an
error. `tools/fixtures/` holds a reply captured from a real VM for the unit
test.

---

# Reference for AI agents

This part is written for an AI agent that reads the repository for its
person. It is all facts, no story. People are welcome too.

**What this is.** An Omarchy 4 shell plugin (a bar widget) plus a root helper
and a command-line tool. It attaches host USB devices to the QEMU process of
Omarchy's Windows VM (a dockur/windows container named `omarchy-windows`)
with `device_add usb-host,hostdevice=/dev/bus/usb/BBB/DDD` on the QEMU
monitor, and keeps the assignment across replugs and restarts.

**Parts.**

| File | Role |
|---|---|
| `Panel.qml` | bar widget and popup (Quickshell, Omarchy's UI kit) |
| `HelperLink.qml` | the popup's socket link to the helper, with reconnect |
| `ClickGuard.qml` | ignores row clicks for 0.7 s after the rows moved |
| `manifest.json` | Omarchy plugin manifest, id `io.github.mechanicsunlocked.winplug` |
| `install.sh`, `uninstall.sh` | user half: widget, "Windows" app entry |
| `system/winplugd.py` | root service: udev watch, QEMU monitor, compose patch, VM start and stop, sleep block |
| `system/winplug` | command-line tool and launcher, installed as `/usr/local/bin/winplug` |
| `system/install.sh`, `system/uninstall.sh` | root half (`--autostart`) |
| `tools/` | tests (see [Tests](#tests)) |
| `tools/proof/` | guided real-device test and its Windows-side watcher |
| `DEVICES.md` | community list of tested devices |

**Paths on an installed machine.** Config `/etc/winplug/winplug.conf`.
Assignments `/var/lib/winplug/state.json`. Socket `/run/winplug/winplug.sock`
(newline-delimited JSON, owned by the one user named in the config). Service
`winplugd.service`. VM compose file `/var/lib/omarchy/windows/docker-compose.yml`.
Shared folder: `~/Windows` on Linux is `\\host.lan\Data` in Windows.

**Commands.** All need no root. `--json` on any command prints the raw state.

| Command | Effect |
|---|---|
| `winplug list` | devices and where they are |
| `winplug add <device>` | assign a device to Windows (sticky) |
| `winplug remove <device>` | take it back and drop the assignment |
| `winplug status` | one line about the VM, plus the sleep block |
| `winplug doctor` | checks the whole chain, says what is wrong |
| `winplug watch` | prints state changes as they happen |
| `winplug launch [-k] [--stop] [--no-connect]` | start Windows if off, wait for RDP, open the window |
| `winplug vm start\|stop\|status` | the VM without a window |
| `winplug autostart on\|off\|status` | start Windows at boot |

`<device>` is a `vendor:product` id, the number from `winplug list`, or a
unique part of the name.

**State message** (`winplug list --json`): `version`, `assigned_count`,
`attached_count`, `vm` and `devices`.

- `vm`: `installed`, `status` (`running`, `starting`, `stopping`, `off`,
  `not-installed`, `unknown`), `usb_access`, `compose_patched`, `autostart`,
  `launcher`, `sleep_blocked`, `message`.
- each device: `key` (`vvvv:pppp`), `vid`, `pid`, `name`, `present`,
  `assigned`, `status`, `detail`, `bus`, `port`, `speed`, `tags`, `drivers`,
  `count`, `serial`.
- device `status`: `available` (on Linux), `attaching`, `attached` (in
  Windows), `detaching`, `waiting-vm` (assigned, Windows is off), `unplugged`
  (assigned, not plugged in), `no-access` (the VM was started without the USB
  lines: stop and start Windows once), `error` (see `detail`).

**Settings** in `/etc/winplug/winplug.conf`, section `[winplug]`: `user`,
`container`, `compose`, `usb_bus` (default `xhci.0`), `vm_tool`, `autostart`,
`autostart_delay`, `inhibit_sleep` (default true), `follow_port` (default
true), `follow_seconds` (default 60), `fix_home_modes`.

**Behaviour you can rely on.**

- An assignment ends only with `winplug remove` or a click. Not with an
  unplug, a Windows restart, a VM stop or a reboot.
- Sleep, idle sleep and lid-close suspend are blocked while a device is
  `attached` or `attaching`, and for 30 s after (60 s after a device left by
  itself).
- A closed Windows window does not stop Windows while a device is in it.
- Hubs are hidden. Two devices with the same id are one entry.

**How to check that a device really is in Windows**, without trusting
Winplug:

- Linux: every interface of the device in `/sys/bus/usb/devices/<port>/` has
  the driver `usbfs`. That means a user-space program (QEMU) holds it.
- Windows: `Get-CimInstance Win32_PnPEntity` lists `USB\VID_vvvv&PID_pppp`
  with `ConfigManagerErrorCode` 0.

**How to run the real-device test** (`tools/proof/`):

1. Windows runs, the device is plugged in and on Linux, `winplug doctor` is
   clean.
2. Once per Windows install, the person starts the watcher in Windows:
   `Win+R`, then `\\host.lan\Data\winplug-proof\start-watch.cmd`. (The folder
   is filled by the first start of `prove.sh`.) After that the watcher starts
   at each Windows login. Remove that again with
   `echo remove-autostart > ~/Windows/winplug-proof/command.txt`.
3. With a person at the machine: `tools/proof/prove.sh <id> <name>`. It asks
   for each hand step (click, unplug, replug). With no person:
   `tools/proof/auto.sh <id> <name>` runs the steps that need no hand, and
   `AUTO_REPLUGS=3 tools/proof/auto.sh <id> <name>` waits for a person to
   pull and replug the plug three times.
4. The result is `~/winplug-proof/<date>_<time>_<name>/report.md`. A run that
   stopped early says so and is no proof. `PROVE_MANUAL=1` tests another
   passthrough method with the same witnesses.

**How to report a device for the community list.**

1. Show `report.md` to your person. It holds no USB serial numbers; the raw
   logs beside it do, so do not publish those.
2. Add what the report cannot know: the service program and its version, and
   what the person did with it (read-out, coding, firmware update).
3. Only after your person says yes, file it. Either
   `gh issue create --repo mechanicsunlocked/winplug --title "Device report: <name> (<id>)" --body-file <file>`,
   or a pull request that adds one row to `DEVICES.md`.
4. No customer data: no frame numbers, no VINs, no names, no screenshots of a
   customer's vehicle.

**Rules for agents that work on a machine with Winplug.**

- Do not take a device back, stop Windows or restart the helper while a
  service program may be writing to a vehicle or a part. Ask your person.
- Do not edit a file in the installed plugin folder
  (`~/.config/omarchy/plugins/io.github.mechanicsunlocked.winplug/`): Omarchy
  reloads the plugin on each change there. Work in a clone.
- A root step (`system/install.sh`) is for your person to run.

## License

MIT.

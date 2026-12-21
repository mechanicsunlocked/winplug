<p align="center"><img src="logo.svg" width="96" alt="Winplug"></p>

# Winplug

**USB devices into the Omarchy Windows VM, from the bar. Hot-plug safe.**

Plug in the dongle, the car interface, the bike tool. Open the USB-on-Windows
icon in the top bar, click the device, and it is in Windows. Click again and it
is back on Linux. It stays assigned across replugs and across Windows restarts
until you take it back, and it goes through QEMU's own USB passthrough, so the
device talks to Windows the way it would on real hardware: no RDP redirection,
no USB/IP, no extra software in the guest.

It also takes over starting Windows: no password prompts, the session opens
once Windows actually answers, and Windows can start at boot if you want it
always ready.

Built for Omarchy 4's Windows VM (`omarchy windows vm`, which is
[dockur/windows](https://github.com/dockur/windows) under the hood).

---

## Install

```bash
omarchy plugin add https://github.com/mechanicsunlocked/winplug.git --enable --yes
~/.config/omarchy/plugins/io.github.mechanicsunlocked.winplug/install.sh
sudo ~/.config/omarchy/plugins/io.github.mechanicsunlocked.winplug/system/install.sh
```

The first two lines put the widget in the bar and point the "Windows" app
entry at `winplug launch`, no root. The third installs `winplugd`, a small
root service, and the `winplug` command. Root is needed because the VM's QEMU
lives inside a root-owned container and Omarchy keeps you out of the docker
group on purpose; the service is the narrow bridge across that. It accepts a
handful of commands (list, send, take back, check compose, start Windows,
stop Windows, set autostart) from exactly one user, and nothing else.

Add `--autostart` to the third line to have Windows start at boot.

If Windows is running when you install, **stop it and start it once**. The
service adds USB access to the VM's compose file, and that only takes effect
at the next start. From then on nothing ever needs a restart.

Check the whole chain with:

```bash
winplug doctor
```

To upgrade, pull the new version and run the two installers again:

```bash
omarchy plugin update io.github.mechanicsunlocked.winplug
~/.config/omarchy/plugins/io.github.mechanicsunlocked.winplug/install.sh
sudo ~/.config/omarchy/plugins/io.github.mechanicsunlocked.winplug/system/install.sh
```

The helper restarts in the last step; the bar reconnects by itself, and a
running Windows and the devices in it are not touched. (If Windows is being
started or shut down at that moment, the installer waits for that first.)

### Removing it

```bash
~/.config/omarchy/plugins/io.github.mechanicsunlocked.winplug/uninstall.sh
sudo ~/.config/omarchy/plugins/io.github.mechanicsunlocked.winplug/system/uninstall.sh
omarchy plugin remove io.github.mechanicsunlocked.winplug
```

The root uninstall also takes the two USB lines back out of the compose file,
so the Windows VM is exactly what Omarchy wrote, and the user uninstall gives
the "Windows" app entry back to Omarchy's launcher.

---

## How to use it

Click the icon. At the top, Windows itself: a power switch (start it, or shut
it down after a "Shut down Windows?" question), an *Open* button (opens the
session, starting Windows first if it is off), and a *Start Windows at boot*
toggle. Below, two lists: **In Windows** and **On this machine**.

| Do this | Get this |
|---|---|
| click a device on this machine | it goes to Windows |
| click a device in Windows | it comes back to Linux |
| right-click a device in Windows | same as click: take it back |
| `j` / `k`, `Enter` | keyboard: move, toggle |
| `x` | take the highlighted device back |
| `s` | open the session (starting Windows first if it is off) |
| `p` | power: start Windows, or shut it down (asks first) |
| `a` | start Windows at boot: on / off |
| `r` | ask the helper for a fresh state |

A device that is in use in Windows asks before it comes back: *Take it back
from Windows?* opens on *Cancel*, like the shutdown question. Pulling the bike
interface out of the VM halfway through a firmware update is the one click
you do not want to make by accident.

The switch and the toggle go through the helper, so none of it asks for a
password. Shutting down is Omarchy's own `docker compose down`: Windows gets
an ACPI power-off and up to two minutes to finish. The question opens on
*Cancel*; Enter alone never shuts Windows down.

The row tells you where things stand: *In Windows*, *Sending…*, *Goes to
Windows when it starts*, *Not plugged in · still assigned*, or *Blocked ·
restart Windows once* (the VM was started with the old compose).

The icon in the bar lights up while any device is in Windows: its USB pane
turns solid, or on a small bar (scale 1) the whole icon fills in. Hover for
the count.

From a terminal:

```
winplug list              # what is plugged in and where it is
winplug add 1a86:7523     # or a list number, or part of the name
winplug remove ch341
winplug status
winplug doctor
winplug watch             # print every change as it happens

winplug launch            # start Windows if needed, open the session
winplug vm start|stop     # without opening a session
winplug autostart on|off  # start Windows at boot
```

Devices that are part of the machine (the Bluetooth radio, the camera, a
server's management keyboard and mouse) are listed too, marked as such. Passing the Bluetooth radio through is one way to
get Bluetooth devices into Windows; that will be a proper feature later.

---

## Starting Windows

"Windows" in the app launcher, the button in the panel and `winplug launch`
all do the same thing: start Windows if it is off, wait until it answers on
RDP, open the session. Close the session and Windows shuts down, unless
autostart is on, you passed `--keep-alive`, or a USB device is in Windows.
In that last case Windows keeps running and a notification says which device
holds it: a window closed by accident must not end a firmware flash. Take the
device back, or use the power switch, when you do want Windows off.

Only one session at a time. Windows (a client edition) allows one interactive
session per account, so a second RDP connection as the same user is refused
with "someone is already signed in". Open Windows again while it is already
open — click the icon, or run `winplug launch` — and it just brings the
existing window to the front instead of starting a rival connection.

Two things about Omarchy's own launcher made this worth doing:

**It asks for your password twice per session.** Omarchy elevates through
`pkexec` for every VM action, and the stock polkit policy does not remember
the answer, so a launch prompts once to start Windows and again to stop it.
Winplug's helper is root already; it runs Omarchy's own privileged entry
point (`omarchy-windows-vm __priv up` and `down`) on your behalf, with all of
Omarchy's mount and compose checks intact, and the prompt is gone. Omarchy's
official alternative is "sudoless Docker", which puts you in the docker group
(root-equivalent for anything running as you). Winplug's socket lets your
processes start and stop the VM, and nothing more.

**It connects before Windows is up.** Omarchy waits for the container to log
"Windows started successfully", which dockur prints when the *firmware* hands
over to the Windows boot manager, a good minute before Windows listens on
RDP. The connection fails, Omarchy treats a closed session as "stop the VM",
and you get a second password prompt for a shutdown you never asked for.
`winplug launch` waits for a real RDP answer (an X.224 handshake, because
Docker's port proxy accepts the TCP connection long before Windows does).

If Windows ends the session itself (a reboot for updates, say), the launcher
waits for it to come back and reopens the session. It does not do that when
another RDP client took the session over or Windows refused the connection;
reopening would only take the session back. In those cases, when the session
was never made, or when Windows keeps ending sessions the moment they open,
Windows is left running and you are told why; it is never stopped behind
your back or under somebody else. Started from the app entry or the bar,
anything that goes wrong arrives as a notification.

If you click the icon while Windows is still coming up from autostart, the
launch simply joins that start and opens the session when Windows answers.

**Autostart.** `winplug autostart on` starts Windows at boot, in the
background, and keeps it running when you close a session, so opening it is
instant and a firmware flash is never one accidental window close away from a
VM shutdown. Stop it from inside Windows or with `winplug vm stop`. Mind the
RAM: the VM takes what Omarchy configured for it the moment it starts.

---

## What it does about hot-plugging

The earlier approach (a `-device usb-host` line in `ARGUMENTS`, plus
`devices: /dev/bus/usb` in the compose) had one failure that mattered: unplug
the device while Windows is running, plug it back in, and it never returned to
the VM until Windows was restarted.

Two things cause that, and Winplug fixes both.

**The container could not see the replugged device.** Docker's `devices:`
copies the device nodes that exist when the container starts. A replugged USB
device gets a new address, so a new node, and that node is not in the
container. Winplug bind-mounts `/dev/bus/usb` itself (the directory, so new
nodes appear) and adds a device-cgroup rule for USB character devices
(`c 189:* rmw`). Those are the only two lines it adds to Omarchy's compose file,
and it re-adds them if `omarchy windows vm install` rewrites the file.

**QEMU never saw the replugged device.** Matched by vendor and product id, a
`usb-host` device is looked up in libusb's device list, and inside the
container that list is filled once, when QEMU first touches USB. libusb hears
about later devices from udev, and no udev event reaches the container. So
QEMU kept an empty device for the one that had been unplugged, went on
listing it, and never opened the new one. Winplug hands QEMU the device node
itself (`usb-host,hostdevice=/dev/bus/usb/003/009`), which needs no device
list, watches udev on the host, and when an assigned device comes back at a
new address it replaces QEMU's empty device with the one that is plugged in
now. It only ever does that on evidence that QEMU's device is the old one;
a device that is in Windows is never taken out on a guess.

Devices are attached and detached live through QEMU's monitor
(`device_add` / `device_del` on the `xhci` controller dockur creates), reached
through the container's own mount namespace. No compose change, no container
restart, no `docker exec`.

## Latency

This is QEMU's native `usb-host` passthrough on the xHCI controller: the same
mechanism virt-manager uses when you add a "USB Host Device". The device is
detached from its Linux driver and handed to the guest whole, including bulk and
interrupt transfers with their real timing. It is what people flash ECUs
through. Two honest notes:

- The device is the guest's only while it is *In Windows*. Do not take it back
  mid-flash. Winplug will not do it for you either: assignments survive
  everything except your click.
- Some flashers restart the device into a bootloader that shows up with a
  *different* vendor:product id. When a device leaves a port while it is in
  Windows and a new id turns up on that same port within 20 seconds, Winplug
  sends the new one to Windows straight away and keeps it assigned, so both
  ids follow the device through every flash. Keyboards, mice, USB sticks,
  cameras and the Bluetooth radio never follow. Set `follow_port = false` in
  `/etc/winplug/winplug.conf` to turn it off.
- While a device is in Windows the laptop does not sleep, and closing the lid
  does not suspend it. A suspend cuts USB power, and a flash that loses power
  halfway can leave the part dead. The block ends 30 seconds after the last
  device leaves Windows; `winplug status` says when it is on. Set
  `inhibit_sleep = false` to turn it off.
- USB *mass storage* can be handled either way; for a plain file exchange the
  `~/Windows` shared folder is simpler. And dockur's warning stands: never have
  a USB drive attached while Windows Setup is still running.

## Tested devices

| Device | Status | Notes |
|---|---|---|
| USB 2.0 devices, hot replug | works | Left assigned, unplugged and plugged back in while Windows runs: it comes back in the VM by itself. |
| Ross-Tech VCDS HEX-NET | works | Over USB. |
| Shimano SM-PCE02 (E-TUBE PROJECT) | device works | Windows shows the interface and keeps it through a Windows restart. E-TUBE PROJECT Professional V5 itself does not start in the VM yet (error 0xc0000142 at start). |
| Bosch eBike, USB-C on the main unit (DiagnosticTool 3) | to test | Newer bikes. |
| Bosch eBike, Mini-USB to USB-A adapter (DiagnosticTool 3) | to test | Older bikes. |

Tried one that is not here? Open an issue with the vendor:product id from
`winplug list` and what happened.

## What it is not

- Not for hubs. Hubs are hidden; plug the device in and send the device.
- Two identical devices (same vendor and product id) show as one entry and
  QEMU takes the first it finds. Serial-number matching is on the list.
- Not Bluetooth yet. See above for the radio-passthrough workaround.

---

## Files

```
Panel.qml              the bar widget and popup (Quickshell, Omarchy's UI kit)
HelperLink.qml         the widget's connection to winplugd; redials with a fresh socket
                       whenever the helper goes away (upgrade, crash, not installed yet)
manifest.json          Omarchy plugin manifest
install.sh             user half: enable the widget, point the Windows app entry at winplug
system/winplugd.py     root service: udev watch, QEMU monitor, compose patch, VM start/stop
system/winplug         CLI and launcher
system/install.sh      root half: service, config, CLI (--autostart)
system/uninstall.sh    root half removal, restores the compose
tools/                 tests: unit tests, an end-to-end run against a fake QEMU monitor
                       and a fake omarchy-windows-vm, and a reconnect test for the widget
```

`winplugd` keeps its assignments in `/var/lib/winplug/state.json` and listens
on `/run/winplug/winplug.sock`, owned by the user named in
`/etc/winplug/winplug.conf`. The protocol is newline-delimited JSON; `winplug
list --json` shows the whole state message.

### A side effect you will like

Omarchy's launcher up to 4.0.4 requires `~/Windows` to be mode `0700`
exactly, but dockur sets an empty shared folder to `2777`, and `chmod 0700`
leaves the setgid bit in place. The result is that the *second* launch fails
with no message. `winplugd` clears the bit whenever it sees it, so
`omarchy windows vm launch` keeps working. Omarchy 4.0.5 clears the bit
itself, so there this is a no-op; set `fix_home_modes = false` in the config
to turn it off.

The helper does this as root inside your home, so it never acts on a path
name: it opens each folder once, refusing symlinks, checks that the open
folder is a directory you own, and changes the mode through that open handle.
Swapping the folder for a symlink can only make it skip the folder. That is
also the rule for the root uninstaller, which restores the "Windows" app entry
as you, not as root.

## Tests

```bash
python3 tools/test_winplugd.py    # compose patching, sysfs and monitor parsing (incl. a captured QEMU echo), launcher checks, RDP probe
tools/test-daemon.sh              # the daemon against a fake QEMU monitor and a fake launcher, as a normal user
tools/test-reconnect.sh           # the widget's link to the helper across a helper stop, crash, restart, and the re-dial trick that once wedged the bar (needs a Wayland session)
```

The fake monitor echoes like the real one: QEMU's monitor is a readline that
redraws the line after every byte it receives, escape sequences and all, so
a parser that expects a clean echo takes a successful `device_add` for an
error. `tools/fixtures/` holds a reply captured from a real VM for the unit
test.

## License

MIT.

#!/usr/bin/env python3
"""winplugd -- USB passthrough helper for the Omarchy Windows VM.

Runs as root (systemd), owns three jobs:

  1. Keep a list of "assigned" USB devices (by vendor:product id) and make
     sure every assigned device that is plugged into the laptop is attached to
     the Windows VM's QEMU, whenever that VM is running.  Attach and detach go
     through QEMU's human monitor (HMP) inside the dockur container, reached
     via /proc/<container pid>/root, so nothing needs a VM restart and nothing
     needs the docker group.

  2. Watch udev.  A dongle that is unplugged and plugged back in gets a new
     device node, and QEMU never opens that one by itself: the daemon hands
     QEMU the node (usb-host,hostdevice=...) and swaps it for the new one
     after a replug.  See qemu_add for why vendor:product matching cannot do
     this inside the container.

  3. Make the container *able* to see hot-plugged devices at all: Omarchy's
     compose only lists /dev/kvm and /dev/net/tun.  Docker's `devices:`
     snapshot the nodes at container start, so a replugged device is
     invisible.  The daemon adds a bind mount of /dev/bus/usb plus a device
     cgroup rule for USB character devices (major 189) to the compose file.
     That takes effect the next time the VM is started; until then the panel
     says so.

  4. Start and stop the VM on request (and at boot, if asked to), without a
     password prompt.  Omarchy's launcher elevates through pkexec for every
     action, which prompts once to start and again to stop.  This daemon is
     already root, so it runs Omarchy's own privileged entry point
     (`omarchy-windows-vm __priv up|down`) on behalf of the configured user,
     with all of Omarchy's mount and compose checks intact.  The user-owned
     socket is the authorization boundary, the same one the USB commands use.

Clients (the bar plugin, the `winplug` CLI) talk newline-delimited JSON over a
unix socket that is owned by the configured user.  Every client receives the
full state on connect and again whenever anything changes.

Nothing here is specific to the Framework 12; the only Omarchy-specific parts
are the container name and the compose path, both in the config file.
"""

import configparser
import errno
import json
import logging
import os
import pwd
import re
import select
import selectors
import signal
import socket
import stat
import subprocess
import sys
import threading
import time

log = logging.getLogger("winplugd")

CONF_PATH = os.environ.get("WINPLUG_CONF", "/etc/winplug/winplug.conf")
PROTOCOL_VERSION = 1
QEMU_ID_PREFIX = "winplug-"
USB_MAJOR = 189
USB_DEV_DIR = "/dev/bus/usb"
TICK_SECONDS = 2.0
DOCKER_POLL_SECONDS = 3.0
# How long a plugged-in, assigned device may sit unattached, with its id
# still taken in QEMU, before the usb-host device is torn down and recreated.
REATTACH_AFTER_SECONDS = 7.0
# A device that is still not attached this long after the container clearly
# has the device nodes points at the cgroup rule, i.e. the VM was started with
# the old compose.
NO_ACCESS_AFTER_SECONDS = 12.0
# With every assigned device attached and no udev event, QEMU is asked this
# often whether that is still so.  With nothing assigned at all the monitor is
# left alone apart from a slow audit for leftovers of ours (a detach that
# failed while the VM was unreachable, a daemon restart).  dockur's own boot
# and shutdown handling use the same monitor, so the less it is shared, the
# better.
ATTACHED_POLL_SECONDS = 5.0
# After QEMU refused a device_add outright (not the "Duplicate" case, which
# has its own clock above), wait this long before asking again.
ADD_RETRY_SECONDS = 10.0
IDLE_AUDIT_SECONDS = float(os.environ.get("WINPLUG_AUDIT_SECONDS", "60"))
# How long the VM start / stop actions may run.  Start includes Omarchy's own
# mount preparation and `docker compose up`; stop waits for the guest to power
# down (Omarchy gives it two minutes).
VM_JOB_TIMEOUT = {"up": 300, "down": 200}
# Autostart means "at boot".  A daemon that comes up later than this after
# the boot (an upgrade, a crash restart, a service enabled by hand) is not
# booting, and does not start Windows on its own.
AUTOSTART_BOOT_WINDOW = 15 * 60
# A device that leaves a USB port while it is in Windows, and a device with
# another vendor:product id that turns up on that same port this soon after,
# are taken to be one device restarting: a flasher that reboots its target, or
# the interface itself, into a bootloader.  The newcomer goes to Windows at
# once, because the tool in there is waiting for it.  The default, and the
# `follow_seconds` setting: a Bosch eBike display took 16 s to come back as
# its update-mode id in the first real flash through Winplug, too near the
# 20 s this was before.
FOLLOW_SECONDS = 60.0
# While a device is in Windows, the laptop may not sleep (and closing the lid
# does not suspend it): sleep cuts USB power, and a firmware flash that loses
# power half way can leave the part dead.  The block outlasts the device by
# this long, so the moment a device restarts does not open a gap.  A device
# that left its port by itself is waited for as long as the port is followed
# (follow_seconds), if that is longer.
INHIBIT_GRACE_SECONDS = 30.0
INHIBIT_WHAT = "sleep:idle:handle-lid-switch"

# Bounds on what the daemon will hold or do for anyone else.  None of them is
# near what the bar and the CLI need; they exist so that neither a client on
# the socket, nor a monitor or a tool that will not stop talking, can make a
# root process grow or spin without end.
#
# One monitor exchange (connect, banner, command, reply): the whole of it is
# held to hmp()'s timeout, and to this many bytes.  QEMU's readline echo of a
# device_add is some 14 KB; `info usb` is a few lines.
HMP_MAX_BYTES = 1 << 20
# Clients: how many at once, how much unparsed input each and all of them
# together may have buffered, and how many requests one read may carry.
MAX_CLIENTS = 32
CLIENT_MAX_BUFFER = 1 << 20
TOTAL_MAX_BUFFER = 4 << 20
MAX_REQUESTS_PER_READ = 16
# A request id comes back in the reply, and is kept while a VM job runs.
MAX_ID_CHARS = 64
MAX_ID_INT = 1 << 53
# Callers waiting for one running VM job, in all and per connection.
MAX_JOB_WAITERS = 32
MAX_JOB_WAITERS_PER_CLIENT = 4
# Of a VM job's stdout and stderr, only this much of each tail is kept; the
# reply quotes the last six lines.
JOB_OUTPUT_KEEP = 8192


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

class Config:
    def __init__(self, path):
        cp = configparser.ConfigParser()
        cp.read_dict({"winplug": {
            "user": "",
            "socket": "/run/winplug/winplug.sock",
            "state": "/var/lib/winplug/state.json",
            "container": "omarchy-windows",
            "compose": "/var/lib/omarchy/windows/docker-compose.yml",
            "docker": "/usr/bin/docker",
            "usb_bus": "xhci.0",
            "fix_home_modes": "true",
            "vm_tool": "/usr/bin/omarchy-windows-vm",
            "autostart": "false",
            "autostart_delay": "15",
            "inhibit_sleep": "true",
            "follow_port": "true",
            "follow_seconds": "%g" % FOLLOW_SECONDS,
        }})
        if os.path.exists(path):
            cp.read(path)
        s = cp["winplug"]
        env = os.environ.get
        self.path = path
        self.user = env("WINPLUG_USER", s["user"])
        self.socket = env("WINPLUG_SOCKET", s["socket"])
        self.state = env("WINPLUG_STATE", s["state"])
        self.container = env("WINPLUG_CONTAINER", s["container"])
        self.compose = env("WINPLUG_COMPOSE", s["compose"])
        self.docker = env("WINPLUG_DOCKER", s["docker"])
        self.usb_bus = env("WINPLUG_USB_BUS", s["usb_bus"])
        self.fix_home_modes = s.getboolean("fix_home_modes") and not env("WINPLUG_NO_HOME_FIX")
        self.vm_tool = env("WINPLUG_VM_TOOL", s["vm_tool"])
        self.autostart = s.getboolean("autostart") or bool(env("WINPLUG_AUTOSTART"))
        self.autostart_delay = float(env("WINPLUG_AUTOSTART_DELAY", s["autostart_delay"]))
        self.inhibit_sleep = s.getboolean("inhibit_sleep") and not env("WINPLUG_NO_INHIBIT")
        self.follow_port = s.getboolean("follow_port")
        try:
            self.follow_seconds = min(max(float(s["follow_seconds"]), 1.0), 600.0)
        except ValueError:
            self.follow_seconds = FOLLOW_SECONDS
        # Test hooks.  None of these are read from the config file on purpose.
        self.sysfs = env("WINPLUG_SYSFS", "/sys/bus/usb/devices")
        self.monitor_override = env("WINPLUG_MONITOR")        # absolute HMP socket path
        self.container_pid_override = env("WINPLUG_CONTAINER_PID")
        self.no_udev = bool(env("WINPLUG_NO_UDEV"))
        self.vm_runner = env("WINPLUG_VM_RUNNER", "systemd-run")   # "direct" in tests
        self.trust_vm_tool = bool(env("WINPLUG_TRUST_VM_TOOL"))    # tests: user-owned fake tool
        # The program that holds the sleep block; tests put a fake in its place.
        self.inhibit_cmd = env("WINPLUG_INHIBIT_CMD", "systemd-inhibit")
        self.uid = None
        self.gid = None
        self.home = None
        if self.user:
            try:
                pw = pwd.getpwnam(self.user)
                self.uid, self.gid, self.home = pw.pw_uid, pw.pw_gid, pw.pw_dir
            except KeyError:
                log.error("configured user %r does not exist", self.user)


# --------------------------------------------------------------------------
# Host USB enumeration (sysfs, no lsusb needed)
# --------------------------------------------------------------------------

def _read(path, default=""):
    try:
        with open(path, "r", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return default


def device_key(vid, pid):
    return "%s:%s" % (vid, pid)


def boot_age():
    """Seconds since boot, suspend included; 0 when unknown."""
    override = os.environ.get("WINPLUG_BOOT_AGE")     # tests: pretend the boot was this long ago
    if override:
        try:
            return float(override)
        except ValueError:
            pass
    try:
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return 0.0


def qemu_id(key):
    return QEMU_ID_PREFIX + key.replace(":", "-")


def enumerate_usb(sysfs):
    """Every USB device on the host that is not a hub, keyed by vid:pid.

    Two identical devices (same vendor and product) collapse into one entry
    with count > 1: QEMU matches usb-host devices by vendor:product too, so
    the panel would not be able to tell them apart either."""
    devices = {}
    try:
        names = sorted(os.listdir(sysfs))
    except OSError:
        return devices
    for name in names:
        # Devices look like "3-7" or "3-7.2"; interfaces like "3-7:1.0";
        # root hubs like "usb3".
        if not re.fullmatch(r"\d+-[\d.]+", name):
            continue
        try:
            entry = _usb_entry(sysfs, name)
        except OSError:
            continue                # unplugged while we were looking
        if entry is None:
            continue
        key = entry["key"]
        if key in devices:
            devices[key]["count"] += 1
            devices[key]["nodes"].append(entry["node"])
        else:
            devices[key] = entry
    return devices


def _usb_entry(sysfs, name):
    """One device's sysfs attributes; None for a hub, an incomplete entry,
    or a device that is disappearing as we read it (this is a hot-plug
    daemon: a directory listed a moment ago may be gone by now).  May also
    raise OSError for the same reason; the caller skips the device."""
    d = os.path.join(sysfs, name)
    vid = _read(d + "/idVendor").lower()
    pid = _read(d + "/idProduct").lower()
    if not re.fullmatch(r"[0-9a-f]{4}", vid) or not re.fullmatch(r"[0-9a-f]{4}", pid):
        return None
    dev_class = _read(d + "/bDeviceClass")
    if dev_class == "09":       # hub
        return None
    drivers = set()
    for entry in os.listdir(d) if os.path.isdir(d) else []:
        if re.fullmatch(re.escape(name) + r":\d+\.\d+", entry):
            drv = os.path.join(d, entry, "driver")
            try:
                if os.path.islink(drv):
                    drivers.add(os.path.basename(os.readlink(drv)))
            except OSError:
                pass                    # the interface went away under us
    manufacturer = _read(d + "/manufacturer")
    product = _read(d + "/product")
    serial = _read(d + "/serial")
    try:
        busnum = int(_read(d + "/busnum"))
        devnum = int(_read(d + "/devnum"))
    except ValueError:
        # Every real device has both.  Missing means it is going away right
        # now: not a device the VM could never see (bus 0), which would show
        # for a tick as "restart Windows".
        return None
    entry = {
        "key": device_key(vid, pid),
        "vid": vid,
        "pid": pid,
        "manufacturer": manufacturer,
        "product": product,
        "serial": serial,
        "speed": _read(d + "/speed"),
        "removable": _read(d + "/removable"),
        "bus": busnum,
        "dev": devnum,
        "node": "%s/%03d/%03d" % (USB_DEV_DIR, busnum, devnum),
        "port": name.split("-", 1)[1],
        "sysname": name,
        "class": dev_class,
        "drivers": sorted(drivers),
        "count": 1,
    }
    entry["nodes"] = [entry["node"]]
    entry["name"] = display_name(entry)
    entry["tags"] = tags_for(entry)
    return entry


def display_name(d):
    prod = d["product"].strip()
    man = d["manufacturer"].strip()
    if prod and man and not prod.lower().startswith(man.lower()):
        return "%s %s" % (man, prod)
    return prod or man or "USB device %s" % d["key"]


# Devices that are part of the machine rather than something plugged into it.
# They are still listed -- passing the Bluetooth radio through is how a later
# version does Bluetooth -- but the panel marks them so they are not sent over
# by accident.
def tags_for(d):
    tags = []
    drivers = set(d["drivers"])
    if d.get("removable") == "fixed":
        # The firmware says this port has no connector: a device on the
        # board (a server's management controller shows up as a keyboard, a
        # mouse and a network card this way).
        tags.append("built in")
    if "btusb" in drivers:
        tags.append("bluetooth radio")
    if "uvcvideo" in drivers:
        tags.append("camera")
    if "usbhid" in drivers:
        tags.append("input")
    if "usb-storage" in drivers or "uas" in drivers:
        tags.append("storage")
    if drivers & {"cdc_acm", "ftdi_sio", "ch341", "cp210x", "pl2303", "usbserial"}:
        tags.append("serial")
    if d["speed"] in ("5000", "10000", "20000"):
        tags.append("USB 3")
    return tags


def interface_classes(sysfs, sysname):
    """(class, subclass, protocol) of each of the device's interfaces, as the
    hex strings sysfs shows."""
    out = []
    d = os.path.join(sysfs, sysname)
    try:
        names = os.listdir(d)
    except OSError:
        return out
    for entry in names:
        if re.fullmatch(re.escape(sysname) + r":\d+\.\d+", entry):
            i = os.path.join(d, entry)
            out.append((_read(i + "/bInterfaceClass"), _read(i + "/bInterfaceSubClass"),
                        _read(i + "/bInterfaceProtocol")))
    return out


def may_follow(sysfs, dev):
    """Whether a device that turned up on a port a device in Windows just left
    may be sent after it without a click.  Not a keyboard or mouse (a HID
    boot interface), not storage, not a camera or a Bluetooth radio: plugging
    one of those into the port right after the bike interface must leave it on
    Linux.  A HID device that is not a keyboard or mouse can follow: plenty of
    bootloaders are HID."""
    if set(dev["tags"]) & {"storage", "camera", "bluetooth radio"}:
        return False
    for cls, sub, proto in interface_classes(sysfs, dev["sysname"]):
        if cls == "08":
            return False                    # mass storage, whatever its driver
        if cls == "03" and sub == "01" and proto in ("01", "02"):
            return False                    # boot keyboard / boot mouse
    return True


# --------------------------------------------------------------------------
# QEMU human monitor client
# --------------------------------------------------------------------------

class HmpError(Exception):
    pass


PROMPT = b"(qemu) "
# CSI sequences: ESC [ parameters intermediates final.
ANSI_ESCAPE = re.compile(rb"\x1b\[[0-9;?]*[ -/]*[@-~]")


def hmp(path, command, timeout=5.0):
    """Run one HMP command over the monitor socket and return its output.

    One short-lived connection per command.  The container's own shutdown
    handler uses the same socket, and QEMU serves one client at a time, so a
    connection that is held open would block the VM from powering down.

    `timeout` covers the whole exchange, not each read: a monitor that keeps
    sending is cut off at the deadline like one that sends nothing, and at
    HMP_MAX_BYTES whichever comes first."""
    if "\n" in command or "\r" in command:
        raise HmpError("command must be a single line")
    deadline = time.monotonic() + timeout
    budget = [HMP_MAX_BYTES]
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(_time_left(deadline))
        s.connect(path)
        _read_until(s, PROMPT, deadline, budget)     # banner + first prompt
        s.settimeout(_time_left(deadline))
        s.sendall(command.encode() + b"\n")
        out = _read_until(s, PROMPT, deadline, budget)
    except (OSError, socket.timeout) as e:
        raise HmpError(str(e) or "monitor did not answer in time")
    finally:
        try:
            s.close()
        except OSError:
            pass
    return hmp_output(out, command)


def hmp_output(raw, command):
    """What the command printed, out of everything the monitor sent back.

    QEMU's monitor is a readline: it echoes every byte it receives with a
    terminal-style redraw -- cursor-left for each character shown so far, the
    whole line again, erase-to-end-of-line -- so the reply to a 90-byte
    device_add opens with some 14 KB of escape sequences before the first
    newline.  With the escapes stripped, that echo is every prefix of the
    command run together, ending in the command itself.  Drop it by its tail
    (a monitor that echoes plainly, or not at all, is handled the same way),
    and what is left up to the prompt is the command's own output."""
    if raw.endswith(PROMPT):
        raw = raw[: -len(PROMPT)]
    text = ANSI_ESCAPE.sub(b"", raw).decode(errors="replace").replace("\r", "")
    lines = text.split("\n")
    cmd = command.strip()
    if lines and cmd and lines[0].strip().endswith(cmd):
        lines = lines[1:]
    return "\n".join(l for l in lines if l.strip() != "").strip()


def _time_left(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise HmpError("monitor did not answer in time")
    return left


def _read_until(s, marker, deadline, budget):
    """Read up to `marker`.  `budget` is a one-element list, the bytes the
    whole exchange may still take; it is shared by the reads of one hmp()."""
    buf = b""
    while not buf.endswith(marker):
        s.settimeout(_time_left(deadline))
        chunk = s.recv(4096)
        if not chunk:
            raise HmpError("monitor closed the connection")
        budget[0] -= len(chunk)
        if budget[0] < 0:
            raise HmpError("monitor sent more than %d bytes" % HMP_MAX_BYTES)
        buf += chunk
    return buf


def run_bounded(argv, timeout, keep=JOB_OUTPUT_KEEP):
    """Run argv to its end and return (returncode, stdout tail, stderr tail).

    Like subprocess.run(capture_output=True), except that the output is read
    as it comes and only the last `keep` bytes of each stream are held, so a
    tool that prints without end costs time (until `timeout`, then it is
    killed and subprocess.TimeoutExpired raised) but not memory."""
    deadline = time.monotonic() + timeout
    p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    tails = {p.stdout: b"", p.stderr: b""}
    sel = selectors.DefaultSelector()
    try:
        for f in tails:
            sel.register(f, selectors.EVENT_READ)
        while sel.get_map():
            left = deadline - time.monotonic()
            if left <= 0:
                raise subprocess.TimeoutExpired(argv, timeout)
            for key, _ in sel.select(left):
                chunk = os.read(key.fd, 65536)
                if chunk:
                    tails[key.fileobj] = (tails[key.fileobj] + chunk)[-keep:]
                else:
                    sel.unregister(key.fileobj)
        p.wait(timeout=max(0.1, deadline - time.monotonic()))
    except BaseException:
        p.kill()
        p.wait()
        raise
    finally:
        sel.close()
        p.stdout.close()
        p.stderr.close()
    return (p.returncode, tails[p.stdout].decode(errors="replace"), tails[p.stderr].decode(errors="replace"))


def parse_info_usb(text):
    """IDs of the USB devices QEMU has.  Being listed does not mean the guest
    has the device: a usb-host device whose host device is gone, or was never
    opened, keeps its port and stays on the list as an empty shell."""
    return set(re.findall(r"ID:\s*(\S+)", text))


def parse_qdev_node(text):
    """The reply to `qom-get <usb-host device> hostdevice`: the node the
    device was added with, "" for one added by vendor:product, None when the
    reply is not an answer to that question."""
    m = re.fullmatch(r'"(%s/\d{3}/\d{3})?"' % re.escape(USB_DEV_DIR), text.strip())
    return (m.group(1) or "") if m else None


def classify_docker_failure(stderr):
    """Map a failed `docker inspect` to (status, error).  'no such object' is a
    stopped/removed container -> off, not an error; Docker changed the casing
    across versions (29 lower-cases it), so match case-insensitively."""
    low = stderr.lower()
    if "no such object" in low or "no such container" in low:
        return "absent", ""
    if "cannot connect" in low or "permission denied" in low or "is the docker daemon running" in low:
        return "unknown", "docker daemon not running"
    return "unknown", stderr.strip()[:200]


# --------------------------------------------------------------------------
# Container / VM tracking
# --------------------------------------------------------------------------

MONITOR_CANDIDATES = ("dev/shm/monitor.sock", "run/shm/monitor.sock")


def container_path(pid, rel):
    """Resolve `rel` inside the container's root, following symlinks *within*
    that root.  A plain /proc/<pid>/root/<rel> would send an absolute symlink
    (dockur links /run/shm -> /dev/shm) back out to the host."""
    root = "/proc/%d/root" % pid
    parts = [p for p in rel.split("/") if p]
    cur = root
    hops = 0
    while parts:
        part = parts.pop(0)
        cand = cur + "/" + part
        try:
            target = os.readlink(cand)
        except OSError:
            cur = cand
            continue
        hops += 1
        if hops > 16:
            return None
        if target.startswith("/"):
            cur = root
            parts = [p for p in target.split("/") if p] + parts
        else:
            parts = [p for p in target.split("/") if p] + parts
    return cur


class Vm:
    def __init__(self, cfg):
        self.cfg = cfg
        self.pid = 0
        self.status = "unknown"        # docker's State.Status, or "absent"
        self.installed = os.path.exists(cfg.compose)
        self.monitor = None
        self.usb_dir = None            # container's /dev/bus/usb, if bound
        self._last_docker = 0.0
        self.error = ""

    @property
    def running(self):
        return self.status == "running" and self.pid > 0

    def refresh(self, now):
        self.installed = os.path.exists(self.cfg.compose) or bool(self.cfg.monitor_override)
        if self.cfg.container_pid_override:
            self.pid = int(self.cfg.container_pid_override)
            self.status = "running" if os.path.exists("/proc/%d" % self.pid) else "exited"
        else:
            if self.pid > 0 and os.path.exists("/proc/%d" % self.pid) and now - self._last_docker < 30:
                pass  # still alive, do not bother docker
            elif now - self._last_docker >= DOCKER_POLL_SECONDS:
                self._last_docker = now
                self._ask_docker()
        if self.running:
            self._locate()
        else:
            self.monitor = None
            self.usb_dir = None

    def _ask_docker(self):
        if not os.path.exists(self.cfg.docker):
            self.status, self.pid, self.error = "absent", 0, "docker not installed"
            return
        try:
            out = subprocess.run(
                [self.cfg.docker, "inspect", "-f", "{{.State.Pid}} {{.State.Status}}", self.cfg.container],
                capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired) as e:
            self.status, self.pid, self.error = "unknown", 0, "docker: %s" % e
            return
        if out.returncode != 0:
            self.status, self.error = classify_docker_failure(out.stderr)
            self.pid = 0
            return
        self.error = ""
        try:
            pid_s, status = out.stdout.split()
            self.pid = int(pid_s)
            self.status = status
        except ValueError:
            self.pid, self.status = 0, "unknown"
        if self.pid <= 0:
            self.status = "exited" if self.status == "running" else self.status

    def _locate(self):
        if self.cfg.monitor_override:
            self.monitor = self.cfg.monitor_override if os.path.exists(self.cfg.monitor_override) else None
        else:
            self.monitor = None
            for rel in MONITOR_CANDIDATES:
                p = container_path(self.pid, rel)
                if p and os.path.exists(p):
                    self.monitor = p
                    break
        usb = container_path(self.pid, "dev/bus/usb")
        self.usb_dir = usb if usb and os.path.isdir(usb) else None

    def sees_device(self, d):
        """Whether the container has this device's node.  With the bind mount
        in place it always does; without it the node is missing."""
        if self.cfg.sysfs != "/sys/bus/usb/devices" or (self.cfg.monitor_override and not self.usb_dir):
            return True   # test mode: fake devices have no nodes to check
        if not self.usb_dir:
            return False
        return os.path.exists("%s/%03d/%03d" % (self.usb_dir, d["bus"], d["dev"]))


def tool_trusted(path):
    """Only run a launcher that root wrote: a regular, root-owned file that
    nobody else can write, in directories with the same property, up to /.
    This is the check Omarchy's own launcher makes before handing a path to
    pkexec; the daemon makes it before running the path as root."""
    try:
        st = os.stat(path)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022 or not st.st_mode & 0o111:
        return False
    probe = os.path.dirname(os.path.realpath(path))
    while True:
        try:
            st = os.stat(probe)
        except OSError:
            return False
        if st.st_uid != 0 or st.st_mode & 0o022:
            return False
        if probe == "/":
            return True
        probe = os.path.dirname(probe)


def clear_setid_dirs(home, uid, names):
    """Set each of `names` under `home` to 0700 when it carries a setuid or
    setgid bit.  Returns the names it changed.

    This runs as root on paths the user controls, so nothing here goes by a
    path name twice.  Each directory is opened once, without following a
    symlink at its last component (O_NOFOLLOW) and only if it is a directory
    (O_DIRECTORY, which also keeps a FIFO from blocking the open); the checks
    are made on that open file and the mode is changed through it (fchmod).
    Swapping a name for a symlink, or for anything else, at any moment can
    only make the open fail or leave the change on the very directory that
    was checked: one owned by `uid`, which only ever loses bits.  The home
    directory is pinned the same way, and the names are opened relative to
    it."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    changed = []
    try:
        home_fd = os.open(home, flags)
    except OSError:
        return changed
    try:
        if os.fstat(home_fd).st_uid != uid:
            return changed
        for name in names:
            try:
                fd = os.open(name, flags, dir_fd=home_fd)
            except OSError:
                continue            # missing, a symlink (ELOOP), or not a directory
            try:
                st = os.fstat(fd)
                if stat.S_ISDIR(st.st_mode) and st.st_uid == uid and st.st_mode & (stat.S_ISGID | stat.S_ISUID):
                    os.fchmod(fd, 0o700)
                    changed.append(name)
            except OSError as e:
                log.warning("could not clear setgid on %s: %s", os.path.join(home, name), e)
            finally:
                os.close(fd)
    finally:
        os.close(home_fd)
    return changed


# --------------------------------------------------------------------------
# Compose file patch
# --------------------------------------------------------------------------

USB_VOLUME = "/dev/bus/usb:/dev/bus/usb"
CGROUP_RULE = 'c %d:* rmw' % USB_MAJOR


def compose_has_usb(text):
    return USB_VOLUME in text and "device_cgroup_rules" in text and ("%d:*" % USB_MAJOR) in text


def patch_compose_text(text):
    """Add the USB bind mount and cgroup rule to Omarchy's compose.  Returns
    the new text, or None if the file does not look like the expected compose
    (in which case leave it alone rather than guess)."""
    if compose_has_usb(text):
        return text
    lines = text.split("\n")
    # Find the service block indentation from the `volumes:` line.
    vol_idx = None
    for i, l in enumerate(lines):
        if re.fullmatch(r"\s+volumes:\s*", l):
            vol_idx = i
            break
    if vol_idx is None:
        return None
    indent = re.match(r"\s*", lines[vol_idx]).group(0)
    item_indent = indent + "  "
    # End of the volumes list.
    j = vol_idx + 1
    while j < len(lines) and (lines[j].startswith(item_indent + "-") or lines[j].strip() == ""):
        if lines[j].strip() == "":
            break
        j += 1
    if USB_VOLUME not in text:
        lines.insert(j, item_indent + "- " + USB_VOLUME)
        j += 1
    if "device_cgroup_rules" not in text:
        lines.insert(j, indent + "device_cgroup_rules:")
        lines.insert(j + 1, item_indent + '- "' + CGROUP_RULE + '"')
    return "\n".join(lines)


def ensure_compose(path):
    """Patch the compose in place, keeping owner and mode.  Returns
    (changed, error)."""
    try:
        st = os.stat(path)
        with open(path) as f:
            text = f.read()
    except OSError as e:
        return False, str(e)
    if compose_has_usb(text):
        return False, ""
    new = patch_compose_text(text)
    if new is None:
        return False, "compose file has no volumes: block; not touching it"
    tmp = path + ".winplug.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(new)
        os.chmod(tmp, stat.S_IMODE(st.st_mode))
        if os.geteuid() == 0:
            os.chown(tmp, st.st_uid, st.st_gid)
        os.replace(tmp, path)
    except OSError as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False, str(e)
    return True, ""


# --------------------------------------------------------------------------
# Persistent assignments
# --------------------------------------------------------------------------

class Store:
    def __init__(self, path):
        self.path = path
        self.assigned = {}     # key -> {"name": str, "added": float}
        # Both mean "the list in memory is not the whole truth", and while
        # either holds the daemon adopts what is in the guest instead of
        # taking it out (Daemon.reconcile).
        self.unusable = False  # the file was there but could not be read
        self.unsaved = False   # the last save failed; retried from the tick
        self.load()

    def load(self):
        self.unusable = False
        try:
            with open(self.path) as f:
                data = json.load(f)
        except FileNotFoundError:
            self.assigned = {}
            return
        except (OSError, ValueError) as e:
            data = e
        assigned = data.get("assigned") if isinstance(data, dict) else None
        if not isinstance(assigned, dict):
            # Unreadable, or not the shape we wrote.  Start with no
            # assignments rather than not at all -- and remember it: whatever
            # is in Windows right now was put there on purpose (maybe
            # mid-flash), so it is adopted, not removed.  The file stays as
            # it is until a good list can be written over it.
            log.warning("state file %s is unusable (%s); adopting what is in Windows", self.path,
                        data if isinstance(data, Exception) else "not the expected shape")
            self.assigned = {}
            self.unusable = True
            return
        self.assigned = {}
        for k, v in assigned.items():
            if not (isinstance(k, str) and re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{4}", k) and isinstance(v, dict)):
                continue
            name = v.get("name")
            name = "".join(ch for ch in name if ch.isprintable()).strip()[:120] if isinstance(name, str) else ""
            added = v.get("added")
            self.assigned[k] = {"name": name or k,
                                "added": float(added) if isinstance(added, (int, float)) else 0.0}

    def save(self):
        """Write the list; False (and `unsaved`) when the disk would not
        take it."""
        d = os.path.dirname(self.path)
        try:
            os.makedirs(d, exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"version": 1, "assigned": self.assigned}, f, indent=2, sort_keys=True)
            os.replace(tmp, self.path)
        except OSError as e:
            log.error("cannot save state to %s: %s", self.path, e)
            self.unsaved = True
            return False
        self.unsaved = False
        self.unusable = False
        return True


# --------------------------------------------------------------------------
# The daemon
# --------------------------------------------------------------------------

class Daemon:
    def __init__(self, cfg):
        self.cfg = cfg
        self.vm = Vm(cfg)
        self.store = Store(cfg.state)
        self.clients = {}            # sock -> {"buf": bytes}
        self.udev = None             # udevadm subprocess
        self.udev_buf = b""
        self.pending_reconcile_at = 0.0
        self.last_state_json = ""
        self.status = {}             # key -> status string
        self.detail = {}             # key -> human detail
        self.unattached_since = {}   # key -> time first seen present-but-unattached
        self.recreate = set()        # keys whose qdev was deleted and must be re-added
        self.qdev_node = {}          # key -> node its qdev was added with; "" = added by vendor:product
        self.by_node = True          # this QEMU takes usb-host,hostdevice=<node>
        self.compose_patched = False
        self.compose_error = ""
        self.compose_checked = 0.0
        self.home_checked = 0.0
        self.running = True
        self.listener = None
        self.socket_id = None
        self.last_hmp_error = ""
        self.udev_kick = False       # a USB event since the last monitor poll
        self.last_poll = 0.0         # last `info usb`
        self.audited_pid = 0         # container pid the leftover audit last ran for
        self.pending_removal = set() # device_del that failed; retried when the VM is back
        self.add_failed = {}         # key -> (when to try again, the error) after QEMU refused a device_add
        self.save_retried = 0.0      # last attempt to write a state file the disk refused
        # VM start/stop: one job at a time, run by a worker thread, finished
        # on the main thread through the wake pipe.
        self.job = None
        self.wake_r, self.wake_w = os.pipe()
        os.set_blocking(self.wake_r, False)
        self.launcher_ok = cfg.trust_vm_tool or tool_trusted(cfg.vm_tool)
        self.autostart_at = 0.0
        self.autostart_marker = os.path.join(os.path.dirname(cfg.socket), "autostarted")
        self.present = None
        # Port follow (see FOLLOW_SECONDS): the port each device in Windows
        # sits on, and the ports such a device left a moment ago.
        self.port_of = {}            # key -> sysfs name of its port ("3-7")
        self.left_port = {}          # sysfs name -> (key that left it, when)
        # The sleep block: a systemd-inhibit child, held while a device is in
        # Windows.  Root only (logind asks anyone else for a password), or a
        # fake one in the tests.
        self.inhibit_enabled = cfg.inhibit_sleep and (os.geteuid() == 0 or "WINPLUG_INHIBIT_CMD" in os.environ)
        self.inhibitor = None
        self.inhibit_until = 0.0
        self.inhibit_retry_at = 0.0
        self.last_in_windows = []    # names, for the grace time after they left

    # -- lifecycle ---------------------------------------------------------

    def run(self):
        self.open_socket()
        if not self.cfg.no_udev:
            self.start_udev()
        signal.signal(signal.SIGTERM, lambda *_: self.stop())
        signal.signal(signal.SIGINT, lambda *_: self.stop())
        log.info("winplugd ready on %s (container %s, user %s)",
                 self.cfg.socket, self.cfg.container, self.cfg.user or "-")
        if not self.launcher_ok:
            log.warning("%s is not a root-owned launcher; VM start/stop is disabled", self.cfg.vm_tool)
        if self.cfg.autostart:
            self.plan_autostart()
        next_tick = 0.0
        while self.running:
            now = time.monotonic()
            timeout = max(0.05, min(next_tick - now,
                                    (self.pending_reconcile_at - now) if self.pending_reconcile_at else 60))
            rlist = [self.listener, self.wake_r] + list(self.clients)
            if self.udev and self.udev.stdout:
                rlist.append(self.udev.stdout)
            try:
                ready, _, _ = select.select(rlist, [], [], timeout)
            except InterruptedError:
                ready = []
            except OSError as e:
                if e.errno == errno.EINTR:
                    ready = []
                else:
                    raise
            for r in ready:
                if r is self.listener:
                    self.accept()
                elif r == self.wake_r:
                    self.finish_job()
                elif self.udev and r is self.udev.stdout:
                    self.read_udev()
                else:
                    self.read_client(r)
            now = time.monotonic()
            if now >= next_tick or (self.pending_reconcile_at and now >= self.pending_reconcile_at):
                self.pending_reconcile_at = 0.0
                next_tick = now + TICK_SECONDS
                self.tick()
        self.close()

    def stop(self):
        self.running = False

    def close(self):
        for c in list(self.clients):
            c.close()
        if self.listener:
            self.listener.close()
            # Only remove the socket file if it is still the one we created; a
            # replacement daemon may already have bound a new one at the path.
            try:
                st = os.lstat(self.cfg.socket)
                if (st.st_dev, st.st_ino) == self.socket_id:
                    os.unlink(self.cfg.socket)
            except OSError:
                pass
        if self.udev:
            self.udev.terminate()
        self.release_inhibit()

    def open_socket(self):
        path = self.cfg.socket
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            if stat.S_ISSOCK(os.lstat(path).st_mode):
                os.unlink(path)
        except OSError:
            pass
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(path)
        st = os.lstat(path)
        self.socket_id = (st.st_dev, st.st_ino)
        self.listener.listen(8)
        self.listener.setblocking(False)
        if self.cfg.uid is not None and os.geteuid() == 0:
            os.chown(path, self.cfg.uid, self.cfg.gid)
        os.chmod(path, 0o660)

    def start_udev(self):
        try:
            self.udev = subprocess.Popen(
                ["udevadm", "monitor", "--udev", "--subsystem-match=usb", "--property"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            os.set_blocking(self.udev.stdout.fileno(), False)
        except OSError as e:
            log.warning("udevadm monitor unavailable (%s); falling back to polling", e)
            self.udev = None

    def read_udev(self):
        try:
            chunk = os.read(self.udev.stdout.fileno(), 65536)
        except BlockingIOError:
            return
        if not chunk:
            log.warning("udevadm monitor exited; polling only")
            self.udev = None
            return
        self.udev_buf += chunk
        while b"\n\n" in self.udev_buf:
            block, self.udev_buf = self.udev_buf.split(b"\n\n", 1)
            props = dict(l.split(b"=", 1) for l in block.split(b"\n") if b"=" in l)
            if props.get(b"DEVTYPE") == b"usb_device" and props.get(b"ACTION") in (b"add", b"remove", b"bind"):
                # Give the kernel a moment to finish binding drivers, then look.
                self.udev_kick = True
                self.schedule_reconcile(0.4)

    def schedule_reconcile(self, delay):
        at = time.monotonic() + delay
        if not self.pending_reconcile_at or at < self.pending_reconcile_at:
            self.pending_reconcile_at = at

    # -- clients -----------------------------------------------------------

    def accept(self):
        try:
            c, _ = self.listener.accept()
        except OSError:
            return
        c.setblocking(False)
        if len(self.clients) >= MAX_CLIENTS:
            # Say so rather than leave it hanging: the caller retries later.
            try:
                c.sendall(b'{"type":"reply","ok":false,"error":"too many connections"}\n')
            except OSError:
                pass
            c.close()
            return
        self.clients[c] = {"buf": b""}
        try:
            self.send(c, self.state_message())
        except Exception:      # the client asks again; the daemon lives on
            log.exception("state snapshot failed")

    def read_client(self, c):
        try:
            data = c.recv(65536)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            data = b""
        if not data:
            self.drop(c)
            return
        st = self.clients[c]
        st["buf"] += data
        if len(st["buf"]) > CLIENT_MAX_BUFFER:
            return self.reject(c, "request too long")
        if sum(len(o["buf"]) for o in self.clients.values()) > TOTAL_MAX_BUFFER:
            # All clients together hold too much unfinished input; the one
            # that just added to it goes.
            return self.reject(c, "too much input pending")
        handled = 0
        while b"\n" in st["buf"]:
            line, st["buf"] = st["buf"].split(b"\n", 1)
            line = line.strip()
            if not line:
                continue
            if handled >= MAX_REQUESTS_PER_READ:
                # One turn of the main loop serves a bounded number of
                # requests; a flood is refused, not queued.
                return self.reject(c, "too many requests at once")
            handled += 1
            try:
                req = json.loads(line.decode())
                if not isinstance(req, dict):
                    raise ValueError("not an object")
            except (ValueError, RecursionError) as e:
                # RecursionError: a request nested deeper than the parser's
                # stack.  It fits under the 1 MiB cap and is not a ValueError,
                # so without this a client could take the daemon down with it.
                self.send(c, {"type": "reply", "ok": False, "error": "bad request: %s" % e})
                continue
            self.handle(c, req)
            if c not in self.clients:      # dropped while being answered
                return

    def reject(self, c, error):
        """Refuse a client outright: one last reply saying why, then close."""
        self.send(c, {"type": "reply", "ok": False, "error": error})
        self.drop(c)

    @staticmethod
    def valid_id(rid):
        """A request id is echoed in the reply and kept while a VM job runs,
        so it is a short string or a plain integer, or absent."""
        if rid is None:
            return True
        if isinstance(rid, str):
            return len(rid) <= MAX_ID_CHARS
        return isinstance(rid, int) and not isinstance(rid, bool) and abs(rid) <= MAX_ID_INT

    def drop(self, c):
        self.clients.pop(c, None)
        try:
            c.close()
        except OSError:
            pass

    def send(self, c, msg):
        try:
            c.sendall((json.dumps(msg, separators=(",", ":")) + "\n").encode())
        except OSError:
            self.drop(c)

    def broadcast_state(self, force=False):
        msg = self.state_message()
        j = json.dumps(msg, sort_keys=True)
        if not force and j == self.last_state_json:
            return
        self.last_state_json = j
        for c in list(self.clients):
            self.send(c, msg)

    def handle(self, c, req):
        # A request must never take the daemon (and with it every assigned
        # device's bookkeeping) down: whatever goes wrong becomes a reply.
        if not self.valid_id(req.get("id")):
            self.send(c, {"type": "reply", "ok": False,
                          "error": "bad request: id must be an integer or a string of at most %d characters" % MAX_ID_CHARS})
            return
        try:
            self._handle(c, req)
        except Exception as e:
            log.exception("request %r failed", req.get("cmd"))
            m = {"type": "reply", "cmd": req.get("cmd"), "ok": False, "error": "internal error: %s" % e}
            if req.get("id") is not None:
                m["id"] = req.get("id")
            self.send(c, m)

    def _handle(self, c, req):
        cmd = req.get("cmd")
        rid = req.get("id")
        def reply(ok, error="", **extra):
            m = {"type": "reply", "cmd": cmd, "ok": ok}
            if rid is not None:
                m["id"] = rid
            if error:
                m["error"] = error
            m.update(extra)
            self.send(c, m)
        if cmd == "state":
            reply(True)
            self.send(c, self.state_message())
        elif cmd == "attach":
            key = self.normalize_key(req.get("key"))
            if not key:
                return reply(False, "key must look like 1a2b:3c4d")
            present = enumerate_usb(self.cfg.sysfs)
            raw = req.get("name") or present.get(key, {}).get("name", "")
            # The name is shown in the panel and written to the log: printable
            # characters only, not endless, and never empty.
            name = "".join(ch for ch in str(raw) if ch.isprintable()).strip()[:120] or key
            self.store.assigned[key] = {"name": name, "added": time.time()}
            self.store.save()
            self.unattached_since.pop(key, None)
            self.add_failed.pop(key, None)
            log.info("assigned %s (%s)", key, name)
            reply(True)
            self.tick()
        elif cmd == "detach":
            key = self.normalize_key(req.get("key"))
            if not key:
                return reply(False, "key must look like 1a2b:3c4d")
            was = self.store.assigned.pop(key, None)
            self.store.save()
            self.forget_port(key)
            self.status[key] = "detaching"
            self.add_failed.pop(key, None)
            err = self.qemu_remove(key)
            if err:
                # Try again whenever the VM is reachable, so nothing of ours
                # lingers in the guest.
                self.pending_removal.add(key)
            log.info("unassigned %s (%s)%s", key, was["name"] if was else "?", (" -- " + err) if err else "")
            reply(not err, err)
            self.tick()
        elif cmd == "ensure_compose":
            changed, err = self.check_compose(force=True)
            reply(not err, err, changed=changed)
            self.broadcast_state(force=True)
        elif cmd in ("vm_up", "vm_down"):
            kind = cmd[3:]
            self.vm._last_docker = 0.0
            self.vm.refresh(time.monotonic())
            if kind == "up" and not self.vm.installed:
                return reply(False, "Windows VM is not installed (omarchy windows vm install)")
            if kind == "up" and self.vm.status == "running":
                return reply(True, already=True)
            if kind == "down" and req.get("unless_devices"):
                # The stop that follows a closed session, not one a person
                # asked for.  A window closed by accident must not shut
                # Windows down under a firmware flash: with a device in
                # there (or out of it for a moment, see the grace time),
                # Windows stays up and the caller is told why.
                held = self.held_in_windows(time.monotonic())
                if held:
                    return reply(True, kept=True, devices=held)
            err = self.start_job(kind, c, rid)
            if err:
                reply(False, err)
            # Otherwise the reply is sent when the job finishes.
        elif cmd == "set_autostart":
            err = self.write_autostart(bool(req.get("on")))
            reply(not err, err, autostart=self.cfg.autostart)
            self.broadcast_state(force=True)
        elif cmd == "ping":
            reply(True)
        else:
            reply(False, "unknown command %r" % cmd)

    @staticmethod
    def normalize_key(key):
        if not isinstance(key, str):
            return None
        key = key.strip().lower()
        m = re.fullmatch(r"(?:0x)?([0-9a-f]{4}):(?:0x)?([0-9a-f]{4})", key)
        return device_key(m.group(1), m.group(2)) if m else None

    # -- starting and stopping the VM ------------------------------------------
    #
    # Omarchy's launcher does the privileged part of a start or stop in
    # `omarchy-windows-vm __priv <action>`, run as root through pkexec with
    # PKEXEC_UID naming the user it acts for.  This daemon is root already, so
    # it runs the same entry point directly for the configured user: the same
    # mount preparation, the same compose checks, the same `docker compose`
    # calls, minus the password prompt.  The tool runs through systemd-run so
    # that it lives in the host mount namespace (this service has a private
    # one, and Omarchy's launcher bind-mounts the VM's data into place), with
    # a clean environment and its own journal entries.

    def job_argv(self, kind):
        env_pairs = ["PKEXEC_UID=%d" % self.cfg.uid, "LANG=C.UTF-8", "LC_ALL=C.UTF-8", "HOME=/root",
                     "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"]
        tool = [self.cfg.vm_tool, "__priv", kind]
        if self.cfg.vm_runner == "systemd-run":
            unit = "winplug-vm-%s-%d" % (kind, int(time.time() * 1000) % 1000000000)
            return (["systemd-run", "--quiet", "--collect", "--wait", "--pipe", "--unit=" + unit,
                     "-p", "RuntimeMaxSec=%d" % VM_JOB_TIMEOUT[kind]]
                    + ["--setenv=" + e for e in env_pairs] + ["--"] + tool)
        return ["env", "-i"] + env_pairs + tool

    def start_job(self, kind, c, rid):
        """Start `omarchy-windows-vm __priv <kind>` in the background.  Returns
        an error string, empty when the job is running."""
        if self.job:
            if self.job["kind"] == kind:
                # The same thing is already under way (autostart, or a second
                # click): this caller gets its answer when that one finishes.
                # Asking twice with the same id on the same connection is
                # one question; beyond that the list is bounded.
                waiters = self.job["waiters"]
                if (c, rid) in waiters:
                    return ""
                if (len(waiters) >= MAX_JOB_WAITERS
                        or sum(1 for wc, _ in waiters if wc is c) >= MAX_JOB_WAITERS_PER_CLIENT):
                    return "too many requests are already waiting for Windows to %s" % (
                        "start" if kind == "up" else "stop")
                waiters.append((c, rid))
                return ""
            return "Windows is already being %s" % ("started" if self.job["kind"] == "up" else "stopped")
        if not self.launcher_ok:
            return "%s is not a root-owned launcher; refusing to run it as root" % self.cfg.vm_tool
        if self.cfg.uid is None:
            return "no user configured in winplug.conf"
        argv = self.job_argv(kind)
        job = {"kind": kind, "waiters": [(c, rid)], "result": None, "started": time.monotonic()}
        t = threading.Thread(target=self.run_job, args=(job, argv), daemon=True)
        job["thread"] = t
        self.job = job
        try:
            t.start()
        except RuntimeError as e:      # no thread to be had: not a stuck "starting"
            self.job = None
            return "cannot run the job: %s" % e
        log.info("%s Windows: %s", "starting" if kind == "up" else "stopping", " ".join(argv[-3:]))
        self.broadcast_state(force=True)
        return ""

    def run_job(self, job, argv):
        """Worker thread: run the tool, park the result, wake the main loop."""
        try:
            rc, out, err = run_bounded(argv, VM_JOB_TIMEOUT[job["kind"]] + 30)
            lines = [l for l in (out + "\n" + err).split("\n") if l.strip()]
            job["result"] = (rc == 0, "" if rc == 0 else "\n".join(lines[-6:]), rc)
        except subprocess.TimeoutExpired:
            job["result"] = (False, "timed out after %ds" % VM_JOB_TIMEOUT[job["kind"]], -1)
        except OSError as e:
            job["result"] = (False, str(e), -1)
        except Exception as e:          # never leave the bar on "starting" for good
            job["result"] = (False, "internal error: %s" % e, -1)
        try:
            os.write(self.wake_w, b"x")
        except OSError:
            pass

    def finish_job(self):
        """Main thread, after the wake pipe fired: reply and refresh."""
        try:
            while os.read(self.wake_r, 64):
                pass
        except (BlockingIOError, OSError):
            pass
        job = self.job
        if not job or job["result"] is None:
            return
        self.job = None
        ok, err, rc = job["result"]
        verb = "start" if job["kind"] == "up" else "stop"
        if ok:
            log.info("Windows %s done", verb)
        else:
            log.warning("Windows %s failed (rc %s): %s", verb, rc, err or "no output")
        self.vm._last_docker = 0.0
        self.tick()
        for c, rid in job["waiters"]:
            if c not in self.clients:       # gone since, or autostart's None
                continue
            m = {"type": "reply", "cmd": "vm_" + job["kind"], "ok": ok}
            if rid is not None:
                m["id"] = rid
            if not ok:
                m["error"] = err or "%s failed (exit %s)" % (verb, rc)
            self.send(c, m)
        self.broadcast_state(force=True)

    def plan_autostart(self):
        """Once per boot: start the VM a little after the daemon comes up.  The
        marker lives in the runtime directory, which is a tmpfs, so a daemon
        restart later in the same boot does not start the VM again."""
        if os.path.exists(self.autostart_marker):
            log.info("autostart: already ran this boot")
            return
        age = boot_age()
        if age > AUTOSTART_BOOT_WINDOW:
            log.info("autostart: the boot was %.0f min ago; this is a restart, not a boot", age / 60)
            return
        if not self.launcher_ok:
            log.warning("autostart: no trusted launcher; not starting Windows")
            return
        self.autostart_at = time.monotonic() + self.cfg.autostart_delay
        log.info("autostart: Windows starts in %.0fs", self.cfg.autostart_delay)

    def touch_autostart_marker(self):
        try:
            with open(self.autostart_marker, "w") as f:
                f.write("%d\n" % time.time())
        except OSError as e:
            log.warning("autostart: cannot write %s: %s", self.autostart_marker, e)

    def do_autostart(self):
        self.touch_autostart_marker()
        self.vm._last_docker = 0.0
        self.vm.refresh(time.monotonic())
        if not self.vm.installed:
            log.info("autostart: Windows VM is not installed; nothing to start")
            return
        if self.vm.status == "running":
            log.info("autostart: Windows is already running")
            return
        err = self.start_job("up", None, None)
        if err:
            log.warning("autostart: %s", err)

    def write_autostart(self, on):
        """Flip `autostart` in the config file, keeping everything else."""
        path = self.cfg.path
        try:
            if os.path.exists(path):
                with open(path) as f:
                    lines = f.read().split("\n")
            else:
                lines = ["[winplug]"]
        except OSError as e:
            return "cannot read %s: %s" % (path, e)
        val = "autostart = %s" % ("true" if on else "false")
        done = False
        for i, l in enumerate(lines):
            if re.match(r"\s*autostart\s*=", l):
                lines[i] = val
                done = True
        if not done:
            for i, l in enumerate(lines):
                if l.strip() == "[winplug]":
                    lines.insert(i + 1, val)
                    done = True
                    break
        if not done:
            lines = ["[winplug]", val] + lines
        tmp = path + ".winplug.tmp"
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(tmp, "w") as f:
                f.write("\n".join(lines).rstrip("\n") + "\n")
            os.chmod(tmp, 0o644)
            os.replace(tmp, path)
        except OSError as e:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return "cannot write %s: %s" % (path, e)
        self.cfg.autostart = on
        if on:
            # Switched on mid-boot: a daemon restart later today is not a boot.
            self.touch_autostart_marker()
        log.info("autostart %s", "on" if on else "off")
        return ""

    # -- periodic work -----------------------------------------------------

    def tick(self):
        try:
            self._tick()
        except Exception:      # never let one bad tick kill the daemon
            log.exception("tick failed")

    def _tick(self):
        now = time.monotonic()
        if self.autostart_at and now >= self.autostart_at:
            self.autostart_at = 0.0
            self.do_autostart()
        if self.store.unsaved and now - self.save_retried > 10:
            self.save_retried = now
            self.store.save()
        self.check_job(now)
        self.vm.refresh(now)
        if now - self.compose_checked > 10:
            self.compose_checked = now
            self.check_compose()
        if self.cfg.fix_home_modes and now - self.home_checked > 5:
            self.home_checked = now
            self.fix_home_modes()
        self.reconcile()
        self.update_inhibit(now)
        self.broadcast_state()

    # -- the sleep block ------------------------------------------------------

    def update_inhibit(self, now):
        """Hold a block on sleep, idle sleep and the lid switch while any
        device is in Windows (or on its way back in after a restart), and for
        INHIBIT_GRACE_SECONDS after.  Released as soon as that is over, so a
        laptop with nothing in Windows sleeps as it always did."""
        names = self.in_windows()
        if names:
            self.inhibit_until = now + INHIBIT_GRACE_SECONDS
            self.last_in_windows = names
        if not self.inhibit_enabled:
            return
        hold = now < self.inhibit_until
        p = self.inhibitor
        if p is not None and p.poll() is not None:
            log.warning("the sleep block ended by itself (exit %s)", p.returncode)
            self.inhibitor = p = None
            self.inhibit_retry_at = now + 10
        if hold and p is None and now >= self.inhibit_retry_at:
            try:
                self.inhibitor = subprocess.Popen(
                    [self.cfg.inhibit_cmd, "--what=" + INHIBIT_WHAT, "--who=Winplug",
                     "--why=A USB device is in the Windows VM; sleep would cut it off",
                     "--mode=block", "sleep", "infinity"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                log.info("sleep and lid-close suspend blocked while a USB device is in Windows")
            except OSError as e:
                log.warning("cannot block sleep: %s", e)
                self.inhibit_retry_at = now + 60
        elif not hold and p is not None:
            self.release_inhibit()
            log.info("sleep allowed again: no USB device in Windows")

    def in_windows(self):
        """Names of the devices that are in Windows now, or on their way in."""
        if not self.vm.running:
            return []
        present = self.present or {}
        return [str(self.store.assigned[k].get("name") or k) for k in self.store.assigned
                if k in present and self.status.get(k) in ("attached", "attaching")]

    def held_in_windows(self, now):
        """The same, with the grace time: a device that left Windows less
        than INHIBIT_GRACE_SECONDS ago (a restart into its bootloader) still
        counts, under the name it had."""
        names = self.in_windows()
        if names:
            return names
        if self.vm.running and now < self.inhibit_until:
            return list(self.last_in_windows)
        return []

    def release_inhibit(self):
        p, self.inhibitor = self.inhibitor, None
        if p is None:
            return
        try:
            p.terminate()
            p.wait(timeout=2)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
        except OSError:
            pass

    # -- port follow ------------------------------------------------------------

    def forget_port(self, key):
        self.port_of.pop(key, None)
        for port, (k, _) in list(self.left_port.items()):
            if k == key:
                del self.left_port[port]

    def follow_ports(self, present, now):
        """A device in Windows that restarts as another vendor:product (a
        bootloader, a flasher's second stage) comes back on the same port
        within a minute, as a device nobody has assigned.  Assign it, so it goes
        to Windows now and every time after: waiting for a click would let the
        tool in Windows time out half way through a flash."""
        assigned = self.store.assigned
        for key in assigned:
            dev = present.get(key)
            if dev is not None:
                # An assigned device on the port (the one that left, back
                # again, or one assigned already): nothing to follow there.
                self.left_port.pop(dev["sysname"], None)
                if self.status.get(key) == "attached":
                    self.port_of[key] = dev["sysname"]
            elif key in self.port_of:
                self.left_port[self.port_of.pop(key)] = (key, now)
                # It may be half way through a flash: no sleep, and no stop
                # of Windows under it, for as long as it is waited for.
                self.inhibit_until = max(self.inhibit_until, now + self.cfg.follow_seconds)
        for port, (_, t) in list(self.left_port.items()):
            if now - t > self.cfg.follow_seconds:
                del self.left_port[port]
        if not self.cfg.follow_port or not self.left_port:
            return
        for key, dev in present.items():
            if key in assigned or dev["sysname"] not in self.left_port:
                continue
            parent, _ = self.left_port.pop(dev["sysname"])
            if not may_follow(self.cfg.sysfs, dev):
                log.info("%s (%s) is on the port %s just left, but it is a %s; it stays on Linux",
                         key, dev["name"], parent, "keyboard, mouse, storage or radio")
                continue
            pname = assigned.get(parent, {}).get("name", parent)
            name = ("%s (%s restarted)" % (dev["name"], pname))[:120]
            assigned[key] = {"name": name, "added": time.time()}
            self.store.save()
            self.unattached_since.pop(key, None)
            self.add_failed.pop(key, None)
            self.udev_kick = True               # look at the monitor in this pass
            log.warning("%s left port %s and %s (%s) came up there: sending it to Windows too",
                        parent, dev["sysname"], key, dev["name"])

    def check_job(self, now):
        """A job whose worker vanished without a result would leave the bar
        on "Windows is starting" for good: the tool has its own timeout, so
        past that plus a margin the job is over, one way or the other."""
        job = self.job
        if not job or job["result"] is not None:
            return
        limit = VM_JOB_TIMEOUT[job["kind"]] + 60
        if now - job["started"] < limit:
            return
        if job["thread"].is_alive() and now - job["started"] < limit + 120:
            return
        job["result"] = (False, "gave up waiting for the %s job" % job["kind"], -1)
        log.error("Windows %s job hung; giving up", job["kind"])
        self.finish_job()

    def check_compose(self, force=False):
        if not os.path.exists(self.cfg.compose):
            self.compose_patched = False
            self.compose_error = ""
            return False, "compose not found (Windows VM not installed)"
        changed, err = ensure_compose(self.cfg.compose)
        self.compose_error = err
        if changed:
            log.info("added USB bind mount and cgroup rule to %s", self.cfg.compose)
        try:
            with open(self.cfg.compose) as f:
                self.compose_patched = compose_has_usb(f.read())
        except OSError:
            self.compose_patched = False
        return changed, err

    def fix_home_modes(self):
        """Omarchy's launcher up to 4.0.4 requires ~/Windows and ~/.windows to
        be mode exactly 0700, but dockur sets the shared folder to 2777
        whenever it is empty, and GNU chmod 0700 keeps that setgid bit.
        Result: the second launch fails with no message.  Clear the bits so
        launch keeps working.  (Omarchy 4.0.5 clears them itself.)"""
        if not self.cfg.home or self.cfg.uid is None or os.geteuid() != 0:
            return
        for name in clear_setid_dirs(self.cfg.home, self.cfg.uid, ("Windows", ".windows")):
            log.info("cleared setgid on %s so 'omarchy windows vm launch' works again",
                     os.path.join(self.cfg.home, name))

    # -- the core: make QEMU match the assignment list -----------------------

    def reconcile(self):
        present = enumerate_usb(self.cfg.sysfs)
        self.present = present
        assigned = self.store.assigned
        vm = self.vm
        now = time.monotonic()

        if not (vm.running and vm.monitor):
            for key in assigned:
                self.status[key] = "waiting-vm" if key in present else "unplugged"
            self.unattached_since.clear()
            self.recreate.clear()
            self.add_failed.clear()
            self.qdev_node.clear()
            self.by_node = True
            self.port_of.clear()
            self.left_port.clear()
            return
        self.follow_ports(present, now)
        if vm.pid != self.audited_pid:
            # Another QEMU: nothing known about the last one's devices holds.
            self.qdev_node.clear()
            self.by_node = True

        # Removals that failed while the VM was unreachable.
        for key in list(self.pending_removal):
            if not self.qemu_remove(key):
                self.pending_removal.discard(key)

        # Is there anything to check?  Assigned devices that are plugged in
        # want watching (closely until they are attached, then now and then);
        # with nothing assigned the monitor is only audited once per VM start
        # and slowly after that, for leftovers of ours.
        active = [k for k in assigned if k in present]
        settled = bool(active) and not self.recreate and all(self.status.get(k) == "attached" for k in active)
        since_poll = now - self.last_poll
        # A device that sits at another node than the one QEMU was given has
        # been replugged; that shows in sysfs alone, udev event or not.
        moved = any(self.qdev_node.get(k) and self.qdev_node[k] not in present[k]["nodes"] for k in active)
        if vm.pid != self.audited_pid or self.udev_kick or self.recreate or moved:
            poll = True
        elif active and not settled:
            poll = True
        elif settled:
            poll = since_poll >= ATTACHED_POLL_SECONDS
        else:
            poll = since_poll >= IDLE_AUDIT_SECONDS
        if not poll:
            for key in assigned:
                if key not in present:
                    self.status[key] = "unplugged"
            return

        try:
            qdevs = parse_info_usb(hmp(vm.monitor, "info usb"))
            self.last_hmp_error = ""
        except HmpError as e:
            self.last_hmp_error = str(e)
            for key in assigned:
                self.status[key] = "waiting-vm"
            return
        self.last_poll = now
        self.audited_pid = vm.pid
        self.udev_kick = False

        for key, info in assigned.items():
            qid = qemu_id(key)
            dev = present.get(key)
            if dev is None:
                # Leave the usb-host device in place: QEMU re-opens the device
                # by vendor:product the moment it comes back.
                self.status[key] = "unplugged"
                self.unattached_since.pop(key, None)
                self.add_failed.pop(key, None)
                continue
            if qid in qdevs and self.qdev_is_stale(key, dev):
                # QEMU still has the device it was given before the replug:
                # an empty shell.  It never opens the new one by itself (see
                # qemu_add), so replace the shell with the device that is
                # plugged in now.
                log.info("%s is back at %s; handing it to Windows again", key, dev["node"])
                err = self.qemu_remove(key)
                if err:
                    self.status[key] = "attaching"
                    self.detail[key] = err
                    continue
                self.recreate.add(key)
            elif qid in qdevs:
                self.status[key] = "attached"
                self.detail[key] = ""
                self.port_of[key] = dev["sysname"]        # for follow_ports
                self.unattached_since.pop(key, None)
                self.recreate.discard(key)
                self.add_failed.pop(key, None)
                continue
            # Present on the host but not in the guest.
            if not vm.sees_device(dev):
                self.status[key] = "no-access"
                self.detail[key] = "the VM was started without USB access; restart Windows"
                continue
            since = self.unattached_since.setdefault(key, now)
            failed = self.add_failed.get(key)
            if failed and now < failed[0]:
                continue            # QEMU refused it a moment ago; not every tick
            if key in self.recreate:
                # A deleted qdev may take a moment to go; keep trying to add.
                err = self.qemu_add(key, dev)
                if err and "Duplicate" in err:
                    # The old one is still going.  Look again in half a
                    # second, not at the next tick: a flasher in Windows is
                    # waiting for this device.
                    self.status[key] = "attaching"
                    self.schedule_reconcile(0.5)
                    continue
                # Keep the original timestamp: the clock towards "no-access"
                # runs from when the device first sat unattached, not from
                # the recreate.
                self.recreate.discard(key)
                if err:
                    self.add_refused(key, err, now)
                else:
                    self.status[key] = "attaching"
                    self.detail[key] = ""
                continue
            err = self.qemu_add(key, dev)
            if not err:
                self.status[key] = "attaching"
                self.detail[key] = ""
                continue
            if "Duplicate" in err:
                # The device exists in QEMU but is not attached: the host
                # device came back (new node) and QEMU has not picked it up,
                # or cannot open it.
                waited = now - since
                if waited > NO_ACCESS_AFTER_SECONDS:
                    self.status[key] = "no-access"
                    self.detail[key] = "QEMU cannot open the device; restart Windows so the USB rule applies"
                elif waited > REATTACH_AFTER_SECONDS:
                    log.info("%s is plugged in but not attached after %.0fs; recreating", key, waited)
                    self.qemu_remove(key)
                    self.recreate.add(key)
                    self.status[key] = "attaching"
                else:
                    self.status[key] = "attaching"
                continue
            self.add_refused(key, err, now)

        # Anything of ours in the guest that is no longer assigned goes away
        # (an unassign that happened while the VM was unreachable) -- unless
        # the list itself is not to be trusted: a state file that could not
        # be read, or one the disk has refused since the last change.  Then
        # what is in Windows stays there (it was put there on purpose, maybe
        # mid-flash) and comes back onto the list instead.
        ours = [qid[len(QEMU_ID_PREFIX):].replace("-", ":", 1)
                for qid in qdevs if qid.startswith(QEMU_ID_PREFIX)]
        if self.store.unusable:
            for key in ours:
                if key not in assigned and re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{4}", key):
                    assigned[key] = {"name": present.get(key, {}).get("name", key), "added": time.time()}
                    self.status[key] = "attached"
                    log.warning("adopting %s: it is in Windows and the state file was unusable", key)
            self.store.save()
            return
        if self.store.unsaved:
            return
        for key in ours:
            if key not in assigned:
                log.info("removing stale %s from the guest", qemu_id(key))
                if self.qemu_remove(key):
                    self.pending_removal.add(key)

    def note_add_failure(self, key, err, now):
        """QEMU refused a device_add.  Say so once (not every two seconds)
        and try again later rather than every tick: a device QEMU cannot
        open must not turn into a monitor command storm."""
        before = self.add_failed.get(key)
        self.add_failed[key] = (now + ADD_RETRY_SECONDS, err)
        # The clock towards "no-access" runs from the last refusal, so a
        # "Duplicate" after a spell of refusals still goes through the
        # recreate step before the device is declared blocked.
        self.unattached_since[key] = now
        if before is None or before[1] != err:
            log.warning("device_add %s failed: %s", key, err)

    def add_refused(self, key, err, now):
        """QEMU answered a device_add with an error."""
        if "not permitted" in err or "ermission denied" in err:
            # The node is there and QEMU may not open it: the device-cgroup
            # rule is missing, i.e. the VM was started with the old compose.
            self.status[key] = "no-access"
            self.detail[key] = "QEMU cannot open the device; restart Windows so the USB rule applies"
        else:
            self.status[key] = "error"
            self.detail[key] = err
        self.note_add_failure(key, err, now)

    def qdev_is_stale(self, key, dev):
        """Whether QEMU's device for `key` is known not to be the device that
        is plugged in now.  Only ever True on evidence: taking a device out of
        Windows on a guess could take it out in the middle of a flash."""
        node = self.qdev_node.get(key)
        if node is None:
            # Not added by this process (the helper was restarted or
            # upgraded while the device was in Windows): ask QEMU.
            try:
                node = parse_qdev_node(hmp(self.vm.monitor, "qom-get /machine/peripheral/%s hostdevice" % qemu_id(key)))
            except HmpError:
                return False
            if node is None:
                node = ""           # a QEMU that cannot say: treat as added by vendor:product
            self.qdev_node[key] = node
        if node:
            # A replugged device always comes back at another address.
            return node not in dev["nodes"]
        # Added by vendor:product (an older helper, or a QEMU without
        # hostdevice).  QEMU takes a device's kernel drivers off when it opens
        # it, so a Linux driver on the device means Windows does not have it.
        # No driver at all proves nothing: plenty of devices have none.
        return self.by_node and bool(set(dev["drivers"]) - {"usbfs"})

    def qemu_add(self, key, dev):
        """device_add; returns an error string, empty on success.

        By device node, not by vendor:product.  QEMU finds a vendor:product
        match in libusb's device list, and inside the container that list is
        only ever filled once, when QEMU first touches USB: libusb learns of
        later devices from udev, and no udev event reaches the container (no
        /run/udev there, and its own network namespace).  So a device plugged
        in afterwards -- every replug -- is invisible to that match for as
        long as the VM runs.  Opening the node needs none of that.  The price
        is that the device is tied to this one node: after a replug the
        reconcile loop swaps it for the new one."""
        qid = qemu_id(key)
        forms = []
        if self.by_node:
            forms.append((dev["node"], "device_add usb-host,hostdevice=%s,id=%s" % (dev["node"], qid)))
        forms.append(("", "device_add usb-host,vendorid=0x%s,productid=0x%s,id=%s" % (dev["vid"], dev["pid"], qid)))
        err = ""
        for node, base in forms:
            for cmd in ([base + ",bus=" + self.cfg.usb_bus, base] if self.cfg.usb_bus else [base]):
                try:
                    out = hmp(self.vm.monitor, cmd)
                except HmpError as e:
                    return "monitor: %s" % e
                if not out:
                    self.qdev_node[key] = node
                    return ""
                err = out
                if "Bus" in out and "not found" in out:
                    continue        # retry without an explicit bus
                break
            if node and "hostdevice" in err and "not found" in err:
                # A QEMU built without it: fall back to vendor:product, which
                # at least holds until the first replug.
                log.warning("this QEMU has no usb-host hostdevice property; a replugged device will need Windows restarted")
                self.by_node = False
                continue
            return err
        return err

    def qemu_remove(self, key):
        if not (self.vm.running and self.vm.monitor):
            return ""
        try:
            out = hmp(self.vm.monitor, "device_del " + qemu_id(key))
        except HmpError as e:
            return "monitor: %s" % e
        if out and "not found" not in out.lower():
            return out
        self.qdev_node.pop(key, None)
        return ""

    # -- state snapshot ----------------------------------------------------

    def state_message(self):
        vm = self.vm
        present = getattr(self, "present", None)
        if present is None:
            present = enumerate_usb(self.cfg.sysfs)
        devices = []
        keys = list(present.keys()) + [k for k in self.store.assigned if k not in present]
        for key in keys:
            d = present.get(key)
            assigned = key in self.store.assigned
            entry = {
                "key": key,
                "vid": key[:4],
                "pid": key[5:],
                "present": d is not None,
                "assigned": assigned,
                "status": self.status.get(key, "unplugged") if assigned else "available",
                "detail": self.detail.get(key, "") if assigned else "",
            }
            if d:
                entry.update({k: d[k] for k in ("name", "manufacturer", "product", "serial", "speed", "bus", "port", "tags", "count", "drivers")})
            else:
                entry.update({"name": str(self.store.assigned[key].get("name") or key), "manufacturer": "", "product": "",
                              "serial": "", "speed": "", "bus": 0, "port": "", "tags": [], "count": 0, "drivers": []})
            if not assigned:
                entry["status"] = "available"
            devices.append(entry)
        devices.sort(key=lambda e: (not e["assigned"], not e["present"], str(e["name"]).lower()))

        if not vm.installed:
            vstatus, message = "not-installed", "Windows VM is not installed (omarchy windows vm install)"
        elif self.job and self.job["kind"] == "up":
            vstatus, message = "starting", "Windows is starting"
        elif self.job and self.job["kind"] == "down":
            vstatus, message = "stopping", "Windows is shutting down"
        elif vm.status == "running":
            if vm.monitor:
                if self.last_hmp_error:
                    vstatus, message = "starting", "Windows is starting"
                elif vm.usb_dir is None:
                    vstatus, message = "running-no-usb", "Windows is running without USB access; restart it once"
                else:
                    vstatus, message = "running", "Windows is running"
            else:
                vstatus, message = "starting", "Windows is starting"
        elif vm.status in ("exited", "created", "absent", "dead", "paused", "removing", "restarting"):
            vstatus, message = "off", "Windows is not running"
        else:
            vstatus, message = "unknown", vm.error or "Cannot reach Docker"
        if self.compose_error and vm.installed:
            message += " · compose: " + self.compose_error
        return {
            "type": "state",
            "version": PROTOCOL_VERSION,
            "vm": {
                "installed": vm.installed,
                "status": vstatus,
                "container_status": vm.status,
                "usb_access": (vm.usb_dir is not None) if vm.running else None,
                "compose_patched": self.compose_patched,
                "message": message,
                "job": self.job["kind"] if self.job else "",
                "autostart": bool(self.cfg.autostart),
                "launcher": bool(self.launcher_ok),
                "sleep_blocked": self.inhibitor is not None,
            },
            "devices": devices,
            "assigned_count": len(self.store.assigned),
            "attached_count": sum(1 for k in self.store.assigned if self.status.get(k) == "attached"),
        }


def main():
    logging.basicConfig(level=logging.DEBUG if os.environ.get("WINPLUG_DEBUG") else logging.INFO,
                        format="%(levelname)s %(message)s", stream=sys.stderr)
    cfg = Config(CONF_PATH)
    if os.geteuid() != 0 and not (cfg.monitor_override or cfg.container_pid_override or cfg.no_udev):
        log.warning("not running as root; this only works for tests with WINPLUG_* overrides")
    Daemon(cfg).run()


if __name__ == "__main__":
    main()

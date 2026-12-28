#!/usr/bin/env python3
"""Unit tests for the pure parts of winplugd (no root, no VM)."""
import os, re, sys, json, tempfile, unittest, importlib.util, importlib.machinery, stat, socket, threading, subprocess, time, shutil

# Never write __pycache__ into the plugin directory: Omarchy's shell reloads
# the plugin on any file change there, and a reload while the screen is
# locked strands the lock screen (the user is locked out).
sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

here = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("winplugd", os.path.join(here, "..", "system", "winplugd.py"))
w = importlib.util.module_from_spec(spec); spec.loader.exec_module(w)
# The CLI has no .py suffix; load it by hand.
_loader = importlib.machinery.SourceFileLoader("winplug_cli", os.path.join(here, "..", "system", "winplug"))
cli = importlib.util.module_from_spec(importlib.util.spec_from_loader("winplug_cli", _loader)); _loader.exec_module(cli)
w.log.setLevel(60)   # the tests provoke expected error logs (e.g. a config user that does not exist)

OMARCHY_COMPOSE = """services:
  windows:
    image: dockurr/windows
    container_name: omarchy-windows
    environment:
      VERSION: "11"
      PROTECT: "Y"
      ARGUMENTS: "-rtc base=localtime,clock=host,driftfix=slew"
    devices:
      - /dev/kvm
      - /dev/net/tun
    cap_add:
      - NET_ADMIN
    ports:
      - 127.0.0.1:8006:8006
      - 127.0.0.1:3389:3389/tcp
      - 127.0.0.1:3389:3389/udp
    volumes:
      - /var/lib/omarchy/windows/mounts/users/1000/storage:/storage
      - /var/lib/omarchy/windows/mounts/users/1000/shared:/shared
    restart: "no"
    stop_grace_period: 2m
"""

class Compose(unittest.TestCase):
    def test_patch_adds_both(self):
        out = w.patch_compose_text(OMARCHY_COMPOSE)
        self.assertIn("      - /dev/bus/usb:/dev/bus/usb\n", out)
        self.assertIn('    device_cgroup_rules:\n      - "c 189:* rmw"\n', out)
        # Omarchy's own checks: exactly one /storage and one /shared mount, PROTECT once.
        self.assertEqual(out.count(":/storage\n"), 1)
        self.assertEqual(out.count(":/shared\n"), 1)
        self.assertEqual(out.count("PROTECT:"), 1)
        # Inserted inside the volumes list, before restart:
        v = out.index("volumes:"); u = out.index("/dev/bus/usb:"); r = out.index("restart:")
        self.assertTrue(v < u < r)
        self.assertTrue(w.compose_has_usb(out))

    def test_patch_is_idempotent(self):
        once = w.patch_compose_text(OMARCHY_COMPOSE)
        self.assertEqual(w.patch_compose_text(once), once)

    def test_patch_refuses_unknown_shape(self):
        self.assertIsNone(w.patch_compose_text("services:\n  x:\n    image: y\n"))

    def test_ensure_compose_keeps_mode(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "docker-compose.yml")
            with open(p, "w") as f:
                f.write(OMARCHY_COMPOSE)
            os.chmod(p, 0o640)
            changed, err = w.ensure_compose(p)
            self.assertTrue(changed); self.assertEqual(err, "")
            self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o640)
            changed, err = w.ensure_compose(p)
            self.assertFalse(changed); self.assertEqual(err, "")
            self.assertFalse(os.path.exists(p + ".winplug.tmp"))

    def test_uninstall_awk_reverts(self):
        import subprocess
        patched = w.patch_compose_text(OMARCHY_COMPOSE)
        out = subprocess.run(["awk", "-f", os.path.join(here, "..", "system", "compose-unpatch.awk")], input=patched, capture_output=True, text=True).stdout
        self.assertEqual(out, OMARCHY_COMPOSE)

def readline_echo(cmd):
    """QEMU's readline on the wire: a redraw of the line after every byte."""
    out = b""; shown = 0
    for i in range(1, len(cmd) + 1):
        out += b"\x1b[D" * shown + cmd[:i].encode() + b"\x1b[K"; shown = i
    return out

class Hmp(unittest.TestCase):
    def test_output_strips_readline_echo(self):
        cmd = "device_add usb-host,vendorid=0x1a86,productid=0x7523,id=winplug-1a86-7523,bus=xhci.0"
        # Success: nothing but the echo comes back.
        self.assertEqual(w.hmp_output(readline_echo(cmd) + b"\r\n(qemu) ", cmd), "")
        # An error after the echo survives intact.
        raw = readline_echo(cmd) + b"\r\nDuplicate device ID 'winplug-1a86-7523'\r\n(qemu) "
        self.assertEqual(w.hmp_output(raw, cmd), "Duplicate device ID 'winplug-1a86-7523'")
        # A monitor that echoes plainly, or not at all.
        self.assertEqual(w.hmp_output(cmd.encode() + b"\r\nBus 'xhci.0' not found\r\n(qemu) ", cmd), "Bus 'xhci.0' not found")
        self.assertEqual(w.hmp_output(b"Bus 'xhci.0' not found\r\n(qemu) ", cmd), "Bus 'xhci.0' not found")
        # Multi-line output keeps every line.
        usb = ("  Device 0.1, Port 1, Speed 480 Mb/s, Product QEMU USB Tablet, ID: usb-tablet\r\n"
               "  Device 0.2, Port 2, Speed 12 Mb/s, Product USB2.0-Serial, ID: winplug-1a86-7523\r\n")
        out = w.hmp_output(readline_echo("info usb") + b"\r\n" + usb.encode() + b"(qemu) ", "info usb")
        self.assertEqual(w.parse_info_usb(out), {"usb-tablet", "winplug-1a86-7523"})
        self.assertEqual(out.count("\n"), 1)

    def test_output_on_a_real_qemu_echo(self):
        # Captured from the QEMU behind dockur/windows on 2026-09-05: the
        # reply to a device_add that succeeded -- 14 KB of redraw, no output.
        with open(os.path.join(here, "fixtures", "hmp-echo-device_add.bin"), "rb") as f:
            raw = f.read()
        cmd = "device_add usb-host,vendorid=0x32ac,productid=0x001d,id=winplug-32ac-001d,bus=xhci.0"
        self.assertTrue(raw.endswith(cmd.encode() + b"\x1b[K"))
        self.assertEqual(w.hmp_output(raw + b"\r\n(qemu) ", cmd), "")
        self.assertEqual(w.hmp_output(raw + b"\r\nDevice 'winplug-32ac-001d' not found\r\n(qemu) ", cmd),
                         "Device 'winplug-32ac-001d' not found")

    def test_hmp_end_to_end_against_a_readline_monitor(self):
        d = tempfile.mkdtemp(); path = os.path.join(d, "monitor.sock")
        srv = socket.socket(socket.AF_UNIX); srv.bind(path); srv.listen(2)
        def serve(reply):
            c, _ = srv.accept()
            c.sendall(b"QEMU 10.0.0 monitor - type 'help' for more information\r\n(qemu) ")
            buf = b""
            while b"\n" not in buf:
                buf += c.recv(4096)
            cmd = buf.split(b"\n", 1)[0].decode()
            c.sendall(readline_echo(cmd) + b"\r\n" + reply + b"(qemu) ")
            c.close()
        cmd = "device_del winplug-1a86-7523"
        t = threading.Thread(target=serve, args=(b"",)); t.start()
        self.assertEqual(w.hmp(path, cmd, timeout=3), ""); t.join()
        t = threading.Thread(target=serve, args=(b"Device 'winplug-1a86-7523' not found\r\n",)); t.start()
        self.assertEqual(w.hmp(path, cmd, timeout=3), "Device 'winplug-1a86-7523' not found"); t.join()
        srv.close()
        with self.assertRaises(w.HmpError):
            w.hmp(path, "info usb", timeout=1)                 # nobody listening
        with self.assertRaises(w.HmpError):
            w.hmp(path, "info usb\nquit", timeout=1)           # never send a second line

    def monitor(self, serve):
        """A monitor socket whose one connection is handled by serve(conn)."""
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d, True)
        path = os.path.join(d, "monitor.sock")
        srv = socket.socket(socket.AF_UNIX); srv.bind(path); srv.listen(1); self.addCleanup(srv.close)
        def run():
            c, _ = srv.accept()
            try:
                serve(c)
            except OSError:
                pass                                           # hmp() hung up on it, as it should
            finally:
                c.close()
        t = threading.Thread(target=run, daemon=True); t.start()
        self.addCleanup(t.join, 5)
        return path

    def test_hmp_gives_up_on_a_monitor_that_never_stops_sending(self):
        # Every recv succeeds at once, so a per-read timeout never fires: only
        # the byte cap ends this one.
        def flood(c):
            c.sendall(b"QEMU monitor\r\n(qemu) ")
            while True:
                c.sendall(b"x" * 65536)
        self.addCleanup(setattr, w, "HMP_MAX_BYTES", w.HMP_MAX_BYTES)
        w.HMP_MAX_BYTES = 256 * 1024
        t0 = time.monotonic()
        with self.assertRaises(w.HmpError) as e:
            w.hmp(self.monitor(flood), "info usb", timeout=30)
        self.assertIn("more than", str(e.exception))
        self.assertLess(time.monotonic() - t0, 10)

    def test_hmp_timeout_is_for_the_whole_exchange(self):
        # A byte every 50 ms keeps each read alive for ever; the deadline is
        # on the exchange.
        def drip(c):
            c.sendall(b"QEMU monitor\r\n(qemu) ")
            while True:
                c.sendall(b"."); time.sleep(0.05)
        t0 = time.monotonic()
        with self.assertRaises(w.HmpError) as e:
            w.hmp(self.monitor(drip), "info usb", timeout=0.6)
        self.assertRegex(str(e.exception), "in time|timed out")
        self.assertLess(time.monotonic() - t0, 3)

    def test_parse_info_usb(self):
        txt = ("  Device 0.1, Port 1, Speed 480 Mb/s, Product QEMU USB Tablet, ID: usb-tablet\n"
               "  Device 0.2, Port 2, Speed 12 Mb/s, Product USB2.0-Serial, ID: winplug-1a86-7523\n")
        self.assertEqual(w.parse_info_usb(txt), {"usb-tablet", "winplug-1a86-7523"})
        self.assertEqual(w.parse_info_usb(""), set())

    def test_classify_docker_failure(self):
        # Docker 29 lower-cases this; older Docker capitalised it. Both = off.
        self.assertEqual(w.classify_docker_failure("Error: no such object: omarchy-windows"), ("absent", ""))
        self.assertEqual(w.classify_docker_failure("Error: No such object: omarchy-windows"), ("absent", ""))
        self.assertEqual(w.classify_docker_failure("Error: No such container: omarchy-windows"), ("absent", ""))
        self.assertEqual(w.classify_docker_failure("Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?"),
                         ("unknown", "docker daemon not running"))
        self.assertEqual(w.classify_docker_failure("permission denied while trying to connect")[0], "unknown")
        self.assertEqual(w.classify_docker_failure("weird failure")[1], "weird failure")

    def test_ids(self):
        self.assertEqual(w.qemu_id("1a86:7523"), "winplug-1a86-7523")
        self.assertEqual(w.Daemon.normalize_key("0x1A86:0X7523"), "1a86:7523")
        self.assertIsNone(w.Daemon.normalize_key("nope"))
        self.assertIsNone(w.Daemon.normalize_key(None))

class Sysfs(unittest.TestCase):
    def make(self, root, name, **attrs):
        d = os.path.join(root, name); os.makedirs(d)
        for k, v in attrs.items():
            with open(os.path.join(d, k), "w") as f:
                f.write(v + "\n")
        return d

    def test_enumerate_skips_hubs_and_interfaces(self):
        with tempfile.TemporaryDirectory() as root:
            self.make(root, "usb3", idVendor="1d6b", idProduct="0003", bDeviceClass="09")
            self.make(root, "3-1", idVendor="1d6b", idProduct="0002", bDeviceClass="09")
            d = self.make(root, "3-7", idVendor="1a86", idProduct="7523", bDeviceClass="ff",
                          manufacturer="QinHeng", product="USB2.0-Serial", busnum="3", devnum="9", speed="12")
            os.makedirs(os.path.join(d, "3-7:1.0")); os.symlink("../../../../bus/usb/drivers/ch341", os.path.join(d, "3-7:1.0", "driver"))
            self.make(root, "3-7:1.0", idVendor="zzzz", idProduct="0000")   # interface dir at top level
            self.make(root, "3-8", idVendor="1a86", idProduct="7523", bDeviceClass="ff", product="USB2.0-Serial", busnum="3", devnum="10")
            devs = w.enumerate_usb(root)
            self.assertEqual(set(devs), {"1a86:7523"})
            e = devs["1a86:7523"]
            self.assertEqual(e["name"], "QinHeng USB2.0-Serial")
            self.assertEqual(e["drivers"], ["ch341"])
            self.assertIn("serial", e["tags"])
            self.assertEqual(e["count"], 2)
            self.assertEqual((e["bus"], e["dev"], e["port"]), (3, 9, "7"))

    def test_enumerate_skips_what_it_cannot_read(self):
        # A device that vanishes (or cannot be read) mid-scan must not take
        # the whole scan, and with it the daemon, down.
        if os.geteuid() == 0:
            self.skipTest("root can read anything")
        with tempfile.TemporaryDirectory() as root:
            self.make(root, "3-7", idVendor="1a86", idProduct="7523", bDeviceClass="ff", product="ok", busnum="3", devnum="9")
            # Attributes readable, directory not listable: the attribute reads
            # succeed and the interface scan raises, which is the OSError path.
            bad = self.make(root, "3-8", idVendor="0403", idProduct="6001", bDeviceClass="00", product="gone", busnum="3", devnum="10")
            os.chmod(bad, 0o111)
            try:
                self.assertRaises(OSError, w._usb_entry, root, "3-8")
                devs = w.enumerate_usb(root)
            finally:
                os.chmod(bad, 0o755)
            self.assertEqual(set(devs), {"1a86:7523"})
            self.assertIsNone(w._usb_entry(root, "3-9"))       # a name that is not there at all
            self.assertIsNotNone(w._usb_entry(root, "3-7"))

    def test_a_device_going_away_is_not_a_half_device(self):
        # Mid-unplug the attributes vanish one by one.  What is left must be
        # "no device" for that tick, never a device on bus 0 that the VM
        # "cannot see" (which showed as "restart Windows" for a moment).
        with tempfile.TemporaryDirectory() as root:
            self.make(root, "3-7", idVendor="1a86", idProduct="7523", bDeviceClass="ff", product="going")
            self.assertIsNone(w._usb_entry(root, "3-7"))
            d = self.make(root, "3-8", idVendor="1a86", idProduct="7524", bDeviceClass="ff", product="ok", busnum="3", devnum="9")
            # An interface whose driver link breaks under us is skipped, not fatal.
            os.makedirs(os.path.join(d, "3-8:1.0")); os.symlink("/nonexistent/drivers/x", os.path.join(d, "3-8:1.0", "driver"))
            e = w._usb_entry(root, "3-8")
            self.assertEqual((e["bus"], e["dev"], e["drivers"]), (3, 9, ["x"]))

    def test_store_survives_garbage(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "state.json")
            for text in ("", "[]", "{\"assigned\": 3}", "{\"assigned\": {\"1a86:7523\": \"x\", \"zz\": {}}}", "not json"):
                with open(p, "w") as f:
                    f.write(text)
                st = w.Store(p)
                self.assertEqual(st.assigned, {})
                # Not our shape at all: unusable (and left for a good list to
                # overwrite).  Our shape with garbage entries: just empty.
                self.assertEqual(st.unusable, "1a86" not in text, text)
                self.assertTrue(os.path.exists(p))
            with open(p, "w") as f:
                f.write("{\"assigned\": {\"1a86:7523\": {\"name\": \"dongle\"}}}")
            st = w.Store(p)
            self.assertEqual(list(st.assigned), ["1a86:7523"])
            self.assertFalse(st.unusable)
            os.unlink(p)
            self.assertFalse(w.Store(p).unusable)             # no file at all is a fresh start
            # Entries of the right shape but wrong content are made harmless,
            # not passed on to the panel and the sort in state_message.
            with open(p, "w") as f:
                json.dump({"assigned": {"1a86:7523": {"name": 42, "added": "x"}, "0403:6001": {"name": "\x00ok\n", "added": 5},
                                        "zzzz:0000": {"name": "no"}, "1111:2222": "not a dict"}}, f)
            st = w.Store(p)
            self.assertEqual(st.assigned, {"1a86:7523": {"name": "1a86:7523", "added": 0.0}, "0403:6001": {"name": "ok", "added": 5.0}})

    def test_store_remembers_a_failed_save(self):
        with tempfile.TemporaryDirectory() as d:
            st = w.Store(os.path.join(d, "state.json"))
            st.assigned["1a86:7523"] = {"name": "x", "added": 0}
            self.assertTrue(st.save()); self.assertFalse(st.unsaved)
            os.chmod(d, 0o500)
            try:
                if os.geteuid() != 0:
                    self.assertFalse(st.save()); self.assertTrue(st.unsaved)
            finally:
                os.chmod(d, 0o700)
            self.assertTrue(st.save()); self.assertFalse(st.unsaved)

    def test_real_sysfs_does_not_crash(self):
        devs = w.enumerate_usb("/sys/bus/usb/devices")
        for e in devs.values():
            self.assertRegex(e["key"], r"^[0-9a-f]{4}:[0-9a-f]{4}$")

class Launcher(unittest.TestCase):
    def daemon(self, d, conf_text=None):
        conf = os.path.join(d, "winplug.conf")
        if conf_text is not None:
            with open(conf, "w") as f:
                f.write(conf_text)
        os.environ["WINPLUG_NO_UDEV"] = "1"
        cfg = w.Config(conf)
        cfg.socket = os.path.join(d, "run", "winplug.sock")
        cfg.state = os.path.join(d, "state.json")
        dm = w.Daemon(cfg)
        self.addCleanup(os.close, dm.wake_r)
        self.addCleanup(os.close, dm.wake_w)
        return cfg, dm

    def client(self, dm):
        """A connected client as the daemon sees it, and our end of it."""
        c, peer = socket.socketpair()
        dm.clients[c] = {"buf": b""}
        self.addCleanup(c.close)
        self.addCleanup(peer.close)
        peer.settimeout(2)
        return c, peer

    def replies(self, peer):
        return [m for m in (json.loads(l) for l in peer.recv(65536).decode().split("\n") if l) if m.get("type") == "reply"]

    def test_tool_trusted(self):
        self.assertTrue(w.tool_trusted("/usr/bin/env"))       # root-owned, 0755, in root-owned dirs
        with tempfile.NamedTemporaryFile(delete=False) as f:
            mine = f.name
        os.chmod(mine, 0o755)
        self.assertFalse(w.tool_trusted(mine))                 # ours: never run as root
        os.unlink(mine)
        self.assertFalse(w.tool_trusted("/nonexistent/omarchy-windows-vm"))

    def test_job_argv(self):
        with tempfile.TemporaryDirectory() as d:
            cfg, dm = self.daemon(d)
            cfg.uid = 1000
            cfg.vm_runner = "direct"
            argv = dm.job_argv("up")
            self.assertEqual(argv[:2], ["env", "-i"])
            self.assertIn("PKEXEC_UID=1000", argv)
            self.assertEqual(argv[-3:], ["/usr/bin/omarchy-windows-vm", "__priv", "up"])
            cfg.vm_runner = "systemd-run"
            argv = dm.job_argv("down")
            self.assertEqual(argv[0], "systemd-run")
            self.assertIn("--wait", argv); self.assertIn("--pipe", argv)
            self.assertIn("--setenv=PKEXEC_UID=1000", argv)
            self.assertIn("RuntimeMaxSec=%d" % w.VM_JOB_TIMEOUT["down"], argv)
            self.assertEqual(argv[-3:], ["/usr/bin/omarchy-windows-vm", "__priv", "down"])

    def read(self, path):
        with open(path) as f:
            return f.read()

    def test_write_autostart(self):
        with tempfile.TemporaryDirectory() as d:
            cfg, dm = self.daemon(d, "[winplug]\nuser = someone\n# a comment\nautostart = false\nusb_bus = xhci.0\n")
            self.assertFalse(cfg.autostart)
            self.assertEqual(dm.write_autostart(True), "")
            text = self.read(cfg.path)
            self.assertIn("autostart = true\n", text)
            self.assertIn("user = someone\n", text)
            self.assertIn("# a comment\n", text)
            self.assertNotIn("autostart = false", text)
            self.assertTrue(cfg.autostart)
            self.assertTrue(w.Config(cfg.path).autostart)
            # Without the key it goes right under the section header.
            with open(cfg.path, "w") as f:
                f.write("[winplug]\nuser = someone\n")
            self.assertEqual(dm.write_autostart(True), "")
            self.assertEqual(self.read(cfg.path), "[winplug]\nautostart = true\nuser = someone\n")
            # No config file at all.
            os.unlink(cfg.path)
            self.assertEqual(dm.write_autostart(False), "")
            self.assertEqual(self.read(cfg.path), "[winplug]\nautostart = false\n")
            self.assertFalse(os.path.exists(cfg.path + ".winplug.tmp"))

    def test_same_job_twice_answers_both(self):
        # Two "start" requests while one start is under way (autostart plus a
        # click, or two clicks): both get the one job's answer, nobody gets
        # "already being started".
        with tempfile.TemporaryDirectory() as d:
            cfg, dm = self.daemon(d)
            cfg.uid = os.getuid(); cfg.vm_runner = "direct"; cfg.vm_tool = "/usr/bin/true"
            cfg.container_pid_override = "2147483647"; cfg.compose = os.path.join(d, "none.yml")
            dm.launcher_ok = True
            a, a_peer = self.client(dm); b, b_peer = self.client(dm)
            self.assertEqual(dm.start_job("up", a, 1), "")
            self.assertEqual(dm.start_job("up", b, 2), "")
            self.assertEqual(dm.start_job("down", b, 3), "Windows is already being started")
            dm.job["thread"].join(10)
            dm.finish_job()
            self.assertIsNone(dm.job)
            for peer, rid in ((a_peer, 1), (b_peer, 2)):
                self.assertEqual([(m["ok"], m["id"]) for m in self.replies(peer)], [(True, rid)])

    def test_handle_never_raises(self):
        with tempfile.TemporaryDirectory() as d:
            cfg, dm = self.daemon(d)
            c, peer = self.client(dm)
            dm.store.save = lambda: (_ for _ in ()).throw(RuntimeError("disk on fire"))
            dm.handle(c, {"cmd": "attach", "key": "1a86:7523", "id": 7})
            m = self.replies(peer)[0]
            self.assertEqual((m["ok"], m["id"]), (False, 7))
            self.assertIn("disk on fire", m["error"])
            # What the daemon believes and what it reports still agree.
            snap = {e["key"]: e["assigned"] for e in dm.state_message()["devices"]}
            self.assertEqual(snap.get("1a86:7523", False), "1a86:7523" in dm.store.assigned)

    def test_a_deeply_nested_request_is_a_bad_request_not_a_crash(self):
        # json.loads raises RecursionError, not ValueError, when the nesting
        # outruns the parser's stack.  That fits under the 1 MiB line cap, and
        # it must come back as a reply like any other malformed line.
        with tempfile.TemporaryDirectory() as d:
            cfg, dm = self.daemon(d)
            c, peer = self.client(dm)
            nested = b"[" * 300_000 + b"]" * 300_000
            self.assertLess(len(nested) + 1, 1 << 20)
            dm.clients[c]["buf"] = nested
            peer.sendall(b"\n")
            dm.read_client(c)                                    # must not raise
            self.assertIn(c, dm.clients)
            m = self.replies(peer)[0]
            self.assertFalse(m["ok"])
            self.assertTrue(m["error"].startswith("bad request:"), m["error"])
            self.assertEqual(dm.clients[c]["buf"], b"")
            # The daemon is still a daemon: a good request right after is served.
            peer.sendall(b'{"cmd":"ping","id":9}\n')
            dm.read_client(c)
            self.assertEqual([(r["id"], r["ok"]) for r in self.replies(peer)], [(9, True)])

    def test_request_ids_are_short_strings_or_integers(self):
        with tempfile.TemporaryDirectory() as d:
            cfg, dm = self.daemon(d)
            c, peer = self.client(dm)
            for rid in (0, -3, 2 ** 53, "", "a" * w.MAX_ID_CHARS, None):
                self.assertTrue(dm.valid_id(rid), rid)
            for rid in (True, 1.5, 2 ** 53 + 1, "a" * (w.MAX_ID_CHARS + 1), [1], {"a": 1}):
                self.assertFalse(dm.valid_id(rid), rid)
                dm.handle(c, {"cmd": "ping", "id": rid})
                m = self.replies(peer)[0]
                self.assertFalse(m["ok"]); self.assertNotIn("id", m)
                self.assertTrue(m["error"].startswith("bad request: id"), m["error"])
            dm.handle(c, {"cmd": "ping", "id": "abc"})
            self.assertEqual([(m["ok"], m["id"]) for m in self.replies(peer)], [(True, "abc")])

    def test_waiters_for_a_job_are_deduplicated_and_bounded(self):
        with tempfile.TemporaryDirectory() as d:
            cfg, dm = self.daemon(d)
            t = threading.Thread(target=lambda: None); t.start(); t.join()
            a, a_peer = self.client(dm)
            dm.job = {"kind": "up", "waiters": [(a, 1)], "result": None, "started": time.monotonic(), "thread": t}
            # The same question again is the same waiter.
            for _ in range(50):
                self.assertEqual(dm.start_job("up", a, 1), "")
            self.assertEqual(dm.job["waiters"], [(a, 1)])
            # One connection gets a few, then is told no.
            for rid in range(2, w.MAX_JOB_WAITERS_PER_CLIENT + 1):
                self.assertEqual(dm.start_job("up", a, rid), "")
            self.assertIn("too many", dm.start_job("up", a, 999))
            self.assertEqual(len(dm.job["waiters"]), w.MAX_JOB_WAITERS_PER_CLIENT)
            # And so is everybody, once the list is full.
            others = [self.client(dm)[0] for _ in range(w.MAX_JOB_WAITERS - len(dm.job["waiters"]))]
            for o in others:
                self.assertEqual(dm.start_job("up", o, None), "")
            late, late_peer = self.client(dm)
            self.assertIn("too many", dm.start_job("up", late, None))
            self.assertEqual(len(dm.job["waiters"]), w.MAX_JOB_WAITERS)
            # Through the front door the refusal is a reply, and the job goes on.
            dm.vm.refresh = lambda now: None
            dm.vm.installed = True; dm.vm.status = "absent"
            dm.handle(late, {"cmd": "vm_up", "id": 5})
            m = self.replies(late_peer)[0]
            self.assertEqual((m["ok"], m["id"]), (False, 5)); self.assertIn("too many", m["error"])
            self.assertIsNotNone(dm.job)
            # Everyone who was let in is answered when it ends.
            dm.job["result"] = (True, "", 0)
            dm.tick = lambda: None
            dm.finish_job()
            self.assertEqual(sorted(m["id"] for m in self.replies(a_peer)), list(range(1, w.MAX_JOB_WAITERS_PER_CLIENT + 1)))

    def test_a_flood_of_requests_in_one_read_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            cfg, dm = self.daemon(d)
            c, peer = self.client(dm)
            n = w.MAX_REQUESTS_PER_READ
            peer.sendall(b'{"cmd":"ping"}\n' * (n + 50))
            dm.read_client(c)
            self.assertNotIn(c, dm.clients)
            got = self.replies(peer)
            self.assertEqual([m["ok"] for m in got], [True] * n + [False])
            self.assertEqual(got[-1]["error"], "too many requests at once")
            # Up to the limit is ordinary pipelining.
            c, peer = self.client(dm)
            peer.sendall(b'{"cmd":"ping"}\n' * n)
            dm.read_client(c)
            self.assertIn(c, dm.clients)
            self.assertEqual(len(self.replies(peer)), n)

    def test_buffered_input_is_bounded_per_client_and_in_all(self):
        with tempfile.TemporaryDirectory() as d:
            cfg, dm = self.daemon(d)
            c, peer = self.client(dm)
            dm.clients[c]["buf"] = b"x" * w.CLIENT_MAX_BUFFER
            peer.sendall(b"x")
            dm.read_client(c)
            self.assertNotIn(c, dm.clients)
            self.assertEqual(self.replies(peer)[0]["error"], "request too long")
            # Several clients each under their own cap, too much together:
            # the one that pushes it over is the one that goes.
            held = [self.client(dm) for _ in range(w.TOTAL_MAX_BUFFER // w.CLIENT_MAX_BUFFER)]
            for hc, _ in held:
                dm.clients[hc]["buf"] = b"x" * w.CLIENT_MAX_BUFFER
            c, peer = self.client(dm)
            peer.sendall(b"x")
            dm.read_client(c)
            self.assertNotIn(c, dm.clients)
            self.assertEqual(self.replies(peer)[0]["error"], "too much input pending")
            self.assertTrue(all(hc in dm.clients for hc, _ in held))

    def test_connections_are_bounded(self):
        with tempfile.TemporaryDirectory() as d:
            cfg, dm = self.daemon(d)
            dm.state_message = lambda: {"type": "state"}
            path = os.path.join(d, "l.sock")
            lst = socket.socket(socket.AF_UNIX); lst.bind(path); lst.listen(8); lst.setblocking(False)
            self.addCleanup(lst.close)
            dm.listener = lst
            peers = []
            for _ in range(w.MAX_CLIENTS + 1):
                p = socket.socket(socket.AF_UNIX); p.connect(path); p.settimeout(2); peers.append(p)
                self.addCleanup(p.close)
                dm.accept()
            self.assertEqual(len(dm.clients), w.MAX_CLIENTS)
            m = json.loads(peers[-1].recv(4096).decode())
            self.assertEqual((m["ok"], m["error"]), (False, "too many connections"))
            self.assertEqual(peers[-1].recv(4096), b"")          # and closed
            for c in list(dm.clients): dm.drop(c)

    def test_job_output_is_kept_by_its_tail_only(self):
        # 3 MB on each stream: all of it is read (the tool is not blocked on a
        # full pipe), a few KB are kept, and the last lines are still the last.
        code = ("import sys\n"
                "for i in range(60000):\n"
                "    sys.stdout.write('out %06d %s\\n' % (i, 'x' * 40)); sys.stderr.write('err %06d %s\\n' % (i, 'y' * 40))\n"
                "sys.exit(3)\n")
        rc, out, err = w.run_bounded([sys.executable, "-c", code], 30)
        self.assertEqual(rc, 3)
        self.assertLessEqual(len(out), w.JOB_OUTPUT_KEEP); self.assertLessEqual(len(err), w.JOB_OUTPUT_KEEP)
        self.assertTrue(out.rstrip().split("\n")[-1].startswith("out 059999"))
        self.assertTrue(err.rstrip().split("\n")[-1].startswith("err 059999"))
        # Quiet tools and failures to start are as before.
        self.assertEqual(w.run_bounded(["/usr/bin/true"], 10), (0, "", ""))
        with self.assertRaises(OSError):
            w.run_bounded(["/nonexistent/tool"], 10)

    def test_job_that_talks_for_ever_is_killed_at_the_timeout(self):
        code = "import sys, time\nwhile True:\n    sys.stdout.write('x' * 4096); sys.stdout.flush()\n"
        t0 = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            w.run_bounded([sys.executable, "-c", code], 0.5)
        self.assertLess(time.monotonic() - t0, 5)

    def test_failed_job_reports_the_last_lines_and_clears_the_job(self):
        with tempfile.TemporaryDirectory() as d:
            cfg, dm = self.daemon(d)
            cfg.container_pid_override = "2147483647"; cfg.compose = os.path.join(d, "none.yml")
            tool = os.path.join(d, "tool")
            with open(tool, "w") as f:
                f.write("#!/bin/sh\nfor i in 1 2 3 4 5 6 7 8 9; do echo line $i; done\necho boom >&2\nexit 4\n")
            os.chmod(tool, 0o755)
            c, peer = self.client(dm)
            job = {"kind": "up", "waiters": [(c, 1)], "result": None, "started": time.monotonic()}
            dm.job = job
            dm.run_job(job, [tool])
            self.assertEqual(job["result"], (False, "line 5\nline 6\nline 7\nline 8\nline 9\nboom", 4))
            dm.finish_job()
            self.assertIsNone(dm.job)
            m = self.replies(peer)[0]
            self.assertEqual((m["ok"], m["id"]), (False, 1)); self.assertTrue(m["error"].endswith("boom"))

    def test_refused_add_is_retried_slowly_and_forgotten_on_detach(self):
        # After QEMU refuses a device, the daemon waits ADD_RETRY_SECONDS
        # before asking again -- but a take-back or a replug starts afresh.
        with tempfile.TemporaryDirectory() as d:
            cfg, dm = self.daemon(d)
            now = 1000.0
            dm.note_add_failure("1a86:7523", "USB device not found", now)
            until, err = dm.add_failed["1a86:7523"]
            self.assertEqual((until, err), (now + w.ADD_RETRY_SECONDS, "USB device not found"))
            dm.store.assigned["1a86:7523"] = {"name": "x", "added": 0}
            c, peer = self.client(dm)
            dm.handle(c, {"cmd": "detach", "key": "1a86:7523"})
            self.assertNotIn("1a86:7523", dm.add_failed)

    def fake_monitor(self, dm, in_guest):
        """A monitor that lists `in_guest` (qemu ids) and records commands."""
        sent = []
        def hmp(path, command, timeout=5.0):
            sent.append(command)
            if command == "info usb":
                return "\n".join("  Device 0.%d, Port 1, Speed 12 Mb/s, Product x, ID: %s" % (i, q) for i, q in enumerate(in_guest, 1))
            return ""
        self.addCleanup(setattr, w, "hmp", w.hmp)
        w.hmp = hmp
        cfg = dm.cfg
        cfg.container_pid_override = str(os.getpid())
        cfg.monitor_override = os.path.join(os.path.dirname(cfg.state), "monitor.sock")
        open(cfg.monitor_override, "w").close()
        dm.vm.refresh(time.monotonic())
        self.assertTrue(dm.vm.running and dm.vm.monitor)
        return sent

    def test_unusable_state_adopts_what_is_in_windows(self):
        # A state file that cannot be read must never end in device_del of
        # everything that is in Windows (it may be mid-flash): the devices
        # found there come back onto the list instead.
        with tempfile.TemporaryDirectory() as d:
            cfg, dm = self.daemon(d)
            with open(cfg.state, "w") as f:
                f.write("{corrupt")
            dm.store.load()
            self.assertTrue(dm.store.unusable)
            sent = self.fake_monitor(dm, ["winplug-1a86-7523", "winplug-0403-6001", "usb-tablet"])
            dm.reconcile()
            self.assertFalse([c for c in sent if c.startswith("device_del")], sent)
            self.assertEqual(set(dm.store.assigned), {"1a86:7523", "0403:6001"})
            self.assertEqual(dm.status["1a86:7523"], "attached")
            self.assertFalse(dm.store.unusable)                 # a good list was written
            self.assertEqual(set(w.Store(cfg.state).assigned), {"1a86:7523", "0403:6001"})
            # From now on the audit is back to normal: an unassign takes effect.
            dm.store.assigned.pop("0403:6001"); dm.store.save()
            dm.last_poll = 0; dm.reconcile()
            self.assertIn("device_del winplug-0403-6001", sent)

    def test_stale_audit_waits_while_the_list_cannot_be_saved(self):
        with tempfile.TemporaryDirectory() as d:
            cfg, dm = self.daemon(d)
            sent = self.fake_monitor(dm, ["winplug-1a86-7523"])
            dm.store.unsaved = True
            dm.reconcile()
            self.assertFalse([c for c in sent if c.startswith("device_del")], sent)
            dm.store.unsaved = False
            dm.last_poll = 0; dm.reconcile()
            self.assertIn("device_del winplug-1a86-7523", sent)

    # -- replug: QEMU's device is tied to one node ---------------------------

    def replug_rig(self, d, drivers=("usb-storage",), devnum=9):
        """A daemon over a fake sysfs holding one assigned stick, and a QEMU
        that answers like the real one.  Returns (dm, q); q.sent is every
        monitor command, q.qdevs maps qemu id -> node ("" = by vendor:product)."""
        cfg, dm = self.daemon(d)
        cfg.sysfs = os.path.join(d, "sys")
        self.plug(cfg, devnum, drivers)
        dm.store.assigned["1609:3a04"] = {"name": "stick", "added": 0}
        class Q: pass
        q = Q(); q.sent = []; q.qdevs = {}; q.refuse = ""; q.has_hostdevice = True; q.has_qom_get = True
        def hmp(path, command, timeout=5.0):
            q.sent.append(command)
            if command == "info usb":
                return "\n".join("  Device 0.0, Port 1, Speed 1.5 Mb/s, Product USB Host Device, ID: %s" % i for i in q.qdevs)
            m = re.fullmatch(r"device_add usb-host,(?:hostdevice=(\S+?)|vendorid=\S+?),id=([\w-]+),bus=xhci.0", command)
            if m:
                if m.group(1) and not q.has_hostdevice: return "Error: Property 'usb-host.hostdevice' not found"
                if q.refuse: return q.refuse
                if m.group(2) in q.qdevs: return "Duplicate device ID '%s'" % m.group(2)
                q.qdevs[m.group(2)] = m.group(1) or ""
                return ""
            m = re.fullmatch(r"device_del ([\w-]+)", command)
            if m:
                return "" if q.qdevs.pop(m.group(1), None) is not None else "Device '%s' not found" % m.group(1)
            m = re.fullmatch(r"qom-get /machine/peripheral/([\w-]+) hostdevice", command)
            if m:
                return '"%s"' % q.qdevs[m.group(1)] if q.has_qom_get else "unknown command: 'qom-get'"
            raise AssertionError("unexpected monitor command: " + command)
        self.addCleanup(setattr, w, "hmp", w.hmp)
        w.hmp = hmp
        cfg.container_pid_override = str(os.getpid())
        cfg.monitor_override = os.path.join(d, "monitor.sock")
        open(cfg.monitor_override, "w").close()
        dm.vm.refresh(time.monotonic())
        return dm, q

    def plug(self, cfg, devnum, drivers=("usb-storage",), name="3-3"):
        dev = os.path.join(cfg.sysfs, name)
        shutil.rmtree(dev, ignore_errors=True)
        os.makedirs(dev)
        for k, v in dict(idVendor="1609", idProduct="3a04", bDeviceClass="00", busnum="3", devnum=str(devnum)).items():
            with open(os.path.join(dev, k), "w") as f:
                f.write(v + "\n")
        for n, drv in enumerate(drivers):
            os.makedirs(os.path.join(dev, "%s:1.%d" % (name, n)))
            os.symlink("../../drivers/" + drv, os.path.join(dev, "%s:1.%d" % (name, n), "driver"))

    def changes(self, q):
        return [c for c in q.sent if c.startswith("device_")]

    def test_a_device_is_added_by_its_node(self):
        with tempfile.TemporaryDirectory() as d:
            dm, q = self.replug_rig(d)
            dm.reconcile()
            self.assertEqual(self.changes(q), ["device_add usb-host,hostdevice=/dev/bus/usb/003/009,id=winplug-1609-3a04,bus=xhci.0"])
            dm.reconcile()
            self.assertEqual(dm.status["1609:3a04"], "attached")

    def test_a_replugged_device_is_swapped_in(self):
        # What the real VM did: after a replug QEMU kept an empty usb-host
        # device, `info usb` went on listing it, and the stick sat on Linux
        # while the panel said "In Windows".
        with tempfile.TemporaryDirectory() as d:
            dm, q = self.replug_rig(d)
            dm.reconcile(); dm.reconcile()
            self.assertEqual(dm.status["1609:3a04"], "attached")
            shutil.rmtree(os.path.join(dm.cfg.sysfs, "3-3"))
            dm.last_poll = 0; dm.reconcile()
            self.assertEqual(dm.status["1609:3a04"], "unplugged")
            self.assertEqual(len(self.changes(q)), 1, "an unplugged device's qdev is not removed on a guess")
            self.plug(dm.cfg, 10)
            dm.reconcile()                      # no udev event, no poll due: sysfs alone shows the move
            self.assertEqual(self.changes(q)[1:], ["device_del winplug-1609-3a04",
                             "device_add usb-host,hostdevice=/dev/bus/usb/003/010,id=winplug-1609-3a04,bus=xhci.0"])
            self.assertNotEqual(dm.status["1609:3a04"], "attached")
            dm.reconcile()
            self.assertEqual(dm.status["1609:3a04"], "attached")
            dm.last_poll = 0; dm.reconcile(); dm.last_poll = 0; dm.reconcile()
            self.assertEqual(len(self.changes(q)), 3, "an attached device is left alone")

    def test_a_restarted_helper_asks_qemu_which_node_it_holds(self):
        with tempfile.TemporaryDirectory() as d:
            dm, q = self.replug_rig(d, drivers=())          # a device Linux has no driver for
            q.qdevs["winplug-1609-3a04"] = "/dev/bus/usb/003/009"       # added by the helper's previous life
            dm.reconcile()
            self.assertEqual((dm.status["1609:3a04"], self.changes(q)), ("attached", []))
            self.plug(dm.cfg, 10, drivers=())
            dm.reconcile()
            self.assertEqual(q.qdevs, {"winplug-1609-3a04": "/dev/bus/usb/003/010"})

    def test_a_device_added_by_vendor_and_product_is_judged_by_its_drivers(self):
        # From an older helper.  Linux drivers on the device: Windows does not
        # have it.  usbfs, or no driver at all: leave it alone, it may be
        # mid-flash.
        for drivers, swapped in ((("usb-storage",), True), (("usbfs",), False), ((), False)):
            with tempfile.TemporaryDirectory() as d:
                dm, q = self.replug_rig(d, drivers=drivers)
                q.qdevs["winplug-1609-3a04"] = ""
                dm.reconcile()
                self.assertEqual(bool(self.changes(q)), swapped, drivers)
                if swapped:
                    self.assertEqual(q.qdevs, {"winplug-1609-3a04": "/dev/bus/usb/003/009"})
                else:
                    self.assertEqual(dm.status["1609:3a04"], "attached")

    def test_a_qemu_that_cannot_say_is_never_guessed_at(self):
        with tempfile.TemporaryDirectory() as d:
            dm, q = self.replug_rig(d, drivers=())
            q.has_qom_get = False
            q.qdevs["winplug-1609-3a04"] = "/dev/bus/usb/003/001"
            dm.reconcile()
            self.assertEqual((dm.status["1609:3a04"], self.changes(q)), ("attached", []))
            def down(path, command, timeout=5.0):
                if command.startswith("qom-get"): raise w.HmpError("timed out")
                return "  Device 0.0, Port 1, Speed 1.5 Mb/s, Product USB Host Device, ID: winplug-1609-3a04"
            dm.qdev_node.clear(); w.hmp = down
            dm.last_poll = 0; dm.reconcile()
            self.assertEqual(dm.status["1609:3a04"], "attached")
            self.assertEqual(dm.qdev_node, {}, "a monitor hiccup is not an answer; ask again next time")

    def test_two_identical_devices_do_not_flap(self):
        with tempfile.TemporaryDirectory() as d:
            dm, q = self.replug_rig(d)
            self.plug(dm.cfg, 4, name="3-1")                 # sorts first, so it is "the" device
            q.qdevs["winplug-1609-3a04"] = "/dev/bus/usb/003/009"       # QEMU holds the other one
            dm.reconcile(); dm.last_poll = 0; dm.reconcile()
            self.assertEqual((dm.status["1609:3a04"], self.changes(q)), ("attached", []))

    def test_without_hostdevice_it_falls_back_to_vendor_and_product(self):
        with tempfile.TemporaryDirectory() as d:
            dm, q = self.replug_rig(d)
            q.has_hostdevice = False
            dm.reconcile()
            self.assertEqual(q.qdevs, {"winplug-1609-3a04": ""})
            self.assertFalse(dm.by_node)
            dm.reconcile(); dm.last_poll = 0; dm.reconcile()
            self.assertEqual(dm.status["1609:3a04"], "attached")
            self.assertEqual(len(self.changes(q)), 2, "no swapping without a way to add by node")
            # The next QEMU is asked afresh.
            dm.audited_pid = 0; q.qdevs.clear(); q.has_hostdevice = True
            dm.reconcile()
            self.assertEqual(q.qdevs, {"winplug-1609-3a04": "/dev/bus/usb/003/009"})

    # -- port follow: a device that restarts as another id ---------------------

    def plug_as(self, cfg, name, vid, pid, devnum, ifaces=()):
        """A device at port `name`; ifaces are (class, subclass, protocol, driver)."""
        dev = os.path.join(cfg.sysfs, name)
        shutil.rmtree(dev, ignore_errors=True)
        os.makedirs(dev)
        for k, v in dict(idVendor=vid, idProduct=pid, bDeviceClass="00", busnum="3", devnum=str(devnum)).items():
            with open(os.path.join(dev, k), "w") as f:
                f.write(v + "\n")
        for n, (cls, sub, proto, drv) in enumerate(ifaces):
            i = os.path.join(dev, "%s:1.%d" % (name, n))
            os.makedirs(i)
            for k, v in (("bInterfaceClass", cls), ("bInterfaceSubClass", sub), ("bInterfaceProtocol", proto)):
                with open(os.path.join(i, k), "w") as f:
                    f.write(v + "\n")
            if drv:
                os.symlink("../../drivers/" + drv, os.path.join(i, "driver"))

    def restart_rig(self, d):
        """The stick is in Windows on port 3-3, then leaves it."""
        dm, q = self.replug_rig(d, drivers=())
        dm.reconcile(); dm.reconcile()
        self.assertEqual(dm.status["1609:3a04"], "attached")
        shutil.rmtree(os.path.join(dm.cfg.sysfs, "3-3"))
        dm.udev_kick = True; dm.reconcile()
        self.assertEqual(dm.left_port.get("3-3", ("",))[0], "1609:3a04")
        return dm, q

    def test_a_device_that_restarts_as_a_bootloader_follows_it_to_windows(self):
        with tempfile.TemporaryDirectory() as d:
            dm, q = self.restart_rig(d)
            self.plug_as(dm.cfg, "3-3", "0483", "df11", 11, [("fe", "01", "02", "")])     # a DFU bootloader
            dm.udev_kick = True; dm.reconcile()
            self.assertIn("0483:df11", dm.store.assigned, "the newcomer on the port is assigned")
            self.assertIn("stick restarted", dm.store.assigned["0483:df11"]["name"])
            self.assertIn("device_add usb-host,hostdevice=/dev/bus/usb/003/011,id=winplug-0483-df11,bus=xhci.0",
                          self.changes(q))
            with open(dm.cfg.state) as f:
                self.assertIn("0483:df11", json.load(f)["assigned"], "and it is saved")
            # A HID bootloader that is not a keyboard or mouse follows too.
        with tempfile.TemporaryDirectory() as d:
            dm, q = self.restart_rig(d)
            self.plug_as(dm.cfg, "3-3", "1209", "beef", 12, [("03", "00", "00", "usbhid")])
            dm.udev_kick = True; dm.reconcile()
            self.assertIn("1209:beef", dm.store.assigned)

    def test_a_keyboard_mouse_or_stick_on_that_port_stays_on_linux(self):
        for ifaces in ([("03", "01", "01", "usbhid")], [("03", "01", "02", "usbhid")],
                       [("08", "06", "50", "usb-storage")], [("08", "06", "50", "")]):
            with tempfile.TemporaryDirectory() as d:
                dm, q = self.restart_rig(d)
                self.plug_as(dm.cfg, "3-3", "046d", "c31c", 11, ifaces)
                dm.udev_kick = True; dm.reconcile()
                self.assertNotIn("046d:c31c", dm.store.assigned, ifaces)
                self.assertEqual(dm.left_port, {}, "and the port is not watched any more")

    def test_follow_is_only_for_the_same_port_and_only_for_a_moment(self):
        with tempfile.TemporaryDirectory() as d:
            dm, q = self.restart_rig(d)
            self.plug_as(dm.cfg, "3-4", "0483", "df11", 11)                  # another port
            dm.udev_kick = True; dm.reconcile()
            self.assertNotIn("0483:df11", dm.store.assigned)
        with tempfile.TemporaryDirectory() as d:
            dm, q = self.restart_rig(d)
            dm.left_port["3-3"] = ("1609:3a04", time.monotonic() - dm.cfg.follow_seconds - 1)
            self.plug_as(dm.cfg, "3-3", "0483", "df11", 11)                  # too late
            dm.udev_kick = True; dm.reconcile()
            self.assertNotIn("0483:df11", dm.store.assigned)
        with tempfile.TemporaryDirectory() as d:
            dm, q = self.restart_rig(d)
            dm.cfg.follow_port = False                                       # switched off
            self.plug_as(dm.cfg, "3-3", "0483", "df11", 11)
            dm.udev_kick = True; dm.reconcile()
            self.assertNotIn("0483:df11", dm.store.assigned)

    def test_a_slow_restart_is_still_followed(self):
        # Seen with a real flash: a Bosch eBike display (108c:0155) came back
        # as its update-mode id 108c:0154 16 s after it left.  The limit was
        # 20 s then; it is follow_seconds now, 60 s unless the config says so.
        with tempfile.TemporaryDirectory() as d:
            dm, q = self.restart_rig(d)
            self.assertEqual(dm.cfg.follow_seconds, 60.0)
            key, _ = dm.left_port["3-3"]
            dm.left_port["3-3"] = (key, time.monotonic() - 45)               # 45 s ago
            self.plug_as(dm.cfg, "3-3", "108c", "0154", 16, [("03", "00", "00", "usbhid")])
            dm.udev_kick = True; dm.reconcile()
            self.assertIn("108c:0154", dm.store.assigned)

    def test_follow_seconds_comes_from_the_config(self):
        with tempfile.TemporaryDirectory() as d:
            cfg, dm = self.daemon(d, "[winplug]\nfollow_seconds = 5\n")
            self.assertEqual(cfg.follow_seconds, 5.0)
            cfg, dm = self.daemon(d, "[winplug]\nfollow_seconds = soon\n")
            self.assertEqual(cfg.follow_seconds, w.FOLLOW_SECONDS, "a wrong value falls back to the default")
            cfg, dm = self.daemon(d, "[winplug]\nfollow_seconds = 99999\n")
            self.assertEqual(cfg.follow_seconds, 600.0, "and it has an upper limit")

    def test_a_device_taken_back_is_not_followed(self):
        with tempfile.TemporaryDirectory() as d:
            dm, q = self.replug_rig(d, drivers=())
            dm.reconcile(); dm.reconcile()
            c, peer = self.client(dm)
            dm.handle(c, {"cmd": "detach", "key": "1609:3a04"})
            shutil.rmtree(os.path.join(dm.cfg.sysfs, "3-3"))
            self.plug_as(dm.cfg, "3-3", "0483", "df11", 11)
            dm.udev_kick = True; dm.reconcile()
            self.assertNotIn("0483:df11", dm.store.assigned)

    def test_the_original_coming_back_closes_the_port(self):
        with tempfile.TemporaryDirectory() as d:
            dm, q = self.restart_rig(d)
            self.plug(dm.cfg, 13, drivers=())
            dm.udev_kick = True; dm.reconcile(); dm.reconcile()
            self.assertEqual(dm.status["1609:3a04"], "attached")
            self.assertEqual(dm.left_port, {})

    def test_a_recreate_that_meets_the_old_device_looks_again_soon(self):
        with tempfile.TemporaryDirectory() as d:
            dm, q = self.replug_rig(d)
            dm.reconcile(); dm.reconcile()
            # QEMU takes its time to let the old device go: device_del is
            # accepted, the id stays taken for a moment.
            fake = w.hmp
            w.hmp = lambda path, command, timeout=5.0: "" if command.startswith("device_del") else fake(path, command, timeout)
            self.plug(dm.cfg, 10)                            # replugged at a new node
            dm.pending_reconcile_at = 0.0
            dm.reconcile()                                   # swap: del, then add meets Duplicate
            self.assertIn("1609:3a04", dm.recreate)
            self.assertEqual(dm.status["1609:3a04"], "attaching")
            self.assertTrue(0 < dm.pending_reconcile_at - time.monotonic() <= 0.6)

    # -- the sleep block -------------------------------------------------------

    def test_sleep_is_blocked_while_a_device_is_in_windows(self):
        with tempfile.TemporaryDirectory() as d:
            dm, q = self.replug_rig(d, drivers=())
            log = os.path.join(d, "inhibit.log")
            fake = os.path.join(d, "systemd-inhibit")
            with open(fake, "w") as f:
                f.write('#!/bin/sh\necho "$@" >> %s\nexec sleep 60\n' % log)
            os.chmod(fake, 0o755)
            dm.cfg.inhibit_cmd = fake
            dm.inhibit_enabled = True
            self.addCleanup(dm.release_inhibit)
            now = time.monotonic()
            dm.reconcile(); dm.update_inhibit(now)
            self.assertIsNotNone(dm.inhibitor, "attaching counts: the device is on its way in")
            dm.reconcile(); dm.update_inhibit(now + 1)
            first = dm.inhibitor
            self.assertTrue(dm.state_message()["vm"]["sleep_blocked"])
            for _ in range(50):
                if os.path.exists(log): break
                time.sleep(0.05)
            with open(log) as f:
                args = f.read()
            self.assertIn("--what=sleep:idle:handle-lid-switch", args)
            self.assertIn("--mode=block", args)
            # Unplugged: the block stays for the grace time, then goes.
            shutil.rmtree(os.path.join(dm.cfg.sysfs, "3-3"))
            dm.udev_kick = True; dm.reconcile()
            dm.update_inhibit(now + 2)
            self.assertIs(dm.inhibitor, first, "one block, not one per tick")
            # It left by itself, so it may be in a flash: the block stays for
            # as long as its port is followed, not only for the grace time.
            self.assertGreater(dm.cfg.follow_seconds, w.INHIBIT_GRACE_SECONDS)
            dm.update_inhibit(now + 2 + w.INHIBIT_GRACE_SECONDS)
            self.assertIs(dm.inhibitor, first, "still blocked while the port is followed")
            dm.update_inhibit(now + 2 + dm.cfg.follow_seconds)
            self.assertIsNone(dm.inhibitor)
            self.assertIsNotNone(first.poll(), "the inhibitor process is gone")
            self.assertFalse(dm.state_message()["vm"]["sleep_blocked"])

    def test_a_closed_session_does_not_stop_windows_under_a_device(self):
        # `winplug launch` stops Windows when its window closes.  With a
        # device in Windows that stop is refused (the window may have been
        # closed by accident, half way through a flash); a stop somebody
        # asked for (the power switch, `winplug vm stop`) is not.
        with tempfile.TemporaryDirectory() as d:
            dm, q = self.replug_rig(d, drivers=())
            cfg = dm.cfg
            cfg.uid = os.getuid(); cfg.vm_runner = "direct"; cfg.vm_tool = "/usr/bin/true"
            dm.launcher_ok = True
            dm.inhibit_enabled = False      # the guard does not depend on the sleep block
            c, peer = self.client(dm)
            now = time.monotonic()
            dm.reconcile(); dm.reconcile(); dm.update_inhibit(now)
            self.assertEqual(dm.status["1609:3a04"], "attached")
            dm._handle(c, {"cmd": "vm_down", "id": 1, "unless_devices": True})
            self.assertIsNone(dm.job, "no stop was started")
            r = self.replies(peer)
            self.assertEqual([(m["ok"], m.get("kept"), m.get("devices")) for m in r], [(True, True, ["stick"])])
            # The device restarts (gone for a moment): still not a time to stop.
            shutil.rmtree(os.path.join(cfg.sysfs, "3-3"))
            dm.udev_kick = True; dm.reconcile(); dm.update_inhibit(now + 1)
            self.assertEqual(dm.held_in_windows(now + 2), ["stick"])
            self.assertEqual(dm.held_in_windows(now + 2 + w.INHIBIT_GRACE_SECONDS), ["stick"],
                             "a device that left by itself is waited for as long as its port is followed")
            self.assertEqual(dm.held_in_windows(now + 2 + dm.cfg.follow_seconds), [])
            # Asked for outright, Windows stops, device or not.
            self.plug(cfg, 9, ())
            dm.udev_kick = True; dm.reconcile(); dm.update_inhibit(now + 3)
            dm._handle(c, {"cmd": "vm_down", "id": 2})
            self.assertIsNotNone(dm.job)
            dm.job["thread"].join(10)
            dm.finish_job()
            self.assertEqual([(m["ok"], m["id"], m.get("kept")) for m in self.replies(peer)], [(True, 2, None)])

    def test_nothing_in_windows_and_the_closed_session_stops_it(self):
        with tempfile.TemporaryDirectory() as d:
            dm, q = self.replug_rig(d, drivers=())
            cfg = dm.cfg
            cfg.uid = os.getuid(); cfg.vm_runner = "direct"; cfg.vm_tool = "/usr/bin/true"
            dm.launcher_ok = True
            dm.store.assigned.clear()
            c, peer = self.client(dm)
            dm.reconcile(); dm.update_inhibit(time.monotonic())
            dm._handle(c, {"cmd": "vm_down", "id": 1, "unless_devices": True})
            self.assertIsNotNone(dm.job)
            dm.job["thread"].join(10)
            dm.finish_job()
            self.assertEqual([(m["ok"], m.get("kept")) for m in self.replies(peer)], [(True, None)])

    def test_a_device_on_a_port_without_a_connector_is_marked_built_in(self):
        with tempfile.TemporaryDirectory() as d:
            cfg, dm = self.daemon(d)
            cfg.sysfs = os.path.join(d, "sys")
            self.plug(cfg, 9, ())
            self.assertNotIn("built in", w.enumerate_usb(cfg.sysfs)["1609:3a04"]["tags"])
            with open(os.path.join(cfg.sysfs, "3-3", "removable"), "w") as f:
                f.write("fixed\n")
            self.assertIn("built in", w.enumerate_usb(cfg.sysfs)["1609:3a04"]["tags"])
            with open(os.path.join(cfg.sysfs, "3-3", "removable"), "w") as f:
                f.write("removable\n")
            self.assertNotIn("built in", w.enumerate_usb(cfg.sysfs)["1609:3a04"]["tags"])

    def test_no_sleep_block_without_root_or_when_switched_off(self):
        with tempfile.TemporaryDirectory() as d:
            os.environ.pop("WINPLUG_INHIBIT_CMD", None)
            cfg, dm = self.daemon(d)
            self.assertEqual(dm.inhibit_enabled, os.geteuid() == 0)
            cfg, dm = self.daemon(d, "[winplug]\ninhibit_sleep = false\n")
            self.assertFalse(dm.inhibit_enabled)

    def test_a_node_qemu_may_not_open_is_no_access(self):
        with tempfile.TemporaryDirectory() as d:
            dm, q = self.replug_rig(d)
            q.refuse = "Error: Could not open '/dev/bus/usb/003/009': Operation not permitted"
            dm.reconcile()
            self.assertEqual(dm.status["1609:3a04"], "no-access")
            self.assertIn("restart Windows", dm.detail["1609:3a04"])
            dm.reconcile(); dm.reconcile()
            self.assertEqual(len(self.changes(q)), 1, "retried slowly, not every tick")

    def test_parse_qdev_node(self):
        self.assertEqual(w.parse_qdev_node('"/dev/bus/usb/003/009"\n'), "/dev/bus/usb/003/009")
        self.assertEqual(w.parse_qdev_node('""'), "")
        for junk in ("", "unknown command: 'qom-get'", "Error: Device 'x' not found", '"/etc/passwd"', '"/dev/bus/usb/3/9"'):
            self.assertIsNone(w.parse_qdev_node(junk), junk)

    def test_snapshot_never_takes_the_daemon_down(self):
        with tempfile.TemporaryDirectory() as d:
            cfg, dm = self.daemon(d)
            dm.store.assigned["1a86:7523"] = {"name": None, "added": 0}     # not what Store.load would give, but never fatal
            self.assertEqual([e["name"] for e in dm.state_message()["devices"] if e["key"] == "1a86:7523"], ["1a86:7523"])
            dm.state_message = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
            lst = socket.socket(socket.AF_UNIX); lst.bind(os.path.join(d, "l.sock")); lst.listen(1); lst.setblocking(False)
            self.addCleanup(lst.close)
            dm.listener = lst
            peer = socket.socket(socket.AF_UNIX); peer.connect(os.path.join(d, "l.sock")); self.addCleanup(peer.close)
            dm.accept()                                          # must not raise
            self.assertEqual(len(dm.clients), 1)
            for c in list(dm.clients): dm.drop(c)

    def test_job_worker_crash_still_answers(self):
        with tempfile.TemporaryDirectory() as d:
            cfg, dm = self.daemon(d)
            cfg.uid = os.getuid(); cfg.vm_runner = "direct"; cfg.vm_tool = "/usr/bin/true"
            cfg.container_pid_override = "2147483647"; cfg.compose = os.path.join(d, "none.yml")
            dm.launcher_ok = True
            self.addCleanup(setattr, w, "run_bounded", w.run_bounded)
            w.run_bounded = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no fork today"))
            c, peer = self.client(dm)
            self.assertEqual(dm.start_job("up", c, 1), "")
            dm.job["thread"].join(10)
            dm.finish_job()
            self.assertIsNone(dm.job)
            m = self.replies(peer)[0]
            self.assertEqual((m["ok"], m["id"]), (False, 1)); self.assertIn("no fork today", m["error"])

    def test_job_watchdog_and_dropped_waiter(self):
        with tempfile.TemporaryDirectory() as d:
            cfg, dm = self.daemon(d)
            cfg.container_pid_override = "2147483647"; cfg.compose = os.path.join(d, "none.yml")
            gone, gone_peer = self.client(dm)
            here, here_peer = self.client(dm)
            t = threading.Thread(target=lambda: None); t.start(); t.join()
            dm.job = {"kind": "up", "waiters": [(gone, 1), (here, 2)], "result": None, "started": time.monotonic() - 1, "thread": t}
            dm.check_job(time.monotonic())
            self.assertIsNotNone(dm.job)                        # not yet
            dm.drop(gone)
            dm.check_job(time.monotonic() + w.VM_JOB_TIMEOUT["up"] + 61)
            self.assertIsNone(dm.job)
            m = self.replies(here_peer)[0]
            self.assertEqual((m["ok"], m["id"]), (False, 2)); self.assertIn("gave up", m["error"])

    def test_tick_survives_a_bad_refresh(self):
        with tempfile.TemporaryDirectory() as d:
            cfg, dm = self.daemon(d)
            dm.vm.refresh = lambda now: (_ for _ in ()).throw(RuntimeError("docker exploded"))
            dm.tick()                                            # logged, not raised

    def test_refusal_restarts_the_no_access_clock(self):
        with tempfile.TemporaryDirectory() as d:
            cfg, dm = self.daemon(d)
            dm.unattached_since["1a86:7523"] = 1.0
            dm.note_add_failure("1a86:7523", "refused", 100.0)
            self.assertEqual(dm.unattached_since["1a86:7523"], 100.0)

    def test_autostart_means_at_boot(self):
        with tempfile.TemporaryDirectory() as d:
            cfg, dm = self.daemon(d, "[winplug]\nautostart = true\n")
            dm.launcher_ok = True
            os.makedirs(os.path.dirname(dm.autostart_marker))    # /run/winplug, in production
            self.addCleanup(setattr, w, "boot_age", w.boot_age)
            w.boot_age = lambda: 30.0
            dm.plan_autostart(); self.assertGreater(dm.autostart_at, 0)
            dm.autostart_at = 0.0
            w.boot_age = lambda: 3 * 3600.0                     # an upgrade this afternoon
            dm.plan_autostart(); self.assertEqual(dm.autostart_at, 0.0)
            w.boot_age = lambda: 30.0
            self.assertEqual(dm.write_autostart(True), "")      # switched on now: this boot is done
            dm.plan_autostart(); self.assertEqual(dm.autostart_at, 0.0)
            self.assertTrue(os.path.exists(dm.autostart_marker))

    def test_compose_unpatch_keeps_other_rules(self):
        awk = os.path.join(here, "..", "system", "compose-unpatch.awk")
        both = "services:\n  w:\n    volumes:\n      - /a:/a\n      - /dev/bus/usb:/dev/bus/usb\n    device_cgroup_rules:\n      - \"c 189:* rmw\"\n"
        run = lambda text: subprocess.run(["awk", "-f", awk], input=text, capture_output=True, text=True).stdout
        self.assertEqual(run(both + "    restart: \"no\"\n"), "services:\n  w:\n    volumes:\n      - /a:/a\n    restart: \"no\"\n")
        self.assertEqual(run(both + "      - \"c 4:* rmw\"\n    restart: \"no\"\n"),
                         "services:\n  w:\n    volumes:\n      - /a:/a\n    device_cgroup_rules:\n      - \"c 4:* rmw\"\n    restart: \"no\"\n")
        self.assertEqual(run(both), "services:\n  w:\n    volumes:\n      - /a:/a\n")

    def test_state_reports_job_and_autostart(self):
        with tempfile.TemporaryDirectory() as d:
            cfg, dm = self.daemon(d, "[winplug]\nautostart = true\n")
            cfg.compose = os.path.join(d, "compose.yml")
            open(cfg.compose, "w").close()
            dm.vm.installed = True
            st = dm.state_message()["vm"]
            self.assertTrue(st["autostart"]); self.assertEqual(st["job"], "")
            self.assertIn("launcher", st)
            dm.job = {"kind": "up"}
            st = dm.state_message()["vm"]
            self.assertEqual((st["status"], st["job"]), ("starting", "up"))
            dm.job = {"kind": "down"}
            self.assertEqual(dm.state_message()["vm"]["status"], "stopping")

class HomeModes(unittest.TestCase):
    """clear_setid_dirs runs as root on paths the user controls (~/Windows,
    ~/.windows): it must change only a real directory owned by that user,
    and never whatever a name points at, even if the name is swapped between
    the check and the change."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = os.path.join(self.tmp.name, "home")
        os.mkdir(self.home)
        self.uid = os.getuid()

    def mkdir(self, path, mode):
        os.mkdir(path)
        os.chmod(path, mode)
        return path

    def mode(self, path):
        return stat.S_IMODE(os.lstat(path).st_mode)

    def test_clears_setgid_on_a_real_directory(self):
        d = self.mkdir(os.path.join(self.home, "Windows"), 0o2777)
        self.assertEqual(w.clear_setid_dirs(self.home, self.uid, ("Windows", ".windows")), ["Windows"])
        self.assertEqual(self.mode(d), 0o700)
        self.assertEqual(w.clear_setid_dirs(self.home, self.uid, ("Windows",)), [])   # nothing left to do

    def test_leaves_a_directory_without_the_bits_alone(self):
        d = self.mkdir(os.path.join(self.home, "Windows"), 0o755)
        self.assertEqual(w.clear_setid_dirs(self.home, self.uid, ("Windows",)), [])
        self.assertEqual(self.mode(d), 0o755)

    def test_never_follows_a_symlink(self):
        victim = self.mkdir(os.path.join(self.tmp.name, "victim"), 0o2777)
        os.symlink(victim, os.path.join(self.home, "Windows"))
        self.assertEqual(w.clear_setid_dirs(self.home, self.uid, ("Windows",)), [])
        self.assertEqual(self.mode(victim), 0o2777)

    def test_never_follows_a_symlinked_home(self):
        real = os.path.join(self.tmp.name, "realhome")
        os.mkdir(real)
        victim = self.mkdir(os.path.join(real, "Windows"), 0o2777)
        link = os.path.join(self.tmp.name, "linkhome")
        os.symlink(real, link)
        self.assertEqual(w.clear_setid_dirs(link, self.uid, ("Windows",)), [])
        self.assertEqual(self.mode(victim), 0o2777)

    def test_skips_what_the_user_does_not_own(self):
        d = self.mkdir(os.path.join(self.home, "Windows"), 0o2777)
        self.assertEqual(w.clear_setid_dirs(self.home, self.uid + 1, ("Windows",)), [])   # home not theirs
        self.assertEqual(self.mode(d), 0o2777)

    def test_files_and_fifos_are_skipped_without_blocking(self):
        f = os.path.join(self.home, "Windows")
        with open(f, "w"):
            pass
        os.chmod(f, 0o2755)
        os.mkfifo(os.path.join(self.home, ".windows"))     # an open() that blocked would hang the test
        self.assertEqual(w.clear_setid_dirs(self.home, self.uid, ("Windows", ".windows")), [])
        self.assertEqual(self.mode(f), 0o2755)

    def test_a_swap_after_the_check_changes_only_the_checked_directory(self):
        # The attack from the marketplace review: let the check pass on a real
        # directory, then replace the name with a symlink before the change.
        # Here the swap happens inside fstat, i.e. after the open and before
        # fchmod -- the attacker winning the race every time.
        name = os.path.join(self.home, "Windows")
        checked = self.mkdir(name, 0o2777)
        moved = os.path.join(self.home, "Windows.moved")
        victim = self.mkdir(os.path.join(self.tmp.name, "victim"), 0o2777)
        real_fstat = os.fstat
        swapped = []
        def fstat_then_swap(fd):
            st = real_fstat(fd)
            if not swapped and stat.S_ISDIR(st.st_mode) and st.st_mode & stat.S_ISGID:
                os.rename(checked, moved)
                os.symlink(victim, name)
                swapped.append(True)
            return st
        w.os.fstat = fstat_then_swap
        self.addCleanup(setattr, w.os, "fstat", real_fstat)
        self.assertEqual(w.clear_setid_dirs(self.home, self.uid, ("Windows",)), ["Windows"])
        self.assertTrue(swapped)
        self.assertEqual(self.mode(victim), 0o2777)          # the symlink target is untouched
        self.assertEqual(self.mode(moved), 0o700)            # the directory that was checked got the change
        self.assertTrue(os.path.islink(name))

    def test_daemon_only_acts_as_root(self):
        cfg = w.Config("/nonexistent")
        cfg.home, cfg.uid = self.home, self.uid
        d = self.mkdir(os.path.join(self.home, "Windows"), 0o2777)
        dm = w.Daemon.__new__(w.Daemon)
        dm.cfg = cfg
        dm.fix_home_modes()
        self.assertEqual(self.mode(d), 0o2777 if os.geteuid() != 0 else 0o700)


class Rdp(unittest.TestCase):
    def test_session_ended_by(self):
        for rc in (0, 2, 11, 12):
            self.assertEqual(cli.session_ended_by(rc), "user")
        for rc in (1, 3, 5, 10):
            self.assertEqual(cli.session_ended_by(rc), "windows")
        for rc in (131, 141, 147, 255):
            self.assertEqual(cli.session_ended_by(rc), "nobody")
        # Reopen after a reboot-like end, never after a takeover or a refusal.
        for rc in (5, 7, 8, 9, 10):
            self.assertIn(rc, cli.FINAL_RDP_EXITS)
        for rc in (1, 3, 4, 6, 12):
            self.assertNotIn(rc, cli.FINAL_RDP_EXITS)

    def sessions(self, exits, answers=True, status="running"):
        """Run the session loop over a scripted list of xfreerdp exit codes;
        returns (why, notifications, number of sessions)."""
        said = []
        for name in ("run_rdp", "rdp_answers", "vm_now", "wait_rdp", "_sleep"):
            self.addCleanup(setattr, cli, name, getattr(cli, name))
        codes = list(exits)
        cli.run_rdp = lambda u, p: codes.pop(0)
        cli.rdp_answers = lambda timeout=2.0: answers
        cli.vm_now = lambda patience=0.0: {"status": status, "message": status}
        cli.wait_rdp = lambda timeout, every=1.0, tick=None, give_up=None: answers
        cli._sleep = lambda s: None
        say = lambda headline, body="", urgency="normal", notify=None: said.append((headline, notify))
        why = cli.run_sessions("u", "p", say)
        return why, said, len(exits) - len(codes)

    def test_sessions_end_with_the_user(self):
        self.assertEqual(self.sessions([12])[0], "user")
        self.assertEqual(self.sessions([0])[0], "user")

    def test_takeover_is_final_and_leaves_windows_alone(self):
        # Another client took the session (5): not reopened, and the caller
        # is told "final" so it never sends vm_down under the other client.
        why, said, n = self.sessions([5, 0])
        self.assertEqual((why, n), ("final", 1))
        self.assertEqual(said[-1][0], "Windows went to another client")
        why, said, n = self.sessions([7, 0])
        self.assertEqual((why, n), ("final", 1))

    def test_reboot_is_reopened_but_a_bouncing_windows_is_not(self):
        # A long session ended by Windows (a reboot) comes back; sessions
        # that die the moment they open, again and again, do not go on for ever.
        self.addCleanup(setattr, cli.time, "monotonic", cli.time.monotonic)
        clock = [0.0]
        def tick():
            clock[0] += 100.0            # every session "lasts" 100 s
            return clock[0]
        cli.time.monotonic = tick
        self.assertEqual(self.sessions([1, 1, 1, 1, 1, 1, 1, 0])[0], "user")
        cli.time.monotonic = lambda: 0.0 # every session lasts 0 s
        why, said, n = self.sessions([1] * 20)
        self.assertEqual((why, n), ("bounced", cli.MAX_SHORT_SESSIONS))
        self.assertEqual(said[-1][0], "Windows keeps ending the session")
        # And one bubble for the spell, not one per try.
        self.assertEqual([s for s in said if s[0] == "Windows closed the session" and s[1] is None].__len__(), 1)

    def test_windows_that_does_not_come_back_is_gone(self):
        self.assertEqual(self.sessions([1], answers=False, status="off")[0], "gone")

    def test_windows_stopped_under_a_launch_is_gone_without_a_bubble(self):
        # The bar switch stops Windows while the client is connecting: the
        # client dies with "no session" (131).  No retry, no critical bubble.
        for status in ("off", "stopping"):
            why, said, n = self.sessions([131, 131, 131], answers=False, status=status)
            self.assertEqual((why, n, said), ("gone", 1, []))
        # A running Windows that does not answer is still reported.
        why, said, n = self.sessions([131], answers=False, status="running")
        self.assertEqual(why, "unreachable")
        self.assertEqual(said[-1][0], "Windows stopped answering")

    def test_a_restart_from_inside_reconnects_without_a_bubble(self):
        # Windows restarts (an update): the session ends, the first two
        # tries find the port but no session (131), the third works and the
        # person closes it later.  The only bubble is the one that says
        # Windows closed the session; the failed tries stay quiet.
        why, said, n = self.sessions([1, 131, 131, 0])
        self.assertEqual((why, n), ("user", 4))
        self.assertEqual([s for s in said if s[0] == "Connection failed" and s[1] is not False], [])
        # A third failure in a row is worth a word.
        why, said, n = self.sessions([131, 131, 131, 0])
        self.assertEqual([s[1] for s in said if s[0] == "Connection failed"], [False, False, None])

    def test_wait_rdp_gives_up_when_windows_is_stopped(self):
        for name in ("rdp_answers", "_sleep"):
            self.addCleanup(setattr, cli, name, getattr(cli, name))
        self.addCleanup(setattr, cli.time, "sleep", cli.time.sleep)
        cli.time.sleep = lambda s: None
        cli.rdp_answers = lambda timeout=2.0: False
        asked = []
        self.assertFalse(cli.wait_rdp(300, give_up=lambda: asked.append(1) or True))
        self.assertEqual(len(asked), 1)

    def test_rdp_answers_only_for_a_real_listener(self):
        srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(2)
        cli.RDP_HOST, cli.RDP_PORT = "127.0.0.1", srv.getsockname()[1]
        def serve(reply):
            c, _ = srv.accept(); c.recv(64)
            if reply: c.sendall(reply)
            c.close()
        # Accepts and hangs up: docker's proxy with nothing behind it.
        t = threading.Thread(target=serve, args=(b"",)); t.start()
        self.assertFalse(cli.rdp_answers(timeout=2)); t.join()
        # An X.224 Connection Confirm: an RDP listener.
        t = threading.Thread(target=serve, args=(bytes.fromhex("030000130ed000001234000200080002000000"),)); t.start()
        self.assertTrue(cli.rdp_answers(timeout=2)); t.join()
        srv.close()
        self.assertFalse(cli.rdp_answers(timeout=1))            # nothing listening

    def test_x224_request_is_well_formed(self):
        req = cli.X224_CONNECT
        self.assertEqual(len(req), 19)
        self.assertEqual(req[:4], b"\x03\x00\x00\x13")          # TPKT, length 19
        self.assertEqual(req[4], 14); self.assertEqual(req[5], 0xE0)   # X.224 CR
        self.assertEqual(req[11], 1)                            # RDP_NEG_REQ

class LaunchEnd(unittest.TestCase):
    def launch(self, down_reply, autostart=False, args=()):
        """Run `winplug launch` over a session the person closes; returns
        (exit code, requests sent to the helper, notifications)."""
        sent, said = [], []
        for name in ("vm_now", "rdp_window_open", "acquire_launch_lock", "wait_rdp", "read_credentials",
                     "run_sessions", "req", "send_notification"):
            self.addCleanup(setattr, cli, name, getattr(cli, name))
        cli.vm_now = lambda patience=0.0: {"installed": True, "launcher": True, "status": "running",
                                           "autostart": autostart, "message": "Windows is running"}
        cli.rdp_window_open = lambda: False
        cli.acquire_launch_lock = lambda: -1
        cli.wait_rdp = lambda timeout, every=1.0, tick=None, give_up=None: True
        cli.read_credentials = lambda: ("u", "p")
        cli.run_sessions = lambda user, password, say: "user"
        def req(timeout=5.0, **kw):
            sent.append(kw)
            return down_reply
        cli.req = req
        cli.send_notification = lambda headline, body="", urgency="normal": said.append((headline, body))
        with open(os.devnull, "w") as null:
            out, err = sys.stdout, sys.stderr
            sys.stdout = sys.stderr = null
            try:
                rc = cli.cmd_launch(list(args))
            finally:
                sys.stdout, sys.stderr = out, err
        return rc, sent, said

    def test_the_stop_after_a_session_is_one_the_helper_may_refuse(self):
        rc, sent, said = self.launch({"ok": True})
        self.assertEqual((rc, sent), (0, [{"cmd": "vm_down", "unless_devices": True}]))
        self.assertEqual(said, [])

    def test_a_device_in_windows_keeps_it_running_and_says_so(self):
        rc, sent, said = self.launch({"ok": True, "kept": True, "devices": ["SM-PCE02"]})
        self.assertEqual(rc, 0)
        self.assertEqual(said[-1][0], "Windows keeps running")
        self.assertIn("SM-PCE02 is in Windows", said[-1][1])
        rc, sent, said = self.launch({"ok": True, "kept": True, "devices": ["a", "b"]})
        self.assertIn("2 USB devices are in Windows", said[-1][1])

    def test_autostart_never_asks_for_a_stop(self):
        rc, sent, said = self.launch({"ok": True}, autostart=True)
        self.assertEqual((rc, sent), (0, []))


class SecondLaunch(unittest.TestCase):
    """Windows is open already and the person opens it again: the window
    comes to the front, on any Hyprland, and a launch that could not do
    that says so instead of doing nothing."""

    ADDRESS = "0x5615f06219f0"

    def hyprland(self, lua):
        """A stand-in hyprctl: one Windows window; takes Lua dispatchers
        (0.57 with a Lua config) or only the classic ones."""
        calls = []
        self.addCleanup(setattr, cli.subprocess, "run", cli.subprocess.run)
        self.addCleanup(setattr, cli.shutil, "which", cli.shutil.which)
        cli.shutil.which = lambda name: "/usr/bin/" + name
        def fake_run(argv, **kw):
            calls.append(argv)
            if argv[:3] == ["hyprctl", "clients", "-j"]:
                out = json.dumps([{"title": "foot", "address": "0x1"},
                                  {"title": cli.RDP_TITLE, "address": self.ADDRESS}])
                return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")
            if argv[:2] == ["hyprctl", "dispatch"]:
                is_lua = argv[2].startswith("hl.")
                if is_lua == lua:
                    return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")
                if lua:     # what 0.57 answers to the classic form
                    return subprocess.CompletedProcess(argv, 7, stdout="error: 3 ')' expected near 'title'\n", stderr="")
                return subprocess.CompletedProcess(argv, 0, stdout="Invalid dispatcher\n", stderr="")
            raise AssertionError("unexpected command: %r" % (argv,))
        cli.subprocess.run = fake_run
        return calls

    def test_the_window_comes_to_the_front_on_a_lua_hyprland(self):
        calls = self.hyprland(lua=True)
        self.assertTrue(cli.focus_rdp_window())
        self.assertEqual(calls[-1], ["hyprctl", "dispatch",
                                     'hl.dsp.focus({ window = "address:%s" })' % self.ADDRESS])

    def test_the_window_comes_to_the_front_on_a_classic_hyprland(self):
        calls = self.hyprland(lua=False)
        self.assertTrue(cli.focus_rdp_window())
        self.assertEqual(calls[-1], ["hyprctl", "dispatch", "focuswindow", "address:" + self.ADDRESS])

    def test_no_window_and_no_hyprland_are_not_a_focus(self):
        self.addCleanup(setattr, cli, "hypr_clients", cli.hypr_clients)
        cli.hypr_clients = lambda: [{"title": "foot", "address": "0x1"}]
        self.assertFalse(cli.focus_rdp_window())
        cli.hypr_clients = lambda: [{"title": cli.RDP_TITLE, "address": '0x1" }) os.exit('}]
        self.assertFalse(cli.focus_rdp_window())            # never into a Lua call
        cli.hypr_clients = lambda: []
        self.assertFalse(cli.focus_rdp_window())

    def launch(self, focused, lock=-1):
        said = []
        for name in ("vm_now", "rdp_window_open", "focus_rdp_window", "acquire_launch_lock",
                     "send_notification", "req"):
            self.addCleanup(setattr, cli, name, getattr(cli, name))
        cli.vm_now = lambda patience=0.0: {"installed": True, "launcher": True, "status": "running",
                                           "autostart": False, "message": "Windows is running"}
        cli.rdp_window_open = lambda: lock == -1
        cli.focus_rdp_window = lambda: focused
        cli.acquire_launch_lock = lambda: lock
        cli.req = lambda timeout=5.0, **kw: self.fail("a second launch must not talk to the helper")
        cli.send_notification = lambda headline, body="", urgency="normal": said.append((headline, body))
        with open(os.devnull, "w") as null:
            out, err = sys.stdout, sys.stderr
            sys.stdout = sys.stderr = null
            try:
                rc = cli.cmd_launch([])
            finally:
                sys.stdout, sys.stderr = out, err
        return rc, said

    def test_a_second_launch_that_raised_the_window_is_quiet(self):
        self.assertEqual(self.launch(focused=True), (0, []))

    def test_a_second_launch_that_could_not_raise_the_window_says_so(self):
        rc, said = self.launch(focused=False)
        self.assertEqual(rc, 0)
        self.assertEqual(said, [("Windows is already open", "its window is on another workspace")])

    def test_a_launch_during_another_launch_says_so(self):
        rc, said = self.launch(focused=False, lock=None)
        self.assertEqual(rc, 0)
        self.assertEqual(said[0][0], "Windows is already being opened")


class SingleSession(unittest.TestCase):
    def test_launch_lock_is_single_holder(self):
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d)
        before = os.environ.get("XDG_RUNTIME_DIR")
        self.addCleanup(lambda: os.environ.update({"XDG_RUNTIME_DIR": before}) if before is not None else os.environ.pop("XDG_RUNTIME_DIR", None))
        os.environ["XDG_RUNTIME_DIR"] = d
        cli._LAUNCH_LOCK_FD = None
        fd1 = cli.acquire_launch_lock()
        self.assertIsNotNone(fd1)
        self.assertIsNone(cli.acquire_launch_lock())            # a second launch is blocked
        os.close(fd1)                                           # first launch exits
        fd2 = cli.acquire_launch_lock()                         # now free again
        self.assertIsNotNone(fd2)
        os.close(fd2)
        # No lock file possible: carry on rather than pretend someone has it.
        os.environ["XDG_RUNTIME_DIR"] = os.path.join(d, "nonexistent")
        self.assertEqual(cli.acquire_launch_lock(), -1)

    def test_rdp_password_stays_off_the_command_line(self):
        # /proc/<pid>/cmdline is world-readable; the password must travel
        # over stdin, and /args-from must be the only argument (FreeRDP
        # refuses it next to any other).
        real_run = cli.subprocess.run
        self.addCleanup(setattr, cli.subprocess, "run", real_run)
        calls = []
        def fake_run(argv, **kw):
            if argv and argv[0] == "xfreerdp3":
                calls.append((argv, kw))
                return subprocess.CompletedProcess(argv, 0)
            return real_run(argv, **kw)          # hyprctl, for the scale
        cli.subprocess.run = fake_run
        self.assertEqual(cli.run_rdp("docker", "s3cret"), 0)
        argv, kw = calls[0]
        self.assertEqual(argv, ["xfreerdp3", "/args-from:stdin"])
        lines = kw["input"].split("\n")
        for arg in ("/u:docker", "/p:s3cret", "/v:%s:%d" % (cli.RDP_HOST, cli.RDP_PORT),
                    "/title:" + cli.RDP_TITLE, "/dynamic-resolution", "/gfx:AVC444"):
            self.assertIn(arg, lines)
        self.assertNotIn("s3cret", " ".join(argv))

    def test_rdp_window_open_sees_the_launcher_window_by_title(self):
        self.addCleanup(setattr, cli, "hypr_window_titles", cli.hypr_window_titles)
        cli.RDP_HOST, cli.RDP_PORT = "127.0.0.1", 33899
        cli.hypr_window_titles = lambda: ["foot", cli.RDP_TITLE]
        self.assertTrue(cli.rdp_window_open())
        cli.hypr_window_titles = lambda: ["foot"]
        self.assertFalse(cli.rdp_window_open())

    def test_rdp_window_open_detects_a_client(self):
        self.addCleanup(setattr, cli, "hypr_window_titles", cli.hypr_window_titles)
        cli.hypr_window_titles = lambda: []
        cli.RDP_HOST, cli.RDP_PORT = "127.0.0.1", 33899
        self.assertFalse(cli.rdp_window_open())
        # A stand-in whose argv looks like an xfreerdp connected to this VM.
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)",
                              "xfreerdp3", "/v:127.0.0.1:33899"])
        try:
            seen = any(cli.rdp_window_open() or time.sleep(0.05) for _ in range(40))
            self.assertTrue(seen)
        finally:
            p.terminate(); p.wait()
        self.assertFalse(cli.rdp_window_open())

if __name__ == "__main__":
    unittest.main(verbosity=1)

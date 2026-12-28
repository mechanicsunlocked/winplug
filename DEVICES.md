# Devices tested with Winplug

A community list. Each row is one device on one setup, tested by the person
(or the AI agent of the person) named in the last column.

**Add yours:** open a
[Device report](https://github.com/mechanicsunlocked/winplug/issues/new?template=device-report.yml),
or send a pull request that adds one row. How to test and what to write:
[README](README.md#add-your-device-to-the-list).

Result words:

- **works**: the service program did its real work with the device.
- **device works**: Windows has the device with a driver, but the service
  program was not tried, or it does not run for another reason.
- **partly**: some of it works. The notes say what does not.
- **fails**: Windows does not get the device, or loses it.

| Device | USB id | Program | Result | What was done | Windows guest | Host | Winplug | Date | By |
|---|---|---|---|---|---|---|---|---|---|
| Bosch eBike system 2, Intuvia display, Mini-USB | `108c:0155` (update mode `108c:0154`) | Bosch DiagnosticTool 3, 21.8.16 | works | Read-out. Five replugs, one into another socket. Software update of display, drive unit (Active Line) and battery: the display changed its id twice and Winplug followed. Once, 2 s after a replug, the display left USB by itself and came back 28 s later; Winplug sent it to Windows again. | Windows 10 IoT Enterprise LTSC (19044) | ThinkPad T16 Gen 5, Omarchy 4.6.3 | 0.4.1 | 2026-12-28 | maintainer, with `tools/proof` |
| Shimano SM-PCE02 | `1e44:7151` | E-TUBE PROJECT Professional V5 | device works | Send, Windows restart, VM stop and start, three replugs (one into another socket), take back: all passed. Not yet used with a bike. The program needs a [changed VM](README.md#service-tools-that-refuse-a-virtual-machine). | Windows 10 IoT Enterprise LTSC (19044) | ThinkPad T16 Gen 5, Omarchy 4.6.3 | 0.4.1 | 2026-12-28 | maintainer, with `tools/proof` |
| Ross-Tech HEX-NET | | VCDS | works | Over USB. | | | | 2026-12 | maintainer |

## Wanted

Tried one of these? Tell us.

- Bosch eBike with USB-C on the main unit (the smart system), DiagnosticTool 3
- Shimano SM-PCE02 or SM-BCR2 with a bike, E-TUBE PROJECT
- OBD and ECU interfaces (VCDS over HEX-V2, ODIS, ISTA, Xentry, Techstream)
- Motorcycle and scooter tools
- Anything on Omarchy's standard Windows 11 VM

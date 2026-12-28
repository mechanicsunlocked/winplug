import QtQuick

// A click on a device row must mean the device the person saw under the
// pointer.  When a device arrives, leaves or changes side, the rows under it
// move, and a click that was already on its way lands on another device.
// Seen in real use: a bike went to Windows from a terminal while the popup
// was open, the list moved up one row, and the click meant for the bike sent
// the laptop's fingerprint reader to Windows instead.
//
// So for a moment after the rows move, a click on a row does nothing.  The
// keyboard is not held: its cursor follows the device, not the position.
QtObject {
  id: guard

  // The rows as shown, top to bottom, as one string: it changes when, and
  // only when, a row is at another place than before.
  property string order: ""
  // How long after a move a click is ignored.  Long enough for a person to
  // see that the list moved, short enough not to be felt as a dead button.
  property int holdMs: 700
  readonly property bool holding: timer.running
  // Clicks ignored so far.
  property int ignored: 0

  onOrderChanged: timer.restart()

  // Ask before acting on a click: false while the rows have just moved.
  function allows() {
    if (!timer.running) return true
    ignored++
    return false
  }

  property Timer timer: Timer { interval: guard.holdMs }
}

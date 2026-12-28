import QtQuick
import QtTest
import ".." as Winplug

// The popup's click guard (ClickGuard.qml): a click on a row is ignored for
// a moment after the rows moved.  Run with:
//   QT_QPA_PLATFORM=offscreen /usr/lib/qt6/bin/qmltestrunner -input tools/tst_clickguard.qml
TestCase {
  name: "ClickGuard"

  Winplug.ClickGuard { id: guard; holdMs: 150 }

  function init() {
    guard.order = "linux:108c:0155 linux:06cb:00f9"
    wait(guard.holdMs + 60)
    guard.ignored = 0
    verify(!guard.holding)
  }

  function test_a_click_on_resting_rows_is_allowed() {
    verify(guard.allows())
    compare(guard.ignored, 0)
  }

  // The real case: the bike goes to Windows from a terminal, the fingerprint
  // reader moves up to where the bike was, and the click lands on it.
  function test_a_click_just_after_the_rows_moved_is_ignored() {
    guard.order = "windows:108c:0155+ linux:06cb:00f9"
    verify(guard.holding)
    verify(!guard.allows())
    verify(!guard.allows())
    compare(guard.ignored, 2)
  }

  function test_the_rows_take_clicks_again_after_the_hold() {
    guard.order = "windows:108c:0155+ linux:06cb:00f9"
    wait(guard.holdMs + 60)
    verify(!guard.holding)
    verify(guard.allows())
  }

  function test_a_second_move_starts_the_hold_again() {
    guard.order = "windows:108c:0155+ linux:06cb:00f9"
    wait(guard.holdMs - 50)
    guard.order = "linux:06cb:00f9"                       // the bike was unplugged
    wait(100)                                             // past the end of the first hold
    verify(!guard.allows(), "the hold counts from the last move")
    wait(guard.holdMs)
    verify(guard.allows())
  }

  function test_a_state_push_that_moves_no_row_does_not_hold() {
    guard.order = "linux:108c:0155 linux:06cb:00f9"       // the same rows again
    verify(!guard.holding)
    verify(guard.allows())
  }

  function test_the_default_hold_is_long_enough_to_see_the_move() {
    var g = Qt.createQmlObject('import ".." as W; W.ClickGuard {}', this)
    verify(g.holdMs >= 500 && g.holdMs <= 1000)
    g.destroy()
  }
}

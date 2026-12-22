"""Exercise real XApp button delivery in an isolated, engine-free process."""

import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bitperfect_dlna as app


def main():
    initialized, _ = app.Gtk.init_check([])
    if not initialized or app.XApp is None:
        return 77
    with patch.object(app, "Engine"):
        tray = app.TrayApp()
    tray._apply_state(app.UiState(
        mode="auto", use_default_sink=True, renderer="Test renderer", status="Idle",
        renderer_location="http://example.test/device.xml",
        renderers=(("Test renderer", "http://example.test/device.xml"),),
    ))
    print("Tray ready", app.Gdk.Display.get_default().__gtype__.name, flush=True)
    bus = app.Gio.bus_get_sync(app.Gio.BusType.SESSION, None)
    steps = iter((
        (1, (True, False)),   # left click opens compact controls
        (1, (False, False)),  # same button closes them again
        (1, (True, False)),
        (3, (False, True)),   # switch to full menu
        (3, (False, False)),  # same button closes it again
        (3, (False, True)),
        (1, (True, False)),   # switch back to compact controls
        (3, (False, True)),
    ))
    current_button = 1
    expected = (False, False)
    failures = []
    skipped = False

    def fail(message):
        failures.append(message)
        app.Gtk.main_quit()

    def call(method, done):
        def finish(connection, result):
            try:
                connection.call_finish(result)
                print(method, current_button, flush=True)
                done()
            except Exception as exc:
                fail(str(exc))
        bus.call(
            "org.x.StatusIcon.xapp_menu_probe_py", "/org/x/StatusIcon/Icon",
            "org.x.StatusIcon", method,
            app.GLib.Variant("(iiuui)", (500, 10, current_button, 0, int(app.Gtk.PositionType.TOP))),
            None, app.Gio.DBusCallFlags.NONE, 2000, None, finish,
        )

    def inspect():
        actual = (tray.control_menu.get_mapped(), tray.menu.get_mapped())
        print("Mapped", current_button, actual, "expected", expected, flush=True)
        if actual != expected:
            fail(f"Button {current_button}: mapped={actual}, expected={expected}")
        else:
            advance()
        return False

    def advance():
        nonlocal current_button, expected
        try:
            current_button, expected = next(steps)
        except StopIteration:
            app.Gtk.main_quit()
            return
        call("ButtonPress", lambda: call(
            "ButtonRelease", lambda: app.GLib.timeout_add(100, inspect)
        ))

    def start():
        nonlocal skipped
        print("Checking XApp host", flush=True)
        if tray.xapp_icon.get_state() != app.XApp.StatusIconState.NATIVE:
            skipped = True
            app.Gtk.main_quit()
        else:
            advance()
        return False

    app.GLib.timeout_add(500, start)
    app.GLib.timeout_add(5000, lambda: (fail("XApp popup sequence timed out"), False)[1])
    app.Gtk.main()
    tray.control_menu.popdown()
    tray.menu.popdown()
    tray.xapp_icon.set_visible(False)
    if skipped:
        return 77
    if failures:
        print("\n".join(failures), file=sys.stderr)
        return 1
    print("XApp left/right popup switching passed:", app.Gdk.Display.get_default().__gtype__.name)
    return 0


if __name__ == "__main__":
    sys.exit(main())

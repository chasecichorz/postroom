"""A stand-in notification service for the tests, on a private session bus only.

    python3 -m tests.fake_notifications LOG NAME

Takes org.freedesktop.Notifications and writes every Notify call to LOG, one JSON line
each. GetServerInformation names itself NAME ("sona-notify" to be taken for the Sona
desktop's, which speaks notifications itself). For the tests it also offers, on the same
object, org.postroom.TestNotifications: Invoke(id) answers a notification as a person
pressing Enter on it would (ActivationToken, ActionInvoked, NotificationClosed), and
SetInhibited(on) is KDE Plasma's do not disturb (the Inhibited property).
"""
import json
import sys

from gi.repository import Gio, GLib

XML = """
<node>
  <interface name="org.freedesktop.Notifications">
    <method name="GetCapabilities"><arg type="as" direction="out"/></method>
    <method name="Notify">
      <arg type="s" direction="in"/><arg type="u" direction="in"/><arg type="s" direction="in"/>
      <arg type="s" direction="in"/><arg type="s" direction="in"/><arg type="as" direction="in"/>
      <arg type="a{sv}" direction="in"/><arg type="i" direction="in"/><arg type="u" direction="out"/>
    </method>
    <method name="CloseNotification"><arg type="u" direction="in"/></method>
    <method name="GetServerInformation">
      <arg type="s" direction="out"/><arg type="s" direction="out"/>
      <arg type="s" direction="out"/><arg type="s" direction="out"/>
    </method>
    <property name="Inhibited" type="b" access="read"/>
    <signal name="NotificationClosed"><arg type="u"/><arg type="u"/></signal>
    <signal name="ActionInvoked"><arg type="u"/><arg type="s"/></signal>
    <signal name="ActivationToken"><arg type="u"/><arg type="s"/></signal>
  </interface>
  <interface name="org.postroom.TestNotifications">
    <method name="Invoke"><arg type="u" direction="in"/><arg type="b" direction="out"/></method>
    <method name="SetInhibited"><arg type="b" direction="in"/></method>
  </interface>
</node>
"""
NAME = "org.freedesktop.Notifications"
PATH = "/org/freedesktop/Notifications"


def main():
    log_path, server_name = sys.argv[1], sys.argv[2]
    loop = GLib.MainLoop()
    state = {"next": 1, "inhibited": False, "senders": {}}
    node = Gio.DBusNodeInfo.new_for_xml(XML)

    def write(entry):
        with open(log_path, "a") as f:
            f.write(json.dumps(entry) + "\n")

    def call(conn, sender, path, iface, method, params, inv):
        if method == "GetCapabilities":
            inv.return_value(GLib.Variant("(as)", (["actions", "body", "body-markup",
                                                    "persistence", "sound"],)))
        elif method == "GetServerInformation":
            inv.return_value(GLib.Variant("(ssss)", (server_name, "Test", "1", "1.2")))
        elif method == "Notify":
            app, _rep, icon, summary, body, actions, hints, timeout = params.unpack()
            nid = state["next"]
            state["next"] += 1
            state["senders"][nid] = sender
            write({"id": nid, "app": app, "summary": summary, "body": body,
                   "actions": actions, "hints": {k: v for k, v in hints.items()},
                   "icon": icon})
            inv.return_value(GLib.Variant("(u)", (nid,)))
        elif method == "CloseNotification":
            inv.return_value(None)
        elif method == "Invoke":
            nid = params.unpack()[0]
            to = state["senders"].get(nid)
            if to is None:
                inv.return_value(GLib.Variant("(b)", (False,)))
                return
            for signal, args in (("ActivationToken", GLib.Variant("(us)", (nid, "test-token"))),
                                 ("ActionInvoked", GLib.Variant("(us)", (nid, "default"))),
                                 ("NotificationClosed", GLib.Variant("(uu)", (nid, 2)))):
                conn.emit_signal(to, PATH, NAME, signal, args)
            inv.return_value(GLib.Variant("(b)", (True,)))
        elif method == "SetInhibited":
            state["inhibited"] = params.unpack()[0]
            inv.return_value(None)

    def get_property(conn, sender, path, iface, prop):
        return GLib.Variant("b", state["inhibited"])

    def acquired(conn, _name):
        for info in node.interfaces:
            conn.register_object(PATH, info, call, get_property, None)

    def got(conn, _name):
        print("ready", flush=True)

    Gio.bus_own_name(Gio.BusType.SESSION, NAME, Gio.BusNameOwnerFlags.NONE, acquired, got,
                     lambda *_: loop.quit())
    loop.run()


if __name__ == "__main__":
    main()

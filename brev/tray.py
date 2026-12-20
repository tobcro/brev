"""An icon in the top bar (StatusNotifierItem), with a small menu (com.canonical.dbusmenu).

Spoken directly over D-Bus, so there is nothing extra to install. GNOME shows these
icons through an AppIndicator extension (Ubuntu ships one); KDE, Cinnamon, Budgie and
others show them by themselves. Without a host to show it, `visible` stays False and
Brev behaves as if there were no icon.
"""

from __future__ import annotations

import logging
import os
from gettext import gettext as _

from gi.repository import Gio, GLib

from . import APP_ID

log = logging.getLogger(__name__)

# Their own icons rather than the app's: wider than tall, like the other icons in the top bar.
ICON = "brev-tray-symbolic"
ICON_NEW = "brev-tray-new-symbolic"

# Menu ids of the "New mail has arrived" line and the separator under it.
_STATUS_ID = 1001
_STATUS_LINE_ID = 1002

_WATCHER = "org.kde.StatusNotifierWatcher"
_ITEM_PATH = "/StatusNotifierItem"
_MENU_PATH = "/MenuBar"

_ITEM_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="i" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="AttentionIconName" type="s" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <method name="Activate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="SecondaryActivate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="ContextMenu"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="Scroll"><arg name="delta" type="i" direction="in"/><arg name="orientation" type="s" direction="in"/></method>
    <signal name="NewIcon"/>
    <signal name="NewToolTip"/>
    <signal name="NewStatus"><arg name="status" type="s"/></signal>
  </interface>
</node>
"""

_MENU_XML = """
<node>
  <interface name="com.canonical.dbusmenu">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg name="parentId" type="i" direction="in"/>
      <arg name="recursionDepth" type="i" direction="in"/>
      <arg name="propertyNames" type="as" direction="in"/>
      <arg name="revision" type="u" direction="out"/>
      <arg name="layout" type="(ia{sv}av)" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg name="ids" type="ai" direction="in"/>
      <arg name="propertyNames" type="as" direction="in"/>
      <arg name="properties" type="a(ia{sv})" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg name="id" type="i" direction="in"/>
      <arg name="name" type="s" direction="in"/>
      <arg name="value" type="v" direction="out"/>
    </method>
    <method name="Event">
      <arg name="id" type="i" direction="in"/>
      <arg name="eventId" type="s" direction="in"/>
      <arg name="data" type="v" direction="in"/>
      <arg name="timestamp" type="u" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg name="events" type="a(isvu)" direction="in"/>
      <arg name="idErrors" type="ai" direction="out"/>
    </method>
    <method name="AboutToShow">
      <arg name="id" type="i" direction="in"/>
      <arg name="needUpdate" type="b" direction="out"/>
    </method>
    <method name="AboutToShowGroup">
      <arg name="ids" type="ai" direction="in"/>
      <arg name="updatesNeeded" type="ai" direction="out"/>
      <arg name="idErrors" type="ai" direction="out"/>
    </method>
    <signal name="ItemsPropertiesUpdated">
      <arg name="updatedProps" type="a(ia{sv})"/>
      <arg name="removedProps" type="a(ias)"/>
    </signal>
    <signal name="LayoutUpdated"><arg name="revision" type="u"/><arg name="parent" type="i"/></signal>
    <signal name="ItemActivationRequested"><arg name="id" type="i"/><arg name="timestamp" type="u"/></signal>
  </interface>
</node>
"""


def _icon_theme_path() -> str:
    """Brev's own icons. A host given this path looks the icon up there and nowhere else
    (GNOME's AppIndicator extension does), so it must be a theme: data/icons/hicolor/index.theme."""
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(os.path.dirname(here), "data", "icons")
    return path if os.path.isdir(path) else ""


class Tray:
    """The top-bar icon. on_activate() for a click; menu: list of (label, callback) or None for a line.

    `visible` is True once a host has accepted the icon; listeners added with
    add_listener(callback) are called with the new value when that changes.
    """

    def __init__(self, on_activate, menu):
        self._on_activate = on_activate
        self._menu = menu
        self._listeners = []
        self._new_mail = False
        self._revision = 1
        self.visible = False
        self._bus = None
        self._name_id = 0
        self._watch_id = 0
        self._registrations = []
        self._bus_name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"

    # --- on / off -------------------------------------------------------

    def start(self):
        if self._watch_id:
            return
        try:
            self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except GLib.Error as err:
            log.warning("No session bus for the tray icon: %s", err.message)
            return
        item = Gio.DBusNodeInfo.new_for_xml(_ITEM_XML).interfaces[0]
        menu = Gio.DBusNodeInfo.new_for_xml(_MENU_XML).interfaces[0]
        self._registrations = [
            self._bus.register_object(_ITEM_PATH, item, self._item_call, self._item_get, None),
            self._bus.register_object(_MENU_PATH, menu, self._menu_call, self._menu_get, None),
        ]
        self._name_id = Gio.bus_own_name_on_connection(self._bus, self._bus_name, Gio.BusNameOwnerFlags.NONE,
                                                       None, None)
        # The host can come later than Brev (at login) or restart (the shell): register each time it appears.
        self._watch_id = Gio.bus_watch_name_on_connection(self._bus, _WATCHER, Gio.BusNameWatcherFlags.NONE,
                                                          self._on_watcher, self._on_watcher_gone)

    def stop(self):
        if not self._watch_id:
            return
        Gio.bus_unwatch_name(self._watch_id)
        Gio.bus_unown_name(self._name_id)
        for registration in self._registrations:
            self._bus.unregister_object(registration)
        self._watch_id = self._name_id = 0
        self._registrations = []
        self._set_visible(False)

    def _on_watcher(self, bus, _name, _owner):
        bus.call(_WATCHER, "/StatusNotifierWatcher", _WATCHER, "RegisterStatusNotifierItem",
                 GLib.Variant("(s)", (bus.get_unique_name(),)), None, Gio.DBusCallFlags.NONE, 5000, None,
                 self._on_registered)

    def _on_registered(self, bus, result):
        try:
            bus.call_finish(result)
        except GLib.Error as err:
            log.info("The tray did not accept Brev's icon: %s", err.message)
            self._set_visible(False)
            return
        self._set_visible(True)

    def _on_watcher_gone(self, _bus, _name):
        self._set_visible(False)

    def add_listener(self, callback):
        self._listeners.append(callback)

    def remove_listener(self, callback):
        if callback in self._listeners:
            self._listeners.remove(callback)

    def _set_visible(self, visible):
        if visible != self.visible:
            self.visible = visible
            for callback in list(self._listeners):
                callback(visible)

    # --- new mail -------------------------------------------------------

    def set_new_mail(self, new: bool):
        if new == self._new_mail:
            return
        self._new_mail = new
        self._revision += 1
        if self._watch_id:
            for signal in ("NewIcon", "NewToolTip"):
                self._bus.emit_signal(None, _ITEM_PATH, "org.kde.StatusNotifierItem", signal, None)
            # Not every host shows tooltips (GNOME's AppIndicator extension does not), so the menu says it too.
            self._bus.emit_signal(None, _MENU_PATH, "com.canonical.dbusmenu", "LayoutUpdated",
                                  GLib.Variant("(ui)", (self._revision, 0)))

    # --- org.kde.StatusNotifierItem ---------------------------------------

    def _item_get(self, _bus, _sender, _path, _iface, name):
        tooltip = _("New mail has arrived") if self._new_mail else ""
        values = {
            "Category": GLib.Variant("s", "Communications"),
            "Id": GLib.Variant("s", APP_ID),
            "Title": GLib.Variant("s", "Brev"),
            "Status": GLib.Variant("s", "Active"),
            "WindowId": GLib.Variant("i", 0),
            "IconName": GLib.Variant("s", ICON_NEW if self._new_mail else ICON),
            "IconThemePath": GLib.Variant("s", _icon_theme_path()),
            "AttentionIconName": GLib.Variant("s", ICON_NEW),
            "ToolTip": GLib.Variant("(sa(iiay)ss)", ("", [], "Brev", tooltip)),
            "ItemIsMenu": GLib.Variant("b", False),
            "Menu": GLib.Variant("o", _MENU_PATH),
        }
        return values.get(name)

    def _item_call(self, _bus, _sender, _path, _iface, method, _params, invocation):
        if method in ("Activate", "SecondaryActivate"):
            GLib.idle_add(lambda: self._on_activate() and False)
        invocation.return_value(None)

    # --- com.canonical.dbusmenu -------------------------------------------

    def _ids(self):
        """The menu's items, top to bottom: the new-mail line (while there is new mail), then the menu."""
        status = [_STATUS_ID, _STATUS_LINE_ID] if self._new_mail else []
        return status + list(range(1, len(self._menu) + 1))

    def _item_props(self, item_id):
        if item_id == _STATUS_ID:
            return {"label": GLib.Variant("s", _("New mail has arrived")), "enabled": GLib.Variant("b", False),
                    "visible": GLib.Variant("b", True)}
        entry = None if item_id == _STATUS_LINE_ID else self._menu[item_id - 1]
        if entry is None:
            return {"type": GLib.Variant("s", "separator")}
        return {"label": GLib.Variant("s", entry[0]), "enabled": GLib.Variant("b", True),
                "visible": GLib.Variant("b", True)}

    def _layout(self):
        children = [GLib.Variant("(ia{sv}av)", (i, self._item_props(i), [])) for i in self._ids()]
        return (0, {"children-display": GLib.Variant("s", "submenu")}, children)

    def _menu_get(self, _bus, _sender, _path, _iface, name):
        return {
            "Version": GLib.Variant("u", 3),
            "TextDirection": GLib.Variant("s", "ltr"),
            "Status": GLib.Variant("s", "normal"),
            "IconThemePath": GLib.Variant("as", []),
        }.get(name)

    def _menu_call(self, _bus, _sender, _path, _iface, method, params, invocation):
        ids = self._ids()
        if method == "GetLayout":
            invocation.return_value(GLib.Variant("(u(ia{sv}av))", (self._revision, self._layout())))
        elif method == "GetGroupProperties":
            wanted = [i for i in (params.unpack()[0] or ids) if i in ids]
            invocation.return_value(GLib.Variant("(a(ia{sv}))", ([(i, self._item_props(i)) for i in wanted],)))
        elif method == "GetProperty":
            item_id, name = params.unpack()
            value = self._item_props(item_id).get(name) if item_id in ids else None
            if value is None:
                invocation.return_dbus_error("com.canonical.dbusmenu.Error", "No such property")
            else:
                invocation.return_value(GLib.Variant("(v)", (value,)))
        elif method == "Event":
            item_id, event = params.unpack()[:2]
            self._clicked(item_id, event)
            invocation.return_value(None)
        elif method == "EventGroup":
            for item_id, event, _data, _time in params.unpack()[0]:
                self._clicked(item_id, event)
            invocation.return_value(GLib.Variant("(ai)", ([],)))
        elif method == "AboutToShow":
            invocation.return_value(GLib.Variant("(b)", (False,)))
        elif method == "AboutToShowGroup":
            invocation.return_value(GLib.Variant("(aiai)", ([], [])))
        else:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", method)

    def _clicked(self, item_id, event):
        if event != "clicked" or not 1 <= item_id <= len(self._menu) or self._menu[item_id - 1] is None:
            return
        callback = self._menu[item_id - 1][1]
        GLib.idle_add(lambda: callback() and False)

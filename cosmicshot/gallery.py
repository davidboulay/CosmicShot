"""Recent screenshots with previews: a floating shelf over the dimmed desktop
(opened from the panel menu), and the same tiles in a popover in the editor.
Plain GTK, so both look the same on every desktop (panel menus shrink icons to
14-16 px, too small to tell screenshots apart)."""
import math

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402
from PIL import Image, ImageChops, ImageDraw, ImageFilter  # noqa: E402

from . import export, history, icons, telemetry, theme  # noqa: E402
from .imaging import pil_to_surface  # noqa: E402

_RADIUS = 12          # corners of a preview
_UNDO_S = 5           # how long a deleted screenshot can be brought back
_SCRIM = 0.42         # how much the shelf dims the desktop
_GLYPH = (1, 1, 1, 0.95)


def _animated():
    return bool(Gtk.Settings.get_default().get_property("gtk-enable-animations"))


class _Spring:
    """A critically damped value (no overshoot) driven by a widget's frame clock.
    A new target continues from the current value and speed, so a movement can
    be reversed halfway without a jump."""

    def __init__(self, widget, on_change, response=0.22, value=0.0):
        self.value, self.target = value, value
        self._widget, self._on_change = widget, on_change
        self._omega = 2 * math.pi / response
        self._speed, self._tick, self._last, self._done = 0.0, 0, None, None

    def to(self, target, done=None, response=None):
        self.target, self._done = target, done
        if response:
            self._omega = 2 * math.pi / response
        if not _animated() or not self._widget.get_mapped():
            self.value, self._speed = target, 0.0
            self._finish()
        elif not self._tick:
            self._last = None
            self._tick = self._widget.add_tick_callback(self._step)

    def _finish(self):
        self._on_change()
        done, self._done = self._done, None
        if done:
            done()

    def _step(self, _w, clock):
        now = clock.get_frame_time() / 1e6
        dt = min(0.05, now - self._last) if self._last else 1 / 120
        self._last = now
        x, w = self.value - self.target, self._omega   # exact solution over dt
        c, e = self._speed + w * x, math.exp(-w * dt)
        self.value = self.target + (x + c * dt) * e
        self._speed = (self._speed - w * c * dt) * e
        if abs(self.value - self.target) < 0.01 and abs(self._speed) < 0.5:
            self.value, self._speed, self._tick = self.target, 0.0, 0
            self._finish()
            return GLib.SOURCE_REMOVE
        self._on_change()
        return GLib.SOURCE_CONTINUE


# --------------------------------------------------------------------- tiles
def _picture(entry, w, h, scale):
    """The preview as a w x h surface: it fills the tile when the shapes are
    close, else it sits whole on a dark, blurred copy of itself. Returns
    (surface, buffer to keep alive)."""
    W, H = w * scale, h * scale
    try:
        with Image.open(entry.thumb) as im:
            im = im.convert("RGBA")
    except (OSError, ValueError):
        return pil_to_surface(Image.new("RGBA", (W, H), (120, 120, 128, 60)))
    ratio = (im.width / im.height) / (W / H)
    # Never enlarged past 1:1 (a small capture should look small).
    native = entry.width / im.width
    if 0.8 < ratio < 1.25 and entry.width >= w * 0.8:
        k = max(W / im.width, H / im.height)
        im = im.resize((max(W, round(im.width * k)), max(H, round(im.height * k))),
                       Image.LANCZOS)
        x = (im.width - W) // 2
        out = im.crop((x, 0, x + W, H))   # keep the top: titles live there
    else:
        out = im.resize((32, 20), Image.BILINEAR).filter(ImageFilter.GaussianBlur(3))
        out = out.resize((W, H), Image.BICUBIC)
        out = Image.blend(out, Image.new("RGBA", (W, H), (22, 22, 26, 255)), 0.62)
        pad = 10 * scale
        k = min(native, (W - 2 * pad) / im.width, (H - 2 * pad) / im.height)
        im = im.resize((max(1, round(im.width * k)), max(1, round(im.height * k))),
                       Image.LANCZOS)
        mask = Image.new("L", im.size, 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            (0, 0, im.width - 1, im.height - 1), 5 * scale, fill=255)
        im.putalpha(ImageChops.multiply(im.getchannel("A"), mask))
        out.alpha_composite(im, ((W - im.width) // 2, (H - im.height) // 2))
    return pil_to_surface(out)


class _Tile(Gtk.EventBox):
    """One screenshot: click to go on editing, hover for Copy and Delete."""

    def __init__(self, shots, entry, size, scale):
        super().__init__()
        self._entry, (self._w, self._h) = entry, size
        self._busy = entry.id == shots.current or history.in_use(entry.id)
        self._pic, self._buf = _picture(entry, self._w, self._h, scale)
        self._pic.set_device_scale(scale, scale)
        self._over = False

        self._area = Gtk.DrawingArea()
        self._area.set_size_request(self._w, self._h)
        self._area.connect("draw", self._draw)
        self._hover = _Spring(self._area, self._area.queue_draw)

        time, size_text = entry.label().split("  ·  ")
        name = Gtk.Label(label=time, xalign=0)
        name.get_style_context().add_class("cs-shot-time")
        dims = Gtk.Label(label=size_text, xalign=1)
        dims.get_style_context().add_class("cs-shot-size")
        caption = Gtk.Box(spacing=8)
        caption.pack_start(name, False, False, 0)
        caption.pack_end(dims, False, False, 0)
        self._caption, self._dims = caption, dims
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=7)
        body.pack_start(self._area, False, False, 0)
        body.pack_start(caption, False, False, 0)

        self.button = Gtk.Button()
        self.button.get_style_context().add_class("cs-shot")
        self.button.add(body)
        self.button.set_sensitive(not self._busy)
        self.button.get_accessible().set_name(f"Screenshot {entry.label()}")
        self.button.connect("clicked", lambda *_: shots.open(entry))
        self.button.connect("key-press-event", self._on_key, shots)
        self.button.connect("state-flags-changed", lambda *_: self._area.queue_draw())

        layers = Gtk.Overlay()
        layers.add(self.button)
        if self._busy:
            badge = Gtk.Label(label="Open")
            badge.get_style_context().add_class("cs-shot-badge")
            badge.set_halign(Gtk.Align.START); badge.set_valign(Gtk.Align.START)
            badge.set_margin_top(12); badge.set_margin_start(12)
            layers.add_overlay(badge)
        else:
            self._actions = Gtk.Box(spacing=6)
            for icon, tip, act in (("copy", "Copy", shots.copy),
                                   ("trash", "Delete", shots.delete)):
                b = Gtk.Button()
                b.set_image(icons.image(icon, 16, _GLYPH, scale))
                b.set_always_show_image(True)
                b.set_can_focus(False)     # the keyboard has Ctrl+C and Delete
                b.set_tooltip_text(tip)
                b.get_style_context().add_class("cs-shot-action")
                b.connect("clicked", lambda _b, a=act: a(entry))
                self._actions.pack_start(b, False, False, 0)
            self._actions.set_halign(Gtk.Align.END)
            self._actions.set_valign(Gtk.Align.START)
            self._actions.set_margin_top(12); self._actions.set_margin_end(12)
            self._actions.set_opacity(0)
            self._fade = _Spring(self._actions, lambda: self._actions.set_opacity(
                self._fade.value), response=0.18)
            layers.add_overlay(self._actions)
        self.add(layers)
        self.add_events(Gdk.EventMask.ENTER_NOTIFY_MASK | Gdk.EventMask.LEAVE_NOTIFY_MASK)
        self.connect("enter-notify-event", self._on_cross, True)
        self.connect("leave-notify-event", self._on_cross, False)

    def _on_cross(self, _w, ev, inside):
        if ev.detail == Gdk.NotifyType.INFERIOR or self._busy:
            return False   # moved onto one of our own buttons
        self._over = inside
        self._hover.to(1.0 if inside else 0.0)
        self._fade.to(1.0 if inside else 0.0)
        return False

    def _on_key(self, _w, ev, shots):
        if ev.keyval in (Gdk.KEY_Delete, Gdk.KEY_BackSpace):
            shots.delete(self._entry)
        elif ev.keyval in (Gdk.KEY_c, Gdk.KEY_C) and ev.state & Gdk.ModifierType.CONTROL_MASK:
            shots.copy(self._entry)
        else:
            return False
        return True

    def fit(self):
        """Once styled: "Yesterday 07:30" plus the size can be wider than a small
        tile and would stretch its whole column. The date matters more."""
        if self._caption.get_preferred_width()[1] > self._w:
            self._dims.hide()

    def _draw(self, _w, cr):
        w, h, t = self._w, self._h, max(0.0, min(1.0, self._hover.value))
        pressed = self.button.get_state_flags() & Gtk.StateFlags.ACTIVE
        icons._round_rect(cr, 0, 0, w, h, _RADIUS)
        cr.save()
        cr.clip()
        k = 1 + 0.035 * t - (0.02 if pressed else 0)
        cr.translate(w / 2, h / 2); cr.scale(max(1, k), max(1, k)); cr.translate(-w / 2, -h / 2)
        cr.set_source_surface(self._pic, 0, 0)
        cr.paint_with_alpha(0.45 if self._busy else 1)
        cr.restore()
        if pressed:
            icons._round_rect(cr, 0, 0, w, h, _RADIUS)
            cr.set_source_rgba(0, 0, 0, 0.18)
            cr.fill()
        # hairline edge, so white captures don't melt into a light panel
        icons._round_rect(cr, 0.5, 0.5, w - 1, h - 1, _RADIUS - 0.5)
        edge = theme.palette()["icon"][:3]
        cr.set_source_rgba(*edge, 0.14)
        cr.set_line_width(1)
        cr.stroke()
        ring = 1.0 if self.button.has_visible_focus() else t
        if ring > 0.01:
            c = Gdk.RGBA(); c.parse(theme.accent())
            icons._round_rect(cr, 1.25, 1.25, w - 2.5, h - 2.5, _RADIUS - 1.25)
            cr.set_source_rgba(c.red, c.green, c.blue, ring)
            cr.set_line_width(2.5)
            cr.stroke()
        return False


class _Shots(Gtk.Box):
    """The scrolling grid of tiles, with the "Deleted / Undo" line under it."""

    def __init__(self, columns, size, max_height, done, current=None, changed=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.current = current
        self._columns, self._size, self._done, self._changed = columns, size, done, changed
        self._deleted, self._timer = None, 0
        self._scroll = Gtk.ScrolledWindow()
        self._scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._scroll.set_propagate_natural_width(True)
        self._scroll.set_propagate_natural_height(True)
        self._scroll.set_max_content_height(max_height)
        self._scroll.get_style_context().add_class("cs-shots")
        self._grid = Gtk.Grid(column_spacing=4, row_spacing=4)
        self._grid.set_halign(Gtk.Align.CENTER)
        self._grid.set_margin_start(8); self._grid.set_margin_end(8)  # scrollbar
        self._scroll.add(self._grid)
        self._stage = Gtk.Overlay()
        self._stage.add(self._scroll)
        self.pack_start(self._stage, True, True, 0)

        pal = theme.palette()
        self._empty = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self._empty.set_border_width(28)
        self._empty.pack_start(icons.image("recent", 40, (*pal["icon"][:3], 0.35),
                                           self.get_scale_factor()), False, False, 4)
        for text, cls in (("No screenshots yet", "cs-shot-time"),
                          ("Your next captures will wait for you here.", "cs-hero-sub")):
            lbl = Gtk.Label(label=text)
            lbl.get_style_context().add_class(cls)
            self._empty.pack_start(lbl, False, False, 0)
        self.pack_start(self._empty, True, True, 0)

        # Floats over the tiles: nothing moves under the pointer.
        self._undo = Gtk.Revealer()
        self._undo.set_transition_type(Gtk.RevealerTransitionType.CROSSFADE)
        self._undo.set_transition_duration(140)
        self._undo.set_halign(Gtk.Align.CENTER)
        self._undo.set_valign(Gtk.Align.END)
        bar = Gtk.Box(spacing=4)
        bar.get_style_context().add_class("cs-undo")
        bar.pack_start(Gtk.Label(label="Screenshot deleted"), False, False, 0)
        undo = Gtk.Button(label="Undo")
        undo.get_style_context().add_class("cs-link")
        undo.connect("clicked", lambda *_: self._restore())
        bar.pack_start(undo, False, False, 0)
        self._undo.add(bar)
        self._stage.add_overlay(self._undo)
        self._stage.set_overlay_pass_through(self._undo, True)
        self.connect("destroy", lambda *_: self.commit())
        self.show_all()
        for w in (self._scroll, self._empty):  # refresh() decides which one shows
            w.set_no_show_all(True)

    def refresh(self):
        """Reload the list; returns how many screenshots there are."""
        old = sorted(self._grid.get_children(), key=lambda t: t.place)
        focus = next((t.place for t in old if t.button.is_focus()), None)
        for child in old:
            child.destroy()
        items = [e for e in history.entries() if e.id != self._deleted]
        scale = self.get_scale_factor()
        for i, e in enumerate(items):
            tile = _Tile(self, e, self._size, scale)
            tile.place = i
            self._grid.attach(tile, i % self._columns, i // self._columns, 1, 1)
        self._grid.show_all()
        for tile in self._grid.get_children():
            tile.fit()
        if focus is not None and items:
            self.focus(min(focus, len(items) - 1))
        self._scroll.set_visible(bool(items))
        self._empty.set_visible(not items)
        if self._changed:
            self._changed(len(items))
        return len(items)

    def focus(self, place=0):
        """Give the keyboard to a tile (the next usable one from `place` on)."""
        for tile in sorted(self._grid.get_children(), key=lambda t: t.place):
            if tile.place >= place and tile.button.get_sensitive():
                tile.button.grab_focus()
                return

    def limit_height(self, height):
        self._scroll.set_max_content_height(height)

    def hold_size(self):
        """Keep the current height when screenshots go away."""
        self.set_size_request(-1, self.get_allocated_height())

    def open(self, entry):
        history.open_editor(entry.id)   # its own window; nothing else changes
        self._done(None)

    def copy(self, entry):
        """Copy with the annotations drawn in, then get out of the way (as Copy
        does in the editor). wl-copy needs the keyboard focus on some desktops,
        so it runs once we're gone."""
        def go():
            try:
                surface, _keep = history.render(entry.id)
                ok = export.copy_to_clipboard(surface)
            except (OSError, ValueError):
                ok = False
            if ok:
                telemetry.count("copies")
            else:
                export.notify("Copy failed")
        self._done(go)

    def delete(self, entry):
        """Hide it now, delete it when the time to undo is over."""
        self.commit()
        self._deleted = entry.id
        self._timer = GLib.timeout_add_seconds(_UNDO_S, self._expired)
        self.refresh()
        self._undo.set_reveal_child(True)

    def _expired(self):
        self._timer = 0
        self.commit()
        return False

    def _restore(self):
        self._deleted = None
        self.commit()
        self.refresh()

    def commit(self):
        """Really delete what "Undo" could still bring back."""
        if self._timer:
            GLib.source_remove(self._timer)
        gone, self._deleted, self._timer = self._deleted, None, 0
        if gone:
            history.remove(gone)
        if not self.in_destruction():
            self._undo.set_reveal_child(False)


# ------------------------------------------------------------------- popover
class _Popover(Gtk.Popover):
    def __init__(self, button, current):
        super().__init__(relative_to=button)
        self.get_style_context().add_class("cs-popover")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.get_style_context().add_class("cs-pop")
        cap = Gtk.Label(label="Recent Screenshots", xalign=0)
        cap.get_style_context().add_class("cs-shot-heading")
        box.pack_start(cap, False, False, 0)
        self._shots = _Shots(2, (184, 115), 440, self._leave, current)
        box.pack_start(self._shots, True, True, 0)
        cap.show(); box.show()
        self.add(box)
        self.connect("closed", lambda *_: self._shots.commit())

    def refresh(self):
        # COSMIC cuts a popover off at the edge of its window: stay inside it.
        window = self.get_relative_to().get_toplevel()
        height = window.get_size()[1] + window.get_titlebar().get_allocated_height()
        self._shots.limit_height(max(150, min(440, height - 80)))
        self._shots.refresh()

    def _leave(self, then):
        self.popdown()
        if then:
            GLib.timeout_add(150, lambda: (then(), False)[1])


def popover(button, current=None):
    """A popover for `button`. `current` is the entry the calling editor shows."""
    return _Popover(button, current)


def confirm_clear(parent):
    """Ask, then delete the stored screenshots. True if they were deleted."""
    dlg = Gtk.MessageDialog(
        transient_for=parent, modal=True, message_type=Gtk.MessageType.QUESTION,
        text="Delete all recent screenshots?")
    dlg.format_secondary_text("Screenshots you saved to a folder are not touched.")
    dlg.add_button("Cancel", Gtk.ResponseType.CANCEL)
    dlg.add_button("Delete", Gtk.ResponseType.ACCEPT).get_style_context().add_class(
        "destructive-action")
    dlg.set_default_response(Gtk.ResponseType.CANCEL)
    ok = dlg.run() == Gtk.ResponseType.ACCEPT
    dlg.destroy()
    if ok:
        history.clear()
    return ok


# --------------------------------------------------------------------- shelf
class _Panel(Gtk.EventBox):
    """The shelf itself. Arrives and leaves the same way: fading, and growing
    the last few percent."""

    def __init__(self):
        super().__init__()
        self.set_visible_window(False)
        self.presence = 1.0

    def do_draw(self, cr):
        p = self.presence
        if p >= 0.999:
            return Gtk.EventBox.do_draw(self, cr)
        a = self.get_allocation()
        k = 0.96 + 0.04 * p
        cr.push_group()
        cr.translate(a.width / 2, a.height / 2); cr.scale(k, k)
        cr.translate(-a.width / 2, -a.height / 2)
        Gtk.EventBox.do_draw(self, cr)
        cr.pop_group_to_source()
        cr.paint_with_alpha(max(0.0, p))
        return False


class HistoryWindow:
    """`cosmicshot history`. A layer over the desktop where the compositor
    allows it (COSMIC, Plasma), else an ordinary window with the same content."""

    def __init__(self):
        theme.install(theme.is_dark())
        self._after = None
        self._leaving = False
        self.win = Gtk.Window(title="Recent Screenshots")
        self._floating = self._float()
        self._panel = _Panel()
        self._panel.set_halign(Gtk.Align.CENTER)
        self._panel.set_valign(Gtk.Align.CENTER)
        shelf = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        shelf.get_style_context().add_class("cs-shelf")
        if self._floating:
            shelf.get_style_context().add_class("floating")
        self._panel.add(shelf)
        display = Gdk.Display.get_default()
        tallest = min(display.get_monitor(i).get_geometry().height
                      for i in range(display.get_n_monitors()))
        self._shots = _Shots(3, (248, 155), max(240, round(tallest * 0.64)),
                             self._leave, changed=self._count)
        shelf.pack_start(self._header(), False, False, 0)
        shelf.pack_start(self._shots, True, True, 0)
        self.win.add(self._panel)
        self._show = _Spring(self.win, self._on_presence, response=0.26)
        self.win.connect("key-press-event", self._on_key)
        self.win.connect("button-press-event", self._on_press)
        self.win.connect("destroy", Gtk.main_quit)

    def _float(self):
        ctx = self.win.get_style_context()
        try:
            gi.require_version("GtkLayerShell", "0.1")
            from gi.repository import GtkLayerShell as L
            if not L.is_supported():
                raise ValueError("no layer shell")
        except (ValueError, ImportError):
            ctx.add_class("cs-window")
            self.win.set_position(Gtk.WindowPosition.CENTER)
            return False
        self._layer = L
        L.init_for_window(self.win)
        L.set_namespace(self.win, "cosmicshot-recent")
        L.set_layer(self.win, L.Layer.OVERLAY)
        for edge in (L.Edge.LEFT, L.Edge.RIGHT, L.Edge.TOP, L.Edge.BOTTOM):
            L.set_anchor(self.win, edge, True)
        L.set_keyboard_mode(self.win, L.KeyboardMode.EXCLUSIVE)
        L.set_exclusive_zone(self.win, -1)
        self.win.set_visual(self.win.get_screen().get_rgba_visual())
        self.win.set_app_paintable(True)
        self.win.connect("draw", self._draw_scrim)
        ctx.add_class("cs-scrim")
        return True

    def _draw_scrim(self, _w, cr):
        cr.save()
        cr.set_operator(1)  # cairo.OPERATOR_SOURCE
        cr.set_source_rgba(0, 0, 0, _SCRIM * max(0.0, min(1.0, self._show.value)))
        cr.paint()
        cr.restore()
        return False

    def _header(self):
        """Title and actions; "Clear" turns the row into its own question."""
        def button(label, style, cb):
            b = Gtk.Button(label=label)
            b.get_style_context().add_class(style)
            b.connect("clicked", lambda *_: cb())
            return b

        title = Gtk.Label(label="Recent Screenshots", xalign=0)
        title.get_style_context().add_class("cs-shelf-title")
        self._sub = Gtk.Label(xalign=0)
        self._sub.get_style_context().add_class("cs-hero-sub")
        names = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        names.pack_start(title, False, False, 0)
        names.pack_start(self._sub, False, False, 0)
        self._clear = button("Clear", "cs-secondary",
                             lambda: self._stack.set_visible_child_name("ask"))
        self._clear.show_all(); self._clear.set_no_show_all(True)
        close = Gtk.Button()
        close.set_image(icons.image("close", 14, theme.palette()["icon"],
                                    self.win.get_scale_factor()))
        close.set_always_show_image(True)
        close.get_style_context().add_class("cs-round")
        close.set_tooltip_text("Close (Esc)")
        close.connect("clicked", lambda *_: self._leave())
        normal = Gtk.Box(spacing=8)
        normal.pack_start(names, True, True, 0)
        normal.pack_end(close, False, False, 0)
        normal.pack_end(self._clear, False, False, 0)

        ask = Gtk.Box(spacing=8)
        q = Gtk.Label(label="Delete all recent screenshots?", xalign=0)
        q.get_style_context().add_class("cs-shelf-title")
        ask.pack_start(q, True, True, 0)
        ask.pack_end(button("Delete All", "cs-danger", self._do_clear), False, False, 0)
        ask.pack_end(button("Cancel", "cs-secondary",
                            lambda: self._stack.set_visible_child_name("title")),
                     False, False, 0)
        for b in (*normal.get_children(), *ask.get_children()):
            b.set_valign(Gtk.Align.CENTER)
        self._stack = Gtk.Stack()
        self._stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._stack.set_transition_duration(140)
        self._stack.add_named(normal, "title")
        self._stack.add_named(ask, "ask")
        self._stack.get_style_context().add_class("cs-shelf-head")
        return self._stack

    def _do_clear(self):
        self._shots.commit()
        history.clear()
        self._stack.set_visible_child_name("title")
        self._shots.refresh()

    def _count(self, n):
        self._sub.set_text("Click one to go on editing" if n else "Nothing here for now")
        self._clear.set_visible(n > 0)

    def _on_presence(self):
        self._panel.presence = self._show.value
        self.win.queue_draw()

    def _leave(self, then=None):
        """Fade out, close, then run `then`."""
        if self._leaving:
            return
        self._leaving, self._after = True, then
        if self._floating:   # the desktop has the keyboard back at once
            self._layer.set_keyboard_mode(self.win, self._layer.KeyboardMode.NONE)
        self._show.to(0.0, self.win.destroy, response=0.13)

    def _on_press(self, _w, ev):
        """A click beside the shelf closes it."""
        if not self._floating:
            return False
        a = self._panel.get_allocation()
        x, y = ev.x_root, ev.y_root   # the layer covers the whole monitor
        if not (a.x <= x < a.x + a.width and a.y <= y < a.y + a.height):
            self._leave()
        return True

    def _on_key(self, _w, ev):
        if ev.keyval != Gdk.KEY_Escape:
            return False
        if self._stack.get_visible_child_name() == "ask":
            self._stack.set_visible_child_name("title")
        else:
            self._leave()
        return True

    def run(self):
        self._shots.refresh()  # first, so it opens at the right size
        self._panel.show_all()
        if self._floating:
            self._panel.presence = 0.0
        self.win.show()
        self._shots.focus()
        GLib.timeout_add(400, lambda: (self._shots.hold_size(), False)[1])
        self._show.to(1.0)
        self._monitor = history.watch(self._shots.refresh)
        Gtk.main()
        if self._after:
            while Gtk.events_pending():
                Gtk.main_iteration()
            Gdk.Display.get_default().sync()
            self._after()

"""
The look of the launcher: a few controls, all drawn on one canvas.

tkinter's own controls can't lie on a picture, so these are pictures made with Pillow plus text of
the canvas. Positions and sizes are for a screen without scaling; px() turns them into real pixels.
Every control can be reached with Tab and used with Space or Enter.
"""

import ctypes
import os
import tkinter as tk

from PIL import Image, ImageDraw, ImageTk

GOLD, TEXT, DIM = "#d9b46c", "#eee6d8", "#a89c8b"
RED, GREEN = "#ec8468", "#93c47d"
DARK = "#14100d"
FIELD, LINE = "#1d1712", "#4b3d2b"
TEXT_FONT, TITLE_FONT = "Segoe UI", "Palatino Linotype"


def sharp_on_scaled_screens():
    """Otherwise Windows enlarges the finished picture. Call before the first window."""
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-2))
    except (AttributeError, OSError):
        pass    # Windows before 1703


def dark_title_bar(window):
    window.update_idletasks()
    hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
    for attribute, value in ((20, 1), (35, 0x0d1014)):      # dark mode; the colour DARK, on Windows 11
        try:
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attribute, ctypes.byref(ctypes.c_int(value)), 4)
        except (AttributeError, OSError):
            pass


def _rgb(color):
    return tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))


class Canvas(tk.Canvas):
    def __init__(self, root, width, height, picture):
        # As large as the screen scaling says, but never larger than the screen.
        self.scale_by = min(round(root.winfo_fpixels("1i") / 96, 2), (root.winfo_screenwidth() - 40) / width,
                            (root.winfo_screenheight() - 90) / height)
        w, h = self.px(width), self.px(height)
        super().__init__(root, width=w, height=h, highlightthickness=0, bd=0, bg=DARK)
        picture = Image.open(picture).resize((w, h), Image.LANCZOS)
        dim = Image.blend(picture, Image.new("RGB", (w, h), DARK), 0.55)
        self.backgrounds = {False: ImageTk.PhotoImage(picture), True: ImageTk.PhotoImage(dim)}
        self.background = self.create_image(0, 0, anchor="nw", image=self.backgrounds[False])
        self.pictures = {}
        self.controls, self.current = [], None
        for key, step in (("<Tab>", 1), ("<Shift-Tab>", -1)):
            root.bind(key, lambda e, s=step: self._next(s))
        for key in ("<space>", "<Return>"):
            self.bind(key, lambda e: self.current and self.current.enabled and self.current.press())

    def px(self, value):
        return round(value * self.scale_by)

    # ---- pictures
    def picture(self, key, make):
        if key not in self.pictures:
            self.pictures[key] = ImageTk.PhotoImage(make())
        return self.pictures[key]

    def shape(self, w, h, radius, fill, border=None, opacity=1.0, thick=1, shine=0.0):
        """A rounded rectangle. fill may be two colours, from top to bottom."""
        def make():
            n = 4       # drawn larger and scaled down, for smooth edges
            size = (self.px(w) * n, self.px(h) * n)
            r = self.px(radius) * n
            colors = fill if isinstance(fill, tuple) else (fill, fill)
            top, bottom = map(_rgb, colors)
            column = Image.new("RGB", (1, 64))
            for y in range(64):
                t = y / 63
                light = shine * max(0, 1 - t * 2.2)
                column.putpixel((0, y), tuple(min(255, round(a + (b - a) * t + 255 * light)) for a, b in zip(top, bottom)))
            image = column.resize(size, Image.BILINEAR)
            mask = Image.new("L", size, 0)
            ImageDraw.Draw(mask).rounded_rectangle([0, 0, size[0] - 1, size[1] - 1], r, fill=round(255 * opacity))
            if border:
                line = max(n, round(thick * self.scale_by * n))
                ImageDraw.Draw(image).rounded_rectangle([0, 0, size[0] - 1, size[1] - 1], r, outline=_rgb(border), width=line)
                ImageDraw.Draw(mask).rounded_rectangle([0, 0, size[0] - 1, size[1] - 1], r, outline=255, width=line)
            image.putalpha(mask)
            return image.resize((size[0] // n, size[1] // n), Image.LANCZOS)
        return self.picture(("shape", w, h, radius, fill, border, opacity, thick, shine), make)

    def icon(self, name, size, color):
        """Simple signs, drawn in a square of 24 x 24."""
        def make():
            n = self.px(size) * 4
            u = n / 24
            image = Image.new("RGBA", (n, n), _rgb(color) + (0,))
            mask = Image.new("L", (n, n), 0)
            d = ImageDraw.Draw(mask)
            box = lambda *v: [x * u for x in v]
            if name == "play":
                d.polygon(box(6, 3, 20, 12, 6, 21), fill=255)
            elif name == "host":
                for y in (3, 13):
                    d.rounded_rectangle(box(2.5, y, 21.5, y + 8), 2 * u, outline=255, width=round(1.9 * u))
                    d.ellipse(box(5.5, y + 2.8, 7.9, y + 5.2), fill=255)
                    d.line(box(11, y + 4, 18, y + 4), fill=255, width=round(1.7 * u))
            elif name == "settings":
                for y, x in ((5, 15), (12, 8), (19, 13)):
                    d.line(box(3, y, 21, y), fill=255, width=round(1.9 * u))
                    d.ellipse(box(x - 3.1, y - 3.1, x + 3.1, y + 3.1), fill=255)
                    d.ellipse(box(x - 1.3, y - 1.3, x + 1.3, y + 1.3), fill=0)
            elif name == "dot":
                d.ellipse(box(2, 2, 22, 22), fill=255)
            image.putalpha(mask)
            return image.resize((n // 4, n // 4), Image.LANCZOS)
        return self.picture(("icon", name, size, color), make)

    def file(self, path, size):
        return self.picture(("file", path, size), lambda: Image.open(path).resize((self.px(size),) * 2, Image.LANCZOS))

    # ---- things on the page
    def image(self, x, y, picture, anchor="nw", tag=""):
        return self.create_image(self.px(x), self.px(y), image=picture, anchor=anchor, tags=("page", tag))

    def text(self, x, y, text, size=13, color=TEXT, bold=False, title=False, anchor="nw", width=None, tag=""):
        font = (TITLE_FONT if title else TEXT_FONT, -self.px(size), "bold" if bold else "normal")
        return self.create_text(self.px(x), self.px(y), text=text, font=font, fill=color, anchor=anchor,
                                width=self.px(width) if width else 0, tags=("page", tag))

    def panel(self, x, y, w, h, opacity=0.80):
        return self.image(x, y, self.shape(w, h, 12, "#1a1511", "#3a2f22", opacity))

    def new_page(self, dim=False):
        for control in self.controls:
            control.remove()
        self.controls, self.current = [], None
        self.delete("page")
        self.itemconfig(self.background, image=self.backgrounds[dim])

    # ---- keyboard
    def _next(self, step):
        usable = [c for c in self.controls if c.enabled]
        if usable:
            i = usable.index(self.current) if self.current in usable else (-1 if step > 0 else 0)
            self.select(usable[(i + step) % len(usable)], by_keyboard=True)
        return "break"

    def select(self, control, by_keyboard=False):
        if self.current and self.current is not control:
            self.current.selected(False)
        self.current = control
        control.selected(True, by_keyboard)


class Control:
    """Something the mouse and the keyboard can use. The items on the canvas share self.tag."""
    enabled = True

    def __init__(self, canvas, x, y, w, h):
        self.canvas, self.box = canvas, (x, y, w, h)
        self.tag = "control%d" % id(self)
        self.over = self.marked = False
        canvas.controls.append(self)

    def listen(self):
        c = self.canvas
        c.tag_bind(self.tag, "<Enter>", lambda e: self._hover(True))
        c.tag_bind(self.tag, "<Leave>", lambda e: self._hover(False))
        c.tag_bind(self.tag, "<ButtonRelease-1>", self._clicked)

    def _hover(self, over):
        self.over = over
        self.canvas.config(cursor="hand2" if over and self.enabled else "")
        self.draw()

    def _clicked(self, event):
        x, y, w, h = map(self.canvas.px, self.box)
        if self.enabled and x <= event.x <= x + w and y <= event.y <= y + h:
            self.canvas.select(self)
            self.press()

    def selected(self, yes, by_keyboard=False):
        self.marked = yes and by_keyboard       # the frame would only distract with the mouse
        if yes:
            self.canvas.focus_set()
        self.draw()

    def enable(self, yes=True):
        self.enabled = yes
        self.draw()

    def show(self, yes=True):
        self.canvas.itemconfig(self.tag, state="normal" if yes else "hidden")
        self.enable(yes)

    def remove(self):
        self.canvas.config(cursor="")

    def draw(self):
        raise NotImplementedError

    def press(self):
        raise NotImplementedError


class Button(Control):
    STYLES = {      # fill, fill under the mouse, border, text
        "gold": (("#e2bd74", "#a97b35"), ("#f3d291", "#bd8c40"), "#f0d8a4", "#24180a"),
        "quiet": ("#2a2119", "#3b2e21", "#57462f", TEXT),
        "red": (("#8d3527", "#5f2018"), ("#a84333", "#73281e"), "#b4604f", "#fbeee6")}

    def __init__(self, canvas, x, y, w, h, text, command, style="quiet", size=14):
        super().__init__(canvas, x, y, w, h)
        self.command, self.style = command, style
        self.back = canvas.image(x, y, "", tag=self.tag)
        self.label = canvas.text(x + w / 2, y + h / 2 - 1, text, size, bold=style != "quiet", anchor="center", tag=self.tag)
        self.listen()
        self.draw()

    def draw(self):
        fill, hover, border, color = self.STYLES[self.style]
        x, y, w, h = self.box
        if not self.enabled:
            fill, border, color = "#241d17", "#3a3026", "#85796a"
        elif self.over:
            fill = hover
        if self.marked:
            border = "#ffffff"
        shine = 0.10 if self.enabled and self.style != "quiet" else 0
        self.canvas.itemconfig(self.back, image=self.canvas.shape(w, h, 8, fill, border, thick=2 if self.marked else 1, shine=shine))
        self.canvas.itemconfig(self.label, fill=color)

    def set_text(self, text):
        self.canvas.itemconfig(self.label, text=text)

    def press(self):
        self.command()


class Link(Control):
    """A word that can be clicked."""

    def __init__(self, canvas, x, y, text, command, size=13, anchor="nw"):
        self.label = canvas.text(x, y, text, size, GOLD, anchor=anchor)
        x0, y0, x1, y1 = (v / canvas.scale_by for v in canvas.bbox(self.label))
        super().__init__(canvas, x0, y0, x1 - x0, y1 - y0)
        canvas.addtag_withtag(self.tag, self.label)
        self.command, self.size = command, size
        self.listen()

    def draw(self):
        style = "underline" if self.over or self.marked else "normal"
        self.canvas.itemconfig(self.label, font=(TEXT_FONT, -self.canvas.px(self.size), style))

    def press(self):
        self.command()


class Toggle(Control):
    def __init__(self, canvas, x, y, text, value, command=None, width=400):
        super().__init__(canvas, x, y, 44, 24)
        self.value, self.command = value, command
        self.back = canvas.image(x, y, "", tag=self.tag)
        self.knob = canvas.image(x, y + 3, "", tag=self.tag)
        label = canvas.text(x + 56, y + 2, text, 13, width=width, tag=self.tag)
        x1, y1 = canvas.bbox(label)[2:]
        self.box = (x, y, x1 / canvas.scale_by - x, max(24, y1 / canvas.scale_by - y))
        self.listen()
        self.draw()

    def draw(self):
        c, (x, y, _, _) = self.canvas, self.box
        c.itemconfig(self.back, image=c.shape(44, 24, 12, "#a97b35" if self.value else "#2a2119",
                                              "#ffffff" if self.marked else "#e2bd74" if self.value or self.over else "#57462f"))
        c.itemconfig(self.knob, image=c.shape(18, 18, 9, "#fff6e4" if self.value else "#a89c8b"))
        c.coords(self.knob, c.px(x + (23 if self.value else 3)), c.px(y + 3))

    def set(self, value):
        self.value = value
        self.draw()

    def press(self):
        self.set(not self.value)
        if self.command:
            self.command(self.value)


class Choice(Control):
    """One of a few, side by side. Left and Right change it, too."""

    def __init__(self, canvas, x, y, w, options, value, command=None, h=34):
        super().__init__(canvas, x, y, w, h)
        self.options, self.value, self.command = options, value, command     # options: [(value, text), ...]
        canvas.image(x, y, canvas.shape(w, h, 8, FIELD, LINE), tag=self.tag)
        self.part = w / len(options)
        self.mark = canvas.image(x, y, "", tag=self.tag)
        self.labels = [canvas.text(x + self.part * (i + .5), y + h / 2 - 1, text, 13, anchor="center", tag=self.tag)
                       for i, (_, text) in enumerate(options)]
        self.listen()
        self.draw()

    def draw(self):
        c, (x, y, _, h) = self.canvas, self.box
        i = [v for v, _ in self.options].index(self.value)
        c.itemconfig(self.mark, image=c.shape(self.part - 4, h - 4, 6, "#4a3824", "#ffffff" if self.marked else GOLD))
        c.coords(self.mark, c.px(x + i * self.part + 2), c.px(y + 2))
        for k, label in enumerate(self.labels):
            c.itemconfig(label, fill=TEXT if k == i else DIM)

    def set(self, value):
        if value != self.value:
            self.value = value
            self.draw()
            if self.command:
                self.command(value)

    def _clicked(self, event):
        if self.enabled:
            self.canvas.select(self)
            i = int((event.x / self.canvas.scale_by - self.box[0]) / self.part)
            self.set(self.options[min(max(i, 0), len(self.options) - 1)][0])

    def press(self):
        values = [v for v, _ in self.options]
        self.set(values[(values.index(self.value) + 1) % len(values)])


class Field(Control):
    """A line to type in."""

    def __init__(self, canvas, x, y, w, text="", hint="", command=None, h=36):
        super().__init__(canvas, x, y, w, h)
        self.back = canvas.image(x, y, "", tag=self.tag)
        self.entry = tk.Entry(canvas, font=(TEXT_FONT, -canvas.px(14)), bg=FIELD, fg=TEXT, insertbackground=GOLD, bd=0,
                              relief="flat", highlightthickness=0, selectbackground="#7a5a2c", selectforeground="#ffffff",
                              disabledbackground=FIELD, disabledforeground=DIM)
        canvas.create_window(canvas.px(x + 11), canvas.px(y + h / 2), window=self.entry, anchor="w",
                             width=canvas.px(w - 22), tags=("page", self.tag))
        self.hint, self.empty = hint, False
        self.entry.bind("<FocusIn>", lambda e: self._focus(True))
        self.entry.bind("<FocusOut>", lambda e: self._focus(False))
        if command:
            self.entry.bind("<Return>", lambda e: command())
        self.set(text)

    def _focus(self, yes):
        if yes and self.canvas.current is not self:
            self.canvas.select(self)
        self.marked = yes
        if yes and self.empty:
            self.empty = False
            self.entry.delete(0, "end")
            self.entry.config(fg=TEXT)
        elif not yes:
            self.set(self.get())
        self.draw()

    def selected(self, yes, by_keyboard=False):
        if yes and self.canvas.focus_get() is not self.entry:
            self.entry.focus_set()
            self.entry.select_range(0, "end")

    def draw(self):
        x, y, w, h = self.box
        self.canvas.itemconfig(self.back, image=self.canvas.shape(w, h, 8, FIELD, GOLD if self.marked else LINE))

    def get(self):
        return "" if self.empty else self.entry.get().strip()

    def set(self, text):
        self.entry.delete(0, "end")
        self.empty = not text and bool(self.hint) and not self.marked
        self.entry.insert(0, self.hint if self.empty else text)
        self.entry.config(fg=DIM if self.empty else TEXT)
        self.entry.xview_moveto(1)      # the end of a long path says more than its start
        self.draw()

    def enable(self, yes=True):
        self.enabled = yes
        self.entry.config(state="normal" if yes else "disabled")

    def press(self):
        pass

    def remove(self):
        self.entry.destroy()


class Progress:
    """A bar that is only there while something is going on."""

    def __init__(self, canvas, x, y, w, h=6):
        self.canvas, self.box = canvas, (x, y, w, h)
        self.back = canvas.image(x, y, canvas.shape(w, h, h / 2, FIELD, LINE))
        self.bar = canvas.image(x, y, "")
        self.set(None)

    def set(self, part):
        """0..1, or None to hide it"""
        c, (x, y, w, h) = self.canvas, self.box
        for item in (self.back, self.bar):
            c.itemconfig(item, state="hidden" if part is None else "normal")
        if part is not None:
            c.itemconfig(self.bar, image=c.shape(max(h, round(w * min(part, 1))), h, h / 2, ("#f0cf8c", "#b98a40")))


def resource(name):
    return os.path.join(getattr(__import__("sys"), "_MEIPASS", os.path.dirname(os.path.abspath(__file__))), "art", name)

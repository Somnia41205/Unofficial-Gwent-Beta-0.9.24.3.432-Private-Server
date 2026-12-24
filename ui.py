"""
The look of the launcher: a few plain controls on one canvas.

tkinter's own controls look dated and stay small on scaled screens, so these are drawn. Positions
and sizes are for a screen without scaling; px() turns them into real pixels. Every control can be
reached with Tab and used with Space or Enter.
"""

import ctypes
import os
import sys
import tkinter as tk
from tkinter import font

from PIL import Image, ImageDraw, ImageTk

import game_setup

BACK, FIELD, LINE = "#1f1f1f", "#2a2a2a", "#454545"
TEXT, DIM, RED = "#e8e8e8", "#9d9d9d", "#f28b7d"
ACCENT, ACCENT_OVER = "#2c7a6c", "#348f7f"
FONTS = ("Arial", "Liberation Sans", "DejaVu Sans", "Tahoma") if game_setup.in_wine() else ("Segoe UI",)     # Proton shows Times for it


def sharp_on_scaled_screens():
    """Otherwise Windows enlarges the finished picture. Call before the first window."""
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-2))
    except (AttributeError, OSError):
        pass    # Windows before 1703


def dark_title_bar(window):
    window.update_idletasks()
    hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
    for attribute, value in ((20, 1), (35, 0x1f1f1f)):      # dark mode; the colour BACK, on Windows 11
        try:
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attribute, ctypes.byref(ctypes.c_int(value)), 4)
        except (AttributeError, OSError):
            pass


def resource(name):
    return os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))), "art", name)


class Canvas(tk.Canvas):
    def __init__(self, root, width, height):
        # As large as the screen scaling says, but never larger than the screen.
        self.scale_by = min(round(root.winfo_fpixels("1i") / 96, 2), (root.winfo_screenwidth() - 40) / width,
                            (root.winfo_screenheight() - 90) / height)
        super().__init__(root, width=self.px(width), height=self.px(height), highlightthickness=0, bd=0, bg=BACK)
        there = font.families(root)
        self.font = next((f for f in FONTS if f in there), "TkDefaultFont")
        self.width = width
        self.shapes = {}
        self.controls, self.current = [], None
        for key, step in (("<Tab>", 1), ("<Shift-Tab>", -1)):
            root.bind(key, lambda e, s=step: self._next(s))
        for key in ("<space>", "<Return>"):
            self.bind(key, lambda e: self.current and self.current.enabled and self.current.press())

    def px(self, value):
        return round(value * self.scale_by)

    # ---- things on the page
    def text(self, x, y, text, color=TEXT, size=13, bold=False, anchor="nw", width=None, tag=""):
        return self.create_text(self.px(x), self.px(y), text=text, font=(self.font, -self.px(size), "bold" if bold else "normal"),
                                fill=color, anchor=anchor, width=self.px(width) if width else 0, tags=("page", tag))

    def line(self, y):
        self.create_rectangle(0, self.px(y), self.px(self.width), self.px(y) + 1, fill="#333333", width=0, tags="page")

    def shape(self, w, h, radius, fill, border, sign=None):
        """A rectangle with round corners, with a check mark or a dot in it."""
        key = (w, h, radius, fill, border, sign)
        if key not in self.shapes:
            n = 4       # drawn larger and scaled down, for smooth edges
            a, b = self.px(w) * n, self.px(h) * n
            image = Image.new("RGB", (a, b), BACK)
            d = ImageDraw.Draw(image)
            d.rounded_rectangle([0, 0, a - 1, b - 1], self.px(radius) * n, fill, border, n * max(1, int(self.scale_by)))
            if sign == "check":
                d.line([a * .25, b * .52, a * .43, b * .70, a * .76, b * .33], "#ffffff", round(a * .11), "curve")
            elif sign == "dot":
                d.ellipse([a * .31, b * .31, a * .69, b * .69], "#ffffff")
            self.shapes[key] = ImageTk.PhotoImage(image.resize((a // n, b // n), Image.LANCZOS))
        return self.shapes[key]

    def right_of(self, item):
        return self.bbox(item)[2] / self.scale_by

    def new_page(self):
        for control in self.controls:
            control.remove()
        self.controls, self.current = [], None
        self.delete("page")
        self.config(cursor="")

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
    """Something the mouse and the keyboard can use. Its items on the canvas share self.tag."""
    enabled = True

    def __init__(self, canvas, x, y, w, h):
        self.canvas = canvas
        self.tag = "control%d" % id(self)
        self.over = self.marked = False
        self.area = canvas.create_rectangle(0, 0, 0, 0, fill=BACK, width=0, tags=("page", self.tag))
        self.place(x, y, w, h)
        canvas.controls.append(self)
        canvas.tag_bind(self.tag, "<Enter>", lambda e: self._hover(True))
        canvas.tag_bind(self.tag, "<Leave>", lambda e: self._hover(False))
        canvas.tag_bind(self.tag, "<ButtonRelease-1>", self._clicked)

    def place(self, x, y, w, h):
        """Where it reacts to the mouse."""
        self.box = (x, y, w, h)
        self.canvas.coords(self.area, *map(self.canvas.px, (x, y, x + w, y + h)))

    def _hover(self, over):
        self.over = over
        self.canvas.config(cursor="hand2" if over and self.enabled else "")
        self.draw()

    def _clicked(self, event):
        x0, y0, x1, y1 = self.canvas.coords(self.area)
        if self.enabled and x0 <= event.x <= x1 and y0 <= event.y <= y1:
            self.canvas.select(self)
            self.press_at(event.x / self.canvas.scale_by)

    def press_at(self, _x):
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
        pass

    def draw(self):
        raise NotImplementedError

    def press(self):
        raise NotImplementedError


class Button(Control):
    def __init__(self, canvas, x, y, w, h, text, command, main=False):
        super().__init__(canvas, x, y, w, h)
        self.command, self.main = command, main
        self.back = canvas.create_image(canvas.px(x), canvas.px(y), anchor="nw", tags=("page", self.tag))
        self.label = canvas.text(x + w / 2, y + h / 2, text, size=15 if main else 13, bold=main, anchor="center", tag=self.tag)
        self.draw()

    def draw(self):
        fill, border, color = (ACCENT_OVER if self.over else ACCENT, None, "#ffffff") if self.main else (
            "#383838" if self.over else FIELD, LINE, TEXT)
        if not self.enabled:
            fill, border, color = FIELD, None, "#777777"
        self.canvas.itemconfig(self.back, image=self.canvas.shape(*self.box[2:], 3, fill, "#ffffff" if self.marked else border))
        self.canvas.itemconfig(self.label, fill=color)

    def set_text(self, text):
        self.canvas.itemconfig(self.label, text=text)

    def press(self):
        self.command()


class Link(Control):
    """Words that can be clicked."""

    def __init__(self, canvas, x, y, text, command, anchor="nw"):
        super().__init__(canvas, x, y, 0, 0)
        self.label = canvas.text(x, y, text, anchor=anchor, tag=self.tag)
        self.command = command
        self.set_text(text)

    def set_text(self, text):
        c = self.canvas
        c.itemconfig(self.label, text=text)
        self.show(bool(text))
        if text:
            x0, y0, self.right, y1 = (v / c.scale_by for v in c.bbox(self.label))
            self.place(x0, y0, self.right - x0, y1 - y0)

    def draw(self):
        self.canvas.itemconfig(self.label, fill="#ffffff" if self.over or self.marked else TEXT, font=(
            self.canvas.font, -self.canvas.px(13), "underline"))

    def press(self):
        self.command()


class Tab(Control):
    """One of the words at the top."""

    def __init__(self, canvas, x, y, text, active, command):
        super().__init__(canvas, x, y, 0, 0)
        self.active, self.command = active, command
        self.label = canvas.text(x, y + 16, text, size=14, anchor="w", tag=self.tag)
        self.right = canvas.right_of(self.label)
        self.place(x, y, self.right - x, 34)
        if active:
            canvas.create_rectangle(canvas.px(x), canvas.px(y + 32), canvas.px(self.right), canvas.px(y + 34),
                                    fill=ACCENT_OVER, width=0, tags="page")
        self.draw()

    def draw(self):
        self.canvas.itemconfig(self.label, fill=TEXT if self.active or self.over or self.marked else DIM)

    def press(self):
        self.command()


class Check(Control):
    """A box to tick."""

    def __init__(self, canvas, x, y, text, value, command=None):
        super().__init__(canvas, x, y, 0, 0)
        self.value, self.command = value, command
        self.back = canvas.create_image(canvas.px(x), canvas.px(y + 2), anchor="nw", tags=("page", self.tag))
        self.label = canvas.text(x + 25, y + 10, text, anchor="w", tag=self.tag)
        self.place(x, y, canvas.right_of(self.label) - x, 20)
        self.draw()

    def draw(self):
        border = "#ffffff" if self.marked else ACCENT if self.value else DIM if self.over else "#6e6e6e"
        self.canvas.itemconfig(self.back, image=self.canvas.shape(16, 16, 2, ACCENT if self.value else BACK, border,
                                                                  "check" if self.value else None))

    def set(self, value):
        self.value = value
        self.draw()

    def press(self):
        self.set(not self.value)
        if self.command:
            self.command(self.value)


class Choice(Control):
    """One of a few, side by side."""

    def __init__(self, canvas, x, y, options, value, command=None):
        super().__init__(canvas, x, y, 0, 0)
        self.values, self.value, self.command = [v for v, _ in options], value, command     # options: [(value, text), ...]
        self.circles, self.ends, right = [], [], x
        for _, text in options:
            self.circles.append(canvas.create_image(canvas.px(right), canvas.px(y + 2), anchor="nw", tags=("page", self.tag)))
            label = canvas.text(right + 23, y + 10, text, anchor="w", tag=self.tag)
            right = canvas.right_of(label) + 22
            self.ends.append(right)
        self.right = right - 22
        self.place(x, y, self.right - x, 20)
        self.draw()

    def draw(self):
        for value, circle in zip(self.values, self.circles):
            on = value == self.value
            border = "#ffffff" if on and self.marked else ACCENT if on else "#6e6e6e"
            self.canvas.itemconfig(circle, image=self.canvas.shape(16, 16, 8, ACCENT if on else BACK, border, "dot" if on else None))

    def set(self, value):
        if value != self.value:
            self.value = value
            self.draw()
            if self.command:
                self.command(value)

    def press_at(self, x):
        self.set(self.values[next(i for i, end in enumerate(self.ends) if x < end)])

    def press(self):
        self.set(self.values[(self.values.index(self.value) + 1) % len(self.values)])


class Field(Control):
    """A line to type in."""

    def __init__(self, canvas, x, y, w, text="", command=None):
        super().__init__(canvas, x, y, w, 30)
        self.command = command
        self.back = canvas.create_image(canvas.px(x), canvas.px(y), anchor="nw", tags=("page", self.tag))
        self.entry = tk.Entry(canvas, font=(canvas.font, -canvas.px(13)), bg=FIELD, fg=TEXT, insertbackground=TEXT, bd=0,
                              highlightthickness=0, selectbackground=ACCENT, selectforeground="#ffffff",
                              disabledbackground=FIELD, disabledforeground=DIM)
        canvas.create_window(canvas.px(x + 8), canvas.px(y + 15), window=self.entry, anchor="w", width=canvas.px(w - 16),
                             tags=("page", self.tag))
        self.entry.bind("<FocusIn>", lambda e: self._focus(True))
        self.entry.bind("<FocusOut>", lambda e: self._focus(False))
        self.entry.bind("<Return>", lambda e: self.press())
        self.set(text)

    def _focus(self, yes):
        if yes and self.canvas.current is not self:
            self.canvas.select(self)
        self.marked = yes
        self.draw()

    def selected(self, yes, by_keyboard=False):
        if yes and self.canvas.focus_get() is not self.entry:
            self.entry.focus_set()
            self.entry.select_range(0, "end")

    def draw(self):
        self.canvas.itemconfig(self.back, image=self.canvas.shape(*self.box[2:], 3, FIELD, DIM if self.marked else LINE))

    def get(self):
        return self.entry.get().strip()

    def set(self, text):
        self.entry.delete(0, "end")
        self.entry.insert(0, text)
        self.entry.xview_moveto(1)      # the end of a long path says more than its start
        self.draw()

    def enable(self, yes=True):
        self.enabled = yes
        self.entry.config(state="normal" if yes else "disabled")

    def press(self):
        if self.command:
            self.command()

    def remove(self):
        self.entry.destroy()


class Progress:
    """A thin bar on the line at height y."""

    def __init__(self, canvas, y):
        self.canvas, self.y = canvas, canvas.px(y)
        self.bar = canvas.create_rectangle(0, 0, 0, 0, fill=ACCENT_OVER, width=0, tags="page")

    def set(self, part):
        """0..1, or None to hide it"""
        c = self.canvas
        c.coords(self.bar, 0, self.y - 1, round(c.px(c.width) * min(part or 0, 1)), self.y + c.px(2))

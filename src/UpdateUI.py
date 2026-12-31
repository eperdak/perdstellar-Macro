"""Main-thread update prompts. Workers only send data through the queue."""
import logging
from pathlib import Path
import queue
import sys
import threading
from tkinter import messagebox

import customtkinter as ctk

import Updater
from Release import VERSION, display


class Updates:
    def __init__(self, app):
        self.app = app
        self.root = app.root
        self.events = queue.SimpleQueue()
        self.window = None
        self.busy = False
        self.installing = False

    def startup(self):
        if getattr(sys, "frozen", False):
            threading.Thread(target=Updater.cleanup_after_restart, daemon=True).start()
            if self.app.auto_updates.get():
                self.check(manual=False)

    def check(self, manual=True):
        if self.busy:
            return
        if self.window is not None:
            self.window.lift()
            return
        self.manual = manual
        self.app.ui.check_button.configure(text="Checking…", state="disabled")
        self._background(Updater.latest)

    def _background(self, task):
        self.busy = True

        def worker():
            try:
                self.events.put(("done", task()))
            except Exception as exc:
                logging.getLogger("biomemacro").warning("Update failed: %s", exc)
                self.events.put(("error", exc))

        threading.Thread(target=worker, daemon=True, name="Update").start()
        self.root.after(70, self._poll)

    def _poll(self):
        while True:
            try:
                kind, value = self.events.get_nowait()
            except queue.Empty:
                self.root.after(70, self._poll)
                return
            if kind == "progress":
                self.bar.set(value)
                self.status.configure(text=f"Downloading… {value:.0%}" if value < 1 else "Checking signature…")
                continue
            self.busy = False
            self.app.ui.check_button.configure(text="Check for updates", state="normal")
            if kind == "error":
                self._error(value)
            elif self.installing:
                try:
                    Updater.handoff(value)
                except OSError as exc:
                    self._error(exc)
                    Updater.discard(value)
                else:
                    self.installing = False
                    self.app.on_close()
            elif value:
                self._prompt(value)
            elif self.manual:
                messagebox.showinfo("Updates", "You're up to date.", parent=self.root)
            return

    def _error(self, exc):
        if not (self.manual or self.installing):
            return
        self.installing = False
        self._dismiss()
        message = str(exc) if isinstance(exc, Updater.UpdateError) else (
            "Unable to update. Check your connection and folder permissions, then try again.")
        messagebox.showwarning("Updates", message, parent=self.root)

    def _dismiss(self):
        if self.window is not None and not self.installing:
            self.window.destroy()
            self.window = None

    def _prompt(self, release):
        self.window = window = ctk.CTkToplevel(self.root, fg_color="#202024")
        window.title("perdstellar's Macro")
        window.geometry("454x380")
        window.resizable(False, False)
        window.transient(self.root)
        if Path(self.app.ui.icon_path).is_file():
            window.after(250, lambda: window.iconbitmap(self.app.ui.icon_path))
        window.protocol("WM_DELETE_WINDOW", self._dismiss)
        window.bind("<Escape>", lambda _: self._dismiss())
        ctk.CTkLabel(window, text="Update available", font=ctk.CTkFont("Segoe UI Semibold", 21)
                     ).pack(anchor="w", padx=22, pady=(18, 4))
        ctk.CTkLabel(window, text=f"Installed   {display(VERSION)}       Latest   {display(release.version)}",
                     font=self.app.ui.body, text_color="#FF969A").pack(anchor="w", padx=22)
        box = ctk.CTkTextbox(window, height=150, font=self.app.ui.body, fg_color="#17171A", wrap="word")
        box.pack(fill="x", padx=22, pady=(10, 4))
        box.insert("1.0", release.notes)
        box.configure(state="disabled")
        self.status = ctk.CTkLabel(window, text="The app will restart after the update.",
                                   font=self.app.ui.small, text_color="#C1BFC8")
        self.status.pack(anchor="w", padx=22)
        self.bar = ctk.CTkProgressBar(window, height=5, progress_color="#FF777B", fg_color="#37373D")
        self.bar.set(0)
        footer = ctk.CTkFrame(window, fg_color="transparent")
        footer.pack(side="bottom", padx=22, pady=20, fill="x")
        self.confirm = ctk.CTkButton(footer, text="Update now", width=198, height=42, font=self.app.ui.heading,
                                     fg_color="#FF777B", hover_color="#FF9194", text_color="#280909",
                                     command=lambda: self._confirm(release))
        self.confirm.pack(side="left")
        self.later = ctk.CTkButton(footer, text="Later", width=198, height=42, font=self.app.ui.heading,
                                   fg_color="#303036", hover_color="#404047", command=self._dismiss)
        self.later.pack(side="right")

    def _confirm(self, release):
        if self.installing:
            return
        if not getattr(sys, "frozen", False):
            messagebox.showinfo("Updates", "Installation is available in the EXE build only.", parent=self.window)
            return
        if self.app.started:
            if not messagebox.askyesno("Update", "Stop the macro and install the update?", parent=self.window):
                return
            self.app.stop_macro()
        self.installing = True
        self.confirm.configure(state="disabled")
        self.later.configure(state="disabled")
        self.status.configure(text="Downloading…")
        self.bar.pack(fill="x", padx=22)
        self.window.grab_set()
        self._background(lambda: Updater.prepare(
            release, Path(sys.executable), lambda fraction: self.events.put(("progress", fraction))))

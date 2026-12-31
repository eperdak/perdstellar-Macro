import codecs
import configparser
import ctypes
import glob
import json
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import time
import webbrowser
import winreg
from ctypes import wintypes
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import customtkinter
import psutil
import pyautogui
import requests
import win32api
import win32con
import win32gui
import win32process
import win32ts
from PIL import Image, ImageChops, ImageGrab


MIN_ROBLOX_LOG_SIZE = 5000  # returned the log file size parser


# logging and exception handling

_log_base_dir = (
    os.path.dirname(sys.executable)
    if getattr(sys, 'frozen', False)
    else os.path.dirname(os.path.abspath(__file__))
)
LOG_FILE_PATH = os.path.join(_log_base_dir, 'crash.log')

logger = logging.getLogger('biomemacro')


def exception_handler(exc_type, exc_value, exc_tb):
    logger.exception(f"Uncaught exception: {exc_value}")
    ctypes.windll.user32.MessageBoxW(0, "Check crash.log for crash details.", "Crashed!", 0)
    sys.exit(1)


def _signal_launcher_ready():
    event_name = os.environ.get('PERDSTALLAR_READY_EVENT')
    if not event_name:
        return

    try:
        kernel32 = ctypes.windll.kernel32
        open_event = kernel32.OpenEventW
        open_event.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
        open_event.restype = ctypes.c_void_p

        set_event = kernel32.SetEvent
        set_event.argtypes = [ctypes.c_void_p]
        set_event.restype = ctypes.c_int

        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [ctypes.c_void_p]
        close_handle.restype = ctypes.c_int

        handle = open_event(0x0002, 0, event_name)
        if handle:
            try:
                set_event(handle)
            finally:
                close_handle(handle)
    except Exception:
        pass


def _asset_path(filename):
    if getattr(sys, 'frozen', False):
        base_path = getattr(sys, '_MEIPASS', os.path.dirname(sys.executable))
    else:
        base_path = os.path.dirname(os.path.abspath(__file__))

    return os.path.join(base_path, 'assets', filename)


# Connection monitoring and recovery adapted from MMacro by Manas
# (game.py and app.py, GPL-3.0, see LICENSE-MMacro.txt).
# Changes for perdstellar: per-run cancellation,
# BiomeTracker log access, Win32/Pillow input and the Anti-AFK clock.
LOG_DIR = os.path.join(os.getenv('LOCALAPPDATA', ''), 'Roblox', 'logs')
QUIET_S = HUNG_S = 300
GONE_S = 15
REJOIN_WAITS = (15, 30, 60)
NO_WINDOW_TRIES = 5
IN_GAME_S = 150
CLOSED_WAIT_S = 10
OUT_S = 180
PLAY_EVERY_S = 20
STALL_S = 600
SLEPT_S = 60
WATCH_EVERY = 0.5
START_S = 60
JOIN_SETTLE_S, CLOSED_SETTLE_S = 8, 2
MENU_S = 90
PLAY_WINDOW_DELAY_S = 30
PLAY_TRIGGER_DELAY_S = 60
PLAY_RETRY_S = 5
PLAY_TIMEOUT_S = 180
REJOIN_FOCUS_S = 3
PLAY_RGBS = ((126, 255, 145), (94, 123, 251))
PLAY_MIN, PLAY_TOL = 0.8, 30
CLIENT_EXES = {'robloxplayerbeta.exe', 'robloxplayerlauncher.exe',
               'robloxplayerinstaller.exe', 'robloxcrashhandler.exe'}
LOST = ('Lost connection with reason', 'Client has been disconnected with reason',
        'Disconnection Notification', 'ID_CONNECTION_LOST', 'leaveUGCGameInternal')
JOINED = ('Connection accepted from', 'Replicator created for player')
GAME_OUTPUT = '[FLog::Creator'
FROZEN = 'frozen'
ASKED = 'rejoin asked from Discord'     # closes Roblox and reopens, no wait
REJOIN_GRACE_S = 30.0   # let the game rejoin first

RPC_MARKER = "[BloxstrapRPC]"
_decoder = json.JSONDecoder()


def _presence(line):
    """The data of a presence line from the log, or None."""
    at = line.find(RPC_MARKER)
    if at < 0:
        return None
    try:
        payload, _ = _decoder.raw_decode(line[at + len(RPC_MARKER):].strip())
    except ValueError:
        return None
    if not isinstance(payload, dict) or payload.get("command") != "SetRichPresence":
        return None
    data = payload.get("data")
    return data if isinstance(data, dict) else {}


def aura_from_line(line):
    """The equipped aura's name from a presence line, or None."""
    data = _presence(line)
    state = data.get("state") if data else None
    m = re.match(r'\s*Equipped\s+(?:"(.*)"|(\S+))\s*$', state) if isinstance(state, str) else None
    if not m:
        return None
    return m.group(1) if m.group(1) is not None else m.group(2)


def time_from_line(line):
    """Epoch seconds from the line's leading timestamp, or None."""
    try:
        stamp = datetime.strptime(line[:24], "%Y-%m-%dT%H:%M:%S.%fZ")
    except (ValueError, TypeError):
        return None
    return stamp.replace(tzinfo=timezone.utc).timestamp()


TRAY_MARK = b"AppState/TrayMode"    # the tray icon's own log
GAME_MARK = b"! Joining game"       # tray launches write this too
JOIN_MARKS = tuple(mark.encode() for mark in JOINED)
SESSION_MARKS = JOIN_MARKS + (b'SetRichPresence',)
NEW_CLIENT_MARKS = SESSION_MARKS + tuple(mark.encode() for mark in LOST)
_tray = {}                          # path -> False (game log) or bytes read


def _find_in(path, start, marks, *, floor=0):
    """Reads a log from `start` in parts (a log can grow to gigabytes): (True, 0) once a mark shows, else
    (False, bytes read)."""
    with open(path, 'rb') as f:
        f.seek(max(floor, start - 64))
        while True:
            data = f.read(1 << 20)
            if any(m in data for m in marks):
                return True, 0
            if len(data) < 1 << 20:
                return False, f.tell()
            f.seek(-64, 1)


def tray_log(path):
    """Tray-only log with no game in it yet?"""
    seen = _tray.get(path)
    if seen is False:
        return False
    try:
        with open(path, "rb") as f:
            if seen is None:
                head = f.read(8192)
                if TRAY_MARK not in head and b'[FLog::RobloxStarter]' not in head:
                    if len(head) == 8192:
                        _tray[path] = False
                    return False                        # too short to tell yet
                seen = 0
        found, at = _find_in(path, seen, (GAME_MARK,) + SESSION_MARKS)
        _tray[path] = False if found else at
    except OSError:
        return False
    return _tray[path] is not False


def log_dirs(log_dir=LOG_DIR):
    """Log folders, plus the Microsoft Store Roblox's."""
    if log_dir != LOG_DIR:
        return [log_dir]
    base = os.getenv("LOCALAPPDATA") or os.path.expanduser("~")
    return [LOG_DIR] + glob.glob(os.path.join(base, "Packages", "ROBLOXCORPORATION.ROBLOX_*", "LocalState", "logs"))


def _stat(path, field):
    try:
        return getattr(os.stat(path), field)
    except OSError:
        return 0.0


def player_logs(log_dir=LOG_DIR, *, include_tray=False):
    candidates = []
    ahead = time.time() + 60
    for folder in log_dirs(log_dir):
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    name = entry.name.lower()
                    if not name.endswith('.log') or '_player_' not in name or 'crashhandler' in name:
                        continue
                    modified = _stat(entry.path, 'st_mtime')
                    candidates.append((modified if modified < ahead else 0, entry.path))
        except OSError:
            continue
    return [path for _, path in sorted(candidates, reverse=True) if include_tray or not tray_log(path)]


def newest_log(log_dir=LOG_DIR):
    names = player_logs(log_dir)
    # A launcher stub or the previous client flushing on exit can have a later
    # modification time than the game. Consider all joined clients.
    return max((p for p in names if joined_log(p)), key=lambda p: _stat(p, 'st_ctime'),
               default=names[0] if names else None)


STUB_QUIET_S = 10        # quiet this long = dead launch stub


_joined = {}             # path -> True or bytes read


def joined_log(path):
    """Has this log joined a game?"""
    seen = _joined.get(path, 0)
    if seen is True:
        return True
    try:
        found, at = _find_in(path, seen, SESSION_MARKS)
        _joined[path] = found or at
    except OSError:
        return False
    return _joined[path] is True


def moved_on(latest, path, joined=False):
    """Switch to a later-created `latest` (once joined, if `path` is), or once an unjoined `path` has gone quiet."""
    if latest is None or latest == path:
        return False
    if path is None or not os.path.exists(path):
        return True
    joined = joined or joined_log(path)
    if _stat(latest, "st_ctime") > _stat(path, "st_ctime"):
        return not joined or joined_log(latest)
    return not joined and time.time() - _stat(path, "st_mtime") > STUB_QUIET_S


def tidy_link(text):
    """Cut a pasted link's code where it stops ('...136155Roblox' has a word stuck on)."""
    text = re.sub(r'(privateServerLinkCode=\d+)[^\d&#\s]+', r'\1', (text or '').strip(), flags=re.I)
    return re.sub(r'(code=[a-fA-F0-9]{32})[^&#\s]+', r'\1', text, flags=re.I)


def web_link(text):
    """The first web address in the text. It ends at a backslash or quote: a browser reads those another way."""
    m = re.search(r'https?://[^\s\\"]+', text or '')
    return m.group(0) if m else ''


def deeplink(text):
    """roblox:// link for a game or private server URL, or None. A private link never falls back to public."""
    try:
        parts = urlsplit(web_link(text))
    except ValueError:
        return None
    if not re.fullmatch(r'([a-z0-9-]+\.)*roblox\.com', (parts.hostname or '').lower()):
        return None
    query = {k.lower(): v[0] for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
    path = [seg for seg in parts.path.split('/') if seg]
    if path and path[0].lower() in ('share', 'share-links', 'share_links'):
        code = query.get('code', '')
        if re.fullmatch(r'[a-fA-F0-9]{32}', code) and query.get('type', '').lower() == 'server':
            return 'roblox://navigation/share_links?code=%s&type=Server' % code
        return None
    for i, seg in enumerate(path[:2]):
        if seg.lower() in ('games', 'game-places') and i + 1 < len(path) and path[i + 1].isdigit():
            code = query.get('privateserverlinkcode')
            if code is None:
                return 'roblox://placeId=%s' % path[i + 1]
            return 'roblox://placeId=%s&linkCode=%s' % (path[i + 1], code) if re.fullmatch(r'[A-Za-z0-9]+', code) else None
    return None


def _lost_reason(line):
    m = re.search(r'reason\s*:?\s*(.+)$', line.strip(), re.I)
    return (m.group(1) if m else line.strip())[-120:]


READ_PART = 4 << 20       # log bytes read at a time


def _read_log_parts(path, position, size):
    """Independent byte cursors for biome detection and connection monitoring."""
    if position >= size:
        return
    with open(path, 'rb') as stream:
        stream.seek(position)
        while stream.tell() < size:
            data = stream.read(min(READ_PART, size - stream.tell()))
            if not data:
                break
            yield stream.tell(), data


def in_menu(watch):
    return watch.in_menu and time.time() - watch.menu_at < MENU_S


def in_game(watch):
    return (watch.aura not in (None, '_None_') or watch.left_menu) and not in_menu(watch)


class Watch:
    """Follow complete lines, keeping a disconnect even if JOINED follows in the same read."""

    def __init__(self, log_dir=None, client=None):
        self.log_dir = log_dir or LOG_DIR
        self.client = client
        self._lock = threading.RLock()
        self.dropped = None
        self._launch_offsets = None
        self._scan_offsets = {}
        self._reset(None)

    def _reset(self, path):
        self.path, self.pos, self.tail = path, 0, ''
        self._decoder = codecs.getincrementaldecoder('utf-8')('replace')
        self.joined = self.in_menu = self.left_menu = self.grew = self.told_idle = False
        self.session_start = 0
        self.menu_at = 0
        self.state, self.why, self.aura = None, '', None
        self.fresh = time.monotonic()

    def poll(self, now=None):
        with self._lock:
            return self._poll(now)

    def follow_from_end(self):
        """Snapshot every file, including the tray process that may become the game."""
        with self._lock:
            self._launch_offsets = {p: int(_stat(p, 'st_size'))
                                    for p in player_logs(self.log_dir, include_tray=True)}
            self._scan_offsets = self._launch_offsets.copy()
            self._reset(None)
            self.dropped = None

    def _launched_log(self):
        """Look for fresh session evidence, independent of file creation/flush order."""
        for path in player_logs(self.log_dir, include_tray=True):
            if path == self.path:
                continue
            try:
                size = os.path.getsize(path)
                offset = self._scan_offsets.get(path, 0)
                if size < offset:
                    self._launch_offsets[path] = offset = 0
                if size == offset:
                    continue
                start = self._launch_offsets.get(path, 0)
                # Late presence updates from a previous game must not steal
                # an established session. A reused file needs a fresh join.
                if self.path and start:
                    marks = JOIN_MARKS
                else:
                    marks = SESSION_MARKS if start or self.path else NEW_CLIENT_MARKS
                found, pos = _find_in(path, offset, marks, floor=start)
                self._scan_offsets[path] = size if found else pos
                if found:
                    return path
            except OSError:
                continue
        return None

    def _poll(self, now=None):
        now = time.time() if now is None else now
        launching = self._launch_offsets is not None
        newest = self._launched_log() if launching else newest_log(self.log_dir)
        initial = self.path is None
        if newest and (launching or moved_on(newest, self.path, self.joined)):
            if not initial:
                self.dropped = 'the client started again'
                if launching:
                    self._launch_offsets[self.path] = self._scan_offsets[self.path] = self.pos
            self._reset(newest)
            if launching:
                self.session_start = self.pos = self._launch_offsets.get(newest, 0)
            logger.info('Tracking Roblox log %s from byte %d', os.path.basename(newest), self.pos)
        if not self.path:
            return self.state
        try:
            size = os.path.getsize(self.path)
            if size < self.pos:
                self._reset(self.path)
            if size > self.pos:
                self.grew = self.grew or self.pos > 0
                self.fresh = time.monotonic()
                for self.pos, data in _read_log_parts(self.path, self.pos, size):
                    lines = (self.tail + self._decoder.decode(data)).split('\n')
                    self.tail = lines.pop()
                    for line in lines:
                        self._line(line, now, initial)
        except OSError:
            pass  # client may rotate a log between scanning and opening it
        return self.state

    def _line(self, line, now, initial):
        if RPC_MARKER in line:
            aura = aura_from_line(line)
            if aura is not None:
                # With no aura equipped, Sol's RNG reports Equipped _None_
                # after the menu. A lone _None_ is not evidence of entry.
                if self.in_menu and self.joined and '"largeImage"' in line:
                    self.left_menu = True
                self.aura, self.in_menu = aura, False
            elif 'In Main Menu' in line:
                self.left_menu = False
                self.in_menu = True
                self.menu_at = time_from_line(line) or now
        if GAME_OUTPUT in line:
            return
        if any(mark in line for mark in LOST):
            self.left_menu = False
            if self.state != 'lost':
                self.state, self.why = 'lost', _lost_reason(line)
            if not initial:
                self.dropped = self.why
        elif any(mark in line for mark in JOINED):
            self.state, self.why, self.joined = 'joined', '', True

    def quiet_for(self):
        return time.monotonic() - self.fresh

    def trouble(self, quiet_s=None, check_process=True):
        quiet_s = QUIET_S if quiet_s is None else quiet_s
        if check_process and self.client:
            if self.client.roblox_gone():
                self.follow_from_end()
                return 'Roblox is not running'
            if self.client.roblox_hung():
                return f'{FROZEN}: Roblox not responding for {HUNG_S} s'
        with self._lock:
            state = self._poll()
            drop, self.dropped = self.dropped, None
            if state == 'lost':
                return f'disconnected ({self.why})'
            if drop:
                return f'disconnected ({drop}) and came back by itself'
            if self.path and self.quiet_for() > quiet_s:
                candidates = player_logs(self.log_dir)
                if self.grew and candidates and candidates[0] == self.path:
                    return f'{FROZEN}: no new Roblox log lines for {quiet_s // 60} minutes'
                if not self.told_idle:
                    self.told_idle = True
                    logger.warning('No active writes to %s, ignoring idle log', os.path.basename(self.path))
        return None


def _processes(names):
    session = win32ts.ProcessIdToSessionId(os.getpid())
    for proc in psutil.process_iter(['name']):
        try:
            if ((proc.info['name'] or '').lower() in names
                    and win32ts.ProcessIdToSessionId(proc.pid) == session):
                yield proc
        except (psutil.Error, win32gui.error, OSError):
            continue


def player_command(scheme):
    """Desktop Roblox's command for this scheme, else the newest RobloxPlayerBeta.exe; None if only the Store one."""
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):     # the second hive holds an install for every user
        try:
            with winreg.OpenKey(hive, r'Software\Classes\%s\shell\open\command' % scheme) as k:
                command = winreg.QueryValueEx(k, '')[0]
        except OSError:
            continue
        if isinstance(command, str) and '%1' in command:
            exe = command.split('"')[1] if command.startswith('"') and command.count('"') > 1 else command.split(' ')[0]
            if os.path.isfile(exe):
                return command
    found = []
    for d in (os.environ.get('LOCALAPPDATA') or os.path.expanduser(r'~\AppData\Local'),
              os.environ.get('ProgramFiles(x86)'), os.environ.get('ProgramFiles')):
        if d:
            found += glob.glob(os.path.join(glob.escape(d), 'Roblox', 'Versions', '*', 'RobloxPlayerBeta.exe'))
    if not found:                                       # installed somewhere else: a running one says where
        for p in _processes({'robloxplayerbeta.exe'}):
            try:
                found.append(p.exe())
            except psutil.Error:
                continue
    try:
        return '"%s" %%1' % max(found, key=os.path.getmtime) if found else None
    except OSError:
        return None


def open_link(target):
    scheme = urlsplit(target).scheme.lower()
    if scheme in ('roblox', 'roblox-player'):
        command = player_command(scheme)
        if command:
            try:
                subprocess.Popen(command.replace('%1', target), close_fds=True)
                return
            except OSError:
                logger.warning('Desktop launch failed, trying the Windows protocol handler')
    os.startfile(target)


def play_mask(rgb, ref=PLAY_RGBS[0]):
    """Match the two secondary channels relative to the brightest one."""
    channels = rgb.convert('RGB').split()
    primary = max(range(3), key=ref.__getitem__)
    value = channels[primary]
    mask = value.point(lambda v: 255 if v >= PLAY_MIN * ref[primary] else 0)
    for i, channel in enumerate(channels):
        if i != primary:
            expected = value.point([round(v * ref[i] / ref[primary]) for v in range(256)])
            diff = ImageChops.difference(channel, expected)
            mask = ImageChops.darker(mask, diff.point(lambda d: 255 if d <= PLAY_TOL else 0))
    return mask


def _runs(projection, gap):
    first = last = None
    for i, present in enumerate(projection):
        if present:
            if last is not None and i - last > gap:
                yield first, last + 1
                first = None
            if first is None:
                first = i
            last = i
    if first is not None:
        yield first, last + 1


def _play_at(mask, box, button):
    """Match grouped pixels near Play, rejecting grass of the same colour above it."""
    left, top, right, bottom = button
    w, h = right - left, bottom - top
    best = None
    area = 0
    for y0, y1 in _runs(mask.getprojection()[1], 8):
        band = mask.crop((0, y0, mask.width, y1))
        for x0, x1 in _runs(band.getprojection()[0], 40):
            pixels = band.crop((x0, 0, x1, band.height))
            count = pixels.histogram()[255]
            if count > area:
                area, best = count, (pixels, x0, y0)
    if not best or not max(20, 150 * w * h / (576 * 108)) <= area <= 1.3 * w * h:
        return None
    pixels, x0, y0 = best
    sx = sy = 0
    for i, matched in enumerate(pixels.getdata()):
        if matched:
            sx += i % pixels.width
            sy += i // pixels.width
    x, y = box[0] + x0 + sx // area, box[1] + y0 + sy // area
    if not (left - h <= x <= right + h and top - h / 2 <= y <= bottom + h / 2):
        return None
    l, t = left - box[0], top - box[1]
    inside = mask.crop((l, t, l + w, t + h))
    above = mask.crop((l, max(0, t - 3 * h), l + w, max(0, t - h // 2)))
    if above.height and above.histogram()[255] * 3 * h > inside.histogram()[255] * above.height:
        return None
    return x, y


def _play_box(rect):
    # MMacro loadingPlayButton (49, 959, 432, 81 on a 1920x1080 client).
    x, y, w, h = rect
    return (x + round(w * .0256), y + round(h * .8875),
            x + round(w * .2506), y + round(h * .9625))


class _MouseInput(ctypes.Structure):
    _fields_ = [('dx', wintypes.LONG), ('dy', wintypes.LONG), ('mouseData', wintypes.DWORD),
                ('dwFlags', wintypes.DWORD), ('time', wintypes.DWORD), ('dwExtraInfo', ctypes.c_size_t)]


class _Input(ctypes.Structure):
    # MOUSEINPUT is the largest member of the Win32 INPUT union.
    _fields_ = [('type', wintypes.DWORD), ('mi', _MouseInput)]


_send_input = ctypes.WinDLL('user32', use_last_error=True).SendInput
_send_input.argtypes = (wintypes.UINT, ctypes.POINTER(_Input), ctypes.c_int)
_send_input.restype = wintypes.UINT
_MOVE = win32con.MOUSEEVENTF_MOVE | win32con.MOUSEEVENTF_MOVE_NOCOALESCE


def _send_mouse(flags, dx=0, dy=0):
    event = _Input(type=0, mi=_MouseInput(dx=dx, dy=dy, dwFlags=flags))
    ctypes.set_last_error(0)
    if _send_input(1, ctypes.byref(event), ctypes.sizeof(event)) != 1:
        logger.warning('Play mouse input rejected: flags=%#x error=%d', flags, ctypes.get_last_error())
        return False
    return True


def _move_mouse(point):
    """Send an absolute move to the centre of a pixel on the virtual desktop."""
    get = win32api.GetSystemMetrics
    x = point[0] - get(win32con.SM_XVIRTUALSCREEN)
    y = point[1] - get(win32con.SM_YVIRTUALSCREEN)
    w, h = get(win32con.SM_CXVIRTUALSCREEN), get(win32con.SM_CYVIRTUALSCREEN)
    if not (0 <= x < w and 0 <= y < h):
        return False
    return _send_mouse(_MOVE | win32con.MOUSEEVENTF_ABSOLUTE | win32con.MOUSEEVENTF_VIRTUALDESK,
                       (x * 65536 + 32768) // w, (y * 65536 + 32768) // h)


def _cursor_shape():
    try:
        return win32gui.GetCursorInfo()[:2]  # visibility flags and cursor handle
    except win32gui.error:
        return None


class RobloxClient:
    """Windows adapter. All window coordinates are relative to the Roblox client area."""

    def __init__(self, find_window):
        self.find_window = find_window
        self.window_seen = None
        self.hung_since = None
        self.hung_hwnd = None

    def roblox_running(self):
        if self.find_window():
            self.window_seen = time.monotonic()
            return True
        return False

    def roblox_gone(self):
        if self.roblox_running():
            return False
        return self.window_seen is None or time.monotonic() - self.window_seen > GONE_S

    def roblox_hung(self):
        hwnd = self.find_window()
        if not hwnd or not ctypes.windll.user32.IsHungAppWindow(wintypes.HWND(hwnd)):
            self.hung_since = None
            return False
        if self.hung_since is None or hwnd != self.hung_hwnd:
            self.hung_since, self.hung_hwnd = time.monotonic(), hwnd
        return time.monotonic() - self.hung_since >= HUNG_S

    def roblox_starting(self):
        return any(_processes(CLIENT_EXES - {'robloxcrashhandler.exe'}))

    def close_roblox(self, stop, nap, wait=15):
        end = time.monotonic() + wait
        while not stop():
            for proc in _processes(CLIENT_EXES):
                if stop():
                    return False
                try:
                    proc.kill()
                except psutil.Error:
                    continue
            if not nap(0.5):
                return False
            if not self.roblox_running() and not self.roblox_starting():
                return True
            if time.monotonic() >= end:
                return False
        return False

    def focus_roblox(self):
        """One activation attempt. Windows can deny a foreground request."""
        try:
            hwnd = self.find_window()
            if not hwnd:
                return None
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            if win32gui.GetForegroundWindow() != hwnd:
                win32gui.SetForegroundWindow(hwnd)
            return hwnd if win32gui.GetForegroundWindow() == hwnd else None
        except (OSError, win32gui.error, RuntimeError):
            logger.debug('Roblox activation failed', exc_info=True)
            return None

    def foreground(self):
        hwnd = self.find_window()
        return bool(hwnd and win32gui.GetForegroundWindow() == hwnd)

    def prepare_play(self, stop):
        """Keep Roblox in front while its input settles. Never switch to the macro."""
        if stop():
            return False
        hwnd = self.focus_roblox()
        if not hwnd:
            return False
        time.sleep(.25)
        try:
            return not stop() and win32gui.GetForegroundWindow() == hwnd
        except (OSError, win32gui.error, RuntimeError):
            logger.debug('Play focus check failed', exc_info=True)
            return False

    def _client(self):
        """Reading the screen or retrying a click must never activate a window."""
        hwnd = self.find_window()
        if not hwnd or win32gui.IsIconic(hwnd) or win32gui.GetForegroundWindow() != hwnd:
            return None
        _, _, w, h = win32gui.GetClientRect(hwnd)
        if w < 100 or h < 100:
            return None
        x, y = win32gui.ClientToScreen(hwnd, (0, 0))
        return hwnd, (x, y, w, h)

    def find_play(self):
        try:
            target = self._client()
            if not target:
                return None
            hwnd, rect = target
            x, y, w, h = rect
            box = (x, y + round(h * .72), x + round(w * .4), y + h)
            if win32gui.GetForegroundWindow() != hwnd:
                return None
            rgb = ImageGrab.grab(bbox=box, all_screens=True)
            for ref in PLAY_RGBS:
                point = _play_at(play_mask(rgb, ref), box, _play_box(rect))
                if point:
                    return point
        except (OSError, win32gui.error, RuntimeError):
            logger.debug('Roblox screen unavailable', exc_info=True)
        return None

    def _hover_play(self, hwnd, rect, point, stop):
        """Cross the button edge on every attempt, including retries at the same pixel."""
        def active(pos):
            return (not stop() and win32gui.GetForegroundWindow() == hwnd
                    and win32gui.WindowFromPoint(pos) == hwnd)

        if not active(point):
            return False
        pyautogui.failSafeCheck()
        _, top, _, bottom = _play_box(rect)
        above = (point[0], max(rect[1], top - max(4, (bottom - top) // 4)))
        if active(above):
            if not _move_mouse(above):
                return False
            time.sleep(.08)
            pos = win32gui.GetCursorPos()
            if abs(pos[0] - above[0]) > 1 or abs(pos[1] - above[1]) > 1:
                logger.debug('Play approach interrupted: expected=%s actual=%s', above, pos)
                return False
        before = _cursor_shape()
        if not active(point) or not _move_mouse(point):
            return False
        # SetCursorPos alone can leave Roblox in its previous input mode.
        # Give it relative motion on separate frames while over Play.
        for dx in (2, -2):
            time.sleep(.05)
            pos = win32gui.GetCursorPos()
            if not active(pos) or abs(pos[0] - point[0]) > 6 or abs(pos[1] - point[1]) > 1:
                return False
            if not _send_mouse(_MOVE, dx, 0):
                return False
        time.sleep(.15)
        after = _cursor_shape()
        logger.debug('Play hover: cursor_changed=%s', before != after)
        pos = win32gui.GetCursorPos()
        return active(pos) and abs(pos[0] - point[0]) <= 4 and abs(pos[1] - point[1]) <= 1

    def click(self, point, stop):
        try:
            if stop():
                return False
            target = self._client()
            if not target:
                return False
            hwnd, rect = target
            x, y, w, h = rect
            if point is None:
                l, t, r, b = _play_box(rect)
                point = ((l + r) // 2, (t + b) // 2)
            if not (x <= point[0] < x + w and y <= point[1] < y + h):
                return False
            if not self._hover_play(hwnd, rect, point, stop):
                return False
            if not _send_mouse(win32con.MOUSEEVENTF_LEFTDOWN):
                return False
            try:
                time.sleep(.08)
            finally:
                if not _send_mouse(win32con.MOUSEEVENTF_LEFTUP):
                    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
            logger.info('Sent Play click at %s', point)
            return True
        except (OSError, win32gui.error, RuntimeError, pyautogui.FailSafeException):
            logger.warning('Could not click Roblox', exc_info=True)
            return False


class Connection:
    """One macro run. Only play() launches the client or sends input."""

    def __init__(self, client, log_dir, server_link='', auto_reconnect=False, rejoin_browser=False,
                 on_disconnect=None, on_game_log=None):
        self.client, self.log_dir = client, log_dir
        self.server_link = tidy_link(server_link)
        self.reconnect_on, self.browser_rejoin = auto_reconnect, rejoin_browser
        self.on_disconnect = on_disconnect
        self.on_game_log = on_game_log
        self.starting_without_window = False
        self.disconnect_notified = False
        self.stopped_by_disconnect = False
        self.abort = threading.Event()
        self.paused = False
        self.watch = self._new_watch()
        self.need_rejoin = self.out_since = None
        self.rejoining = False
        self.beat = time.monotonic()
        self._look_at = self._played = -float('inf')
        self.afk_left = None

    def _new_watch(self):
        return Watch(self.log_dir, self.client)

    def stopped(self):
        return self.abort.is_set() or self.paused

    def nap(self, seconds):
        end = time.monotonic() + seconds
        while not self.stopped():
            self.beat = time.monotonic()
            if self.beat >= end:
                return True
            self.abort.wait(min(0.25, end - self.beat))
        return False

    def connected(self, watch=None):
        watch = watch or self.watch
        return self.client.roblox_running() and watch.poll() == 'joined' and in_game(watch)

    def came_back(self, wait=REJOIN_GRACE_S):
        end = time.monotonic() + wait
        while not self.stopped() and time.monotonic() < end:
            if self.connected():
                return True
            if not self.nap(min(3, end - time.monotonic())):
                break
        return False

    def press_play(self, point=None, *, focus=False):
        if self.stopped():
            return False
        if focus:
            if not self.client.prepare_play(self.stopped):
                return False
            # The previous press can finish loading while focus settles.
            if self._poll_entry(self.watch) == 'lost' or in_game(self.watch):
                return False
        if point is None or focus:
            point = self.client.find_play() or point
        return self.client.click(point, self.stopped)

    def _poll_entry(self, watch):
        """Follow biomes during loading without advancing the Anti-AFK clock."""
        previous = watch.path, watch.pos
        state = watch.poll()
        if (self.on_game_log and watch.path and state != 'lost' and not self.stopped()
                and previous != (watch.path, watch.pos)):
            self.on_game_log(watch.path, watch.session_start)
        return state

    def _hold_rejoin_focus(self, now, next_focus_at):
        """Only the two launch loops call this. No background focus worker survives entry."""
        if now >= next_focus_at and not self.stopped():
            if not self.client.focus_roblox():
                logger.debug('Roblox is not in front, retrying focus in %d s', REJOIN_FOCUS_S)
            return now + REJOIN_FOCUS_S
        return next_focus_at

    def rejoin(self, frozen=False, *, trigger_at=None):
        if trigger_at is None:
            trigger_at = time.monotonic()
        target = deeplink(self.server_link)
        if not target or self.stopped():
            return False
        if not frozen and self.client.roblox_running() and self.came_back():
            return True
        if self.stopped():
            return False
        if frozen or self.client.roblox_running():
            if not self.client.close_roblox(self.stopped, self.nap) or not self.nap(CLOSED_SETTLE_S):
                return False
        watch = self._new_watch()
        watch.follow_from_end()
        if self.stopped():
            return False
        open_link(web_link(self.server_link) if self.browser_rejoin else target)
        self.watch = watch
        return self._join(watch, trigger_at=trigger_at)

    def _join(self, watch, *, trigger_at=None):
        """Wait for a new client and the first successful Play click or direct entry."""
        launched = time.monotonic()
        if trigger_at is None:
            trigger_at = launched
        deadline = trigger_at + PLAY_TIMEOUT_S
        play_at = trigger_at + PLAY_TRIGGER_DELAY_S
        window_seen = started = False
        next_focus_at = launched
        while not self.stopped():
            self._poll_entry(watch)
            now = time.monotonic()
            # A normal launch may log a leave immediately before joining.
            if watch.state == 'lost' and (watch.joined or 'leaveUGCGameInternal' not in watch.why):
                return False
            if now >= deadline:
                return False
            if not self.client.roblox_running():
                if not started and not window_seen and now - launched > START_S:
                    started = self.client.roblox_starting()
                    if not started:
                        return False
                self.nap(min(1, deadline - now))
                continue
            if not window_seen:
                window_seen = True
                play_at = min(play_at, now + PLAY_WINDOW_DELAY_S)
            if in_game(watch):
                return (self.nap(JOIN_SETTLE_S) and self.client.roblox_running()
                        and watch.poll() != 'lost' and in_game(watch))
            next_focus_at = self._hold_rejoin_focus(now, next_focus_at)
            if now >= play_at:
                at = self.client.find_play()
                if at is not None or watch.in_menu:
                    clicked = self.press_play(at, focus=True)
                    play_at = now + PLAY_RETRY_S
                    if clicked:
                        # Only a successful click enables the no-log fallback.
                        remaining = max(0, deadline - time.monotonic())
                        return self.wait_in_game(min(IN_GAME_S, remaining), next_play_at=play_at,
                                                 next_focus_at=next_focus_at)
            until = min(deadline, play_at) if play_at > now else deadline
            self.nap(max(0, min(.5, min(until, next_focus_at) - time.monotonic())))
        return False

    def wait_in_game(self, limit=IN_GAME_S, *, next_play_at=None, next_focus_at=None):
        """Keep the same focus and Play timers until the new session is ready."""
        end = time.monotonic() + limit
        if next_play_at is None:
            next_play_at = time.monotonic()
        if next_focus_at is None:
            next_focus_at = time.monotonic()
        clear_since = None
        while not self.stopped() and time.monotonic() < end:
            if not self.client.roblox_running() or self._poll_entry(self.watch) == 'lost':
                return False
            if in_game(self.watch):
                return True
            now = time.monotonic()
            next_focus_at = self._hold_rejoin_focus(now, next_focus_at)
            at = self.client.find_play()
            # This watch starts at launch. An old menu timestamp alone cannot
            # confirm entry when the button was clicked but nothing changed.
            if at is not None or self.watch.in_menu:
                clear_since = None
                if now >= next_play_at:
                    self.press_play(at, focus=True)
                    next_play_at = now + PLAY_RETRY_S
            elif (self.watch.path is None or self.watch.state == 'joined') and self.client.foreground():
                if clear_since is None:
                    clear_since = now
                if now - clear_since > 20:
                    return True
            else:
                clear_since = None
            until = min(end, next_play_at) if next_play_at > now else end
            self.nap(max(0, min(1, min(until, next_focus_at) - time.monotonic())))
        return False

    def _try_play(self, at):
        now = time.monotonic()
        if now - self._played >= PLAY_EVERY_S:
            self.press_play(at)
            self._played = now

    def wait_for_game(self, why):
        logger.info('Waiting for initial Roblox launch: %s', why)
        while self.nap(5):
            if not self.client.roblox_running():
                continue
            if self.connected():
                return True
            at = self.client.find_play()
            if at is not None:
                self._try_play(at)
        return False

    def reconnect(self):
        self.rejoining = True
        why = self.need_rejoin
        try:
            ok = self._reconnect()
            if ok:
                self.starting_without_window = False
                self.disconnect_notified = False
                self.watch.dropped = None
                self.watch.fresh = time.monotonic()
                self._look_at = 0
            elif self.paused:
                self.need_rejoin = why
            return ok
        finally:
            self.rejoining = False

    def _reconnect(self):
        # The first deadline includes the manual-close and self-rejoin grace periods.
        trigger_at = time.monotonic()
        why, self.need_rejoin = self.need_rejoin or '', None
        self.out_since = None
        if self.stopped():
            return False
        # An absent window at Start isn't a crash. Keep the initial manual
        # wait, but stop detection on an actual disconnect when reconnect is off.
        reconnecting = self.reconnect_on
        if self.starting_without_window and not reconnecting:
            return self.wait_for_game(why)
        if not self.starting_without_window and why != ASKED and not self.disconnect_notified:
            self.disconnect_notified = True
            self.stopped_by_disconnect = not reconnecting
            if self.on_disconnect:
                self.on_disconnect(reconnecting)
        if self.stopped_by_disconnect:
            self.abort.set()
            return False
        if 'by itself' in why and self.connected():
            return True
        frozen = why.startswith(FROZEN) and bool(deeplink(self.server_link))
        if why.startswith('disconnected (') and not self.client.roblox_running():
            if not self.nap(CLOSED_WAIT_S):
                return False
        attempt = no_window = 0
        while not self.stopped():
            self.beat = time.monotonic()
            try:
                ok = self.rejoin(frozen=frozen or why == ASKED or attempt > 0,
                                 trigger_at=trigger_at)
                self.beat = time.monotonic()
                if self.stopped():
                    return False
                if ok:
                    return True
            except Exception as exc:
                logger.warning('Rejoin failed (%s)', type(exc).__name__)
            if self.stopped():
                return False
            no_window = 0 if self.client.roblox_running() else no_window + 1
            if no_window >= NO_WINDOW_TRIES:
                logger.error('Roblox failed to open %d times, stopping macro', no_window)
                self.abort.set()
                return False
            wait = REJOIN_WAITS[min(attempt, len(REJOIN_WAITS) - 1)]
            attempt += 1
            if time.monotonic() >= trigger_at + PLAY_TIMEOUT_S:
                logger.warning('Roblox entry timed out after %d s, reopening', PLAY_TIMEOUT_S)
            else:
                logger.warning('Rejoin attempt %d failed, retrying in %d s', attempt, wait)
                if not self.nap(wait):
                    return False
            trigger_at = time.monotonic()
        return False

    def ready_to_play(self):
        why = self.watch.trouble(quiet_s=float('inf'))
        if why and self.client.roblox_running() and self.client.find_play() is None and in_game(self.watch):
            # A stale disconnect on startup shouldn't close a running game.
            why = self.watch.state = self.watch.dropped = None
        self.need_rejoin = why
        self.starting_without_window = why == 'Roblox is not running'
        return not why

    def check_in_game(self):
        now = time.monotonic()
        if now < self._look_at or self.need_rejoin:
            return
        self._look_at = now + 5
        if not self.client.roblox_running() or in_game(self.watch):
            self.out_since = None
            return
        at = self.client.find_play()
        if at is None and not in_menu(self.watch):
            self.out_since = None
            return
        if self.out_since is None:
            self.out_since = now
        if at is not None:
            self._try_play(at)
        if now - self.out_since > OUT_S:
            self.need_rejoin = f'not in a game for {OUT_S // 60} minutes'

    def _watch_connection(self, restart):
        last = time.time()
        while not self.abort.wait(WATCH_EVERY):
            now = time.time()
            gap, last = now - last, now
            if gap > SLEPT_S:
                self.beat = time.monotonic()
                logger.warning('PC asleep for %.0f s', gap)
            if self.paused:
                self.beat = time.monotonic()
                continue
            if not self.rejoining and not self.need_rejoin:
                watch = self.watch
                try:
                    why = watch.trouble()
                except Exception:
                    logger.exception('Connection check failed')
                else:
                    if why and watch is self.watch and not self.rejoining and not self.need_rejoin:
                        self.need_rejoin = why
                        logger.warning('Connection trouble: %s', why)
            if time.monotonic() - self.beat > STALL_S and not self.abort.is_set():
                logger.error('No macro progress for %d s, restarting worker', STALL_S)
                restart()
                self.abort.set()
                return

    def play(self, tick, restart):
        self.ready_to_play()
        self.beat = time.monotonic()
        threading.Thread(target=self._watch_connection, args=(restart,), daemon=True,
                         name='ConnectionWatch').start()
        previous = None
        while not self.abort.is_set():
            now = self.beat = time.monotonic()
            if self.paused:
                previous = None
                self.abort.wait(.25)
                continue
            if self.need_rejoin:
                previous = None
                if not self.reconnect() and not self.paused:
                    return
                continue
            self.check_in_game()
            # Credit only consecutive active ticks. Pauses, sleep and all waits
            # (including manual reconnection) leave the remaining interval intact.
            if self.out_since is not None or self.need_rejoin or not self.client.roblox_running():
                previous = None
            else:
                elapsed = 0 if previous is None or now - previous > SLEPT_S else now - previous
                previous = now
                tick(elapsed)
            self.abort.wait(1)


class BiomeTracker:

    def __init__(self):
        self.logs_dir = LOG_DIR
        self.current_biome = "NORMAL"
        self.last_position = 0
        self.biome_callback = None
        self.log_file_path = None
        self.current_log_timestamp = None
        self.lock = threading.Lock()
        # Clean once per app launch so Stop -> Start resumes at the saved position.
        self._startup_log_cleanup_done = False
        self._small_log_warnings = set()
        self.biome_data = self._load_biome_data()

    def _load_biome_data(self):

        default_data = {
            "NORMAL": {"color": "0xffffff", "thumbnail_url": r""},
            "WINDY": {"color": "0x9ae5ff", "thumbnail_url": r"https://raw.githubusercontent.com/eperdak/perdstellar-Macro/refs/heads/main/assets/Biomes/WINDY.png"},
            "RAINY": {"color": "0x027cbd", "thumbnail_url": r"https://raw.githubusercontent.com/eperdak/perdstellar-Macro/refs/heads/main/assets/Biomes/RAINY.png"},
            "SNOWY": {"color": "0xDceff9", "thumbnail_url": r"https://raw.githubusercontent.com/eperdak/perdstellar-Macro/refs/heads/main/assets/Biomes/SNOWY.png"},
            "SAND STORM": {"color": "0x8F7057", "thumbnail_url": r"https://raw.githubusercontent.com/eperdak/perdstellar-Macro/refs/heads/main/assets/Biomes/SAND%20STORM.png"},
            "HELL": {"color": "0xff4719", "thumbnail_url": r"https://raw.githubusercontent.com/eperdak/perdstellar-Macro/refs/heads/main/assets/Biomes/HELL.png"},
            "STARFALL": {"color": "0x011ab7", "thumbnail_url": r"https://raw.githubusercontent.com/eperdak/perdstellar-Macro/refs/heads/main/assets/Biomes/STARFALL.png"},
            "CORRUPTION": {"color": "0x6d32a8", "thumbnail_url": r"https://raw.githubusercontent.com/eperdak/perdstellar-Macro/refs/heads/main/assets/Biomes/CORRUPTION.png"},
            "NULL": {"color": "0x838383", "thumbnail_url": r"https://raw.githubusercontent.com/eperdak/perdstellar-Macro/refs/heads/main/assets/Biomes/NULL.png"},
            "HEAVEN": {"color": "0xe8c49e", "thumbnail_url": r"https://raw.githubusercontent.com/eperdak/perdstellar-Macro/refs/heads/main/assets/Biomes/HEAVEN.png"},
            "GLITCHED": {"color": "0xbfff00", "thumbnail_url": r"https://raw.githubusercontent.com/eperdak/perdstellar-Macro/refs/heads/main/assets/Biomes/GLITCHED.png"},
            "DREAMSPACE": {"color": "0xea9dda", "thumbnail_url": r"https://raw.githubusercontent.com/eperdak/perdstellar-Macro/refs/heads/main/assets/Biomes/DREAMSPACE.png"},
            "CYBERSPACE": {"color": "0x0A1A3D", "thumbnail_url": r"https://raw.githubusercontent.com/eperdak/perdstellar-Macro/refs/heads/main/assets/Biomes/CYBERSPACE.png"},
            "SINGULARITY": {"color": "0x0A1A3D", "thumbnail_url": r"https://raw.githubusercontent.com/eperdak/perdstellar-Macro/refs/heads/main/assets/Biomes/SINGULARITY.png"},
            "LOST FOREST": {"color": "0x1a6942", "thumbnail_url": r"https://raw.githubusercontent.com/eperdak/perdstellar-Macro/refs/heads/main/assets/Biomes/LOST%20FOREST.png"},
            "RADIANT FOREST": {"color": "0x9b59b6", "thumbnail_url": r"https://raw.githubusercontent.com/eperdak/perdstellar-Macro/refs/heads/main/assets/Biomes/RAIDANT%20FOREST.png"},

            # XMAS
            "AURORA": {"color": "0x2abfae", "thumbnail_url": r"https://raw.githubusercontent.com/eperdak/perdstellar-Macro/refs/heads/main/assets/Biomes/AURORA.png"}
            
            # Halloween (using it next year)
            # "PUMPKIN MOON": {"color": "0xd55e09", "thumbnail_url": r"https://raw.githubusercontent.com/eperdak/perdstellar-Macro/refs/heads/main/assets/Biomes/PUMPKIN%20MOON.png"},
            # "GRAVEYARD": {"color": "0x2c2c2f", "thumbnail_url": r"https://raw.githubusercontent.com/eperdak/perdstellar-Macro/refs/heads/main/assets/Biomes/GRAVEYARD.png"}

        }

        return default_data

    def set_biome_callback(self, callback):
        self.biome_callback = callback

    def _parse_log_timestamp(self, filename):
        try:
            parts = filename.split('_')
            if len(parts) >= 2:
                timestamp = parts[1]
                return timestamp
        except Exception:
            pass
        return None

    def _has_biome_data(self, log_file_path):
        """Check if log file contains BloxstrapRPC biome data"""
        try:
            if not os.path.exists(log_file_path):
                return False

            with open(log_file_path, 'r', encoding='utf-8', errors='ignore') as file:
                for line in file:
                    if RPC_MARKER in line and '"largeImage"' in line:
                        return True
            return False
        except Exception:
            return False


    def _tracker_log(self, message, level="info"):
        """Write tracker diagnostics to both the console and crash.log."""
        print(message)
        log_method = getattr(logger, level, logger.info)
        log_method(message)

    def _is_roblox_running(self):
        """Return whether the Roblox player process is currently running."""
        try:
            for process in psutil.process_iter(["name"]):
                try:
                    if (process.info.get("name") or "").lower() == "robloxplayerbeta.exe":
                        return True
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                    continue
        except Exception as e:
            self._tracker_log(
                f"[LogCleanup] Could not inspect Roblox processes: {type(e).__name__}: {e}",
                "warning",
            )
        return False

    def _cleanup_roblox_logs(self):
        """Remove stale Roblox logs while preserving the likely active log if Roblox is open."""
        self._tracker_log(f"[LogCleanup] Starting cleanup in: {self.logs_dir}")

        if not self.logs_dir or not os.path.isdir(self.logs_dir):
            self._tracker_log(
                f"[LogCleanup] Log directory does not exist; cleanup skipped: {self.logs_dir}",
                "warning",
            )
            return

        try:
            log_paths = [
                os.path.join(self.logs_dir, name)
                for name in os.listdir(self.logs_dir)
                if name.lower().endswith(".log")
                and os.path.isfile(os.path.join(self.logs_dir, name))
            ]
        except OSError as e:
            self._tracker_log(
                f"[LogCleanup] Cannot list log directory: {type(e).__name__}: {e}",
                "error",
            )
            return

        if not log_paths:
            self._tracker_log("[LogCleanup] No .log files found; nothing to clean")
            return

        roblox_running = self._is_roblox_running()
        self._tracker_log(
            f"[LogCleanup] Found {len(log_paths)} .log file(s); Roblox process running: {roblox_running}"
        )

        preserve_path = None
        if roblox_running:
            game_logs = [
                path for path in log_paths
                if "installer" not in os.path.basename(path).lower()
                and "crashhandler" not in os.path.basename(path).lower()
            ]
            # Tiny logs are often transient startup/ghost logs, not the active game log.
            eligible_game_logs = []
            for path in game_logs:
                try:
                    size = os.path.getsize(path)
                    if size >= MIN_ROBLOX_LOG_SIZE:
                        eligible_game_logs.append(path)
                    else:
                        self._tracker_log(
                            f"[LogCleanup] Excluding small log from active-log selection: "
                            f"{os.path.basename(path)} ({size} bytes < {MIN_ROBLOX_LOG_SIZE})"
                        )
                except OSError as e:
                    self._tracker_log(
                        f"[LogCleanup] Could not check size of {os.path.basename(path)}: {e}",
                        "warning",
                    )
            if not eligible_game_logs:
                self._tracker_log(
                    f"[LogCleanup] Roblox is running, but no game log is at least "
                    f"{MIN_ROBLOX_LOG_SIZE} bytes. Skipping deletion to avoid disrupting log discovery.",
                    "warning",
                )
                return
            game_logs = eligible_game_logs
            try:
                preserve_path = max(game_logs, key=os.path.getmtime)
            except OSError as e:
                self._tracker_log(
                    f"[LogCleanup] Could not determine newest game log: {type(e).__name__}: {e}. "
                    "Skipping cleanup for safety.",
                    "warning",
                )
                return
            self._tracker_log(
                f"[LogCleanup] Roblox is running; preserving newest candidate: "
                f"{os.path.basename(preserve_path)} (mtime={datetime.fromtimestamp(os.path.getmtime(preserve_path)).isoformat()})"
            )

        # A newer launch/exit log must not displace the active session during cleanup.
        active_path = newest_log(self.logs_dir) if roblox_running else None
        deleted = 0
        failed = 0
        preserved = 0
        for path in log_paths:
            if path == active_path or (preserve_path and os.path.normcase(path) == os.path.normcase(preserve_path)):
                preserved += 1
                continue
            try:
                os.remove(path)
                deleted += 1
                self._tracker_log(f"[LogCleanup] Deleted: {os.path.basename(path)}")
            except OSError as e:
                failed += 1
                self._tracker_log(
                    f"[LogCleanup] Could not delete {os.path.basename(path)}: "
                    f"{type(e).__name__} (errno={e.errno}): {e}",
                    "warning",
                )

        self._tracker_log(
            f"[LogCleanup] Cleanup finished: deleted={deleted}, preserved_active_candidate={preserved}, failed={failed}"
        )

    def _get_latest_log_file(self):
        if not os.path.exists(self.logs_dir):
            return None

        try:
            files = [
                filename for filename in os.listdir(self.logs_dir)
                if filename.lower().endswith('.log')
                and 'installer' not in filename.lower()
                and 'crashhandler' not in filename.lower()
            ]

            if not files:
                return None

            # Ignore tiny startup/ghost logs; wait until a candidate reaches ~5 KB.
            eligible_files = []
            for filename in files:
                full_path = os.path.join(self.logs_dir, filename)
                try:
                    size = os.path.getsize(full_path)
                    if size >= MIN_ROBLOX_LOG_SIZE:
                        eligible_files.append(filename)
                    else:
                        if filename not in self._small_log_warnings:
                            self._small_log_warnings.add(filename)
                            self._tracker_log(
                                f"[BiomeTracker] Ignoring small log: {filename} "
                                f"({size} bytes < {MIN_ROBLOX_LOG_SIZE})"
                            )
                except OSError as e:
                    self._tracker_log(
                        f"[BiomeTracker] Could not check log size for {filename}: {e}",
                        "warning",
                    )

            files = eligible_files
            if not files:
                return None

            log_files_with_timestamps = []
            for filename in files:
                timestamp = self._parse_log_timestamp(filename)
                if timestamp:
                    full_path = os.path.join(self.logs_dir, filename)
                    log_files_with_timestamps.append((timestamp, full_path, filename))

            if not log_files_with_timestamps:
                # newest modification time among the already-filtered game logs
                files_full = [os.path.join(self.logs_dir, filename) for filename in files]
                return max(files_full, key=os.path.getmtime)

            log_files_with_timestamps.sort(key=lambda x: x[0], reverse=True)
            latest_timestamp, latest_file, latest_filename = log_files_with_timestamps[0]

            if self.current_log_timestamp is None:
                self.current_log_timestamp = latest_timestamp
                self._tracker_log(f"[BiomeTracker] Tracking new log: {latest_filename}")
                return latest_file

            # If the latest log is newer than the current one, switch to it immediately.
            if latest_timestamp > self.current_log_timestamp:
                self._tracker_log(f"[BiomeTracker] Switching to newer log: {latest_filename}")
                self.current_log_timestamp = latest_timestamp
                return latest_file

            # Otherwise, keep using the current log if it still exists.
            if self.log_file_path and os.path.exists(self.log_file_path):
                return self.log_file_path

            # If the current log no longer exists, use the latest available game log.
            self.current_log_timestamp = latest_timestamp
            return latest_file

        except Exception as e:
            print(f"[BiomeTracker] Error finding log file: {e}")
            return None

    def _read_log_file(self, log_file_path, session_start=0):
        if not os.path.exists(log_file_path):
            return []

        # reset position if file changed
        if self.log_file_path != log_file_path:
            self._tracker_log(f"[BiomeTracker] Log file changed, resetting position: {os.path.basename(log_file_path)}")
            self.log_file_path = log_file_path
            self.last_position = session_start

        try:
            self.last_position = max(self.last_position, session_start)
            size = os.path.getsize(log_file_path)
            if size < self.last_position:
                self.last_position = 0
            lines = []
            tail = b''
            for pos, data in _read_log_parts(log_file_path, self.last_position, size):
                batch = (tail + data).split(b'\n')
                tail = batch.pop()
                lines.extend(line.decode('utf-8', 'ignore') for line in batch if b'[BloxstrapRPC]' in line)
                self.last_position = pos - len(tail)
            return lines
        except Exception as e:
            self._tracker_log(f"[BiomeTracker] Error reading log: {type(e).__name__}: {e}", "error")
            return []

    def _check_biome_in_logs(self, log_file_path, session_start=0):
        log_lines = self._read_log_file(log_file_path, session_start)

        if not log_lines:
            return

        biome_changes = []
        for line in log_lines:
            if RPC_MARKER in line and '"largeImage"' in line:
                match = re.search(r'"largeImage"\s*:\s*\{[^}]*"hoverText"\s*:\s*"([^"]+)"', line)
                if match:
                    biome = match.group(1).strip().upper()
                    biome_changes.append(biome)

        if not biome_changes:
            return

        # only process the last biome change from this batch
        latest_biome = biome_changes[-1]

        # add unknown biomes to data
        if latest_biome not in self.biome_data and latest_biome != "NORMAL":
            print(f"[BiomeTracker] New biome detected: {latest_biome}")
            self.biome_data[latest_biome] = {
                "color": "0xffffff",
                "thumbnail_url": "https://raw.githubusercontent.com/xVapure/Noteab-Macro/refs/heads/main/images/biome_placeholder.png"
            }

        if latest_biome != self.current_biome:
            with self.lock:
                old_biome = self.current_biome
                self.current_biome = latest_biome

            print(f"[BiomeTracker] Biome changed: {old_biome} -> {latest_biome}")

            # trigger callback
            if self.biome_callback:
                try:
                    threading.Thread(
                        target=self.biome_callback,
                        args=(latest_biome, old_biome),
                        daemon=True
                    ).start()
                except Exception as e:
                    print(f"[BiomeTracker] Callback error: {e}")

    def prepare_detection(self):
        # On the first detection start after launching the app, clean stale logs and
        # read the selected log from the beginning. If the user stops and starts the
        # macro again, preserve log_file_path, current_log_timestamp, last_position,
        # and current_biome so monitoring resumes exactly where it stopped.
        if not self._startup_log_cleanup_done:
            self._tracker_log("[LogCleanup] Running startup cleanup (once per app launch)")
            self._cleanup_roblox_logs()
            self._startup_log_cleanup_done = True
        else:
            self._tracker_log(
                f"[BiomeTracker] Resuming detection from saved position: "
                f"file={os.path.basename(self.log_file_path) if self.log_file_path else '<not selected>'}, "
                f"position={self.last_position}, biome={self.current_biome}"
            )

    def detect_once(self, path, session_start=0):
        # Prefer the same log as Watch. Keep support for older log names.
        path = path or self._get_latest_log_file()
        if path:
            self._check_biome_in_logs(path, session_start)

    def stop_detection(self):
        self._tracker_log(
            f"[BiomeTracker] Detection stopped; saved position: "
            f"file={os.path.basename(self.log_file_path) if self.log_file_path else '<not selected>'}, "
            f"position={self.last_position}, biome={self.current_biome}"
        )


class _GlobalHotkeyListener:
    WM_HOTKEY = 0x0312
    WM_QUIT = 0x0012
    MOD_NOREPEAT = 0x4000
    HOTKEYS = {
        1: (0x70, "start"),
        2: (0x71, "stop"),
        3: (0x72, "pause"),
    }

    def __init__(self, commands):
        self.commands = commands
        self.available = False
        self.error = None
        self._thread = None
        self._thread_id = 0
        self._ready = threading.Event()
        self._stopped = threading.Event()
        self._stop_requested = threading.Event()
        self._lock = threading.Lock()

        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        self._register_hotkey = self._user32.RegisterHotKey
        self._register_hotkey.argtypes = [wintypes.HWND, wintypes.INT, wintypes.UINT, wintypes.UINT]
        self._register_hotkey.restype = wintypes.BOOL

        self._unregister_hotkey = self._user32.UnregisterHotKey
        self._unregister_hotkey.argtypes = [wintypes.HWND, wintypes.INT]
        self._unregister_hotkey.restype = wintypes.BOOL

        self._get_message = self._user32.GetMessageW
        self._get_message.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        self._get_message.restype = wintypes.BOOL

        self._post_thread_message = self._user32.PostThreadMessageW
        self._post_thread_message.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        self._post_thread_message.restype = wintypes.BOOL

        self._get_current_thread_id = self._kernel32.GetCurrentThreadId
        self._get_current_thread_id.argtypes = []
        self._get_current_thread_id.restype = wintypes.DWORD

    def start(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return self.available

            self.available = False
            self.error = None
            self._thread_id = 0
            self._ready.clear()
            self._stopped.clear()
            self._stop_requested.clear()
            self._thread = threading.Thread(target=self._listen, daemon=True, name="GlobalHotkeys")
            self._thread.start()

        if not self._ready.wait(timeout=3):
            self.error = "Timed out while registering global hotkeys."
            self.stop()
            return False

        return self.available

    def stop(self):
        self._stop_requested.set()

        with self._lock:
            thread = self._thread
            thread_id = self._thread_id

        if thread_id:
            self._post_thread_message(thread_id, self.WM_QUIT, 0, 0)

        if thread and thread is not threading.current_thread():
            thread.join(timeout=3)

    def _listen(self):
        registered_ids = []

        try:
            with self._lock:
                self._thread_id = self._get_current_thread_id()

            for hotkey_id, (virtual_key, _) in self.HOTKEYS.items():
                if self._stop_requested.is_set():
                    return

                if not self._register_hotkey(None, hotkey_id, self.MOD_NOREPEAT, virtual_key):
                    error_code = ctypes.get_last_error()
                    self.error = f"F{hotkey_id} is already used by another application (Windows error {error_code})."
                    return

                registered_ids.append(hotkey_id)

            self.available = True
            self._ready.set()

            message = wintypes.MSG()
            while True:
                result = self._get_message(ctypes.byref(message), None, 0, 0)
                if result <= 0:
                    break

                if message.message == self.WM_HOTKEY:
                    command = self.HOTKEYS.get(int(message.wParam))
                    if command:
                        self.commands.put(command[1])
        except Exception as error:
            self.error = f"Could not register global hotkeys: {error}"
        finally:
            for hotkey_id in registered_ids:
                self._unregister_hotkey(None, hotkey_id)

            with self._lock:
                self.available = False
                self._thread_id = 0

            self._ready.set()
            self._stopped.set()


class BiomeMacroApp:

    RARE_BIOMES = ["GLITCHED", "DREAMSPACE", "CYBERSPACE"]

    def __init__(self):
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('perdstellar.biomemacro.app.1.0')
        except OSError:
            logger.debug('Could not set Windows AppUserModelID', exc_info=True)
        customtkinter.set_default_color_theme("dark-blue")
        self.root = customtkinter.CTk()
        self.root.title("perdstellar's Macro")
        self.root.geometry('498x300')
        self.root.resizable(False, False)

        icon_path = _asset_path('icon.ico')
        if os.path.exists(icon_path):
            try:
                self.root.iconbitmap(default=icon_path)
            except:
                pass

        self.started = False
        self.paused = False
        self.destroyed = False
        self._hotkey_commands = queue.Queue()
        self._global_hotkeys = _GlobalHotkeyListener(self._hotkey_commands)
        self._hotkey_dispatch_after_id = None

        self.config_name = os.path.join(_log_base_dir, 'config.ini') if getattr(sys, 'frozen', False) else 'config.ini'
        self.config = self._load_config()

        self.tracker = BiomeTracker()
        self.tracker.set_biome_callback(self.on_biome_change)

        self.webhook_urls = self._parse_webhook_urls()

        self.biome_vars = {}
        self._init_biome_vars()

        self.anti_afk_enabled = customtkinter.BooleanVar(self.root, value=self.config.getboolean('Macro', 'anti_afk', fallback=True))
        self.anti_afk_interval = customtkinter.StringVar(self.root, value=self.config.get('Macro', 'anti_afk_interval', fallback='5'))
        self.connection = None
        self.worker = None

        self.auto_reconnect = customtkinter.BooleanVar(
            self.root, value=self.config.getboolean('Macro', 'auto_reconnect', fallback=False)
        )

        self._build_ui()

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._schedule_hotkey_dispatch()

    def _load_config(self):
        config = configparser.ConfigParser(interpolation=None)

        if not os.path.exists(self.config_name):
            config['Webhook'] = {
                'webhook_url': "",
                'private_server': "",
                'discord_user_id': ""
            }
            config['Biomes'] = {
                'windy': "Message",
                'snowy': "Message",
                'rainy': "Message",
                'sand_storm': "Message",
                'hell': "Message",
                'starfall': "Message",
                'corruption': "Message",
                'null': "Message"
            }
            config['Macro'] = {
                'anti_afk': "True",
                'anti_afk_interval': "5",
                'auto_reconnect': "False",
                'rejoin_browser': "False",
                'server_link': ""
            }

            with open(self.config_name, 'w') as f:
                config.write(f)
            print("[Config] Created default config.ini")

        config.read(self.config_name)
        if not config.has_section('Macro'):
            config.add_section('Macro')
        for key, default in [('auto_reconnect', 'False'), ('rejoin_browser', 'False'), ('server_link', '')]:
            if not config.has_option('Macro', key):
                config.set('Macro', key, default)
        return config

    def _parse_webhook_urls(self):
        raw = self.config.get('Webhook', 'webhook_url', fallback="")
        if not raw:
            return []

        if raw.startswith('['):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return [u.strip() for u in parsed if u and isinstance(u, str)]
            except:
                pass

        return [raw.strip()] if raw.strip() else []

    def _init_biome_vars(self):
        for biome_key in ['windy', 'snowy', 'rainy', 'sand_storm', 'hell', 'starfall', 'corruption', 'null']:
            value = self.config.get('Biomes', biome_key, fallback="Message")
            self.biome_vars[biome_key] = customtkinter.StringVar(self.root, value)

    def _build_ui(self):
        # Configure grid layout
        self.root.grid_rowconfigure(0, weight=1)
        self.root.grid_rowconfigure(1, weight=0)
        self.root.grid_columnconfigure(0, weight=1)

        self.tabview = customtkinter.CTkTabview(self.root, width=505, height=230, command=self._on_tab_change)
        self.tabview.grid(row=0, column=0, sticky='nsew', columnspan=75, padx=10, pady=(0, 0))
        self.tabview.add("Webhook")
        self.tabview.add("Macro")
        self.tabview.add("Credits")
        self.tabview._segmented_button.configure(font=customtkinter.CTkFont(family="Segoe UI", size=16))
        self.tabview._segmented_button.grid(sticky="w", padx=15)

        self._build_webhook_tab(self.tabview.tab("Webhook"))

        self._build_macro_tab(self.tabview.tab("Macro"))

        self._build_credits_tab(self.tabview.tab("Credits"))

        self._build_control_buttons()

        self.tabview.set("Webhook")
        self._adjust_window_size("Webhook")

    def _on_tab_change(self):
        current_tab = self.tabview.get()
        self._adjust_window_size(current_tab)

    def _adjust_window_size(self, tab_name):
        if tab_name == "Webhook":
            self.root.geometry('498x300')
        elif tab_name == "Macro":
            self.root.geometry('498x335')
        elif tab_name == "Credits":
            self.root.geometry('498x335')

    def _build_webhook_tab(self, parent):
        # Configure parent to center content vertically
        parent.grid_rowconfigure(0, weight=1)
        parent.grid_rowconfigure(1, weight=0)
        parent.grid_rowconfigure(2, weight=1)

        # Create centered frame
        center_frame = customtkinter.CTkFrame(parent, fg_color="transparent")
        center_frame.grid(row=1, column=0, sticky="ew")

        # Webhook URL
        webhook_label = customtkinter.CTkLabel(center_frame, text="Webhook URL:",
                                               font=customtkinter.CTkFont(family="Segoe UI", size=20))
        webhook_label.grid(column=0, row=0, columnspan=2, padx=(10, 0), pady=(0, 0), sticky="w")

        self.webhook_field = customtkinter.CTkEntry(center_frame,
                                                    font=customtkinter.CTkFont(family="Segoe UI", size=20),
                                                    width=319)
        webhook_value = self.config.get('Webhook', 'webhook_url', fallback="")
        if webhook_value:
            self.webhook_field.insert(0, webhook_value)
        self.webhook_field.grid(row=0, column=1, padx=(144, 0), pady=(5, 0), sticky="w")

        # Private Server
        ps_label = customtkinter.CTkLabel(center_frame, text="Private Server URL:",
                                         font=customtkinter.CTkFont(family="Segoe UI", size=20))
        ps_label.grid(column=0, row=1, padx=(10, 0), pady=(15, 0), columnspan=2, sticky="w")

        self.ps_field = customtkinter.CTkEntry(center_frame,
                                              font=customtkinter.CTkFont(family="Segoe UI", size=20),
                                              width=285)
        ps_value = self.config.get('Webhook', 'private_server', fallback="")
        if ps_value:
            self.ps_field.insert(0, ps_value)
        self.ps_field.grid(row=1, column=1, padx=(179, 0), pady=(18, 0), sticky="w")

        # Discord User ID
        discid_label = customtkinter.CTkLabel(center_frame, text="Discord User ID:",
                                             font=customtkinter.CTkFont(family="Segoe UI", size=20))
        discid_label.grid(column=0, row=2, padx=(10, 0), pady=(15, 0), columnspan=2, sticky="w")

        self.discid_field = customtkinter.CTkEntry(center_frame,
                                                   font=customtkinter.CTkFont(family="Segoe UI", size=20),
                                                   width=309)
        discid_value = self.config.get('Webhook', 'discord_user_id', fallback="")
        if discid_value:
            self.discid_field.insert(0, discid_value)
        self.discid_field.grid(row=2, column=1, padx=(155, 0), pady=(18, 0), sticky="w")

    def _build_macro_tab(self, parent):
        biome_button = customtkinter.CTkButton(parent, text="Configure Pings",
                                              font=customtkinter.CTkFont(family="Segoe UI", size=20, weight="bold"),
                                              width=200,
                                              command=self.open_configure_pings)
        biome_button.grid(row=0, column=0, padx=(10, 0), pady=(12, 0), sticky="w")

        anti_afk_toggle = customtkinter.CTkCheckBox(parent, text="Anti-AFK",
                                                    font=customtkinter.CTkFont(family="Segoe UI", size=18),
                                                    variable=self.anti_afk_enabled,
                                                    command=self._save_anti_afk_settings)
        anti_afk_toggle.grid(row=1, column=0, padx=(10, 0), pady=(15, 0), sticky="w")

        interval_label = customtkinter.CTkLabel(parent, text="Interval (minutes):",
                                               font=customtkinter.CTkFont(family="Segoe UI", size=16))
        interval_label.grid(row=2, column=0, padx=(10, 0), pady=(10, 0), sticky="w")

        self.anti_afk_interval_entry = customtkinter.CTkEntry(parent,
                                                              font=customtkinter.CTkFont(family="Segoe UI", size=16),
                                                              width=150,
                                                              textvariable=self.anti_afk_interval)
        self.anti_afk_interval_entry.grid(row=2, column=0, padx=(160, 0), pady=(10, 0), sticky="w")
        self.anti_afk_interval_entry.bind("<FocusOut>", lambda e: self._save_anti_afk_settings())

        reconnect_toggle = customtkinter.CTkCheckBox(
            parent, text="Auto reconnect", font=customtkinter.CTkFont(family="Segoe UI", size=18),
            variable=self.auto_reconnect, command=self._save_reconnect_settings)
        reconnect_toggle.grid(row=3, column=0, padx=(10, 0), pady=(15, 0), sticky="w")

        info_label = customtkinter.CTkLabel(parent,
                                           text="Anti-AFK will jump in-game to prevent disconnect",
                                           font=customtkinter.CTkFont(family="Segoe UI", size=12))
        info_label.grid(row=4, column=0, padx=(10, 0), pady=(10, 0), sticky="w")

    def _build_credits_tab(self, parent):
        try:
            perd_pfp_path = _asset_path("perd.png")
            if os.path.exists(perd_pfp_path):
                perd_pfp = customtkinter.CTkImage(dark_image=Image.open(perd_pfp_path), size=(60, 60))
                perd_pfp_label = customtkinter.CTkLabel(parent, image=perd_pfp, text="")
                perd_pfp_label.grid(row=0, column=0, padx=(10, 0), pady=(10, 0), sticky="w")
                perd_pfp_label.image = perd_pfp
        except:
            pass

        credits_frame_1 = customtkinter.CTkFrame(parent)
        credits_frame_1.grid(row=0, column=1, padx=(7, 0), pady=(10, 0), sticky="w")

        eperdak_label = customtkinter.CTkLabel(credits_frame_1, text="eperdak - Refactored & Maintained",
                                              font=customtkinter.CTkFont(family="Segoe UI", size=14, weight="bold"))
        eperdak_label.grid(row=0, column=0, padx=(5, 0), sticky="nw")

        github_link = customtkinter.CTkLabel(credits_frame_1, text="GitHub",
                                            font=("Segoe UI", 12, "underline"),
                                            text_color="dodgerblue", cursor="hand2")
        github_link.grid(row=1, column=0, padx=(5, 0), sticky="nw")
        github_link.bind("<Button-1>", lambda e: webbrowser.open("https://github.com/eperdak"))

        try:
            max_pfp_path = _asset_path("maxstellar.png")
            if os.path.exists(max_pfp_path):
                max_pfp = customtkinter.CTkImage(dark_image=Image.open(max_pfp_path), size=(60, 60))
                max_pfp_label = customtkinter.CTkLabel(parent, image=max_pfp, text="")
                max_pfp_label.grid(row=1, column=0, padx=(10, 0), pady=(5, 0), sticky="w")
                max_pfp_label.image = max_pfp
        except:
            pass

        credits_frame_2 = customtkinter.CTkFrame(parent)
        credits_frame_2.grid(row=1, column=1, padx=(7, 0), pady=(5, 0), sticky="w")

        max_label = customtkinter.CTkLabel(credits_frame_2, text="maxstellar - Original Creator",
                                          font=customtkinter.CTkFont(family="Segoe UI", size=14, weight="bold"))
        max_label.grid(row=0, column=0, padx=(5, 0), sticky="nw")

        youtube_link = customtkinter.CTkLabel(credits_frame_2, text="YouTube",
                                             font=("Segoe UI", 12, "underline"),
                                             text_color="dodgerblue", cursor="hand2")
        youtube_link.grid(row=1, column=0, padx=(5, 0), sticky="nw")
        youtube_link.bind("<Button-1>", lambda e: webbrowser.open("https://youtube.com/@maxstellar_"))

        # Row 2: sols_sniper (dannw & yeswe)
        try:
            sols_sniper_path = _asset_path("sols_sniper.png")
            if os.path.exists(sols_sniper_path):
                sols_sniper = customtkinter.CTkImage(dark_image=Image.open(sols_sniper_path), size=(60, 60))
                sols_sniper_label = customtkinter.CTkLabel(parent, image=sols_sniper, text="")
                sols_sniper_label.grid(row=2, column=0, padx=(10, 0), pady=(5, 0), sticky="w")

                sols_sniper_label.image = sols_sniper
        except:
            pass

        credits_frame_3 = customtkinter.CTkFrame(parent)
        credits_frame_3.grid(row=2, column=1, padx=(7, 0), pady=(5, 0), sticky="w")

        sniper_label = customtkinter.CTkLabel(credits_frame_3, text="dannw & yeswe - Developers",
                                             font=customtkinter.CTkFont(family="Segoe UI", size=14, weight="bold"))
        sniper_label.grid(row=0, column=0, padx=(5, 0), sticky="nw")

        support_link = customtkinter.CTkLabel(credits_frame_3, text="Discord",
                                             font=("Segoe UI", 12, "underline"),
                                             text_color="dodgerblue", cursor="hand2")
        support_link.grid(row=1, column=0, padx=(5, 0), sticky="nw")
        support_link.bind("<Button-1>", lambda e: webbrowser.open("https://discord.gg/solsniper"))

    def _build_control_buttons(self):
        self.start_button = customtkinter.CTkButton(self.root, text="Start",
                                                    font=customtkinter.CTkFont(family="Segoe UI", size=20, weight="bold"),
                                                    width=75,
                                                    command=self.start_macro)
        self.start_button.grid(row=1, column=0, padx=(10, 0), pady=(10, 10), sticky="w")

        self.pause_button = customtkinter.CTkButton(self.root, text="Pause",
                                                    font=customtkinter.CTkFont(family="Segoe UI", size=20, weight="bold"),
                                                    width=75,
                                                    command=self.pause_macro)
        self.pause_button.grid(row=1, column=1, padx=(5, 0), pady=(10, 10), sticky="w")

        self.stop_button = customtkinter.CTkButton(self.root, text="Stop",
                                                   font=customtkinter.CTkFont(family="Segoe UI", size=20, weight="bold"),
                                                   width=75,
                                                   command=self.stop_macro)
        self.stop_button.grid(row=1, column=2, padx=(5, 10), pady=(10, 10), sticky="w")

        self.shortcut_label = customtkinter.CTkLabel(
            self.root,
            text="Shortcuts: F1 Start/Resume  |  F2 Stop  |  F3 Pause",
            font=customtkinter.CTkFont(family="Segoe UI", size=13)
        )
        self.shortcut_label.grid(row=2, column=0, columnspan=3, padx=10, pady=(0, 8), sticky="w")

    def open_configure_pings(self):
        window = customtkinter.CTkToplevel(self.root)
        window.title("Configure Pings")
        window.geometry("530x270")
        window.resizable(False, False)

        label = customtkinter.CTkLabel(window, text="Choose what you get notified for!",
                                      font=customtkinter.CTkFont(family="Segoe UI", size=20))
        label.grid(row=0, column=0, columnspan=4, pady=10, padx=10)

        biomes = [
            ("Windy", "windy", 1, 0),
            ("Snowy", "snowy", 2, 0),
            ("Rainy", "rainy", 3, 0),
            ("Sand Storm", "sand_storm", 4, 0),
            ("Hell", "hell", 1, 2),
            ("Starfall", "starfall", 2, 2),
            ("Corruption", "corruption", 3, 2),
            ("Null", "null", 4, 2)
        ]

        for display_name, key, row, col_offset in biomes:
            biome_label = customtkinter.CTkLabel(window, text=display_name,
                                                font=customtkinter.CTkFont(family="Segoe UI", size=18))
            biome_label.grid(row=row, column=col_offset, padx=(10, 0), pady=10, sticky="w")

            dropdown = customtkinter.CTkOptionMenu(window,
                                                  values=["Message", "Ping", "Nothing"],
                                                  font=customtkinter.CTkFont(family="Segoe UI", size=18),
                                                  variable=self.biome_vars[key],
                                                  command=lambda val, k=key: self._save_biome_config(k, val))
            dropdown.grid(row=row, column=col_offset+1, padx=10, pady=10, sticky="w")

    def _save_biome_config(self, biome_key, value):
        self.config.set('Biomes', biome_key, value)
        with open(self.config_name, 'w') as f:
            self.config.write(f)
        print(f"[Config] Saved {biome_key} = {value}")

    def _save_anti_afk_settings(self):
        if not self.config.has_section('Macro'):
            self.config.add_section('Macro')

        self.config.set('Macro', 'anti_afk', str(self.anti_afk_enabled.get()))
        self.config.set('Macro', 'anti_afk_interval', self.anti_afk_interval.get())

        with open(self.config_name, 'w') as f:
            self.config.write(f)
        print(f"[Config] Saved Anti-AFK settings: enabled={self.anti_afk_enabled.get()}, interval={self.anti_afk_interval.get()}")

    def _save_reconnect_settings(self):
        enabled = self.auto_reconnect.get()
        if self.started:
            if enabled and not deeplink(self.connection.server_link):
                self.auto_reconnect.set(False)
                ctypes.windll.user32.MessageBoxW(0, "Auto reconnect requires a valid Roblox server link.", "Error", 0)
                return
            self.connection.reconnect_on = enabled
        self.config.set('Macro', 'auto_reconnect', str(enabled))
        with open(self.config_name, 'w') as f:
            self.config.write(f)

    def _schedule_hotkey_dispatch(self):
        if not self.destroyed and self._hotkey_dispatch_after_id is None:
            self._hotkey_dispatch_after_id = self.root.after(50, self._dispatch_global_hotkeys)

    def _dispatch_global_hotkeys(self):
        self._hotkey_dispatch_after_id = None
        if self.destroyed:
            return

        while True:
            try:
                command = self._hotkey_commands.get_nowait()
            except queue.Empty:
                break

            if isinstance(command, tuple):
                action, run = command
                if self.started and run is self.connection:
                    if action == "restart":
                        self._start_worker()
                    elif action == "stop":
                        self.stop_macro()
            elif command == "start":
                self._on_hotkey_start()
            elif command == "stop":
                self._on_hotkey_stop()
            elif command == "pause":
                self._on_hotkey_pause()

        self._schedule_hotkey_dispatch()

    def _start_global_hotkeys(self):
        if self._global_hotkeys.start():
            print("[Hotkeys] Global F1/F2/F3 hotkeys registered")
            return

        error = self._global_hotkeys.error or "Unknown registration error"
        print(f"[Hotkeys] Global hotkeys unavailable: {error}")
        self.shortcut_label.configure(text="Global hotkeys unavailable - use the buttons")

    def _stop_global_hotkeys(self):
        if self._hotkey_dispatch_after_id is not None:
            try:
                self.root.after_cancel(self._hotkey_dispatch_after_id)
            except Exception:
                pass
            self._hotkey_dispatch_after_id = None
        self._global_hotkeys.stop()

    def _on_hotkey_start(self, event=None):
        if not self.started or self.paused:
            self.start_macro()
        return "break"

    def _on_hotkey_stop(self, event=None):
        if self.started:
            self.stop_macro()
        return "break"

    def _on_hotkey_pause(self, event=None):
        if self.started and not self.paused:
            self.pause_macro()
        return "break"

    def start_macro(self):
        if self.started and not self.paused:
            return

        if self.paused:
            self.connection.paused = False
            self.paused = False
            self.root.title("perdstellar's Macro - Running")
            print("[Macro] Resumed")
            return

        webhook_url = self.webhook_field.get().strip()
        if not webhook_url or 'discord' not in webhook_url or 'https://' not in webhook_url:
            ctypes.windll.user32.MessageBoxW(0, "Invalid or missing webhook link.", "Error", 0)
            return

        discord_id = self.discid_field.get().strip()
        if discord_id and not discord_id.isdigit():
            ctypes.windll.user32.MessageBoxW(0, "Discord User ID should only contain numbers.", "Error", 0)
            return

        server = self.config.get('Macro', 'server_link').strip() or self.ps_field.get()
        self.server_link = tidy_link(server)
        if self.auto_reconnect.get() and not deeplink(self.server_link):
            ctypes.windll.user32.MessageBoxW(0, "Auto reconnect requires a valid Roblox server link.", "Error", 0)
            return

        self.config.set('Webhook', 'webhook_url', webhook_url)
        self.config.set('Webhook', 'private_server', self.ps_field.get().strip())
        self.config.set('Webhook', 'discord_user_id', discord_id)
        with open(self.config_name, 'w') as f:
            self.config.write(f)

        self.webhook_field.configure(state="disabled", text_color="gray")
        self.ps_field.configure(state="disabled", text_color="gray")
        self.discid_field.configure(state="disabled", text_color="gray")

        self.webhook_urls = self._parse_webhook_urls()

        self._send_status_webhook("Macro started!", 0x64ff5e)

        # set started flag before starting threads
        self.started = True

        self._start_worker()

        self.root.title("perdstellar's Macro - Running")
        print("[Macro] Started")

    def pause_macro(self):
        if not self.started:
            return

        if not self.paused:
            self.paused = True
            self.connection.paused = True
            self.root.title("perdstellar's Macro - Paused")
            print("[Macro] Paused")

    def stop_macro(self):
        if not self.started:
            self.root.quit()
            return

        self.connection.abort.set()
        if self.worker and self.worker.is_alive():
            self.worker.join(timeout=2)
        self.tracker.stop_detection()

        if not self.connection.stopped_by_disconnect:
            self._send_status_webhook("Macro stopped.", 0xff4719)

        self.webhook_field.configure(state="normal", text_color="white")
        self.ps_field.configure(state="normal", text_color="white")
        self.discid_field.configure(state="normal", text_color="white")

        self.started = False
        self.paused = False
        self.root.title("perdstellar's Macro - Stopped")
        print("[Macro] Stopped")

    def on_close(self):
        if self.destroyed:
            return

        self.destroyed = True
        self._stop_global_hotkeys()
        if self.started:
            self.stop_macro()
        self.root.quit()
        self.root.destroy()

    def on_biome_change(self, new_biome, old_biome):
        if self.paused or not self.started:
            return

        print(f"[Callback] Biome changed: {old_biome} -> {new_biome}")

        # send "ended" webhook for previous biome
        if old_biome and old_biome != "NORMAL":
            biome_key = old_biome.lower().replace(" ", "_")

            # get notification type for the old biome
            if biome_key in self.biome_vars:
                notif_type = self.biome_vars[biome_key].get()
            else:
                # for biomes not in config (new/rare biomes), default to Ping
                notif_type = "Ping" if old_biome in self.RARE_BIOMES else "Message"

            if notif_type != "Nothing":
                self._send_biome_webhook(old_biome, "end", notif_type)

        # send "started" webhook for new biome
        if new_biome != "NORMAL":
            biome_key = new_biome.lower().replace(" ", "_")

            # default for new biomes - message, ping for rare
            if biome_key not in self.biome_vars:
                notif_type = "Ping" if new_biome in self.RARE_BIOMES else "Message"
            else:
                notif_type = self.biome_vars[biome_key].get()

            if notif_type != "Nothing" or new_biome in self.RARE_BIOMES:
                self._send_biome_webhook(new_biome, "start", notif_type)

    def _notify_disconnect(self, reconnecting):
        if reconnecting:
            message = "Roblox disconnected/crashed. Reconnecting..."
        else:
            message = "Roblox disconnected/crashed. Stopping the detection..."
        # A slow webhook must not delay recovery, Stop or the Tk event loop.
        threading.Thread(target=self._send_status_webhook, args=(message, 0xff4719),
                         daemon=True, name='DisconnectWebhook').start()

    def _send_status_webhook(self, message, color):
        if not self.webhook_urls:
            return

        embed = {
            "description": f"[{time.strftime('%H:%M:%S')}]: {message}",
            "color": color,
            "footer": {
                "text": "perdstellar's Macro | v1.5",
                "icon_url": "https://raw.githubusercontent.com/eperdak/perdstellar-Macro/ffb828546cfd9ea64b1619065b8b28f8d0a2c857/assets/embed_footer_icon.png"
            }
        }

        for url in self.webhook_urls:
            try:
                payload = {"embeds": [embed]}
                requests.post(url, json=payload, timeout=5)
            except Exception as e:
                print(f"[Webhook] Failed to send to {url}: {e}")

    def _send_biome_webhook(self, biome, event_type, notif_type):
        if not self.webhook_urls:
            return

        biome_info = self.tracker.biome_data.get(biome, {})
        color_str = biome_info.get("color", "0xffffff").replace("0x", "")
        try:
            biome_color = int(color_str, 16)
        except:
            biome_color = 0xffffff

        private_server = self.ps_field.get().strip()

        if event_type == "start":
            description = f"> ## Biome Started - {biome}"
        else:
            description = f"> ## Biome Ended - {biome}"

        embed = {
            "title": f"[{time.strftime('%H:%M:%S')}]",
            "description": description,
            "color": biome_color,
            "footer": {
                "text": "perdstellar's Macro | v1.5",
                "icon_url": "https://raw.githubusercontent.com/eperdak/perdstellar-Macro/ffb828546cfd9ea64b1619065b8b28f8d0a2c857/assets/embed_footer_icon.png"
            }
        }

        if event_type == "start" and private_server:
            embed["fields"] = [{"name": "Private Server Link", "value": private_server}]

        thumbnail_url = biome_info.get("thumbnail_url", "")
        if thumbnail_url:
            embed["thumbnail"] = {"url": thumbnail_url}

        content = ""
        if event_type == "start":
            if biome in self.RARE_BIOMES:
                content = "@everyone"
            elif notif_type == "Ping":
                discord_id = self.discid_field.get().strip()
                if discord_id:
                    content = f"<@{discord_id}>"

        for url in self.webhook_urls:
            try:
                payload = {"content": content, "embeds": [embed]}
                requests.post(url, json=payload, timeout=5)
                print(f"[Webhook] Sent {event_type} notification for {biome}")
            except Exception as e:
                print(f"[Webhook] Failed to send to {url}: {e}")

    def _start_worker(self):
        run = Connection(RobloxClient(self._find_roblox_window), self.tracker.logs_dir,
                         self.server_link, self.auto_reconnect.get(),
                         self.config.getboolean('Macro', 'rejoin_browser'), self._notify_disconnect,
                         self._detect_biome)
        run.paused = self.paused
        self.connection = run
        self.worker = threading.Thread(target=self._run_macro, args=(run,), daemon=True, name='BiomeDetection')
        self.worker.start()

    def _run_macro(self, run):
        # Only the Tk thread handles stop/restart. Queued actions carry the
        # run identity so Stop -> Start cannot affect the new session.
        try:
            self.tracker.prepare_detection()
            if not run.abort.is_set():
                run.play(lambda elapsed: self._tick(run, elapsed),
                         lambda: self._hotkey_commands.put(("restart", run)))
        except Exception:
            logger.exception('Macro worker failed')
        finally:
            run.abort.set()
            self._hotkey_commands.put(("stop", run))

    def _detect_biome(self, path, session_start):
        try:
            self.tracker.detect_once(path, session_start)
        except Exception:
            logger.exception('Biome detection error')

    def _tick(self, run, elapsed):
        self._detect_biome(run.watch.path, run.watch.session_start)
        if run.stopped() or run.need_rejoin or not self.config.getboolean('Macro', 'anti_afk', fallback=True):
            return
        if run.afk_left is None:
            try:
                minutes = self.config.getfloat('Macro', 'anti_afk_interval', fallback=5)
            except ValueError:
                minutes = 5
            run.afk_left = max(1, min(20, minutes)) * 60
        run.afk_left -= elapsed
        if run.afk_left <= 0:
            run.afk_left = None
            self._perform_anti_afk_action(run)

    def _perform_anti_afk_action(self, run):
        def allowed():
            return (not run.stopped() and not run.need_rejoin and not run.rejoining
                    and self.config.getboolean('Macro', 'anti_afk', fallback=True))

        if not allowed():
            return
        previous = roblox = None
        try:
            previous = win32gui.GetForegroundWindow()
            if not previous:
                return
            roblox = run.client.focus_roblox()
            if not roblox or not run.nap(0.3):
                return
            if allowed() and win32gui.GetForegroundWindow() == roblox:
                pyautogui.press('space')
        except Exception:
            logger.exception('Anti-AFK jump failed')
        finally:
            # Never override a window the user selected during the jump.
            if roblox and previous != roblox:
                try:
                    if win32gui.IsWindow(previous) and win32gui.GetForegroundWindow() == roblox:
                        win32gui.SetForegroundWindow(previous)
                except (OSError, win32gui.error, RuntimeError):
                    logger.debug('Could not restore the previous window', exc_info=True)

    def _find_roblox_window(self):
        def callback(hwnd, windows):
            if win32gui.IsWindowVisible(hwnd) and win32gui.GetWindowText(hwnd) == "Roblox":
                try:
                    _, pid = win32process.GetWindowThreadProcessId(hwnd)
                    if psutil.Process(pid).name().lower() == 'robloxplayerbeta.exe':
                        windows.append(hwnd)
                except (psutil.Error, win32gui.error):
                    pass
            return True

        windows = []
        try:
            win32gui.EnumWindows(callback, windows)
        except win32gui.error:
            logger.debug('Roblox window lookup failed', exc_info=True)
        return windows[0] if windows else None

    def run(self):
        print("[App] Starting perdstellar's Macro...")
        self._start_global_hotkeys()
        try:
            self.root.mainloop()
        finally:
            self._stop_global_hotkeys()


def show_migration_notice(root):
    """Keep this notice self-contained for clients that download just this file."""
    window = customtkinter.CTkToplevel(root, fg_color="#202024")
    window.title("perdstellar's Macro")
    window.geometry("458x296")
    window.resizable(False, False)
    window.transient(root)
    if os.path.isfile(_asset_path("icon.ico")):
        window.after(250, lambda: window.iconbitmap(_asset_path("icon.ico")))

    def label(text, size=14, color="#F6F5F7", bold=False):
        widget = customtkinter.CTkLabel(
            window, text=text, justify="left", anchor="w", text_color=color,
            font=customtkinter.CTkFont("Segoe UI Semibold" if bold else "Segoe UI", size))
        widget.pack(fill="x", padx=24, pady=(12, 0))

    label("We've moved to EXE!", 22, bold=True)
    label("The standalone Windows app includes a redesigned\ninterface and built-in updates. No Python required.")
    label("Download perdstellar-Macro.exe and place it next to\nyour existing config.ini to keep your settings.", 14, "#FFADB0")
    label("The Python version will no longer receive updates.\nYou can still use it by choosing Remind me later.", 13, "#C1BFC8")

    def download():
        if webbrowser.open("https://github.com/eperdak/perdstellar-Macro/releases/latest"):
            window.destroy()
        else:
            ctypes.windll.user32.MessageBoxW(0, "Open github.com/eperdak/perdstellar-Macro/releases/latest",
                                           "Could not open browser", 0)

    footer = customtkinter.CTkFrame(window, fg_color="transparent")
    footer.pack(side="bottom", fill="x", padx=24, pady=22)
    for action, title, bg, hover, fg in (
        (download, "Download EXE", "#FF777B", "#FF9194", "#280909"),
        (window.destroy, "Remind me later", "#303036", "#404047", "#F6F5F7"),
    ):
        customtkinter.CTkButton(footer, text=title, command=action, width=198, height=42,
                               fg_color=bg, hover_color=hover, text_color=fg,
                               font=customtkinter.CTkFont("Segoe UI Semibold", 15)).pack(
                                   side="left" if action == download else "right")
    window.bind("<Escape>", lambda _: window.destroy())
    window.grab_set()
    root.wait_window(window)


if __name__ == "__main__":
    if sys.argv[1:] == ['--self-test']:
        # Exercise the entry point itself without opening Tk or registering hotkeys.
        sys.modules['BiomeMacro'] = sys.modules[__name__]
        from ConnectionDiagnostics import run_diagnostics
        sys.exit(run_diagnostics(os.path.join(_log_base_dir, 'ConnectionDiagnostics.log')))

    logging.basicConfig(
        filename=LOG_FILE_PATH, level=logging.DEBUG,
        format='%(asctime)s - %(levelname)s - %(message)s'
    )
    # HTTP debug traces include the private webhook URL.
    logging.getLogger('urllib3.connectionpool').setLevel(logging.WARNING)
    sys.excepthook = exception_handler
    app = None
    try:
        customtkinter.set_appearance_mode("dark")
        app = BiomeMacroApp()
        app.root.after_idle(_signal_launcher_ready)
        show_migration_notice(app.root)
        app.run()
    except KeyboardInterrupt:
        if app is not None:
            app.on_close()
        print("\n[App] Interrupted by user")
        sys.exit(0)
    except Exception as e:
        logger.exception(f"Fatal error: {e}")
        ctypes.windll.user32.MessageBoxW(0, f"Fatal error: {e}\nCheck crash.log for details.", "Error", 0)
        sys.exit(1)

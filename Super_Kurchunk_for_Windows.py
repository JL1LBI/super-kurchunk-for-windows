"""
========================================================================================
 Super Kurchunk for Windows - QSO One RS-232C Hardware Controller
 Credit: JL1LBi (https://www.qrz.com/db/JL1LBI)
========================================================================================
"""

import sys
sys.coinit_flags = 2  # STA (Tkinter / COM 互換)

import warnings
# pywinauto が coinit_flags 設定を検知して出す無害な警告を抑止 (意図した設定のため)
warnings.filterwarnings("ignore", message="Apply externally defined coinit_flags")

import os
import io
import re
import json
import math
import time
import wave
import array
import queue
import random
import ctypes
import winreg
import winsound
import threading
import subprocess
import webbrowser
import urllib.request
from ctypes import wintypes
from typing import Dict, List, Optional, Tuple
import tkinter as tk
from tkinter import ttk, messagebox

import serial
import serial.tools.list_ports
import win32gui
import win32con
import win32process
import psutil
from PIL import Image, ImageDraw, ImageFont
import pystray

from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
from comtypes import CLSCTX_ALL
from pywinauto import Application
from pywinauto.uia_defines import IUIA


APP_NAME = "Super Kurchunk for Windows"
APP_VERSION = "1.0.0"  # 配布のたびに上げる
GITHUB_REPO = "JL1LBI/super-kurchunk-for-windows"  # 更新確認先。空なら更新確認をしない
UPDATE_INTERVAL = 24 * 3600
STARTUP_REG_NAME = "SuperKurchunkForWindows"
CREDIT_URL = "https://www.qrz.com/db/JL1LBI"
MUTEX_NAME = "Local\\SuperKurchunkForWindows_SingleInstance"

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
ole32 = ctypes.windll.ole32
winmm = ctypes.windll.winmm


def get_base_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


BASE_DIR = get_base_dir()
CONFIG_FILE = os.path.join(BASE_DIR, "super_kurchunk_config.json")


LOG_FILE = os.path.join(BASE_DIR, "super_kurchunk.log")


def log(msg: str):
    """コンソールがあれば print、無い場合 (pythonw / --noconsole EXE) は super_kurchunk.log へ追記"""
    if sys.stdout is not None:
        try:
            print(msg, flush=True)
            return
        except Exception:
            pass
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass


def _install_exception_logging():
    """コンソール無し運用で例外が闇に消えないよう、未捕捉例外をログへ出す"""
    import traceback

    def _hook(exc_type, exc, tb):
        log("[EXC] " + "".join(traceback.format_exception(exc_type, exc, tb)).rstrip())

    def _thread_hook(args):
        _hook(args.exc_type, args.exc_value, args.exc_traceback)

    sys.excepthook = _hook
    threading.excepthook = _thread_hook


def _trim_log_file(max_bytes: int = 512 * 1024):
    try:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > max_bytes:
            os.remove(LOG_FILE)
    except Exception:
        pass


# ==============================================================================
#  Win32 SendInput / ウィンドウ制御ヘルパー
# ==============================================================================
class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_ulonglong),
    ]


class INPUT(ctypes.Structure):
    class _INPUT(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT)]

    _anonymous_ = ("_input",)
    _fields_ = [("type", wintypes.DWORD), ("_input", _INPUT)]


def send_space_key(down: bool):
    flags = 0x0008  # KEYEVENTF_SCANCODE
    if not down:
        flags |= 0x0002  # KEYEVENTF_KEYUP
    inp = INPUT()
    inp.type = 1
    inp.ki.wVk = 0x20
    inp.ki.wScan = 0x39
    inp.ki.dwFlags = flags
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


def force_foreground_window(hwnd: int):
    if not hwnd or not win32gui.IsWindow(hwnd):
        return
    try:
        top_hwnd = hwnd
        while True:
            parent = win32gui.GetParent(top_hwnd)
            if not parent:
                break
            top_hwnd = parent

        if win32gui.IsIconic(top_hwnd):
            win32gui.ShowWindow(top_hwnd, win32con.SW_RESTORE)

        fore_hwnd = win32gui.GetForegroundWindow()
        fore_thread, _ = win32process.GetWindowThreadProcessId(fore_hwnd)
        curr_thread = kernel32.GetCurrentThreadId()

        if fore_thread != curr_thread:
            user32.AttachThreadInput(curr_thread, fore_thread, True)
            win32gui.BringWindowToTop(top_hwnd)
            win32gui.SetForegroundWindow(top_hwnd)
            user32.AttachThreadInput(curr_thread, fore_thread, False)
        else:
            win32gui.BringWindowToTop(top_hwnd)
            win32gui.SetForegroundWindow(top_hwnd)
    except Exception:
        pass


# ==============================================================================
#  PTT フィードバックサウンド生成器 & 非同期プレイヤ
#   UP   = PTT Permit Tone  (FUNA Orchestrator から移植 / 44100Hz)
#   DOWN = Roger Beep       (FUNA Orchestrator から移植 / 三角波3段下降)
#   BONK = Bonk Tone        (FUNA Orchestrator から移植 / PTT 不可の通知)
#   ステップ列合成: 各ステップ先頭・末尾に 5ms 線形フェード、位相は全ステップ通して連続
# ==============================================================================
SOUND_SAMPLE_RATE = 44100
SOUND_FADE_MS = 5.0

# ステップ定義: (波形, 周波数Hz, 持続ms, 直後のギャップms)
# PTT Permit: Standard (TETRA風) - 短い2連高音「ピピッ」
PTT_PERMIT_STEPS: List[Tuple[str, float, int, int]] = [
    ("sine", 1800.0, 40, 30),
    ("sine", 1800.0, 40, 0),
]
# Bonk Tone: Double Buzz - 矩形波の短い2連NGブザー「ブ・ブ」
BONK_STEPS: List[Tuple[str, float, int, int]] = [
    ("square", 420.0, 70, 45),
    ("square", 420.0, 90, 0),
]
# Roger Beep: Sci-Fi / Cyber - 三角波の3段ステップ下降
ROGER_BEEP_STEPS: List[Tuple[str, float, int, int]] = [
    ("triangle", 1600.0, 45, 10),
    ("triangle", 1200.0, 45, 10),
    ("triangle", 800.0, 90, 0),
]
# 矩形波は実効値が大きいので振幅は低め
PTT_PERMIT_AMPLITUDE = 0.50
ROGER_BEEP_AMPLITUDE = 0.50
BONK_AMPLITUDE = 0.30


def _synthesize_wav(samples_float: List[float], sample_rate: int = 22050) -> bytes:
    pcm = array.array("h", [max(-32767, min(32767, int(s * 32767))) for s in samples_float])
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


def _osc(wave_kind: str, phase: float) -> float:
    """phase: 0.0 <= phase < 1.0 (周期内位置) -> -1.0 .. +1.0"""
    if wave_kind == "sine":
        return math.sin(2.0 * math.pi * phase)
    if wave_kind == "square":
        return 1.0 if phase < 0.5 else -1.0
    if wave_kind == "triangle":
        if phase < 0.25:
            return 4.0 * phase
        if phase < 0.75:
            return 2.0 - 4.0 * phase
        return 4.0 * phase - 4.0
    raise ValueError(f"unknown wave: {wave_kind}")


def _synth_sequence(
    steps: List[Tuple[str, float, int, int]],
    amplitude: float,
    sample_rate: int = SOUND_SAMPLE_RATE,
    fade_ms: float = SOUND_FADE_MS,
) -> List[float]:
    """ステップ列を合成する。位相は全ステップ(ギャップ含む)を通じて連続に保持する。"""
    out: List[float] = []
    phase = 0.0
    for wave_kind, freq, dur_ms, gap_ms in steps:
        n = int(round(sample_rate * dur_ms / 1000.0))
        fade_n = max(1, min(int(sample_rate * fade_ms / 1000.0), n // 2))
        inc = freq / sample_rate
        for i in range(n):
            env = min(1.0, i / fade_n, (n - 1 - i) / fade_n)
            out.append(amplitude * env * _osc(wave_kind, phase))
            phase += inc
            if phase >= 1.0:
                phase -= 1.0
        if gap_ms > 0:
            out.extend([0.0] * int(round(sample_rate * gap_ms / 1000.0)))
    return out


def build_ptt_permit_wav() -> bytes:
    """PTT 押下 (送信可能) 時: PTT Permit Tone"""
    return _synthesize_wav(_synth_sequence(PTT_PERMIT_STEPS, PTT_PERMIT_AMPLITUDE), SOUND_SAMPLE_RATE)


def build_bonk_wav() -> bytes:
    """PTT 押下 (送信不可) 時: Bonk Tone"""
    return _synthesize_wav(_synth_sequence(BONK_STEPS, BONK_AMPLITUDE), SOUND_SAMPLE_RATE)


def build_roger_beep_wav() -> bytes:
    """PTT 解放時: Roger Beep"""
    return _synthesize_wav(_synth_sequence(ROGER_BEEP_STEPS, ROGER_BEEP_AMPLITUDE), SOUND_SAMPLE_RATE)


def _fallback_beep(steps: List[Tuple[str, float, int, int]]):
    """WAV 再生に失敗した場合の最終手段 (winsound.Beep)"""
    for _wave, freq, dur_ms, gap_ms in steps:
        winsound.Beep(max(37, int(freq)), int(dur_ms))
        if gap_ms > 0:
            time.sleep(gap_ms / 1000.0)


class SoundFeedbackPlayer:
    """専用ワーカースレッドで SND_MEMORY 再生を行い、SND_ASYNC 非対応制限を回避
    UP=PTT Permit Tone / DOWN=Roger Beep / BONK=Bonk Tone"""

    def __init__(self, wav_permit: bytes, wav_roger: bytes, wav_bonk: bytes):
        self.wavs: Dict[str, bytes] = {"UP": wav_permit, "DOWN": wav_roger, "BONK": wav_bonk}
        self.fallback_steps = {
            "UP": PTT_PERMIT_STEPS,
            "DOWN": ROGER_BEEP_STEPS,
            "BONK": BONK_STEPS,
        }
        self.queue: "queue.Queue[str]" = queue.Queue()
        self.running = True
        self.thread = threading.Thread(target=self._worker, daemon=True)
        self.thread.start()

    def play_up(self):
        self._enqueue("UP")

    def play_down(self):
        self._enqueue("DOWN")

    def play_bonk(self):
        self._enqueue("BONK")

    def _enqueue(self, kind: str):
        while not self.queue.empty():
            try:
                self.queue.get_nowait()
            except queue.Empty:
                break
        self.queue.put(kind)

    def _worker(self):
        while self.running:
            try:
                kind = self.queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if kind == "STOP":
                break
            data = self.wavs.get(kind)
            if data is None:
                continue
            try:
                winsound.PlaySound(data, winsound.SND_MEMORY | winsound.SND_NODEFAULT)
            except Exception:
                try:
                    _fallback_beep(self.fallback_steps[kind])
                except Exception:
                    pass

    def stop(self):
        self.running = False
        self.queue.put("STOP")


# ==============================================================================
#  Windows マイク入力モニター (winmm.dll waveIn - マイク非占有)
# ==============================================================================
class WAVEFORMATEX(ctypes.Structure):
    _fields_ = [
        ("wFormatTag", wintypes.WORD),
        ("nChannels", wintypes.WORD),
        ("nSamplesPerSec", wintypes.DWORD),
        ("nAvgBytesPerSec", wintypes.DWORD),
        ("nBlockAlign", wintypes.WORD),
        ("wBitsPerSample", wintypes.WORD),
        ("cbSize", wintypes.WORD),
    ]


class WAVEHDR(ctypes.Structure):
    _fields_ = [
        ("lpData", ctypes.c_void_p),
        ("dwBufferLength", wintypes.DWORD),
        ("dwBytesRecorded", wintypes.DWORD),
        ("dwUser", ctypes.c_size_t),
        ("dwFlags", wintypes.DWORD),
        ("dwLoops", wintypes.DWORD),
        ("lpNext", ctypes.c_void_p),
        ("reserved", ctypes.c_size_t),
    ]


class WAVEINCAPSW(ctypes.Structure):
    _fields_ = [
        ("wMid", wintypes.WORD),
        ("wPid", wintypes.WORD),
        ("vDriverVersion", wintypes.UINT),
        ("szPname", wintypes.WCHAR * 32),
        ("dwFormats", wintypes.DWORD),
        ("wChannels", wintypes.WORD),
        ("wReserved1", wintypes.WORD),
    ]


class AudioVoxMonitor:
    WHDR_DONE = 0x00000001

    def __init__(self):
        self.running = False
        self.thread: Optional[threading.Thread] = None
        self.device_id = 0
        self.level_pct = 0.0
        self.lock = threading.Lock()

    @staticmethod
    def list_input_devices() -> List[Tuple[int, str]]:
        devices: List[Tuple[int, str]] = []
        try:
            count = winmm.waveInGetNumDevs()
            for idx in range(count):
                caps = WAVEINCAPSW()
                res = winmm.waveInGetDevCapsW(idx, ctypes.byref(caps), ctypes.sizeof(caps))
                if res == 0:
                    devices.append((idx, caps.szPname))
        except Exception:
            pass
        return devices

    def start(self, device_id: int = 0):
        if self.running and self.device_id == device_id:
            return
        self.stop()
        self.device_id = device_id
        self.running = True
        self.thread = threading.Thread(target=self._worker, daemon=True)
        self.thread.start()

    def stop(self):
        self.running = False
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=0.8)
        self.thread = None
        with self.lock:
            self.level_pct = 0.0

    def get_level(self) -> float:
        with self.lock:
            return self.level_pct

    def _worker(self):
        h_wave_in = wintypes.HANDLE()
        wfx = WAVEFORMATEX(
            wFormatTag=1,
            nChannels=1,
            nSamplesPerSec=8000,
            nAvgBytesPerSec=16000,
            nBlockAlign=2,
            wBitsPerSample=16,
            cbSize=0,
        )
        res = winmm.waveInOpen(ctypes.byref(h_wave_in), self.device_id, ctypes.byref(wfx), 0, 0, 0)
        if res != 0:
            self.running = False
            return

        buf_size = 800
        num_bufs = 4
        raw_buffers = [ctypes.create_string_buffer(buf_size) for _ in range(num_bufs)]
        headers = []

        for buf in raw_buffers:
            hdr = WAVEHDR()
            hdr.lpData = ctypes.addressof(buf)
            hdr.dwBufferLength = buf_size
            hdr.dwFlags = 0
            winmm.waveInPrepareHeader(h_wave_in, ctypes.byref(hdr), ctypes.sizeof(hdr))
            winmm.waveInAddBuffer(h_wave_in, ctypes.byref(hdr), ctypes.sizeof(hdr))
            headers.append(hdr)

        winmm.waveInStart(h_wave_in)

        try:
            while self.running:
                got_data = False
                for i, hdr in enumerate(headers):
                    if hdr.dwFlags & self.WHDR_DONE:
                        got_data = True
                        rec_bytes = hdr.dwBytesRecorded
                        if rec_bytes >= 2:
                            raw = raw_buffers[i].raw[:rec_bytes]
                            samples = array.array("h")
                            samples.frombytes(raw[: (len(raw) // 2) * 2])
                            if samples:
                                sq_sum = sum(s * s for s in samples)
                                rms = math.sqrt(sq_sum / len(samples))
                                pct = min(100.0, (rms / 32768.0) * 350.0)
                                with self.lock:
                                    self.level_pct = pct

                        winmm.waveInUnprepareHeader(h_wave_in, ctypes.byref(hdr), ctypes.sizeof(hdr))
                        hdr.dwFlags = 0
                        hdr.dwBytesRecorded = 0
                        winmm.waveInPrepareHeader(h_wave_in, ctypes.byref(hdr), ctypes.sizeof(hdr))
                        winmm.waveInAddBuffer(h_wave_in, ctypes.byref(hdr), ctypes.sizeof(hdr))

                if not got_data:
                    time.sleep(0.02)
        finally:
            try:
                winmm.waveInReset(h_wave_in)
                for hdr in headers:
                    winmm.waveInUnprepareHeader(h_wave_in, ctypes.byref(hdr), ctypes.sizeof(hdr))
                winmm.waveInClose(h_wave_in)
            except Exception:
                pass


# ==============================================================================
#  QSO One コントローラ (高速一括キャッシュ UIA + バックグラウンド PTT / 録音 / 切断)
# ==============================================================================
class QsoOneController:
    _RX_PREFIX_RE = re.compile(r"^\s*(?:送信中|Transmitting)\s*[:：]\s*(.+)")
    _RX_BEACON_RE = re.compile(r"^\s*([A-Za-z0-9/\-_]{2,24})\s+(?:送信中|Transmitting)\s*[·・]")
    _PTT_BTN_NAMES = ("押して送信", "Push to talk", "Press to talk", "Hold to talk")
    # ルームをクリックした後に確認ボタンが出る場合に備えた候補 (設定 autojoin_confirm_names で上書き可)
    _JOIN_CONFIRM_NAMES_DEFAULT = ("入室", "参加", "接続", "Join", "Connect", "Enter")
    _CTYPE_LABELS = {50000: "Button", 50002: "CheckBox", 50020: "Text", 50026: "Group"}

    def __init__(self):
        self.main_hwnd: Optional[int] = None
        self.flutter_hwnd: Optional[int] = None
        self.pid: Optional[int] = None
        self.is_tx: bool = False
        self.lock = threading.Lock()
        self._no_room_miss_count = 0

        self._iuia_root = None
        self._uia_cond = None
        self._uia_cache_req = None
        self._uia_fallback_win = None

        # FLUTTERVIEW 基準の相対クリック座標キャッシュ
        self.record_rel: Optional[Tuple[int, int]] = None
        self.disconnect_rel: Optional[Tuple[int, int]] = None
        self.ptt_rel: Optional[Tuple[int, int]] = None
        self.is_recording: Optional[bool] = None

        # ルーム自動入室用 (UIA ポーリングスレッドが更新 / 入室スレッドは get_join_snapshot() で参照)
        self._room_re: Optional["re.Pattern[str]"] = None
        self._confirm_names: Tuple[str, ...] = self._JOIN_CONFIRM_NAMES_DEFAULT
        self.join_target_rel: Optional[Tuple[int, int]] = None
        self.join_confirm_rel: Optional[Tuple[int, int]] = None
        self.scan_seq: int = 0
        self._last_items: List[Tuple[int, str, Tuple[int, int, int, int], Optional[bool]]] = []

        # 送信中の解放用スナップショット
        self._active_ptt_mode: Optional[str] = None  # "MOUSE" | "KEY_BG" | "KEY_FG"
        self._active_ptt_target: Optional[int] = None
        self._active_ptt_lparam: int = 0

        self.status: Dict[str, object] = {
            "app_running": False,
            "online": False,
            "tg": "---",
            "callsign": "Standby",
            "is_receiving": False,
            "disconnect_visible": False,
        }

    def configure_join(self, room_regex: str, confirm_names: List[str]):
        """入室対象ルーム名の正規表現と確認ボタン名を設定する"""
        try:
            self._room_re = re.compile(room_regex, re.IGNORECASE) if room_regex else None
        except re.error as e:
            log(f"[AutoJoin] 正規表現が不正です ({e})。自動入室は無効になります。")
            self._room_re = None
        names = tuple(n for n in confirm_names if n)
        self._confirm_names = names or self._JOIN_CONFIRM_NAMES_DEFAULT

    def find_hwnds(self) -> bool:
        found_hwnd = user32.FindWindowW("FLUTTER_RUNNER_WIN32_WINDOW", None)
        if found_hwnd and win32gui.IsWindowVisible(found_hwnd):
            title = win32gui.GetWindowText(found_hwnd)
            if "qso" not in title.lower():
                found_hwnd = 0
        else:
            found_hwnd = 0

        if not found_hwnd:
            found_list: List[int] = []

            def enum_cb(hwnd, _):
                if win32gui.IsWindowVisible(hwnd):
                    title = win32gui.GetWindowText(hwnd)
                    cls = win32gui.GetClassName(hwnd)
                    if "FLUTTER_RUNNER_WIN32_WINDOW" in cls or "qso one" in title.lower():
                        found_list.append(hwnd)
                        return False
                return True

            try:
                win32gui.EnumWindows(enum_cb, None)
            except Exception:
                pass
            if found_list:
                found_hwnd = found_list[0]

        if not found_hwnd:
            self.main_hwnd = None
            self.flutter_hwnd = None
            self.pid = None
            self._iuia_root = None
            self._uia_fallback_win = None
            return False

        if self.main_hwnd != found_hwnd:
            self.main_hwnd = found_hwnd
            self._iuia_root = None
            self._uia_fallback_win = None
            _, self.pid = win32process.GetWindowThreadProcessId(self.main_hwnd)

            self.flutter_hwnd = None
            def enum_child(hwnd, _):
                if win32gui.GetClassName(hwnd) == "FLUTTERVIEW":
                    self.flutter_hwnd = hwnd
                    return False
                return True

            try:
                win32gui.EnumChildWindows(self.main_hwnd, enum_child, None)
            except Exception:
                pass
            if not self.flutter_hwnd:
                self.flutter_hwnd = self.main_hwnd

        return True

    def _init_fast_uia(self):
        uia = IUIA()
        iuia = uia.iuia
        uia_dll = uia.UIA_dll

        if self._uia_cond is None:
            c_btn = iuia.CreatePropertyCondition(uia_dll.UIA_ControlTypePropertyId, uia_dll.UIA_ButtonControlTypeId)
            c_chk = iuia.CreatePropertyCondition(uia_dll.UIA_ControlTypePropertyId, uia_dll.UIA_CheckBoxControlTypeId)
            c_grp = iuia.CreatePropertyCondition(uia_dll.UIA_ControlTypePropertyId, uia_dll.UIA_GroupControlTypeId)
            c_txt = iuia.CreatePropertyCondition(uia_dll.UIA_ControlTypePropertyId, uia_dll.UIA_TextControlTypeId)
            self._uia_cond = iuia.CreateOrCondition(
                iuia.CreateOrCondition(c_btn, c_chk),
                iuia.CreateOrCondition(c_grp, c_txt),
            )

        if self._uia_cache_req is None:
            req = iuia.CreateCacheRequest()
            req.AddProperty(uia_dll.UIA_NamePropertyId)
            req.AddProperty(uia_dll.UIA_ControlTypePropertyId)
            req.AddProperty(uia_dll.UIA_BoundingRectanglePropertyId)
            req.AddProperty(uia_dll.UIA_ToggleToggleStatePropertyId)
            self._uia_cache_req = req

        if self._iuia_root is None:
            self._iuia_root = iuia.ElementFromHandle(self.main_hwnd)

        return uia_dll

    def _collect_elements_fast(self) -> List[Tuple[int, str, Tuple[int, int, int, int], Optional[bool]]]:
        uia_dll = self._init_fast_uia()
        arr = self._iuia_root.FindAllBuildCache(
            uia_dll.TreeScope_Descendants,
            self._uia_cond,
            self._uia_cache_req,
        )
        items: List[Tuple[int, str, Tuple[int, int, int, int], Optional[bool]]] = []
        if not arr:
            return items

        length = arr.Length
        for i in range(length):
            el = arr.GetElement(i)
            name = el.CachedName
            if not name:
                continue
            ctype_id = el.CachedControlType
            rect_raw = el.CachedBoundingRectangle
            rect = (rect_raw.left, rect_raw.top, rect_raw.right, rect_raw.bottom)

            tstate: Optional[bool] = None
            if ctype_id == uia_dll.UIA_CheckBoxControlTypeId:
                try:
                    raw_ts = el.GetCachedPropertyValue(uia_dll.UIA_ToggleToggleStatePropertyId)
                    if isinstance(raw_ts, int):
                        tstate = bool(raw_ts)
                except Exception:
                    pass
            items.append((ctype_id, name, rect, tstate))
        return items

    def _to_rel_center(self, rect: Tuple[int, int, int, int]) -> Optional[Tuple[int, int]]:
        if (rect[2] - rect[0]) <= 10 or (rect[3] - rect[1]) <= 10:
            return None
        target = self.flutter_hwnd if (self.flutter_hwnd and win32gui.IsWindow(self.flutter_hwnd)) else self.main_hwnd
        if not target or not win32gui.IsWindow(target):
            return None
        if self.main_hwnd and win32gui.IsIconic(self.main_hwnd):
            return None
        w_rect = win32gui.GetWindowRect(target)
        rx = (rect[0] + rect[2]) // 2 - w_rect[0]
        ry = (rect[1] + rect[3]) // 2 - w_rect[1]
        if rx <= 0 or ry <= 0:
            return None
        return (rx, ry)

    def scan_once(self) -> bool:
        if not self.main_hwnd or not win32gui.IsWindow(self.main_hwnd):
            if not self.find_hwnds():
                with self.lock:
                    self.status.update({
                        "app_running": False,
                        "online": False,
                        "tg": "---",
                        "callsign": "Offline",
                        "is_receiving": False,
                        "disconnect_visible": False,
                    })
                    self.record_rel = None
                    self.disconnect_rel = None
                    self.ptt_rel = None
                    self.is_recording = None
                    self.join_target_rel = None
                    self.join_confirm_rel = None
                    self._last_items = []
                    self.scan_seq += 1
                return False

        try:
            items = self._collect_elements_fast()
            uia_dll = IUIA().UIA_dll
            id_btn = uia_dll.UIA_ButtonControlTypeId
            id_chk = uia_dll.UIA_CheckBoxControlTypeId
            id_grp = uia_dll.UIA_GroupControlTypeId
            id_txt = uia_dll.UIA_TextControlTypeId
        except Exception:
            self._iuia_root = None
            try:
                if self._uia_fallback_win is None:
                    app = Application(backend="uia").connect(handle=self.main_hwnd)
                    self._uia_fallback_win = app.window(handle=self.main_hwnd)
                items = []
                id_btn, id_chk, id_txt, id_grp = 50000, 50002, 50020, 50026
                type_map = {"Button": id_btn, "CheckBox": id_chk, "Group": id_grp, "Text": id_txt}
                for elem in self._uia_fallback_win.descendants():
                    info = elem.element_info
                    if info.name and info.control_type in type_map:
                        r = info.rectangle
                        items.append((type_map[info.control_type], info.name, (r.left, r.top, r.right, r.bottom), None))
            except Exception:
                self._uia_fallback_win = None
                return True

        tg_val = None
        disconnect_found = False
        rec_rect = None
        disc_rect = None
        ptt_rect = None
        rec_state = None
        rx_candidates: List[Tuple[int, str, Tuple[int, int, int, int]]] = []
        room_best: Optional[Tuple[int, Tuple[int, int, int, int]]] = None  # (面積, rect)
        confirm_rect = None

        try:
            win_h = win32gui.GetWindowRect(self.main_hwnd)[3] - win32gui.GetWindowRect(self.main_hwnd)[1]
        except Exception:
            win_h = 0
        confirm_names = self._confirm_names

        for ctype_id, name, rect, tstate in items:
            # --- 自動入室: 対象ルーム要素 / 確認ボタンの検出 (最小面積の要素を採用) ---
            if self._room_re is not None and ctype_id in (id_btn, id_grp, id_txt):
                rw, rh = rect[2] - rect[0], rect[3] - rect[1]
                # ルーム一覧全体をまとめた巨大な Group を誤クリックしないよう高さで足切り
                if rw > 10 and rh > 10 and (win_h <= 0 or rh <= win_h * 0.5) and self._room_re.search(name):
                    area = rw * rh
                    if room_best is None or area < room_best[0]:
                        room_best = (area, rect)
            if ctype_id == id_btn and name.strip() in confirm_names:
                confirm_rect = rect

            if ctype_id == id_chk and name in ("録音", "Record"):
                rec_rect = rect
                if tstate is not None:
                    rec_state = tstate
                continue

            if ctype_id == id_btn and name in ("切断", "Disconnect"):
                disc_rect = rect
                disconnect_found = True
                continue

            if ctype_id == id_btn and name in self._PTT_BTN_NAMES:
                ptt_rect = rect
                continue

            if ctype_id in (id_txt, id_grp):
                if "TG " in name or "TG" in name:
                    m = re.search(r"TG\s*(\d+)", name)
                    if m:
                        tg_val = f"TG{m.group(1)}"
                elif "ID " in name:
                    m = re.search(r"ID\s*(\d{4,6})", name)
                    if m and not tg_val:
                        tg_val = f"TG{m.group(1)}"
                elif ctype_id == id_grp and ("\nオンエア" in name or "\nOn Air" in name):
                    lines = [ln.strip() for ln in name.splitlines() if ln.strip()]
                    if lines and not tg_val:
                        tg_val = lines[0].replace(" ", "")

                if "送信中" in name or "Transmitting" in name:
                    rx_candidates.append((ctype_id, name, rect))

        panel_right = disc_rect[2] if disc_rect else (rec_rect[2] if rec_rect else None)
        receiving = False
        call_val = None

        for ctype_id, name, rect in rx_candidates:
            m_dmr = self._RX_PREFIX_RE.match(name)
            if m_dmr:
                clean = m_dmr.group(1).strip()
                parts = re.split(r"[,、\s]+", clean)
                if parts and parts[0]:
                    call_val = parts[0].upper()
                    receiving = True
                    break

            if ctype_id == id_txt:
                m_bcn = self._RX_BEACON_RE.match(name)
                if m_bcn:
                    if panel_right is None or rect[2] >= (panel_right - 150):
                        call_val = m_bcn.group(1).upper()
                        receiving = True
                        break

        if not tg_val and disconnect_found:
            tg_val = "ONLINE"

        rec_rel = self._to_rel_center(rec_rect) if rec_rect else None
        disc_rel = self._to_rel_center(disc_rect) if disc_rect else None
        ptt_rel = self._to_rel_center(ptt_rect) if ptt_rect else None
        join_rel = self._to_rel_center(room_best[1]) if room_best else None
        confirm_rel = self._to_rel_center(confirm_rect) if confirm_rect else None

        with self.lock:
            self.status["app_running"] = True
            self.status["disconnect_visible"] = disconnect_found
            self.join_target_rel = join_rel
            self.join_confirm_rel = confirm_rel
            self._last_items = items
            self.scan_seq += 1
            if rec_rel:
                self.record_rel = rec_rel
            if rec_state is not None:
                self.is_recording = rec_state
            self.disconnect_rel = disc_rel

            if ptt_rel:
                self.ptt_rel = ptt_rel
            elif not self.is_tx and not (self.main_hwnd and win32gui.IsIconic(self.main_hwnd)):
                self.ptt_rel = None

            if tg_val:
                self.status["tg"] = tg_val
                self.status["online"] = True
                self._no_room_miss_count = 0
            else:
                self._no_room_miss_count += 1
                if self._no_room_miss_count >= 3:
                    self.status["tg"] = "---"
                    self.status["online"] = False

            if receiving and call_val:
                self.status["callsign"] = call_val
                self.status["is_receiving"] = True
            else:
                self.status["is_receiving"] = False
                self.status["callsign"] = "Standby" if self.status["online"] else "Ready"

        return True

    def _get_target_hwnd(self) -> Optional[int]:
        if self.flutter_hwnd and win32gui.IsWindow(self.flutter_hwnd):
            return self.flutter_hwnd
        if self.main_hwnd and win32gui.IsWindow(self.main_hwnd):
            return self.main_hwnd
        return None

    def _ensure_not_minimized_bg(self):
        """最小化時のみ、フォーカスを奪わずに復元する"""
        if self.main_hwnd and win32gui.IsWindow(self.main_hwnd) and win32gui.IsIconic(self.main_hwnd):
            win32gui.ShowWindow(self.main_hwnd, win32con.SW_SHOWNOACTIVATE)
            time.sleep(0.06)

    def _post_click_rel(self, rel_pos: Tuple[int, int]):
        self._ensure_not_minimized_bg()
        target = self._get_target_hwnd()
        if not target:
            return
        lparam = (int(rel_pos[1]) << 16) | (int(rel_pos[0]) & 0xFFFF)
        user32.PostMessageW(target, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, lparam)
        time.sleep(0.025)
        user32.PostMessageW(target, win32con.WM_LBUTTONUP, 0, lparam)

    def can_ptt(self) -> Tuple[bool, str]:
        """PTT を押せる状況か判定する (NG のときは Bonk 音の対象)。
        NG条件: QSO One 未起動 / ルーム(TG)未接続"""
        with self.lock:
            app_run = bool(self.status.get("app_running", False))
            online = bool(self.status.get("online", False))
        if not app_run:
            return False, "QSO One 未起動"
        if not online:
            return False, "ルーム未接続"
        return True, ""

    def ptt_on(self, allow_fg_fallback: bool = False) -> bool:
        """送信開始。実際に送信操作を発行できたら True、できなければ False。"""
        if not self.main_hwnd or not win32gui.IsWindow(self.main_hwnd):
            self.find_hwnds()
        if not self.main_hwnd:
            return False

        self._ensure_not_minimized_bg()
        target = self._get_target_hwnd()
        if not target:
            return False

        with self.lock:
            ptt_rel = self.ptt_rel

        # 1. バックグラウンドで「押して送信」ボタンへ直接 WM_LBUTTONDOWN を送信
        if ptt_rel is not None:
            lparam = (int(ptt_rel[1]) << 16) | (int(ptt_rel[0]) & 0xFFFF)
            user32.PostMessageW(target, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, lparam)
            self._active_ptt_mode = "MOUSE"
            self._active_ptt_target = target
            self._active_ptt_lparam = lparam
            self.is_tx = True
            return True

        # 2. ボタン未検出時: オプション有効時のみ前面化 + Space送信、無効時はバックグラウンド PostMessage
        if allow_fg_fallback:
            force_foreground_window(self.main_hwnd)
            if self.flutter_hwnd and win32gui.IsWindow(self.flutter_hwnd):
                user32.SetFocus(self.flutter_hwnd)
            time.sleep(0.025)
            send_space_key(True)
            user32.PostMessageW(target, win32con.WM_KEYDOWN, win32con.VK_SPACE, (0x39 << 16) | 1)
            self._active_ptt_mode = "KEY_FG"
            self._active_ptt_target = target
        else:
            user32.PostMessageW(target, win32con.WM_KEYDOWN, win32con.VK_SPACE, (0x39 << 16) | 1)
            self._active_ptt_mode = "KEY_BG"
            self._active_ptt_target = target
        self.is_tx = True
        return True

    def ptt_off(self):
        if not self.is_tx:
            return
        target = self._active_ptt_target or self._get_target_hwnd()
        mode = self._active_ptt_mode

        if mode == "MOUSE":
            if target and win32gui.IsWindow(target):
                user32.PostMessageW(target, win32con.WM_LBUTTONUP, 0, self._active_ptt_lparam)
        elif mode == "KEY_FG":
            send_space_key(False)
            if target and win32gui.IsWindow(target):
                user32.PostMessageW(target, win32con.WM_KEYUP, win32con.VK_SPACE, (0x39 << 16) | 0xC0000001)
        else:
            if target and win32gui.IsWindow(target):
                user32.PostMessageW(target, win32con.WM_KEYUP, win32con.VK_SPACE, (0x39 << 16) | 0xC0000001)

        self.is_tx = False
        self._active_ptt_mode = None
        self._active_ptt_target = None
        self._active_ptt_lparam = 0

    def toggle_recording(self):
        with self.lock:
            rel = self.record_rel
            cur = self.is_recording
        if rel:
            threading.Thread(target=self._post_click_rel, args=(rel,), daemon=True).start()
            if cur is not None:
                with self.lock:
                    self.is_recording = not cur

    def set_recording(self, enable: bool):
        with self.lock:
            rel = self.record_rel
            cur = self.is_recording
        if not rel:
            return
        if cur is None or cur != enable:
            threading.Thread(target=self._post_click_rel, args=(rel,), daemon=True).start()
            with self.lock:
                self.is_recording = enable

    def disconnect_session(self):
        with self.lock:
            rel = self.disconnect_rel
        if rel:
            threading.Thread(target=self._post_click_rel, args=(rel,), daemon=True).start()

    # ------------------------------------------------------------------
    #  自動入室ヘルパー
    # ------------------------------------------------------------------
    def get_join_snapshot(self) -> Dict[str, object]:
        with self.lock:
            return {
                "seq": self.scan_seq,
                "app_running": bool(self.status.get("app_running", False)),
                "connected": bool(self.status.get("disconnect_visible", False)),
                "target_rel": self.join_target_rel,
                "confirm_rel": self.join_confirm_rel,
            }

    def is_minimized(self) -> bool:
        return bool(self.main_hwnd and win32gui.IsWindow(self.main_hwnd) and win32gui.IsIconic(self.main_hwnd))

    def restore_bg(self):
        self._ensure_not_minimized_bg()

    def click_rel(self, rel: Tuple[int, int]):
        """マウス移動 → 押下 → 解放 を同期で送る (Flutter のホバー判定対策で MOUSEMOVE を先行)"""
        self._ensure_not_minimized_bg()
        target = self._get_target_hwnd()
        if not target:
            return
        lparam = (int(rel[1]) << 16) | (int(rel[0]) & 0xFFFF)
        user32.PostMessageW(target, win32con.WM_MOUSEMOVE, 0, lparam)
        time.sleep(0.05)
        self._post_click_rel(rel)

    def dump_ui(self, path: str) -> bool:
        """直近の UIA スキャン結果 (名前・種別・座標) をテキスト出力する。入室要素の特定・調整用。"""
        with self.lock:
            items = list(self._last_items)
            target_rel = self.join_target_rel
            confirm_rel = self.join_confirm_rel
            connected = bool(self.status.get("disconnect_visible", False))
        try:
            lines = [
                f"# QSO One UIA dump  {time.strftime('%Y-%m-%d %H:%M:%S')}",
                f"# main_hwnd={self.main_hwnd} flutter_hwnd={self.flutter_hwnd} items={len(items)}",
                f"# room_regex={self._room_re.pattern if self._room_re else None!r} connected(disconnect button)={connected}",
                f"# join_target_rel={target_rel} join_confirm_rel={confirm_rel}",
                "# type | rect(l,t,r,b) | name",
            ]
            for ctype_id, name, rect, tstate in items:
                label = self._CTYPE_LABELS.get(ctype_id, str(ctype_id))
                lines.append(f"{label:8s} | {rect} | {name!r}" + (f" | toggle={tstate}" if tstate is not None else ""))
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            return True
        except Exception as e:
            log(f"[AutoJoin] ダンプ失敗: {e}")
            return False


# ==============================================================================
#  Super Kurchunk for Windows メインアプリ
# ==============================================================================
INPUT_ACTIONS = {
    "PTT_QSO1": "QSO One PTT (押下中送信)",
    "MUTE": "Windows 音量ミュート / 解除",
    "RECORD_TOGGLE": "録音 開始/停止 (押すたび切替)",
    "RECORD_SWITCH": "録音 開始/停止 (スイッチ連動)",
    "DISCONNECT": "セッション切断",
    "LAUNCH_QSO1": "QSO One 起動",
    "NONE": "未使用 (NONE)",
}

OUTPUT_ACTIONS = {
    "MIC_BURST": "マイク入力連動 (バースト点滅)",
    "LED_ONLINE": "オンライン時点灯 (接続時)",
    "LED_BUSY": "BUSY時点灯 (受信/通話中)",
    "LED_ONLINE_BUSY_BLINK": "オンライン点灯 + BUSY点滅",
    "LED_TX": "送信中 (PTT ON) 点灯",
    "NONE": "未使用 (NONE)",
}

DEFAULT_CONFIG = {
    "com_port": "COM5",
    "pin_map": {
        "1": "PTT_QSO1",
        "6": "RECORD_TOGGLE",
        "8": "MUTE",
        "9": "DISCONNECT",
    },
    "pin_invert": {
        "1": False,
        "6": False,
        "8": True,
        "9": False,
    },
    "led_map": {
        "3": "MIC_BURST",
        "4": "LED_ONLINE",
        "7": "LED_BUSY",
    },
    "led_invert": {
        "3": False,
        "4": False,
        "7": False,
    },
    "ptt_sound_enabled": True,
    "ptt_fallback_fg_space": False,
    "autojoin_enabled": True,
    "autojoin_room_regex": r"(?<![\w\-])Japan(?![\w\-])",  # "Japan" 単独のみ (Japan-X / JP-Izumo_Room は除外)
    "autojoin_timeout_sec": 90,
    "autojoin_confirm_names": ["入室", "参加", "接続", "Join", "Connect", "Enter"],
    "mic_device_name": "",
    "mic_device_idx": 0,
    "vox_threshold": 12.0,
    "tx_burst_pattern": "0x55 (50%矩形波)",
    "burst_only_during_tx": True,
    "startup_enabled": True,
    "qso_one_path": r"C:\Program Files\WindowsApps\QSOOne.QSOOne_4.2.682.0_x64__gf9frtg7kha18\qso_one.exe",
}


def parse_version(text: str) -> Tuple[int, ...]:
    """ "v1.2.0" -> (1, 2, 0)。読めなければ空タプル。"""
    parts = str(text).strip().lstrip("vV").split("-")[0].split(".")
    if not parts or not all(x.isdecimal() for x in parts):
        return ()
    nums = [int(x) for x in parts]
    return tuple(nums + [0] * (3 - len(nums)))


def fetch_latest_release() -> Optional[Tuple[str, str]]:
    """GitHub Releases の最新版 (タグ, URL) を返す。失敗時は None。"""
    if not GITHUB_REPO:
        return None
    try:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": f"{APP_NAME}/{APP_VERSION}",
            },
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        tag = str(data.get("tag_name", ""))
        if not parse_version(tag):
            return None
        url = str(data.get("html_url") or f"https://github.com/{GITHUB_REPO}/releases/latest")
        return tag, url
    except Exception as e:
        log(f"[Update] 更新確認に失敗しました: {e}")
        return None


def fetch_update() -> Optional[Tuple[str, str]]:
    """最新版が現在より新しければ (タグ, URL) を返す。

    Dashboard PRO と同じ掲示板方式。自動更新はせず、通知だけを行う。
    失敗時や最新版のときは None（通知は無くても本体は動く）。
    """
    latest = fetch_latest_release()
    if latest and parse_version(latest[0]) > parse_version(APP_VERSION):
        return latest
    return None


class SuperKurchunkApp:
    def __init__(self):
        self.running = True
        self.qso1 = QsoOneController()
        self.vox_monitor = AudioVoxMonitor()
        self.vox_lock = threading.Lock()

        self.ser: Optional[serial.Serial] = None
        self.ser_lock = threading.RLock()

        self.live_in_states: Dict[str, Optional[bool]] = {"1": None, "6": None, "8": None, "9": None}
        self.live_out_states: Dict[str, Optional[bool]] = {"3": None, "4": None, "7": None}
        self.led_test_override: Dict[str, bool] = {"3": False, "4": False, "7": False}

        self.tray_icon: Optional[pystray.Icon] = None
        self.gui_queue: "queue.Queue[str]" = queue.Queue()
        self.settings_visible = False
        self._config_snapshot: Optional[Dict] = None
        self.wizard: Optional["SetupWizard"] = None
        self.wizard_mode: Optional[str] = None  # None | "capture" | "live"
        self._return_to_settings_after_wizard = False
        self.update_info: Optional[Tuple[str, str]] = None
        self._notified_update_tag: Optional[str] = None
        self._manual_update_checking = False
        self._manual_update_result: Optional[Tuple[str, str]] = None
        self.btn_update_check = None
        self.update_banner: Optional[tk.Label] = None
        self.raw_in_states: Dict[str, bool] = {}

        self.root: Optional[tk.Tk] = None

        self.sound_player = SoundFeedbackPlayer(build_ptt_permit_wav(), build_roger_beep_wav(), build_bonk_wav())

        self.config: Dict = json.loads(json.dumps(DEFAULT_CONFIG))
        config_existed = self.load_config()
        self.qso1.configure_join(
            str(self.config.get("autojoin_room_regex", "")),
            list(self.config.get("autojoin_confirm_names", [])),
        )

        if not config_existed or self.config.get("startup_enabled", True):
            self.set_startup_registration(True, save=not config_existed)

    # ------------------------------------------------------------------
    #  設定の読み書き・スタートアップ管理
    # ------------------------------------------------------------------
    def load_config(self) -> bool:
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                for k, v in data.items():
                    if isinstance(v, dict) and isinstance(self.config.get(k), dict):
                        self.config[k].update(v)
                    else:
                        self.config[k] = v
                if "pin_invert" not in data and "invert_mute_switch" in data:
                    for pid, act in self.config.get("pin_map", {}).items():
                        if act == "MUTE":
                            self.config["pin_invert"][pid] = bool(data["invert_mute_switch"])
                return True
            except Exception as e:
                log(f"[Config] 読み込み失敗: {e}")
        return False

    def save_config(self):
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(self.config, f, indent=2, ensure_ascii=False)
        except Exception as e:
            log(f"[Config] 保存失敗: {e}")

    @staticmethod
    def _get_startup_command() -> str:
        if getattr(sys, "frozen", False):
            return f'"{sys.executable}"'
        return f'"{sys.executable}" "{os.path.abspath(__file__)}"'

    @staticmethod
    def is_startup_registered() -> bool:
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Run",
                0,
                winreg.KEY_READ,
            ) as key:
                winreg.QueryValueEx(key, STARTUP_REG_NAME)
                return True
        except FileNotFoundError:
            return False
        except Exception:
            return False

    def set_startup_registration(self, enable: bool, save: bool = True) -> bool:
        reg_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_path, 0, winreg.KEY_SET_VALUE) as key:
                if enable:
                    winreg.SetValueEx(key, STARTUP_REG_NAME, 0, winreg.REG_SZ, self._get_startup_command())
                else:
                    try:
                        winreg.DeleteValue(key, STARTUP_REG_NAME)
                    except FileNotFoundError:
                        pass
            self.config["startup_enabled"] = enable
            if save:
                self.save_config()
            return True
        except Exception as e:
            log(f"[Startup] レジストリ操作失敗: {e}")
            return False

    # ------------------------------------------------------------------
    #  シリアル / オーディオ / サウンド / ミュート制御
    # ------------------------------------------------------------------
    def connect_serial(self) -> bool:
        port = self.config.get("com_port", "COM5")
        with self.ser_lock:
            self.close_serial()
            try:
                self.ser = serial.Serial(port=port, baudrate=9600, timeout=0.03, write_timeout=0.15)
                log(f"[COM] {port} に接続しました。")
                return True
            except Exception as e:
                self.ser = None
                self.live_in_states = {"1": None, "6": None, "8": None, "9": None}
                self.live_out_states = {"3": None, "4": None, "7": None}
                log(f"[COM] {port} 接続失敗: {e}")
                return False

    def close_serial(self):
        with self.ser_lock:
            if self.ser and self.ser.is_open:
                try:
                    self.ser.break_condition = False
                    self.ser.dtr = False
                    self.ser.rts = False
                    self.ser.close()
                except Exception:
                    pass
            self.ser = None
            self.live_in_states = {"1": None, "6": None, "8": None, "9": None}
            self.live_out_states = {"3": None, "4": None, "7": None}

    def start_audio_vox(self, force_preview: bool = False):
        with self.vox_lock:
            needs_mic = force_preview or self.settings_visible or ("MIC_BURST" in self.config.get("led_map", {}).values())
            if not needs_mic:
                self.vox_monitor.stop()
                return

            devs = AudioVoxMonitor.list_input_devices()
            if not devs:
                self.vox_monitor.stop()
                return

            target_name = self.config.get("mic_device_name", "")
            fallback_idx = int(self.config.get("mic_device_idx", 0))
            resolved_idx = devs[0][0]
            if target_name:
                for idx, name in devs:
                    if name == target_name:
                        resolved_idx = idx
                        break
            else:
                valid_ids = [idx for idx, _ in devs]
                if fallback_idx in valid_ids:
                    resolved_idx = fallback_idx

            self.vox_monitor.start(resolved_idx)

    def play_ptt_up_sound(self, force: bool = False):
        if force or self.config.get("ptt_sound_enabled", True):
            self.sound_player.play_up()

    def play_ptt_down_sound(self, force: bool = False):
        if force or self.config.get("ptt_sound_enabled", True):
            self.sound_player.play_down()

    def play_ptt_bonk_sound(self, force: bool = False):
        if force or self.config.get("ptt_sound_enabled", True):
            self.sound_player.play_bonk()

    @staticmethod
    def set_system_mute(mute: bool):
        ole32.CoInitialize(None)
        try:
            try:
                devices = AudioUtilities.GetSpeakers()
                interface = devices.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
                volume = ctypes.cast(interface, ctypes.POINTER(IAudioEndpointVolume))
                volume.SetMute(1 if mute else 0, None)
            except Exception:
                try:
                    devices = AudioUtilities.GetSpeakers()
                    devices.EndpointVolume.SetMute(1 if mute else 0, None)
                except Exception:
                    pass

            try:
                sessions = AudioUtilities.GetAllSessions()
                for s in sessions:
                    if s.Process:
                        s.SimpleAudioVolume.SetMute(1 if mute else 0, None)
            except Exception:
                pass
        finally:
            ole32.CoUninitialize()

    # ------------------------------------------------------------------
    #  QSO One 起動・終了管理
    # ------------------------------------------------------------------
    def launch_qso_one(self):
        if self.qso1.find_hwnds():
            log("[QSO One] 既に起動中のためアタッチしました。")
            return

        log("[QSO One] 起動中...")
        launched = False
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

        try:
            ps_cmd = (
                'powershell -NoProfile -WindowStyle Hidden -Command "'
                "$app = Get-StartApps | Where-Object { $_.Name -like '*QSO*' } | Select-Object -First 1; "
                "if ($app) { Start-Process ('shell:AppsFolder\\' + $app.AppID) } else { exit 1 }\""
            )
            res = subprocess.run(ps_cmd, shell=True, timeout=8, capture_output=True, creationflags=creation_flags)
            if res.returncode == 0:
                launched = True
        except Exception:
            pass

        if not launched:
            q_path = self.config.get("qso_one_path", "")
            if q_path and os.path.exists(q_path):
                try:
                    os.startfile(q_path)
                    launched = True
                except Exception:
                    pass

        for _ in range(20):
            if not self.running:
                return
            time.sleep(0.5)
            if self.qso1.find_hwnds():
                log("[QSO One] アタッチ完了。")
                return

    def qso_startup_sequence(self):
        """QSO One の起動(未起動時のみ) → Japan ルーム自動入室 を順に実行する"""
        self.launch_qso_one()
        self.auto_join_room()

    def auto_join_room(self):
        """起動時に 1 回だけ実行するルーム自動入室。
        - 切断状態 (切断ボタンなし)               -> 対象ルーム(既定: Japan) に入室
        - 接続済み (Japan / 他ルームいずれも)    -> 何もしない (維持)
        ※ 接続中は現在のルーム名を判定する必要がないため、「Japan 維持」と「他ルーム維持」は同じ動作になる。
        ※ 起動後にユーザーが切断ピンで切断しても再入室はしない (1 回限り)。"""
        if not self.config.get("autojoin_enabled", True):
            return
        if self.qso1._room_re is None:
            log("[AutoJoin] 対象ルームの正規表現が未設定のためスキップします。")
            return

        timeout = float(self.config.get("autojoin_timeout_sec", 90))
        deadline = time.monotonic() + timeout
        q = self.qso1

        last_seq = -1
        stable = 0            # 「切断状態 かつ 対象ルーム要素が見えている」状態の連続スキャン回数
        clicks = 0
        last_click = 0.0
        confirm_clicked_for = 0   # 直近の入室クリック番号に対して確認ボタンを押したか
        max_clicks = 5
        log("[AutoJoin] QSO One の状態を確認しています...")

        while self.running and time.monotonic() < deadline:
            time.sleep(0.3)
            snap = q.get_join_snapshot()
            if snap["seq"] == last_seq:
                continue  # 新しい UIA スキャン結果が来るまで待つ
            last_seq = int(snap["seq"])  # type: ignore[arg-type]

            if not snap["app_running"]:
                stable = 0
                continue

            if snap["connected"]:
                if clicks:
                    log("[AutoJoin] 入室を確認しました。")
                else:
                    log("[AutoJoin] 既に接続済みのためルームを維持します。")
                return

            # --- 以降は切断状態 ---
            if q.is_minimized():
                q.restore_bg()
                stable = 0
                continue

            now = time.monotonic()

            # 入室クリック後に確認ボタンが出ていれば押す
            if clicks and confirm_clicked_for != clicks and snap["confirm_rel"] and (now - last_click) >= 0.6:
                q.click_rel(snap["confirm_rel"])  # type: ignore[arg-type]
                confirm_clicked_for = clicks
                log("[AutoJoin] 確認ボタンをクリックしました。")
                continue

            if not snap["target_rel"]:
                stable = 0
                continue

            stable += 1
            if stable >= 2 and (now - last_click) >= 6.0:
                if clicks >= max_clicks:
                    break
                q.click_rel(snap["target_rel"])  # type: ignore[arg-type]
                clicks += 1
                last_click = now
                log(f"[AutoJoin] 対象ルームをクリックしました ({clicks}/{max_clicks})。")

        if self.running:
            dump_path = os.path.join(BASE_DIR, "qso_one_ui_dump.txt")
            q.dump_ui(dump_path)
            log(f"[AutoJoin] 入室できませんでした。UI 情報を {dump_path} に出力しました。")

    def terminate_qso_one(self):
        self.qso1.ptt_off()
        target_pids = set()
        if self.qso1.pid:
            target_pids.add(self.qso1.pid)

        self_pid = os.getpid()
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                pname = (proc.info["name"] or "").lower()
                pid = proc.info["pid"]
                if pid == self_pid:
                    continue
                if "qso_one" in pname or "qsoone" in pname or "qso one" in pname:
                    target_pids.add(pid)
            except Exception:
                continue

        for pid in target_pids:
            try:
                psutil.Process(pid).terminate()
            except Exception:
                pass

        time.sleep(0.25)
        for pid in target_pids:
            try:
                p = psutil.Process(pid)
                if p.is_running():
                    p.kill()
            except Exception:
                pass

    # ------------------------------------------------------------------
    #  ワーカースレッド群
    # ------------------------------------------------------------------
    def uia_polling_worker(self):
        ole32.CoInitialize(None)
        try:
            while self.running:
                app_ok = self.qso1.scan_once()
                time.sleep(0.8 if app_ok else 1.5)
        finally:
            ole32.CoUninitialize()

    def serial_input_worker(self):
        """RS-232C 入力ピン (CD / DSR / CTS / RI) の超低遅延監視 (個別極性反転対応)"""
        ole32.CoInitialize(None)
        pin_attrs = {"1": "cd", "6": "dsr", "8": "cts", "9": "ri"}
        last_states: Dict[str, bool] = {}
        qso1_ptt_blocked = False  # 押下時に送信できず Bonk を鳴らした場合 True (解放時の音と ptt_off を抑止)

        try:
            while self.running:
                with self.ser_lock:
                    if self.ser and self.ser.is_open:
                        try:
                            raw_readings = {p: (not getattr(self.ser, attr)) for p, attr in pin_attrs.items()}
                        except Exception:
                            raw_readings = None
                    else:
                        raw_readings = None

                if not raw_readings:
                    self.live_in_states = {"1": None, "6": None, "8": None, "9": None}
                    last_states.clear()
                    self.raw_in_states = {}
                    time.sleep(0.2)
                    continue

                self.raw_in_states = raw_readings
                if self.wizard_mode == "capture":
                    last_states.clear()  # 設定中はボタン操作を実行しない
                    time.sleep(0.014)
                    continue
                pin_map = self.config.get("pin_map", {})
                pin_invert = self.config.get("pin_invert", {})
                allow_fg = bool(self.config.get("ptt_fallback_fg_space", False))

                logical_readings: Dict[str, bool] = {}
                for pin_num, base_val in raw_readings.items():
                    is_inv = bool(pin_invert.get(pin_num, False))
                    logical_readings[pin_num] = (not base_val) if is_inv else base_val

                self.live_in_states = logical_readings

                for pin_num, is_pressed in logical_readings.items():
                    prev_pressed = last_states.get(pin_num)
                    if prev_pressed is not None and is_pressed == prev_pressed:
                        continue

                    action = pin_map.get(pin_num, "NONE")
                    if self.wizard_mode == "live" and action != "PTT_QSO1":
                        action = "NONE"

                    if action == "PTT_QSO1":
                        if prev_pressed is not None:
                            if is_pressed:
                                can_tx, reason = self.qso1.can_ptt()
                                if not can_tx:
                                    # PTT 不可 (未起動 / ルーム未接続) -> Bonk、送信しない
                                    qso1_ptt_blocked = True
                                    self.play_ptt_bonk_sound()
                                    log(f"[!] QSO1 PTT 不可: {reason}")
                                else:
                                    self.play_ptt_up_sound()  # PTT Permit Tone
                                    if self.qso1.ptt_on(allow_fg_fallback=allow_fg):
                                        qso1_ptt_blocked = False
                                    else:
                                        # 判定後にウィンドウを見失った等 -> Bonk
                                        qso1_ptt_blocked = True
                                        self.play_ptt_bonk_sound()
                                        log("[!] QSO1 PTT 不可: 送信ボタン操作に失敗")
                            else:
                                if qso1_ptt_blocked:
                                    # 押下時に Bonk 済み: 解放音は鳴らさない
                                    qso1_ptt_blocked = False
                                else:
                                    self.play_ptt_down_sound()
                                    self.qso1.ptt_off()

                    elif action == "MUTE":
                        threading.Thread(target=self.set_system_mute, args=(is_pressed,), daemon=True).start()

                    elif action == "RECORD_TOGGLE":
                        if prev_pressed is not None and is_pressed:
                            self.qso1.toggle_recording()

                    elif action == "RECORD_SWITCH":
                        self.qso1.set_recording(is_pressed)

                    elif action == "LAUNCH_QSO1":
                        if prev_pressed is not None and is_pressed:
                            threading.Thread(target=self.launch_qso_one, daemon=True).start()
                    elif action == "DISCONNECT":
                        if prev_pressed is not None and is_pressed:
                            self.qso1.disconnect_session()

                    last_states[pin_num] = is_pressed

                time.sleep(0.014)
        finally:
            ole32.CoUninitialize()

    def _get_qso_flags(self) -> Tuple[bool, bool, bool]:
        with self.qso1.lock:
            online = bool(self.qso1.status.get("online", False))
            busy = bool(self.qso1.status.get("is_receiving", False))
        tx = bool(self.qso1.is_tx)
        return online, busy, tx

    @staticmethod
    def _eval_steady_or_blink_led(action: str, now: float, online: bool, busy: bool, tx: bool) -> bool:
        if action == "LED_ONLINE":
            return online
        if action == "LED_BUSY":
            return busy
        if action == "LED_TX":
            return tx
        if action == "LED_ONLINE_BUSY_BLINK":
            if busy:
                return int(now / 0.08) % 2 == 0
            return online
        return False

    def _set_txd_break(self, state: bool):
        with self.ser_lock:
            try:
                if self.ser and self.ser.is_open:
                    self.ser.break_condition = state
            except Exception:
                pass

    def txd_output_worker(self):
        """Pin 3 (TXD) 出力ドライバー: LEDテスト / マイクバースト / ステータス LED (出力反転対応)"""
        break_state: Optional[bool] = None

        while self.running:
            with self.ser_lock:
                ser_ok = bool(self.ser and self.ser.is_open)

            if not ser_ok:
                break_state = None
                self.live_out_states["3"] = None
                time.sleep(0.25)
                continue

            invert = bool(self.config.get("led_invert", {}).get("3", False))

            if self.led_test_override.get("3", False):
                pattern_str = self.config.get("tx_burst_pattern", "0x55 (50%矩形波)")
                self.live_out_states["3"] = True
                if "BREAK" in pattern_str:
                    break_state = not bool(break_state)
                    self._set_txd_break(break_state)
                    time.sleep(0.18)
                else:
                    if break_state is not False:
                        self._set_txd_break(False)
                        break_state = False
                    if "0x55" in pattern_str:
                        p_byte = b"\x55"
                    else:
                        p_byte = b"\xFF" if invert else b"\x00"
                    with self.ser_lock:
                        try:
                            if self.ser and self.ser.is_open and self.ser.out_waiting <= 16:
                                self.ser.write(p_byte * 16)
                        except Exception:
                            pass
                    time.sleep(0.018)
                continue

            action = self.config.get("led_map", {}).get("3", "MIC_BURST")

            if action == "MIC_BURST":
                only_tx = self.config.get("burst_only_during_tx", True)
                idle_break = invert

                if only_tx and not self.qso1.is_tx:
                    if break_state != idle_break:
                        self._set_txd_break(idle_break)
                        break_state = idle_break
                    self.live_out_states["3"] = False
                    time.sleep(0.04)
                    continue

                level = self.vox_monitor.get_level()
                thresh = float(self.config.get("vox_threshold", 12.0))

                if level >= thresh:
                    self.live_out_states["3"] = True
                    pattern_str = self.config.get("tx_burst_pattern", "0x55 (50%矩形波)")
                    norm = min(1.0, max(0.0, (level - thresh) / max(1.0, 100.0 - thresh)))
                    on_ms = random.randint(int(10 + norm * 15), int(25 + norm * 35))
                    off_ms = random.randint(int(12 + (1.0 - norm) * 20), int(30 + (1.0 - norm) * 45))

                    try:
                        if "BREAK" in pattern_str:
                            break_state = not bool(break_state)
                            self._set_txd_break(break_state)
                            time.sleep((on_ms if (break_state != idle_break) else off_ms) / 1000.0)
                        else:
                            if break_state is not False:
                                self._set_txd_break(False)
                                break_state = False

                            if "0x55" in pattern_str:
                                p_byte = b"\x55"
                            else:
                                p_byte = b"\xFF" if invert else b"\x00"

                            with self.ser_lock:
                                if self.ser and self.ser.is_open:
                                    bytes_per_sec = max(1.0, self.ser.baudrate / 10.0)
                                    send_bytes = max(1, int(bytes_per_sec * (on_ms / 1000.0)))
                                    if self.ser.out_waiting <= 16:
                                        self.ser.write(p_byte * send_bytes)
                                    actual_on_sec = send_bytes / bytes_per_sec
                                else:
                                    actual_on_sec = 0.02

                            time.sleep(actual_on_sec)
                            if idle_break:
                                self._set_txd_break(True)
                                break_state = True
                            time.sleep(off_ms / 1000.0)
                    except Exception:
                        time.sleep(0.05)
                else:
                    if break_state != idle_break:
                        self._set_txd_break(idle_break)
                        break_state = idle_break
                    self.live_out_states["3"] = False
                    time.sleep(0.03)
            else:
                online, busy, tx = self._get_qso_flags()
                logical = self._eval_steady_or_blink_led(action, time.monotonic(), online, busy, tx)
                self.live_out_states["3"] = logical
                physical = (not logical) if invert else logical
                if physical != break_state:
                    self._set_txd_break(physical)
                    break_state = physical
                time.sleep(0.05)

    def dtr_rts_output_worker(self):
        """Pin 4 (DTR) / Pin 7 (RTS) 出力ドライバー (非ブロッキング・LEDテスト・出力反転対応)"""
        burst_state = {"4": False, "7": False}
        burst_next = {"4": 0.0, "7": 0.0}
        last_phys: Dict[str, Optional[bool]] = {"4": None, "7": None}

        while self.running:
            with self.ser_lock:
                ser_ok = bool(self.ser and self.ser.is_open)

            if not ser_ok:
                last_phys = {"4": None, "7": None}
                self.live_out_states["4"] = None
                self.live_out_states["7"] = None
                time.sleep(0.25)
                continue

            now = time.monotonic()
            led_map = self.config.get("led_map", {})
            led_invert = self.config.get("led_invert", {})
            online, busy, tx = self._get_qso_flags()
            only_tx = self.config.get("burst_only_during_tx", True)
            level = self.vox_monitor.get_level()
            thresh = float(self.config.get("vox_threshold", 12.0))

            any_fast = False
            logical_out: Dict[str, bool] = {}
            physical_out: Dict[str, bool] = {}

            for pin in ("4", "7"):
                if self.led_test_override.get(pin, False):
                    logical = True
                else:
                    action = led_map.get(pin, "NONE")
                    if action == "MIC_BURST":
                        if only_tx and not tx:
                            burst_state[pin] = False
                            logical = False
                        elif level >= thresh:
                            any_fast = True
                            if now >= burst_next[pin]:
                                burst_state[pin] = not burst_state[pin]
                                norm = min(1.0, max(0.0, (level - thresh) / max(1.0, 100.0 - thresh)))
                                if burst_state[pin]:
                                    dur_ms = random.randint(int(12 + norm * 15), int(28 + norm * 35))
                                else:
                                    dur_ms = random.randint(int(14 + (1.0 - norm) * 20), int(32 + (1.0 - norm) * 45))
                                burst_next[pin] = now + dur_ms / 1000.0
                            logical = burst_state[pin]
                        else:
                            burst_state[pin] = False
                            logical = False
                    else:
                        if action == "LED_ONLINE_BUSY_BLINK" and busy:
                            any_fast = True
                        logical = self._eval_steady_or_blink_led(action, now, online, busy, tx)

                logical_out[pin] = logical
                physical_out[pin] = (not logical) if bool(led_invert.get(pin, False)) else logical

            with self.ser_lock:
                if self.ser and self.ser.is_open:
                    try:
                        if physical_out["4"] != last_phys["4"]:
                            self.ser.dtr = physical_out["4"]
                            last_phys["4"] = physical_out["4"]
                        if physical_out["7"] != last_phys["7"]:
                            self.ser.rts = physical_out["7"]
                            last_phys["7"] = physical_out["7"]
                        self.live_out_states["4"] = logical_out["4"]
                        self.live_out_states["7"] = logical_out["7"]
                    except Exception:
                        last_phys = {"4": None, "7": None}

            time.sleep(0.018 if any_fast else 0.05)

    # ------------------------------------------------------------------
    #  設定 GUI (メインスレッド単一 Tk / ステータス・反転・LEDテスト付き)
    # ------------------------------------------------------------------
    def _build_main_gui(self):
        root = tk.Tk()
        self.root = root
        root.title(f"{APP_NAME} - 設定")
        root.resizable(False, False)
        root.withdraw()

        # --- 更新通知バナー (新しいバージョンがあるときだけ表示) ---
        self.update_banner = tk.Label(
            root,
            text="",
            bg="#fff3cd",
            fg="#7a4d00",
            cursor="hand2",
            font=("Yu Gothic UI", 10, "bold"),
            padx=10,
            pady=6,
        )
        self.update_banner.bind(
            "<Button-1>",
            lambda _e: webbrowser.open(self.update_info[1]) if self.update_info else None,
        )
        # pack は更新が見つかったときに _show_update_banner で行う

        # --- 1. COMポート設定とリセット / PTT / サウンド ---
        frm_com = ttk.LabelFrame(root, text=" シリアルポート (RS-232C) / PTT 動作 & サウンド ")
        self._settings_top_frame = frm_com
        frm_com.pack(fill="x", padx=12, pady=(10, 4))

        row_com = ttk.Frame(frm_com)
        row_com.pack(fill="x", padx=10, pady=5)
        ttk.Label(row_com, text="COMポート:", width=11).pack(side="left")

        def _list_ports():
            return [p.device for p in serial.tools.list_ports.comports()]

        self.combo_com = ttk.Combobox(row_com, values=_list_ports(), width=12)
        self.combo_com.set(self.config.get("com_port", "COM5"))
        self.combo_com.pack(side="left", padx=4)

        self.lbl_com_stat = ttk.Label(row_com, text="", width=10)
        self.lbl_com_stat.pack(side="left", padx=4)

        def _refresh_com_status():
            with self.ser_lock:
                ok = bool(self.ser and self.ser.is_open)
            self.lbl_com_stat.config(
                text="● 接続中" if ok else "● 未接続",
                foreground="#007700" if ok else "#bb0000",
            )

        def _on_refresh_ports():
            self.combo_com["values"] = _list_ports()
            _refresh_com_status()

        def _on_reset_com():
            self.config["com_port"] = self.combo_com.get().strip() or "COM5"
            self.save_config()
            ok = self.connect_serial()
            _refresh_com_status()
            if ok:
                messagebox.showinfo("COMリセット", f"{self.config['com_port']} を再接続しました。", parent=root)
            else:
                messagebox.showwarning("COMリセット", f"{self.config['com_port']} のオープンに失敗しました。", parent=root)

        ttk.Button(row_com, text="再接続/リセット", command=_on_reset_com, width=14).pack(side="right", padx=2)
        ttk.Button(row_com, text="更新", command=_on_refresh_ports, width=6).pack(side="right", padx=2)

        row_snd = ttk.Frame(frm_com)
        row_snd.pack(fill="x", padx=10, pady=(0, 3))
        self.ptt_sound_var = tk.BooleanVar(value=self.config.get("ptt_sound_enabled", True))
        ttk.Checkbutton(
            row_snd,
            text="PTT フィードバック音 (Permit / Roger / Bonk)",
            variable=self.ptt_sound_var,
        ).pack(side="left")
        ttk.Button(row_snd, text="試聴(NG)", width=8, command=lambda: self.play_ptt_bonk_sound(force=True)).pack(side="right", padx=2)
        ttk.Button(row_snd, text="試聴(OFF)", width=8, command=lambda: self.play_ptt_down_sound(force=True)).pack(side="right", padx=2)
        ttk.Button(row_snd, text="試聴(ON)", width=8, command=lambda: self.play_ptt_up_sound(force=True)).pack(side="right", padx=2)

        self.ptt_fg_fallback_var = tk.BooleanVar(value=self.config.get("ptt_fallback_fg_space", False))
        ttk.Checkbutton(
            frm_com,
            text="送信ボタン未検出時のみ前面化してSpaceキー送信 (OFF=完全バックグラウンド)",
            variable=self.ptt_fg_fallback_var,
        ).pack(anchor="w", padx=10, pady=(0, 5))

        # --- 2. 入力ピンアサイン + リアルタイムステータス + 極性反転 ---
        frm_in = ttk.LabelFrame(root, text=" 入力ピンアサイン & 状態確認 (スイッチON/OFF特定・反転) ")
        frm_in.pack(fill="x", padx=12, pady=4)

        in_labels = list(INPUT_ACTIONS.values())
        self.in_label_to_key = {v: k for k, v in INPUT_ACTIONS.items()}
        self.in_combos: Dict[str, ttk.Combobox] = {}
        self.in_stat_labels: Dict[str, tk.Label] = {}
        self.in_invert_vars: Dict[str, tk.BooleanVar] = {}

        in_defs = [
            ("1", "Pin 1 (CD)"),
            ("6", "Pin 6 (DSR)"),
            ("8", "Pin 8 (CTS)"),
            ("9", "Pin 9 (RI)"),
        ]

        def _on_in_invert_toggle(pin_id: str):
            self.config["pin_invert"][pin_id] = self.in_invert_vars[pin_id].get()

        for pid, label_txt in in_defs:
            r = ttk.Frame(frm_in)
            r.pack(fill="x", padx=10, pady=2)
            ttk.Label(r, text=label_txt, width=11).pack(side="left")

            st_lbl = tk.Label(r, text="---", width=7, anchor="w", font=("Segoe UI", 9, "bold"), fg="#777777")
            st_lbl.pack(side="left", padx=(2, 4))
            self.in_stat_labels[pid] = st_lbl

            inv_var = tk.BooleanVar(value=bool(self.config.get("pin_invert", {}).get(pid, False)))
            self.in_invert_vars[pid] = inv_var
            ttk.Checkbutton(
                r,
                text="反転",
                variable=inv_var,
                command=lambda p=pid: _on_in_invert_toggle(p),
            ).pack(side="left", padx=(0, 6))

            cb = ttk.Combobox(r, values=in_labels, state="readonly", width=29)
            cb.set(INPUT_ACTIONS.get(self.config["pin_map"].get(pid, "NONE"), INPUT_ACTIONS["NONE"]))
            cb.pack(side="right")
            self.in_combos[pid] = cb

        # --- 3. 出力ピンアサイン + LED テスト + 極性反転 ---
        frm_out = ttk.LabelFrame(root, text=" 出力ピンアサイン & LED 点灯テスト / 反転 ")
        frm_out.pack(fill="x", padx=12, pady=4)

        out_labels = list(OUTPUT_ACTIONS.values())
        self.out_label_to_key = {v: k for k, v in OUTPUT_ACTIONS.items()}
        self.out_combos: Dict[str, ttk.Combobox] = {}
        self.out_stat_labels: Dict[str, tk.Label] = {}
        self.out_test_btns: Dict[str, ttk.Button] = {}
        self.out_invert_vars: Dict[str, tk.BooleanVar] = {}

        out_defs = [
            ("3", "Pin 3 (TXD)"),
            ("4", "Pin 4 (DTR)"),
            ("7", "Pin 7 (RTS)"),
        ]

        def _toggle_led_test(pin_id: str):
            new_val = not self.led_test_override.get(pin_id, False)
            self.led_test_override[pin_id] = new_val
            self.out_test_btns[pin_id].config(text="停止" if new_val else "テスト")

        def _on_out_invert_toggle(pin_id: str):
            self.config["led_invert"][pin_id] = self.out_invert_vars[pin_id].get()

        for pid, label_txt in out_defs:
            r = ttk.Frame(frm_out)
            r.pack(fill="x", padx=10, pady=2)
            ttk.Label(r, text=label_txt, width=11).pack(side="left")

            st_lbl = tk.Label(r, text="---", width=7, anchor="w", font=("Segoe UI", 9, "bold"), fg="#777777")
            st_lbl.pack(side="left", padx=(2, 4))
            self.out_stat_labels[pid] = st_lbl

            inv_var = tk.BooleanVar(value=bool(self.config.get("led_invert", {}).get(pid, False)))
            self.out_invert_vars[pid] = inv_var
            ttk.Checkbutton(
                r,
                text="反転",
                variable=inv_var,
                command=lambda p=pid: _on_out_invert_toggle(p),
            ).pack(side="left", padx=(0, 6))

            btn_test = ttk.Button(r, text="テスト", width=6, command=lambda p=pid: _toggle_led_test(p))
            btn_test.pack(side="right", padx=(4, 0))
            self.out_test_btns[pid] = btn_test

            cb = ttk.Combobox(r, values=out_labels, state="readonly", width=23)
            cb.set(OUTPUT_ACTIONS.get(self.config["led_map"].get(pid, "NONE"), OUTPUT_ACTIONS["NONE"]))
            cb.pack(side="right")
            self.out_combos[pid] = cb

        # --- 4. マイクバースト点滅設定 ---
        frm_mic = ttk.LabelFrame(root, text=" マイク入力連動設定 (バースト点滅用) ")
        frm_mic.pack(fill="x", padx=12, pady=4)

        devs = AudioVoxMonitor.list_input_devices()
        dev_labels = [f"[{idx}] {name}" for idx, name in devs]

        r_mic = ttk.Frame(frm_mic)
        r_mic.pack(fill="x", padx=10, pady=3)
        ttk.Label(r_mic, text="マイク:", width=10).pack(side="left")
        self.combo_mic = ttk.Combobox(r_mic, values=dev_labels, state="readonly")
        if dev_labels:
            saved_name = self.config.get("mic_device_name", "")
            saved_idx = int(self.config.get("mic_device_idx", 0))
            sel = dev_labels[0]
            for idx, name in devs:
                if (saved_name and name == saved_name) or (not saved_name and idx == saved_idx):
                    sel = f"[{idx}] {name}"
                    break
            self.combo_mic.set(sel)
        self.combo_mic.pack(side="left", fill="x", expand=True)

        def _parse_mic_idx(text: str) -> int:
            m = re.match(r"\[(\d+)\]", text)
            return int(m.group(1)) if m else 0

        def _on_mic_preview(_evt=None):
            if self.combo_mic.get():
                self.vox_monitor.start(_parse_mic_idx(self.combo_mic.get()))

        self.combo_mic.bind("<<ComboboxSelected>>", _on_mic_preview)

        r_lvl = ttk.Frame(frm_mic)
        r_lvl.pack(fill="x", padx=10, pady=2)
        ttk.Label(r_lvl, text="入力音量:", width=10).pack(side="left")
        self.pb_lvl = ttk.Progressbar(r_lvl, maximum=100, length=310)
        self.pb_lvl.pack(side="left", padx=4)
        self.lbl_lvl = ttk.Label(r_lvl, text="0%", width=5)
        self.lbl_lvl.pack(side="left")

        r_th = ttk.Frame(frm_mic)
        r_th.pack(fill="x", padx=10, pady=2)
        ttk.Label(r_th, text="感度閾値:", width=10).pack(side="left")
        self.th_var = tk.DoubleVar(value=float(self.config.get("vox_threshold", 12.0)))
        ttk.Scale(r_th, from_=1, to=60, variable=self.th_var, orient="horizontal", length=310).pack(side="left", padx=4)
        self.lbl_th = ttk.Label(r_th, text=f"{int(self.th_var.get())}%", width=5)
        self.lbl_th.pack(side="left")

        r_pat = ttk.Frame(frm_mic)
        r_pat.pack(fill="x", padx=10, pady=(2, 5))
        ttk.Label(r_pat, text="TXD波形:", width=10).pack(side="left")
        self.combo_pat = ttk.Combobox(
            r_pat,
            values=["0x55 (50%矩形波)", "0x00 (高輝度Low)", "BREAK (トグル)"],
            state="readonly",
            width=18,
        )
        self.combo_pat.set(self.config.get("tx_burst_pattern", "0x55 (50%矩形波)"))
        self.combo_pat.pack(side="left", padx=4)

        self.only_tx_var = tk.BooleanVar(value=self.config.get("burst_only_during_tx", True))
        ttk.Checkbutton(r_pat, text="PTT送信中のみ点滅", variable=self.only_tx_var).pack(side="left", padx=6)

        # --- 4.5 QSO One 自動入室 ---
        frm_join = ttk.LabelFrame(root, text=" QSO One 自動入室 (起動時 1 回) ")
        frm_join.pack(fill="x", padx=12, pady=4)

        r_join = ttk.Frame(frm_join)
        r_join.pack(fill="x", padx=10, pady=5)
        self.autojoin_var = tk.BooleanVar(value=bool(self.config.get("autojoin_enabled", True)))
        ttk.Checkbutton(
            r_join,
            text="切断状態なら Japan ルームへ自動入室 (接続済みなら維持)",
            variable=self.autojoin_var,
        ).pack(side="left")

        def _on_dump_ui():
            path = os.path.join(BASE_DIR, "qso_one_ui_dump.txt")
            if self.qso1.dump_ui(path):
                messagebox.showinfo("UI ダンプ", f"QSO One の UI 要素を出力しました。\n{path}", parent=root)
            else:
                messagebox.showwarning("UI ダンプ", "出力に失敗しました。", parent=root)

        ttk.Button(r_join, text="UIダンプ出力", command=_on_dump_ui, width=12).pack(side="right", padx=2)

        # --- 5. Windows スタートアップ管理 ---
        frm_st = ttk.LabelFrame(root, text=" Windows スタートアップ ")
        frm_st.pack(fill="x", padx=12, pady=4)

        r_st = ttk.Frame(frm_st)
        r_st.pack(fill="x", padx=10, pady=5)
        self.lbl_st = ttk.Label(r_st, text="", width=22)
        self.lbl_st.pack(side="left")

        def _refresh_startup_label():
            reg_ok = self.is_startup_registered()
            self.lbl_st.config(
                text="状態: 登録済み" if reg_ok else "状態: 未登録",
                foreground="#007700" if reg_ok else "#666666",
            )

        def _reg_startup():
            self.set_startup_registration(True)
            _refresh_startup_label()

        def _unreg_startup():
            self.set_startup_registration(False)
            _refresh_startup_label()

        ttk.Button(r_st, text="スタートアップ解除", command=_unreg_startup, width=16).pack(side="right", padx=2)
        ttk.Button(r_st, text="スタートアップ登録", command=_reg_startup, width=16).pack(side="right", padx=2)
        _refresh_startup_label()

        # --- フッター (保存・初期化 ＆ 右下 JL1LBi クレジット) ---
        frm_foot = ttk.Frame(root)
        frm_foot.pack(fill="x", padx=12, pady=(8, 10))

        def _clear_led_tests():
            for pid in ("3", "4", "7"):
                self.led_test_override[pid] = False
                self.out_test_btns[pid].config(text="テスト")

        def _on_reset_defaults():
            if not messagebox.askyesno("設定リセット", "ピンアサイン等の設定を初期値に戻しますか？", parent=root):
                return
            self.combo_com.set(DEFAULT_CONFIG["com_port"])
            for pid, cb in self.in_combos.items():
                cb.set(INPUT_ACTIONS[DEFAULT_CONFIG["pin_map"][pid]])
                inv = DEFAULT_CONFIG["pin_invert"][pid]
                self.in_invert_vars[pid].set(inv)
                self.config["pin_invert"][pid] = inv
            for pid, cb in self.out_combos.items():
                cb.set(OUTPUT_ACTIONS[DEFAULT_CONFIG["led_map"][pid]])
                inv = DEFAULT_CONFIG["led_invert"][pid]
                self.out_invert_vars[pid].set(inv)
                self.config["led_invert"][pid] = inv
            self.ptt_sound_var.set(DEFAULT_CONFIG["ptt_sound_enabled"])
            self.ptt_fg_fallback_var.set(DEFAULT_CONFIG["ptt_fallback_fg_space"])
            self.autojoin_var.set(DEFAULT_CONFIG["autojoin_enabled"])
            self.th_var.set(DEFAULT_CONFIG["vox_threshold"])
            self.combo_pat.set(DEFAULT_CONFIG["tx_burst_pattern"])
            self.only_tx_var.set(DEFAULT_CONFIG["burst_only_during_tx"])

        def _on_save():
            _clear_led_tests()
            old_port = self.config.get("com_port")
            self.config["com_port"] = self.combo_com.get().strip() or "COM5"
            for pid, cb in self.in_combos.items():
                self.config["pin_map"][pid] = self.in_label_to_key.get(cb.get(), "NONE")
                self.config["pin_invert"][pid] = self.in_invert_vars[pid].get()
            for pid, cb in self.out_combos.items():
                self.config["led_map"][pid] = self.out_label_to_key.get(cb.get(), "NONE")
                self.config["led_invert"][pid] = self.out_invert_vars[pid].get()

            self.config["ptt_sound_enabled"] = self.ptt_sound_var.get()
            self.config["ptt_fallback_fg_space"] = self.ptt_fg_fallback_var.get()
            self.config["autojoin_enabled"] = self.autojoin_var.get()
            self.config["vox_threshold"] = round(float(self.th_var.get()), 1)
            self.config["tx_burst_pattern"] = self.combo_pat.get()
            self.config["burst_only_during_tx"] = self.only_tx_var.get()

            m = re.match(r"\[(\d+)\]\s*(.*)", self.combo_mic.get())
            if m:
                self.config["mic_device_idx"] = int(m.group(1))
                self.config["mic_device_name"] = m.group(2)

            self.save_config()
            self._config_snapshot = None
            if old_port != self.config["com_port"] or not self.ser or not self.ser.is_open:
                self.connect_serial()

            self.settings_visible = False
            root.withdraw()
            self.start_audio_vox()

        def _on_close():
            _clear_led_tests()
            if self._config_snapshot is not None:
                self.config = self._config_snapshot
                self._config_snapshot = None
            self.settings_visible = False
            root.withdraw()
            self.start_audio_vox()

        def _on_launch_setup():
            if not messagebox.askyesno(
                "初期セットアップ",
                "Super Kurchunkデバイスの初期セットアップを開始しますか？\n"
                "保存していない設定変更は破棄されます。\n"
                "セットアップの完了後、または中止後は設定画面に戻ります。",
                parent=root,
            ):
                return
            _clear_led_tests()
            self._show_wizard(from_settings=True)

        def _on_check_update():
            if self._manual_update_checking:
                return
            self._manual_update_checking = True
            if self.btn_update_check is not None:
                self.btn_update_check.config(text="確認中…", state="disabled")

            def worker():
                self._manual_update_result = fetch_latest_release()
                self.gui_queue.put("MANUAL_UPDATE_RESULT")

            threading.Thread(target=worker, daemon=True).start()

        ttk.Button(frm_foot, text="初期値に戻す", command=_on_reset_defaults, width=12).pack(side="left")
        ttk.Button(frm_foot, text="保存して適用", command=_on_save, width=14).pack(side="left", padx=6)
        ttk.Button(frm_foot, text="初期セットアップ", command=_on_launch_setup, width=16).pack(side="left", padx=6)
        self.btn_update_check = ttk.Button(
            frm_foot, text="更新確認", command=_on_check_update, width=12
        )
        self.btn_update_check.pack(side="left", padx=6)

        lbl_credit = tk.Label(
            frm_foot,
            text=f"v{APP_VERSION}  JL1LBi",
            fg="#0066cc",
            cursor="hand2",
            font=("Segoe UI", 9, "underline"),
        )
        lbl_credit.pack(side="right", anchor="se", pady=(6, 0))
        lbl_credit.bind("<Button-1>", lambda _e: webbrowser.open(CREDIT_URL))

        self._refresh_com_status_fn = _refresh_com_status
        self._refresh_startup_fn = _refresh_startup_label

        root.protocol("WM_DELETE_WINDOW", _on_close)

        root.after(60, self._process_gui_queue)
        root.after(80, self._update_live_ui)

    def _sync_widgets_from_config(self):
        self.combo_com.set(self.config.get("com_port", "COM5"))
        for pid, cb in self.in_combos.items():
            cb.set(INPUT_ACTIONS.get(self.config["pin_map"].get(pid, "NONE"), INPUT_ACTIONS["NONE"]))
            self.in_invert_vars[pid].set(bool(self.config.get("pin_invert", {}).get(pid, False)))
        for pid, cb in self.out_combos.items():
            cb.set(OUTPUT_ACTIONS.get(self.config["led_map"].get(pid, "NONE"), OUTPUT_ACTIONS["NONE"]))
            self.out_invert_vars[pid].set(bool(self.config.get("led_invert", {}).get(pid, False)))
        self.ptt_sound_var.set(bool(self.config.get("ptt_sound_enabled", True)))
        self.ptt_fg_fallback_var.set(bool(self.config.get("ptt_fallback_fg_space", False)))
        self.autojoin_var.set(bool(self.config.get("autojoin_enabled", True)))
        self.th_var.set(float(self.config.get("vox_threshold", 12.0)))
        self.combo_pat.set(self.config.get("tx_burst_pattern", "0x55 (50%矩形波)"))
        self.only_tx_var.set(bool(self.config.get("burst_only_during_tx", True)))

    def _show_settings_window(self):
        if not self.root:
            return
        self._config_snapshot = json.loads(json.dumps(self.config))
        self._sync_widgets_from_config()

        self.settings_visible = True
        self._show_update_banner()
        self._refresh_com_status_fn()
        self._refresh_startup_fn()
        self.combo_com["values"] = [p.device for p in serial.tools.list_ports.comports()]
        self.start_audio_vox(force_preview=True)

        self.root.deiconify()
        self.root.state("normal")
        self.root.lift()
        self.root.attributes("-topmost", True)
        self.root.after(100, lambda: self.root.attributes("-topmost", False))
        self.root.focus_force()

    def _show_wizard(self, from_settings: bool = False):
        if self.wizard is not None:
            self.wizard.win.lift()
            self.wizard.win.focus_force()
            return
        # 設定画面から起動した場合は、ウィザード中だけ設定画面を隠し、
        # 完了・中止のどちらでも最新の config を反映して設定画面へ戻す。
        # トレイから設定画面表示中に起動した場合も同じ扱いにする。
        self._return_to_settings_after_wizard = bool(from_settings or self.settings_visible)
        if self.settings_visible:
            # 未保存のウィジェット変更は持ち越さない。古い snapshot を
            # ウィザード終了後に復元して結果を消さないよう、ここで破棄する。
            self._config_snapshot = None
            self.settings_visible = False
            if self.root:
                self.root.withdraw()
        self.wizard = SetupWizard(self)

    def _show_update_banner(self):
        if not self.update_info or self.update_banner is None:
            return
        tag, _url = self.update_info
        self.update_banner.config(
            text=f"新しいバージョン {tag} があります（現在 v{APP_VERSION}）― クリックでGitHubを開く"
        )
        if not self.update_banner.winfo_ismapped():
            self.update_banner.pack(fill="x", padx=12, pady=(10, 0), before=self._settings_top_frame)

    def _notify_update(self):
        """タスクトレイ通知は同じタグにつき1回だけ。設定画面には帯を残す。"""
        if not self.update_info:
            return
        tag, _url = self.update_info
        self._show_update_banner()
        if self._notified_update_tag == tag:
            return
        self._notified_update_tag = tag
        if self.tray_icon is not None:
            try:
                self.tray_icon.notify(
                    f"新しいバージョン {tag} があります（現在 v{APP_VERSION}）。設定画面の帯をクリックするとGitHubを開きます。",
                    APP_NAME,
                )
            except Exception as e:
                log(f"[Update] トレイ通知に失敗しました: {e}")

    def update_check_worker(self):
        """起動直後と24時間ごとに GitHub Releases を確認する。"""
        while self.running and GITHUB_REPO:
            found = fetch_update()
            if found:
                self.update_info = found
                self.gui_queue.put("UPDATE_AVAILABLE")
            # 終了時に長く待たないよう、細かく刻んで待つ
            for _ in range(UPDATE_INTERVAL):
                if not self.running:
                    return
                time.sleep(1)

    def _on_manual_update_result(self):
        self._manual_update_checking = False
        if self.btn_update_check is not None:
            self.btn_update_check.config(text="更新確認", state="normal")
        latest = self._manual_update_result
        self._manual_update_result = None
        if latest is None:
            messagebox.showwarning(
                APP_NAME,
                "更新を確認できませんでした。\nインターネット接続を確認して、もう一度お試しください。",
                parent=self.root,
            )
            return
        tag, url = latest
        if parse_version(tag) > parse_version(APP_VERSION):
            self.update_info = latest
            self._notify_update()
            if messagebox.askyesno(
                APP_NAME,
                f"新しいバージョン {tag} があります（現在 v{APP_VERSION}）。\n配布ページを開きますか？",
                parent=self.root,
            ):
                webbrowser.open(url)
        else:
            messagebox.showinfo(
                APP_NAME,
                f"最新版です。\n現在のバージョン: v{APP_VERSION}",
                parent=self.root,
            )

    def _process_gui_queue(self):
        if not self.root:
            return
        try:
            while True:
                cmd = self.gui_queue.get_nowait()
                if cmd == "SHOW_SETTINGS":
                    if self.wizard is None:
                        self._show_settings_window()
                elif cmd == "SHOW_WIZARD":
                    self._show_wizard()
                elif cmd == "UPDATE_AVAILABLE":
                    self._notify_update()
                elif cmd == "MANUAL_UPDATE_RESULT":
                    self._on_manual_update_result()
                elif cmd == "QUIT":
                    self.shutdown()
                    self.root.quit()
                    self.root.destroy()
                    return
        except queue.Empty:
            pass

        if self.running:
            self.root.after(60, self._process_gui_queue)

    def _update_live_ui(self):
        if not self.root or not self.running:
            return

        if self.settings_visible:
            in_snapshot = dict(self.live_in_states)
            for pid, lbl in self.in_stat_labels.items():
                val = in_snapshot.get(pid)
                if val is None:
                    lbl.config(text="---", fg="#888888")
                elif val:
                    lbl.config(text="● ON", fg="#009900")
                else:
                    lbl.config(text="○ OFF", fg="#777777")

            out_snapshot = dict(self.live_out_states)
            for pid, lbl in self.out_stat_labels.items():
                if self.led_test_override.get(pid, False):
                    lbl.config(text="● TEST", fg="#cc6600")
                else:
                    val = out_snapshot.get(pid)
                    if val is None:
                        lbl.config(text="---", fg="#888888")
                    elif val:
                        lbl.config(text="● 点灯", fg="#0077cc")
                    else:
                        lbl.config(text="○ 消灯", fg="#777777")

            lvl = self.vox_monitor.get_level()
            self.pb_lvl["value"] = lvl
            self.lbl_lvl.config(text=f"{int(lvl)}%")
            self.lbl_th.config(text=f"{int(self.th_var.get())}%")
            self._refresh_com_status_fn()

        self.root.after(80, self._update_live_ui)

    # ------------------------------------------------------------------
    #  タスクトレイ常駐 & 終了処理
    # ------------------------------------------------------------------
    @staticmethod
    def _create_tray_image() -> Image.Image:
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.ellipse((4, 4, 60, 60), fill=(16, 110, 190), outline=(255, 255, 255), width=3)
        font = None
        for fname in ("arialbd.ttf", "segoeuib.ttf", "arial.ttf"):
            try:
                font = ImageFont.truetype(fname, 28)
                break
            except Exception:
                continue
        if font is not None:
            draw.text((32, 33), "SK", fill=(255, 255, 255), font=font, anchor="mm")
        else:
            draw.text((19, 24), "SK", fill=(255, 255, 255))
        return img

    def _tray_status_text(self, _item) -> str:
        with self.qso1.lock:
            tg = self.qso1.status.get("tg", "---")
            call = self.qso1.status.get("callsign", "Offline")
        return f"QSO One: {tg} ({call})"

    def _on_tray_open_settings(self, _icon=None, _item=None):
        self.gui_queue.put("SHOW_SETTINGS")

    def _on_tray_reset_com(self, _icon=None, _item=None):
        self.connect_serial()

    def _on_tray_exit(self, icon=None, _item=None):
        self.running = False
        if icon:
            icon.stop()
        self.gui_queue.put("QUIT")

    def shutdown(self):
        log(f"[*] {APP_NAME} を終了しています...")
        self.running = False
        self.vox_monitor.stop()
        self.sound_player.stop()
        self.set_system_mute(False)
        self.terminate_qso_one()
        self.close_serial()
        if self.tray_icon:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
        log("[+] 終了完了。73!")

    def _start_tray(self):
        menu = pystray.Menu(
            pystray.MenuItem(self._tray_status_text, None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("設定を開く (Settings)", self._on_tray_open_settings, default=True),
            pystray.MenuItem("COMポート再接続 (Reset COM)", self._on_tray_reset_com),
            pystray.MenuItem("セットアップウィザード", lambda _i, _m: self.gui_queue.put("SHOW_WIZARD")),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("終了 (QSO Oneも終了)", self._on_tray_exit),
        )
        self.tray_icon = pystray.Icon("SuperKurchunk", self._create_tray_image(), APP_NAME, menu)
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

    def run(self):
        log(f"[*] {APP_NAME} を起動しています...")

        # 最優先: 起動直後からタスクトレイに格納する (ウィンドウは一切表示しない)。
        # COM 接続やマイク初期化など時間のかかる処理より前にアイコンを出す。
        self._start_tray()
        self._build_main_gui()  # 内部で root.withdraw() 済み (設定画面はトレイから開くまで非表示)

        self.connect_serial()
        self.start_audio_vox()

        if self.config.get("setup_completed", False):
            threading.Thread(target=self.qso_startup_sequence, daemon=True).start()
        else:
            self.gui_queue.put("SHOW_WIZARD")  # 初回は自動入室せずウィザードを表示
        threading.Thread(target=self.update_check_worker, daemon=True).start()
        threading.Thread(target=self.uia_polling_worker, daemon=True).start()
        threading.Thread(target=self.serial_input_worker, daemon=True).start()
        threading.Thread(target=self.txd_output_worker, daemon=True).start()
        threading.Thread(target=self.dtr_rts_output_worker, daemon=True).start()

        try:
            self.root.mainloop()
        except KeyboardInterrupt:
            self.shutdown()


# ---------------- 初回セットアップウィザード ----------------
class SetupWizard:
    CHOICES = (("録音 開始/停止", "RECORD_TOGGLE"), ("セッション切断", "DISCONNECT"), ("QSO One 起動", "LAUNCH_QSO1"))

    def __init__(self, app):
        self.app = app
        self.snapshot = json.loads(json.dumps(app.config))
        self.poll = None
        self.pins = {}  # pin -> (action, invert)
        self.ports0, self.mics0 = set(), set()
        self.port, self.mic = "", ""
        app.wizard_mode = "capture"
        self.win = w = tk.Toplevel(app.root)
        w.title(f"{APP_NAME} - セットアップ")
        w.geometry(f"520x330+20+{max(0, w.winfo_screenheight() - 420)}")
        w.attributes("-topmost", True)
        w.protocol("WM_DELETE_WINDOW", self.cancel)
        self.msg = tk.Label(w, font=("Yu Gothic UI", 12), wraplength=480, justify="left")
        self.msg.pack(anchor="w", padx=18, pady=(18, 8))
        self.sub = tk.Label(w, font=("Yu Gothic UI", 10), fg="#0066cc", wraplength=480, justify="left")
        self.sub.pack(anchor="w", padx=18)
        self.extra = ttk.Frame(w)
        self.extra.pack(anchor="w", padx=18, pady=6)
        self.bar = ttk.Frame(w)
        self.bar.pack(side="bottom", fill="x", padx=14, pady=12)
        self.step_welcome()
        self._tick()

    def alive(self):
        return bool(self.win.winfo_exists())

    def _tick(self):
        if not self.alive():
            return
        if self.poll:
            try:
                self.poll()
            except Exception as e:
                log(f"[Wizard] {e}")
        self.win.after(50, self._tick)

    def page(self, text, buttons=(), poll=None, sub=""):
        self.poll = poll
        self.msg.config(text=text)
        self.sub.config(text=sub)
        for child in list(self.extra.winfo_children()) + list(self.bar.winfo_children()):
            child.destroy()
        for label, cmd in reversed(list(buttons)):
            ttk.Button(self.bar, text=label, command=cmd).pack(side="right", padx=4)
        ttk.Button(self.bar, text="中止", command=self.cancel).pack(side="left")

    def cancel(self):
        if self.snapshot.get("setup_completed", False):
            note = "現在の設定は変更されません。"
        else:
            note = "次回起動時にもう一度表示されます。"
        if not messagebox.askyesno(APP_NAME, f"セットアップを中止しますか？\n{note}", parent=self.win):
            return
        self.app.config = self.snapshot
        self._close()
        self.app.connect_serial()

    def _close(self):
        self.app.led_test_override.update({"3": False, "4": False, "7": False})
        self.app.set_system_mute(False)
        self.app.wizard_mode = None
        self.app.wizard = None
        return_to_settings = self.app._return_to_settings_after_wizard
        self.app._return_to_settings_after_wizard = False
        self.win.destroy()
        if return_to_settings:
            # _show_settings_window が現在の config から snapshot を取り直し、
            # ウィジェットも同期するので、ウィザード結果が古い表示で上書きされない。
            self.app._show_settings_window()
        else:
            self.app.start_audio_vox()

    @staticmethod
    def _ports():
        return {p.device for p in serial.tools.list_ports.comports()}

    @staticmethod
    def _mics():
        return {name for _, name in AudioVoxMonitor.list_input_devices()}

    # ① ②
    def step_welcome(self):
        self.page("Super Kurchunkへようこそ。\nもし、PCにSuper Kurchunkデバイスを接続している場合は取り外してください。",
                  [("取り外しました / 接続していません", self.step_detect)])

    def step_detect(self):
        self.app.close_serial()
        self.ports0, self.mics0 = self._ports(), self._mics()
        state = {"next": 0.0, "since": time.time(), "found": 0.0}

        def poll():
            now = time.time()
            if now < state["next"]:
                return
            state["next"] = now + 0.7
            ports = sorted(self._ports() - self.ports0)
            mics = sorted(self._mics() - self.mics0)
            if ports:
                state["found"] = state["found"] or now
                # サウンドカードの認識はCOMより遅れることがあるので最大6秒待つ
                if mics or now - state["found"] > 6:
                    self.port, self.mic = ports[0], mics[0] if mics else ""
                    if len(ports) == 1 and len(mics) == 1:
                        self.step_detected()
                    else:
                        self.step_manual()
            elif now - state["since"] > 20:
                self.sub.config(text="検出できません。ケーブルとドライバを確認してください。手動でも選べます。")

        self.page("Super Kurchunkデバイスを接続してください。\nCOMポートとサウンドカードを自動検出します。",
                  [("戻る", self.step_welcome), ("手動で選ぶ", self.step_manual)], poll, "検出中…")

    def step_manual(self):
        self.page("COMポートとサウンドカードを確認して選んでください。",
                  [("再検出", self.step_welcome), ("決定", lambda: decide())])
        ports, mics = sorted(self._ports()), sorted(self._mics())
        cp = ttk.Combobox(self.extra, values=ports, state="readonly", width=44)
        cm = ttk.Combobox(self.extra, values=mics, state="readonly", width=44)
        for cb, values, cur in ((cp, ports, self.port), (cm, mics, self.mic)):
            cb.pack(anchor="w", pady=3)
            if values:
                cb.set(cur if cur in values else values[0])

        def decide():
            if cp.get() and cm.get():
                self.port, self.mic = cp.get(), cm.get()
                self.step_detected()

    # ③
    def step_detected(self):
        self.app.config["com_port"] = self.port
        self.app.config["mic_device_name"] = self.mic
        for idx, name in AudioVoxMonitor.list_input_devices():
            if name == self.mic:
                self.app.config["mic_device_idx"] = idx
        if not self.app.connect_serial():
            self.page(f"{self.port} を開けませんでした。他のソフトが使用していないか確認してください。",
                      [("やり直す", self.step_welcome)])
            return
        self.page(f"COMポート： {self.port}\nサウンドカード： {self.mic}\n\n念のため、この2つをお控えください。",
                  [("控えました", self.step_led)])

    # ④
    def step_led(self):
        state = {"next": 0.0, "on": False}

        def poll():
            if time.time() >= state["next"]:
                state["next"] = time.time() + 0.5
                state["on"] = not state["on"]
                self.app.led_test_override.update(dict.fromkeys(("3", "4", "7"), state["on"]))

        def done(ok):
            self.app.led_test_override.update({"3": False, "4": False, "7": False})
            if ok:
                self.step_mute()
            else:
                self.page("COMポートが違うか、接触不良の可能性があります。",
                          [("もう一度点滅", self.step_led), ("最初から", self.step_welcome)])

        self.page("LEDインジケーターを点滅させています。\n点滅していますか？",
                  [("いいえ", lambda: done(False)), ("はい", lambda: done(True))], poll)

    # ⑤～⑧ 共通: 押して(切替えて)、戻すまでを検出
    def capture(self, text, on_done, on_press=None, on_release=None):
        st = {"base": None, "pin": None, "count": 0}

        def poll():
            raw = dict(self.app.raw_in_states)
            if not raw:
                self.sub.config(text="デバイスの信号を読めません。接続を確認してください。")
                return
            if st["base"] is None:
                st["base"] = raw
                self.sub.config(text="入力待ち…")
                return
            if st["pin"] is None:
                changed = [p for p in raw if raw[p] != st["base"][p] and p not in self.pins]
                st["count"] = st["count"] + 1 if len(changed) == 1 else 0
                if st["count"] >= 2:
                    st["pin"] = changed[0]
                    self.sub.config(text="検出しました。ボタンを元に戻して(離して)ください。")
                    if on_press:
                        on_press()
            elif raw[st["pin"]] == st["base"][st["pin"]]:
                self.poll = None
                if on_release:
                    on_release()
                on_done(st["pin"], bool(st["base"][st["pin"]]))

        self.page(text, [("最初から", self.step_welcome)], poll)

    def step_mute(self):
        self.pins = {}

        def done(pin, inv):
            self.pins[pin] = ("MUTE", inv)
            self.step_ptt()

        self.capture("3つのボタンのうち、左側のボタンはWindows全体のミュートです。\n一度ミュートにして、解除してください。",
                     done, lambda: self.app.set_system_mute(True), lambda: self.app.set_system_mute(False))

    def step_ptt(self):
        def done(pin, inv):
            self.pins[pin] = ("PTT_QSO1", inv)
            self.step_assign("左から2つ目", self.step_right)

        self.capture("PTTハンドマイクのPTTボタンを押して、離してください。", done)

    def step_right(self):
        self.step_assign("一番右", self.step_launch)

    def step_assign(self, which, next_step):
        def done(pin, inv):
            used = {a for a, _ in self.pins.values()}

            def choose(action):
                self.pins[pin] = (action, inv)
                next_step()

            self.page(f"{which}のボタンを検出しました。\nどの機能に割り当てますか？",
                      [(label, lambda a=action: choose(a)) for label, action in self.CHOICES if action not in used])

        self.capture(f"{which}のボタンを押して、離してください。", done)

    def apply_pins(self):
        cfg = self.app.config
        for pin in ("1", "6", "8", "9"):
            action, inv = self.pins.get(pin, ("NONE", False))
            cfg["pin_map"][pin] = action
            cfg["pin_invert"][pin] = inv

    # ⑨
    def step_launch(self):
        self.apply_pins()
        state = {"since": time.time()}

        def launch():
            state["since"] = time.time()
            threading.Thread(target=self.app.launch_qso_one, daemon=True).start()

        def poll():
            q = self.app.qso1
            if q.main_hwnd and win32gui.IsWindow(q.main_hwnd):
                win32gui.ShowWindow(q.main_hwnd, win32con.SW_MAXIMIZE)
                force_foreground_window(q.main_hwnd)
                self.win.lift()
                self.step_echo_room()
            elif time.time() - state["since"] > 20:
                self.sub.config(text="起動を確認できません。QSO Oneを手動で起動してください。自動で先へ進みます。")

        self.page("QSO Oneを起動します。", [("再試行", launch)], poll, "起動を待っています…")
        launch()

    # ⑩
    def step_echo_room(self):
        def poll():
            q = self.app.qso1
            with q.lock:
                connected = q.status.get("disconnect_visible", False)
                items = list(q._last_items)
            # 50000=Button は「最近の接続」の履歴を含むので除外する
            echo = any(c != 50000 and re.search(r"\bEcho\b", n, re.I) for c, n, _, _ in items)
            if connected and echo:
                self.step_devices()
            elif connected:
                self.sub.config(text="入室は検出しましたがEchoか判別できません。Echoルームなら下のボタンを押してください。")

        def manual():
            if self.app.qso1.status.get("disconnect_visible"):
                self.step_devices()
            else:
                self.sub.config(text="まだ入室を確認できません。")

        self.page("QSO OneのBeaconで「Echo」ルームに入室してください。",
                  [("Echoに入室しました", manual)], poll, "入室を待っています…")

    # ⑪
    def step_devices(self):
        self.page("Echoルームへの入室を確認しました。\nQSO One画面上部の入出力デバイスを確認してください。\n\n"
                  f"マイク入力は「{self.mic}」になっていますか？\n出力は聞きたいスピーカーになっていますか？",
                  [("いいえ", lambda: self.sub.config(text="QSO Oneの「入力デバイス」「出力デバイス」で選び直してから「はい」を押してください。")),
                   ("はい", self.step_kerchunk)])

    # ⑫ ⑬ (ここからPTTを実際に動かす)
    def step_kerchunk(self):
        self.app.wizard_mode = "live"
        self.page("PTTハンドマイクでカーチャンクしてください。\nQSO Oneの画面上のPTTボタンは反応しましたか？",
                  [("いいえ", lambda: self.sub.config(text="ルーム入室とPTTボタンの表示を確認して、もう一度押してください。直らない場合は中止し、設定画面の「PTT動作」を確認してください。")),
                   ("はい", self.step_speak)])

    def step_speak(self):
        self.page("PTTを押しながらマイクに向かって話し、離してください。\n正しくエコーされましたか？",
                  [("いいえ", lambda: self.sub.config(text="QSO Oneの入出力デバイス、Windowsのマイク権限と音量、ミュートを確認して、もう一度話してください。")),
                   ("はい", self.step_bonk)])

    # ※ 失敗音を覚えてもらう
    def step_bonk(self):
        ptt = next(p for p, (a, _) in self.pins.items() if a == "PTT_QSO1")
        st = {"heard": False}

        def poll():
            if st["heard"] or self.app.qso1.status.get("online"):
                return
            if self.app.live_in_states.get(ptt):
                st["heard"] = True
                if not self.app.config.get("ptt_sound_enabled", True):
                    self.app.play_ptt_bonk_sound(force=True)
                self.page("この音(ボンク音)が鳴ったときは、QSO OneにPTTが送れていません。\n"
                          "QSO Oneが起動しているか、ルームに入室しているかを確認してください。",
                          [("分かりました", self.step_finish)])

        self.page("最後にもう一つ。Echoルームから退室してから、PTTボタンを押してください。", [], poll)

    # ⑭
    def step_finish(self):
        def finish():
            self.app.config["setup_completed"] = True
            self.app.save_config()
            self._close()

        self.page("おめでとうございます。お疲れ様でした。\nセットアップは成功しました。", [("完了", finish)])


def acquire_single_instance_mutex():
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        user32.MessageBoxW(
            None,
            f"{APP_NAME} は既に起動しています。\nタスクトレイのアイコンをご確認ください。",
            APP_NAME,
            0x40,
        )
        return None
    return handle


if __name__ == "__main__":
    _trim_log_file()
    _install_exception_logging()
    mutex_handle = acquire_single_instance_mutex()
    if mutex_handle is not None:
        try:
            app = SuperKurchunkApp()
            app.run()
        finally:
            kernel32.CloseHandle(mutex_handle)
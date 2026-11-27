#!/usr/bin/env python3
"""
Единый CLI-инструмент управления аппаратным KVM-контуром Masha-Operator:
- Глаза (Video RX): захват кадров через V4L2/ffmpeg с автоопределением внешнего устройства
- Руки (HID TX): эмуляция клавиатуры (нажатия, хоткеи, текст ASCII) и мыши через HAKRCF405V2 (STM32F405) / CH9329
"""

import argparse
import glob
import os
import subprocess
import sys
import time

try:
    import serial
except ImportError:
    serial = None

# Базовые коды клавиш USB HID Keyboard (Page 0x07)
KEYS = {
    **{c: 0x04 + i for i, c in enumerate("abcdefghijklmnopqrstuvwxyz")},
    "1": 0x1E, "2": 0x1F, "3": 0x20, "4": 0x21, "5": 0x22,
    "6": 0x23, "7": 0x24, "8": 0x25, "9": 0x26, "0": 0x27,
    "enter": 0x28, "esc": 0x29, "backspace": 0x2A, "tab": 0x2B, "space": 0x2C,
    "minus": 0x2D, "equal": 0x2E, "leftbracket": 0x2F, "rightbracket": 0x30,
    "backslash": 0x31, "semicolon": 0x33, "apostrophe": 0x34, "grave": 0x35,
    "comma": 0x36, "dot": 0x37, "slash": 0x38,
}

# Отображение печатных символов ASCII на базовую клавишу и необходимость Shift
ASCII_MAP = {}
for ch in "abcdefghijklmnopqrstuvwxyz":
    ASCII_MAP[ch] = (ch, False)
    ASCII_MAP[ch.upper()] = (ch, True)

# Цифры и их Shift-символы на US клавиатуре
NUM_SHIFTS = {
    "1": "!", "2": "@", "3": "#", "4": "$", "5": "%",
    "6": "^", "7": "&", "8": "*", "9": "(", "0": ")"
}
for n, sym in NUM_SHIFTS.items():
    ASCII_MAP[n] = (n, False)
    ASCII_MAP[sym] = (n, True)

PUNCT_MAP = {
    " ": ("space", False),
    "\n": ("enter", False),
    "\t": ("tab", False),
    "-": ("minus", False), "_": ("minus", True),
    "=": ("equal", False), "+": ("equal", True),
    "[": ("leftbracket", False), "{": ("leftbracket", True),
    "]": ("rightbracket", False), "}": ("rightbracket", True),
    "\\": ("backslash", False), "|": ("backslash", True),
    ";": ("semicolon", False), ":": ("semicolon", True),
    "'": ("apostrophe", False), '"': ("apostrophe", True),
    "`": ("grave", False), "~": ("grave", True),
    ",": ("comma", False), "<": ("comma", True),
    ".": ("dot", False), ">": ("dot", True),
    "/": ("slash", False), "?": ("slash", True),
}
ASCII_MAP.update(PUNCT_MAP)

MODIFIERS = {"ctrl": 0x01, "shift": 0x02, "alt": 0x04}
MOUSE_BUTTONS = {"none": 0, "left": 1, "right": 2, "middle": 4}

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
LOG_DIR = os.path.join(PROJECT_DIR, "logs", "operator")
DEFAULT_SCREEN_PATH = os.path.join(LOG_DIR, "screen_latest.png")


def find_serial_device():
    """Находит порт USB-UART FTDI или адаптера моста."""
    by_id = glob.glob("/dev/serial/by-id/*")
    for path in by_id:
        if "FTDI" in path or "UART" in path or "USB_Serial" in path:
            return path
    if by_id:
        return by_id[0]
    ttys = glob.glob("/dev/ttyUSB*")
    return ttys[0] if ttys else None


def find_video_device():
    """Находит внешний USB-видеозахват, исключая встроенную камеру ноутбука."""
    by_id = glob.glob("/dev/v4l/by-id/*-video-index0")
    for path in by_id:
        lower = path.lower()
        if "integrated" in lower or "rgb_camera" in lower or "uvc_camera" in lower:
            continue
        if "macrosilicon" in lower or "video" in lower or "usb2.0" in lower or "hdmi" in lower or "capture" in lower:
            return path
    # Если явного внешнего по имени не нашли, берём первый не-integrated
    for path in by_id:
        if "integrated" not in path.lower() and "rgb_camera" not in path.lower():
            return path
    return None


class MashaHID:
    def __init__(self, port=None, baud=115200):
        self.port_path = port or find_serial_device()
        self.baud = baud
        if not self.port_path:
            raise RuntimeError("Не найден порт USB-UART (/dev/serial/by-id/ или /dev/ttyUSB*)")
        if serial is None:
            raise RuntimeError("Не установлен модуль pyserial (pip install pyserial)")
        self.ser = None

    def connect(self):
        if not self.ser or not self.ser.is_open:
            self.ser = serial.Serial(self.port_path, self.baud, timeout=1.5, write_timeout=1.5)
            self.ser.reset_input_buffer()

    def close(self):
        if self.ser and self.ser.is_open:
            self.ser.close()
            self.ser = None

    def send_key(self, key_name, ctrl=False, shift=False, alt=False):
        key = key_name.lower()
        if key not in KEYS:
            raise ValueError(f"Неизвестная клавиша: {key_name}. Доступны: {sorted(KEYS.keys())}")
        usage = KEYS[key]
        mod = (MODIFIERS["ctrl"] if ctrl else 0) | (MODIFIERS["shift"] if shift else 0) | (MODIFIERS["alt"] if alt else 0)
        magic = 0xA5
        checksum = magic ^ mod ^ usage
        frame = bytes((magic, mod, usage, checksum))

        self.connect()
        self.ser.reset_input_buffer()
        self.ser.write(frame)
        self.ser.flush()
        resp = self.ser.read(3)
        if resp != b"ACK":
            detail = resp.decode("ascii", errors="replace") or "нет ответа"
            raise RuntimeError(f"Мост вернул ошибку на клавишу {key_name}: {detail}")
        return True

    def send_char(self, ch, delay=0.03):
        if ch not in ASCII_MAP:
            raise ValueError(f"Символ {ch!r} не поддерживается в стандартной US-раскладке")
        key_name, need_shift = ASCII_MAP[ch]
        self.send_key(key_name, shift=need_shift)
        if delay > 0:
            time.sleep(delay)

    def type_text(self, text, char_delay=0.04):
        self.connect()
        for ch in text:
            self.send_char(ch, delay=char_delay)

    def send_mouse(self, dx=0, dy=0, wheel=0, button="none"):
        if button not in MOUSE_BUTTONS:
            raise ValueError(f"Неизвестная кнопка мыши: {button}")
        btn_mask = MOUSE_BUTTONS[button]
        dx_val = int(dx) & 0xFF
        dy_val = int(dy) & 0xFF
        wheel_val = int(wheel) & 0xFF
        magic = 0xA6
        checksum = magic ^ btn_mask ^ dx_val ^ dy_val ^ wheel_val
        frame = bytes((magic, btn_mask, dx_val, dy_val, wheel_val, checksum))

        self.connect()
        self.ser.reset_input_buffer()
        self.ser.write(frame)
        self.ser.flush()
        resp = self.ser.read(3)
        if resp != b"ACK":
            detail = resp.decode("ascii", errors="replace") or "нет ответа"
            raise RuntimeError(f"Мост вернул ошибку на событие мыши: {detail}")
        return True


def cmd_doctor(args):
    print("=== [MASHA-OPERATOR: ДИАГНОСТИКА СТЕНДА] ===")
    v_dev = find_video_device()
    s_dev = find_serial_device()
    print(f"1. Видеовход (Video RX): {v_dev or 'НЕ НАЙДЕН'}")
    print(f"2. Мост управления (HID TX): {s_dev or 'НЕ НАЙДЕН'}")
    if s_dev:
        try:
            hid = MashaHID(s_dev)
            hid.connect()
            hid.close()
            print("   -> Подключение к UART открыто успешно.")
        except Exception as e:
            print(f"   -> Ошибка доступа к UART: {e}")
    if v_dev:
        print("   -> Захват поддерживается через v4l2/ffmpeg.")
    return 0


def cmd_snap(args):
    os.makedirs(LOG_DIR, exist_ok=True)
    v_dev = args.device or find_video_device()
    if not v_dev:
        print("[ОШИБКА] Внешний видеозахват не обнаружен!", file=sys.stderr)
        return 1

    out_file = args.output or DEFAULT_SCREEN_PATH
    width = args.width
    height = args.height

    vf_filters = ["select='gte(n,4)'"]
    if args.yadif:
        vf_filters.insert(0, "yadif=0:-1:0")
    if args.crop:
        vf_filters.append(f"crop={args.crop}")

    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "v4l2", "-input_format", "mjpeg", "-video_size", f"{width}x{height}",
        "-i", v_dev,
        "-vf", ",".join(vf_filters),
        "-frames:v", "1",
        out_file
    ]
    try:
        subprocess.run(cmd, check=True)
        size_kb = os.path.getsize(out_file) / 1024
        print(f"Кадр сохранён: {out_file} ({size_kb:.1f} КБ)")
        return 0
    except subprocess.CalledProcessError as e:
        print(f"[ОШИБКА] Сбой захвата кадра ffmpeg: {e}", file=sys.stderr)
        return 1


def cmd_record(args):
    os.makedirs(LOG_DIR, exist_ok=True)
    v_dev = args.device or find_video_device()
    if not v_dev:
        print("[ОШИБКА] Внешний видеозахват не обнаружен!", file=sys.stderr)
        return 1

    out_file = args.output or os.path.join(LOG_DIR, f"boot_{int(time.time())}.mp4")
    duration = args.duration
    width = args.width
    height = args.height

    print(f"Запись видео {duration} сек с {v_dev} в {out_file}...")
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "warning", "-y",
        "-f", "v4l2", "-input_format", "mjpeg", "-video_size", f"{width}x{height}",
        "-i", v_dev,
        "-t", str(duration),
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
        out_file
    ]
    try:
        subprocess.run(cmd, check=True)
        size_mb = os.path.getsize(out_file) / (1024 * 1024)
        print(f"Видео успешно записано: {out_file} ({size_mb:.2f} МБ)")
        return 0
    except subprocess.CalledProcessError as e:
        print(f"[ОШИБКА] Сбой записи видео ffmpeg: {e}", file=sys.stderr)
        return 1


def cmd_key(args):
    hid = MashaHID(args.port)
    hid.send_key(args.name, ctrl=args.ctrl, shift=args.shift, alt=args.alt)
    print(f"Нажата клавиша: {args.name} (ctrl={args.ctrl}, shift={args.shift}, alt={args.alt})")
    hid.close()
    return 0


def cmd_hotkey(args):
    hid = MashaHID(args.port)
    parts = [p.strip().lower() for p in args.combo.split("+")]
    ctrl = "ctrl" in parts
    shift = "shift" in parts
    alt = "alt" in parts
    key = [p for p in parts if p not in ("ctrl", "shift", "alt")][0]
    hid.send_key(key, ctrl=ctrl, shift=shift, alt=alt)
    print(f"Отправлен хоткей: {args.combo}")
    hid.close()
    return 0


def cmd_type(args):
    hid = MashaHID(args.port)
    text = args.text
    if args.enter:
        text += "\n"
    print(f"Печать строки ({len(text)} симв.)...")
    hid.type_text(text, char_delay=args.delay)
    print("Готово.")
    hid.close()
    return 0


def cmd_mouse(args):
    hid = MashaHID(args.port)
    hid.send_mouse(dx=args.dx, dy=args.dy, wheel=args.wheel, button=args.button)
    print(f"Мышь: dx={args.dx}, dy={args.dy}, wheel={args.wheel}, button={args.button}")
    hid.close()
    return 0


def main():
    parser = argparse.ArgumentParser(description="Masha-Operator: единый инструмент KVM глаза и руки")
    subparsers = parser.add_subparsers(dest="cmd")

    p_doc = subparsers.add_parser("doctor", help="Диагностика подключенных портов и устройств")
    p_doc.set_defaults(func=cmd_doctor)

    p_snap = subparsers.add_parser("snap", help="Снять актуальный кадр с экрана")
    p_snap.add_argument("-d", "--device", help="Путь к V4L2 устройству")
    p_snap.add_argument("-o", "--output", help="Файл для сохранения PNG")
    p_snap.add_argument("--width", type=int, default=720, help="Ширина (по умолч. 720 для AV или 1280 для HDMI)")
    p_snap.add_argument("--height", type=int, default=480, help="Высота (по умолч. 480)")
    p_snap.add_argument("--yadif", action="store_true", help="Включить деинтерлейсинг для аналогового сигнала")
    p_snap.add_argument("--crop", help="Crop область w:h:x:y")
    p_snap.set_defaults(func=cmd_snap)

    p_rec = subparsers.add_parser("record", help="Записать видеопоток заданной длительности (в сек)")
    p_rec.add_argument("-d", "--device", help="Путь к V4L2 устройству")
    p_rec.add_argument("-t", "--duration", type=int, default=30, help="Длительность записи в секундах (по умолч. 30)")
    p_rec.add_argument("-o", "--output", help="Файл для сохранения MP4")
    p_rec.add_argument("--width", type=int, default=720, help="Ширина (по умолч. 720 для AV или 1280/1920)")
    p_rec.add_argument("--height", type=int, default=480, help="Высота (по умолч. 480)")
    p_rec.set_defaults(func=cmd_record)

    p_key = subparsers.add_parser("key", help="Нажать одну клавишу")
    p_key.add_argument("name", help="Имя клавиши (a..z, enter, esc, space, tab и т.д.)")
    p_key.add_argument("-p", "--port", help="Порт USB-UART")
    p_key.add_argument("--ctrl", action="store_true")
    p_key.add_argument("--shift", action="store_true")
    p_key.add_argument("--alt", action="store_true")
    p_key.set_defaults(func=cmd_key)

    p_hot = subparsers.add_parser("hotkey", help="Нажать комбинацию клавиш (например, ctrl+alt+t)")
    p_hot.add_argument("combo", help="Комбинация, разделённая плюсом")
    p_hot.add_argument("-p", "--port", help="Порт USB-UART")
    p_hot.set_defaults(func=cmd_hotkey)

    p_type = subparsers.add_parser("type", help="Напечатать строку текста посимвольно")
    p_type.add_argument("text", help="Текст для ввода (ASCII)")
    p_type.add_argument("-p", "--port", help="Порт USB-UART")
    p_type.add_argument("--enter", action="store_true", help="Нажать Enter после ввода")
    p_type.add_argument("--delay", type=float, default=0.04, help="Задержка между символами (сек)")
    p_type.set_defaults(func=cmd_type)

    p_mouse = subparsers.add_parser("mouse", help="Событие мыши")
    p_mouse.add_argument("-p", "--port", help="Порт USB-UART")
    p_mouse.add_argument("--dx", type=int, default=0, help="Смещение по X (-127..127)")
    p_mouse.add_argument("--dy", type=int, default=0, help="Смещение по Y (-127..127)")
    p_mouse.add_argument("--wheel", type=int, default=0, help="Прокрутка колеса")
    p_mouse.add_argument("--button", choices=["none", "left", "right", "middle"], default="none")
    p_mouse.set_defaults(func=cmd_mouse)

    args = parser.parse_args()
    if not hasattr(args, "func"):
        parser.print_help()
        return 1
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

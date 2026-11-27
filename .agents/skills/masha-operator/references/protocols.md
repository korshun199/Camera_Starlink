# Технический справочник протоколов `masha-operator`

---

## 0. Профиль M: Наш полётный контроллер `HAKRCF405V2` (STM32F405, прошивка Betaflight KVM)

Штатный аппаратный мост проекта (`masha-operator-hid/`).
- **Связка:** Ноутбук USB ⇄ FT232R (3.3V) ⇄ UART4 (`PA1` RXD полётника, `PA0` TXD полётника, `GND`) ⇄ HAKRCF405V2 ⇄ USB-A цели.
- **Параметры порта:** `115200 8N1`.
- **Протокол клавиатуры (`0xA5`):** `[0xA5] [MOD] [USAGE] [CHECKSUM]`, где `CHECKSUM = 0xA5 ^ MOD ^ USAGE`.
  - `MOD`: `0x01` Ctrl, `0x02` Shift, `0x04` Alt.
  - Поддерживает печать всех символов ASCII (через авто-Shift).
  - Ответ контроллера: `ACK` (принято), `ERR` (ошибка кадра), `ARM` (заблокировано arming).
- **Протокол мыши (`0xA6`):** `[0xA6] [BUTTONS] [DX] [DY] [WHEEL] [CHECKSUM]`, где `CHECKSUM = 0xA6 ^ BUTTONS ^ DX ^ DY ^ WHEEL`.
  - `BUTTONS`: `0x01` Left, `0x02` Right, `0x04` Middle.
  - `DX`, `DY`, `WHEEL`: знаковые int8 (`-127..127`).
- **Единый инструмент:** `scripts/masha_operator.py` (`doctor`, `snap`, `key`, `hotkey`, `type`, `mouse`).

---

## 1. Захват видео через V4L2 и `ffmpeg`

### 1.1. Отделение внешнего видеозахвата от встроенной камеры ноутбука
Просмотреть все устройства и их USB-пути:
```bash
v4l2-ctl --list-devices
ls -l /dev/v4l/by-id/
```
При сомнениях проверить свойства конкретного узла:
```bash
udevadm info -q property -n /dev/videoX | grep -E 'ID_VENDOR=|ID_MODEL=|ID_SERIAL_SHORT=|ID_PATH='
```

### 1.2. Профиль HDMI → USB (MS2109 / MS2130 и аналогичные UVC)
Оптимальный формат для чёткого текста без перегрузки USB-шины — `MJPG` `1280x720` или `1920x1080`:
```bash
v4l2-ctl -d /dev/v4l/by-id/<CAPTURE_ID>-video-index0 \
  --set-fmt-video=width=1280,height=720,pixelformat=MJPG
```
Снятие актуального кадра с пропуском первых 4 закэшированных кадров V4L2:
```bash
mkdir -p logs/operator
ffmpeg -hide_banner -loglevel error -y \
  -f v4l2 -input_format mjpeg -video_size 1280x720 \
  -i /dev/v4l/by-id/<CAPTURE_ID>-video-index0 \
  -vf "select='gte(n,4)'" -vframes 1 \
  logs/operator/screen_latest.png
```
*(Если мелкий консольный текст плохо читается — переключить на `1920x1080` при поддержке адаптером; если адаптер отдаёт только несжатый `YUYV`, убрать `-input_format mjpeg` или указать `-input_format yuyv422`.)*

### 1.3. Профиль AV / CVBS / RCA → USB (аналоговый видеовход)
Для композитного сигнала сначала выбрать стандарт (`PAL` или `NTSC`) и вход (`Composite` / `CVBS`), если адаптер имеет несколько входов:
```bash
v4l2-ctl -d /dev/v4l/by-id/<CAPTURE_ID>-video-index0 --list-standards
v4l2-ctl -d /dev/v4l/by-id/<CAPTURE_ID>-video-index0 --set-standard=pal   # или ntsc
```
Захват с деинтерлейсингом (`yadif`) для устранения «гребёнки» на тексте:
```bash
mkdir -p logs/operator
ffmpeg -hide_banner -loglevel error -y \
  -f v4l2 -video_size 720x576 \
  -i /dev/v4l/by-id/<CAPTURE_ID>-video-index0 \
  -vf "yadif=0:-1:0,select='gte(n,4)'" -vframes 1 \
  logs/operator/screen_latest.png
```
*(Для `NTSC` использовать `-video_size 720x480`.)*

---

## 2. Профиль A: Протокол чипа `CH9329` (UART → USB HID)

Параметры UART по умолчанию: `9600 8N1` (без аппаратного управления потоком).

### 2.1. Формат пакета
```text
[0x57] [0xAB] [ADDR=0x00] [CMD] [LEN] [DATA_0 ... DATA_{LEN-1}] [CHECKSUM]
```
- `CHECKSUM = sum(всех байтов от 0x57 до конца DATA) & 0xFF`

### 2.2. Команда клавиатуры (`CMD = 0x02`, `LEN = 0x08`)
8 байт `DATA` — стандартный USB HID Boot Keyboard Report:
- `DATA[0]` — битовая маска модификаторов:
  - `0x01` — Left Ctrl
  - `0x02` — Left Shift
  - `0x04` — Left Alt
  - `0x08` — Left GUI (Super / Win / Cmd)
  - `0x10` — Right Ctrl
  - `0x20` — Right Shift
  - `0x40` — Right Alt
  - `0x80` — Right GUI
- `DATA[1]` — `0x00` (резерв)
- `DATA[2..7]` — до 6 одновременно нажатых HID Usage ID клавиш (`0x00`, если не используются).

**Обязательный пакет отпускания (`release-all`):**
```text
57 AB 00 02 08 00 00 00 00 00 00 00 00 0C
```
Отправляется после каждого нажатия клавиши/комбинации!

### 2.3. Команда относительной мыши (`CMD = 0x05`, `LEN = 0x05`)
- `DATA[0]` — `0x01` (константа режима)
- `DATA[1]` — кнопки (`0x01` LMB, `0x02` RMB, `0x04` MMB, `0x00` отпущены)
- `DATA[2]` — смещение `dx` (int8, `-127..127`)
- `DATA[3]` — смещение `dy` (int8, `-127..127`)
- `DATA[4]` — колесо прокрутки (`int8`)

---

## 3. Профиль B: Протокол микроконтроллерного моста (RP2040 / ESP32-S3 / Pro Micro / STM32)

Для самодельной прошивки на TinyUSB / Arduino HID рекомендуется строковый протокол через UART (`115200 8N1`, окончание строки `\n`) с подтверждением `OK\n` / `ERR\n`:

- `PING` → `OK PONG` — проверка связи и готовности USB HID.
- `REPORT <mod_hex> <k1_hex> [k2_hex...]` → отправить 8-байтный HID-репорт (например, `REPORT 05 17` для `Ctrl+Alt+T`).
- `RELEASE` → сбросить все клавиши и кнопки мыши (`0x00 * 8`).
- `TEXT <ascii_line>` → посимвольная печать ASCII с автоматическим `Shift` и задержкой `20 мс` на символ (использовать только при подтверждённой латинской раскладке на цели!).
- `MOUSE_REL <btn_mask> <dx> <dy> <wheel>` → относительное перемещение/клик.

---

## 4. Базовые USB HID Usage ID (Keyboard Page 0x07, US QWERTY)

| Клавиша | Usage ID | Клавиша | Usage ID |
| :--- | :--- | :--- | :--- |
| `a`..`z` | `0x04`..`0x1D` | `Enter` | `0x28` |
| `1`..`9` | `0x1E`..`0x26` | `Esc` | `0x29` |
| `0` | `0x27` | `Backspace` | `0x2A` |
| `Tab` | `0x2B` | `Space` | `0x2C` |
| `-` / `_` | `0x2D` | `=` / `+` | `0x2E` |
| `[` / `{` | `0x2F` | `]` / `}` | `0x30` |
| `\` / `\|` | `0x31` | `;` / `:` | `0x33` |
| `'` / `"` | `0x34` | `` ` `` / `~` | `0x35` |
| `,` / `<` | `0x36` | `.` / `>` | `0x37` |
| `/` / `?` | `0x38` | `CapsLock` | `0x39` |
| `F1`..`F12` | `0x3A`..`0x45` | `Delete` | `0x4C` |
| `Right` | `0x4F` | `Left` | `0x50` |
| `Down` | `0x51` | `Up` | `0x52` |

**Пример `Ctrl + Alt + T` (`mod = 0x01 | 0x04 = 0x05`, `'t' = 0x17`):**
1. Отправить репорт `[0x05, 0x00, 0x17, 0x00, 0x00, 0x00, 0x00, 0x00]`.
2. Пауза `50 мс`.
3. Отправить репорт отпускания `[0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00]`.

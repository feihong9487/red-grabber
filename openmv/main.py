import sensor
import time
import struct
from pyb import UART, LED
try:
    from pyb import USB_VCP
    usb = USB_VCP()
    usb.setinterrupt(-1)
except Exception:
    usb = None

UART_BAUD = 115200
SEND_EVERY_MS = 66
uart = UART(3, UART_BAUD, timeout_char=10)

FW_VER = "1.1.0"
RED_TH = (20, 100, 25, 127, 5, 127)
TH_FILE = "red_th.txt"
try:
    with open(TH_FILE) as f:
        _v = tuple(int(x) for x in f.read().strip().split(","))
    if len(_v) == 6:
        RED_TH = _v
except Exception:
    pass
MIN_PIXELS = 150
MIN_AREA = 150

FLIP_V = True
FLIP_H = True
WARMUP_MS = 2000
LOCK_GAIN_DB = None
LOCK_EXPOSURE_US = None
LOCK_RGB_GAIN_DB = None

sensor.reset()
sensor.set_pixformat(sensor.RGB565)
sensor.set_framesize(sensor.QVGA)
sensor.set_vflip(FLIP_V)
sensor.set_hmirror(FLIP_H)
sensor.skip_frames(time=WARMUP_MS)

if LOCK_GAIN_DB is None:
    LOCK_GAIN_DB = sensor.get_gain_db()
if LOCK_EXPOSURE_US is None:
    LOCK_EXPOSURE_US = sensor.get_exposure_us()
if LOCK_RGB_GAIN_DB is None:
    LOCK_RGB_GAIN_DB = sensor.get_rgb_gain_db()
sensor.set_auto_gain(False, gain_db=LOCK_GAIN_DB)
sensor.set_auto_exposure(False, exposure_us=int(LOCK_EXPOSURE_US))
sensor.set_auto_whitebal(False, rgb_gain_db=LOCK_RGB_GAIN_DB)
sensor.skip_frames(time=200)
print("gain_db =", LOCK_GAIN_DB, " exposure_us =", LOCK_EXPOSURE_US,
      " rgb_gain_db =", LOCK_RGB_GAIN_DB)

led_found = LED(2)

def bv(blob, name):
    v = getattr(blob, name)
    return v() if callable(v) else v

def send_packet(values):
    vals = [max(0, min(65535, int(v))) for v in values]
    payload = struct.pack("<%dH" % len(vals), *vals)
    chk = 0xAA ^ len(vals)
    for b in payload:
        chk ^= b
    uart.write(bytes([0xAA, len(vals)]) + payload + bytes([chk & 0xFF]))

JPEG_QUALITY = 50

def to_jpeg_bytes(img):
    try:
        j = img.to_jpeg(quality=JPEG_QUALITY, copy=True)
    except (AttributeError, TypeError):
        j = img.compressed(quality=JPEG_QUALITY)
    return j.bytearray()

usb_buf = b""
want_frame = False

def usb_poll():
    global usb_buf, RED_TH, want_frame
    if usb is None or not usb.isconnected():
        return
    n = usb.any()
    if not n:
        return
    usb_buf += usb.read(n)
    if len(usb_buf) > 256:
        usb_buf = usb_buf[-64:]
    while b"\n" in usb_buf:
        line, usb_buf = usb_buf.split(b"\n", 1)
        line = line.strip()
        if line == b"F":
            want_frame = True
        elif line.startswith(b"T,"):
            try:
                v = [int(x) for x in line[2:].split(b",")]
                if len(v) == 6:
                    RED_TH = tuple(v)
            except ValueError:
                pass
        elif line == b"RESET":
            import machine
            machine.soft_reset()
        elif line == b"SAVE":
            with open(TH_FILE, "w") as f:
                f.write("%d,%d,%d,%d,%d,%d" % RED_TH)
            usb.send(b"#SAVED\n", timeout=100)
        elif line == b"REPL":
            usb.setinterrupt(3)
            raise SystemExit
        elif line == b"V":
            usb.send(("#V,%s\n" % FW_VER).encode(), timeout=100)
        elif line == b"G":
            usb.send(("#TH,%d,%d,%d,%d,%d,%d\n" % RED_TH).encode(), timeout=100)

def usb_send_frame(img, vals):
    data = to_jpeg_bytes(img)
    vals = [max(0, min(65535, int(v))) for v in vals]
    head = b"FRM" + struct.pack("<I7H", len(data), *vals)
    if usb.send(head, timeout=30) != len(head):
        return
    for i in range(0, len(data), 2048):
        chunk = data[i:i + 2048]
        if usb.send(chunk, timeout=30) != len(chunk):
            return

frame_no = 0
last_send = time.ticks_ms()
clock = time.clock()

fail = 0
while True:
    try:
        clock.tick()
        img = sensor.snapshot()

        usb_poll()
        blobs = img.find_blobs([RED_TH], pixels_threshold=MIN_PIXELS,
                               area_threshold=MIN_AREA, merge=True, margin=5)
        best = max(blobs, key=lambda b: bv(b, "pixels")) if blobs else None

        if best:
            led_found.on()
            img.draw_rectangle(bv(best, "rect"), color=(0, 255, 0))
            img.draw_cross((bv(best, "cx"), bv(best, "cy")), color=(0, 255, 0))
        else:
            led_found.off()

        if best:
            vals = [1, bv(best, "cx"), bv(best, "cy"), bv(best, "w"), bv(best, "h"), bv(best, "pixels"), frame_no]
        else:
            vals = [0, 0, 0, 0, 0, 0, frame_no]
        now = time.ticks_ms()
        if time.ticks_diff(now, last_send) >= SEND_EVERY_MS:
            last_send = now
            frame_no = (frame_no + 1) & 0xFFFF
            if best:
                send_packet([1, bv(best, "cx"), bv(best, "cy"), bv(best, "w"), bv(best, "h"),
                             bv(best, "pixels"), frame_no])
            else:
                send_packet([0, 0, 0, 0, 0, 0, frame_no])

        if want_frame:
            want_frame = False
            try:
                usb_send_frame(img, vals)
            except Exception as e:
                pass
        fail = 0
    except Exception as e:
        fail += 1
        led_found.off()
        LED(1).on()
        if fail == 1:
            try:
                import sys, io
                buf = io.StringIO()
                sys.print_exception(e, buf)
                with open("error.txt", "w") as f:
                    f.write(buf.getvalue())
            except Exception:
                pass
        try:
            import gc
            gc.collect()
        except Exception:
            pass
        time.sleep_ms(20)
        continue
    LED(1).off()

import base64
import collections
import ctypes
import ctypes.wintypes as wt
import hashlib
import http.server
import json
import os
import queue
import re
import shutil
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import winreg

APP_NAME = "紅色夾取車"
APP_ID = "RedGrabber"
PORT = 8765
INSTALL_DIR = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), APP_ID)
INSTALLED_EXE = os.path.join(INSTALL_DIR, APP_ID + ".exe")
NO_WINDOW = 0x08000000

R4_IDS = [("2341", "1002"), ("2341", "006D")]
CAM_IDS = [("37C5", None), ("1209", "ABD1")]

def res(*p):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "payload", *p)

MANIFEST = json.load(open(res("manifest.json"), encoding="utf-8"))
APP_VER = MANIFEST["app"]

_log = collections.deque(maxlen=300)
_log_id = 0
_log_lock = threading.Lock()

def log(msg, kind="info"):
    global _log_id
    with _log_lock:
        _log_id += 1
        _log.append({"id": _log_id, "t": time.strftime("%H:%M:%S"), "msg": msg, "kind": kind})
    try:
        with open(os.path.join(INSTALL_DIR, "log.txt"), "a", encoding="utf-8") as f:
            f.write(time.strftime("%m-%d %H:%M:%S  ") + msg + "\n")
    except OSError:
        pass

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.CreateFileW.restype = wt.HANDLE
k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE]
INVALID_HANDLE = wt.HANDLE(-1).value

class DCB(ctypes.Structure):
    _fields_ = [("DCBlength", wt.DWORD), ("BaudRate", wt.DWORD), ("flags", wt.DWORD),
                ("wReserved", wt.WORD), ("XonLim", wt.WORD), ("XoffLim", wt.WORD),
                ("ByteSize", ctypes.c_ubyte), ("Parity", ctypes.c_ubyte), ("StopBits", ctypes.c_ubyte),
                ("XonChar", ctypes.c_char), ("XoffChar", ctypes.c_char), ("ErrorChar", ctypes.c_char),
                ("EofChar", ctypes.c_char), ("EvtChar", ctypes.c_char), ("wReserved1", wt.WORD)]

class COMMTIMEOUTS(ctypes.Structure):
    _fields_ = [("ReadIntervalTimeout", wt.DWORD), ("ReadTotalTimeoutMultiplier", wt.DWORD),
                ("ReadTotalTimeoutConstant", wt.DWORD), ("WriteTotalTimeoutMultiplier", wt.DWORD),
                ("WriteTotalTimeoutConstant", wt.DWORD)]

class Serial:
    def __init__(self, port, baud=115200, dtr=True):
        self.port = port
        self.h = k32.CreateFileW("\\\\.\\" + port, 0xC0000000, 0, None, 3, 0, None)
        if self.h == INVALID_HANDLE or self.h is None:
            err = ctypes.get_last_error()
            self.h = None
            if err == 5:
                raise OSError("%s 被其他程式占用（請關掉 OpenMV IDE、Arduino IDE 或其他序列埠工具）" % port)
            raise OSError("%s 打不開（錯誤碼 %d）" % (port, err))
        dcb = DCB(); dcb.DCBlength = ctypes.sizeof(DCB)
        k32.GetCommState(self.h, ctypes.byref(dcb))
        dcb.BaudRate = baud; dcb.ByteSize = 8; dcb.Parity = 0; dcb.StopBits = 0
        dcb.flags = 1 | ((1 if dtr else 0) << 4) | (1 << 12)
        if not k32.SetCommState(self.h, ctypes.byref(dcb)):
            self.close(); raise OSError("%s 設定失敗" % port)
        to = COMMTIMEOUTS(0xFFFFFFFF, 0, 0, 0, 2000)
        k32.SetCommTimeouts(self.h, ctypes.byref(to))
        k32.PurgeComm(self.h, 0x000F)
        self._buf = ctypes.create_string_buffer(65536)

    def write(self, data):
        if isinstance(data, str):
            data = data.encode()
        n = wt.DWORD()
        if not k32.WriteFile(self.h, data, len(data), ctypes.byref(n), None):
            raise OSError("%s 寫入失敗（裝置被拔掉？）" % self.port)
        return n.value

    def read_now(self):
        n = wt.DWORD()
        if not k32.ReadFile(self.h, self._buf, 65536, ctypes.byref(n), None):
            raise OSError("%s 讀取失敗（裝置被拔掉？）" % self.port)
        return self._buf.raw[:n.value]

    def read_for(self, seconds, until=None):
        out = b""; end = time.time() + seconds
        while time.time() < end:
            out += self.read_now()
            if until and until in out:
                break
            time.sleep(0.01)
        return out

    def clear_dtr(self):
        k32.EscapeCommFunction(self.h, 6)

    def close(self):
        if self.h:
            k32.CloseHandle(self.h); self.h = None

def present_ports():
    ports = set()
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\SERIALCOMM") as k:
            i = 0
            while True:
                try:
                    ports.add(str(winreg.EnumValue(k, i)[1]).upper()); i += 1
                except OSError:
                    break
    except OSError:
        pass
    return ports

def find_port(ids):
    present = present_ports()
    if not present:
        return None
    try:
        usb = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Enum\USB")
    except OSError:
        return None
    i = 0
    while True:
        try:
            dev = winreg.EnumKey(usb, i); i += 1
        except OSError:
            break
        up = dev.upper()
        if not any(("VID_" + v) in up and (p is None or ("PID_" + p) in up) for v, p in ids):
            continue
        with winreg.OpenKey(usb, dev) as dk:
            j = 0
            while True:
                try:
                    inst = winreg.EnumKey(dk, j); j += 1
                except OSError:
                    break
                try:
                    with winreg.OpenKey(dk, inst + r"\Device Parameters") as pk:
                        name = str(winreg.QueryValueEx(pk, "PortName")[0]).upper()
                        if name in present:
                            return name
                except OSError:
                    pass
    return None

class Device(threading.Thread):
    name_zh = ""
    ids = []

    def __init__(self):
        super().__init__(daemon=True)
        self.st = {"state": "none", "port": None, "msg": "", "progress": None, "ver": None}
        self.cmdq = queue.Queue()
        self.confirm = False
        self.lock = threading.Lock()

    err_at = 0.0

    def set(self, state, **kw):
        if state == "error":
            self.err_at = time.time()
        with self.lock:
            self.st["state"] = state
            self.st.update(kw)

    def busy(self):
        return self.st["state"] == "flashing"

    def gone(self, port):
        return port not in present_ports()

    def run(self):
        while True:
            try:
                self.step()
            except Exception as e:
                self.set("error", msg="發生錯誤：%r" % (e,), progress=None)
                log("%s 發生錯誤：%r" % (self.name_zh, e), "err")
                time.sleep(2)

    def step(self):
        port = find_port(self.ids)
        if not port:
            if self.st["state"] != "none":
                log("%s已拔除" % self.name_zh)
            self.set("none", port=None, msg="", progress=None, ver=None)
            self.confirm = False
            time.sleep(0.7)
            return
        same = self.st["port"] == port
        if same and not self.confirm and (self.st["state"] == "unknown" or
                                          (self.st["state"] == "error" and time.time() - self.err_at < 5)):
            time.sleep(0.5)
            return
        if self.confirm:
            self.confirm = False
            self.flash(port)
            return
        self.check_and_link(port)

class R4(Device):
    name_zh = "R4"
    ids = R4_IDS

    def __init__(self):
        super().__init__()
        self.st.update(tel=None, params={})

    def check_and_link(self, port):
        self.set("checking", port=port, msg="讀取 R4 的程式版本…", progress=None)
        try:
            s = Serial(port)
        except OSError as e:
            self.set("error", msg=str(e)); return
        try:
            time.sleep(0.3)
            s.write("GET\n")
            out = s.read_for(2.5, b"#P,")
            out += s.read_for(0.2)
        except OSError:
            s.close(); return
        m = re.search(rb"#V,([\w.]+)", out)
        ver = m.group(1).decode() if m else None
        if ver == MANIFEST["r4"]:
            self.set("ready", ver=ver, msg="已連線")
            log("R4 已連線（%s，程式 v%s）" % (port, ver), "ok")
            self.link(s, out)
            return
        s.close()
        if b"#P," in out or b"#T," in out:
            log("R4 是舊版夾取車程式（%s），自動更新成 v%s" % (ver or "沒有版本號", MANIFEST["r4"]))
            self.flash(port)
        else:
            self.set("unknown", ver=None, msg="這片 R4 裡不是夾取車的程式")
            log("R4 裡是別的程式，等你確認要不要燒錄", "warn")

    def handle_line(self, line):
        if line.startswith("#T,"):
            f = line.split(",")
            if len(f) >= 13:
                try:
                    self.st["tel"] = {"state": f[1], "fresh": f[2] == "1", "found": f[3] == "1",
                                      "x": int(f[4]), "y": int(f[5]), "w": int(f[6]), "h": int(f[7]),
                                      "bottom": int(f[8]), "err": int(f[9]), "arrived": f[10] == "1",
                                      "t": time.time()}
                except ValueError:
                    pass
        elif line.startswith("#P,"):
            p = {}
            for kv in line[3:].split(","):
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    try:
                        p[k] = float(v)
                    except ValueError:
                        pass
            self.st["params"] = p
        elif line.startswith("#V,"):
            pass
        elif line.startswith("#S,OK"):
            log("R4 參數已存進機器人，下次開機自動載入", "ok")
        elif line.startswith("#S,FACTORY"):
            log("R4 參數已恢復預設（重開機後生效）", "ok")
        elif line.strip():
            log("R4：" + line.strip())

    def link(self, s, first=b""):
        buf = first.decode("utf-8", "replace")
        last_chk = time.time()
        try:
            while True:
                while not self.cmdq.empty():
                    s.write(self.cmdq.get() + "\n")
                buf += s.read_now().decode("utf-8", "replace")
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    self.handle_line(line.rstrip("\r"))
                if len(buf) > 4000:
                    buf = ""
                if self.confirm:
                    return
                if time.time() - last_chk > 1.0:
                    last_chk = time.time()
                    if self.gone(s.port):
                        return
                time.sleep(0.02)
        except OSError:
            pass
        finally:
            s.close()
            self.st["tel"] = None

    def flash(self, port):
        self.set("flashing", port=port, msg="把夾取車程式燒進 R4…", progress=0)
        log("開始燒錄 R4（%s）" % port)
        try:
            s = Serial(port, 1200); time.sleep(0.1); s.clear_dtr(); s.close()
        except OSError as e:
            self.set("error", msg=str(e), progress=None); log("R4 燒錄失敗：" + str(e), "err"); return
        time.sleep(2.0)
        port2 = find_port(R4_IDS) or port
        cmd = [res("tools", "bossac.exe"), "--port=" + port2, "-U", "-e", "-w",
               res("firmware", "r4_red_grabber.bin"), "-R"]
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
        text = b""
        while True:
            ch = p.stdout.read(1)
            if not ch:
                break
            text += ch
            if ch == b"%":
                m = re.search(rb"(\d+)%$", text[-8:])
                if m:
                    self.st["progress"] = int(m.group(1))
        rc = p.wait()
        if rc != 0:
            tail = text.decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
            self.set("error", msg="燒錄失敗，請拔插 R4 的 USB 線再試一次", progress=None)
            log("R4 燒錄失敗（bossac %d）：%s" % (rc, tail[0]), "err")
            return
        self.set("checking", msg="燒錄完成，等 R4 重新開機…", progress=100)
        log("R4 燒錄完成", "ok")
        time.sleep(3)

class Camera(Device):
    name_zh = "相機"
    ids = CAM_IDS

    def __init__(self):
        super().__init__()
        self.st.update(th=None, th_id=0, fps=0.0)
        self.frame = None
        self.frame_id = 0
        self.cond = threading.Condition()

    def check_and_link(self, port):
        self.set("checking", port=port, msg="讀取相機的程式版本…", progress=None)
        try:
            s = Serial(port)
        except OSError as e:
            self.set("error", msg=str(e)); return
        try:
            time.sleep(0.3)
            s.read_now()
            s.write("V\n")
            out = s.read_for(1.5, b"#V,")
            out += s.read_for(0.2)
            if b"#V," not in out:
                s.write("G\n")
                out += s.read_for(1.2, b"#TH,")
        except OSError:
            s.close(); return
        m = re.search(rb"#V,([\w.]+)", out)
        ver = m.group(1).decode() if m else None
        if ver == MANIFEST["cam"]:
            self.set("ready", ver=ver, msg="已連線")
            log("相機已連線（%s，程式 v%s）" % (port, ver), "ok")
            self.link(s)
            return
        s.close()
        if ver or b"#TH," in out:
            log("相機是舊版夾取車程式（%s），自動更新成 v%s" % (ver or "沒有版本號", MANIFEST["cam"]))
            self.flash(port)
        else:
            self.set("unknown", ver=None, msg="這顆相機裡不是夾取車的程式")
            log("相機裡是別的程式，等你確認要不要寫入", "warn")

    def handle_text(self, txt):
        for line in txt.replace("\r", "").split("\n"):
            line = line.strip()
            if line.startswith("#TH,"):
                try:
                    self.st["th"] = [int(x) for x in line[4:].split(",")][:6]
                    self.st["th_id"] += 1
                except ValueError:
                    pass
            elif line == "#SAVED":
                log("相機的紅色門檻已存進相機，下次開機自動載入", "ok")
            elif line.startswith("#V,"):
                pass
            elif line:
                log("相機：" + line[:200])

    def link(self, s):
        buf = b""
        req_at = 0
        waiting = False
        nfps, fps_t = 0, time.time()
        last_chk = time.time()
        try:
            s.write("G\n")
            while True:
                while not self.cmdq.empty():
                    s.write(self.cmdq.get() + "\n")
                now = time.time()
                if not waiting or now - req_at > 1.5:
                    if waiting:
                        buf = b""
                    s.write("F\n"); waiting = True; req_at = now
                buf += s.read_now()
                while True:
                    i = buf.find(b"FRM")
                    if i < 0:
                        if len(buf) > 2:
                            self.handle_text(buf[:-2].decode("utf-8", "replace")); buf = buf[-2:]
                        break
                    if i > 0:
                        self.handle_text(buf[:i].decode("utf-8", "replace")); buf = buf[i:]
                    if len(buf) < 21:
                        break
                    n = int.from_bytes(buf[3:7], "little")
                    if n == 0 or n > 200000:
                        buf = buf[3:]; continue
                    if len(buf) < 21 + n:
                        break
                    vals = [int.from_bytes(buf[7 + 2 * k:9 + 2 * k], "little") for k in range(7)]
                    jpg = buf[21:21 + n]; buf = buf[21 + n:]
                    with self.cond:
                        self.frame_id += 1
                        self.frame = (self.frame_id, jpg, vals)
                        self.cond.notify_all()
                    nfps += 1; waiting = False
                if now - fps_t >= 1.0:
                    self.st["fps"] = round(nfps / (now - fps_t), 1); nfps, fps_t = 0, now
                if self.confirm:
                    return
                if now - last_chk > 1.0:
                    last_chk = now
                    if self.gone(s.port):
                        return
                time.sleep(0.003)
        except OSError:
            pass
        finally:
            s.close()
            self.st["fps"] = 0.0
            with self.cond:
                self.frame = None
                self.cond.notify_all()

    def flash(self, port):
        data = open(res("camera", "main.py"), "rb").read()
        sha = hashlib.sha256(data).hexdigest()
        self.set("flashing", port=port, msg="把夾取車程式寫進相機…", progress=5)
        log("開始寫入相機程式（%s）" % port)
        for method in (self.via_repl, self.via_ide_protocol):
            try:
                if method(port, data, sha):
                    self.set("checking", msg="寫入完成，等相機重新啟動…", progress=100)
                    log("相機程式寫入完成", "ok")
                    time.sleep(4)
                    return
            except OSError as e:
                log("相機寫入方式 %s 失敗：%s" % (method.__name__, e), "warn")
            time.sleep(1.5)
            port = find_port(CAM_IDS) or port
        self.via_disk(data)

    def via_repl(self, port, data, sha):
        s = Serial(port)
        try:
            s.write("REPL\n"); time.sleep(0.4)
            ok = False
            for _ in range(6):
                s.write(b"\x03"); s.write(b"\r\n")
                if b">>>" in s.read_for(0.4, b">>>"):
                    ok = True; break
            if not ok:
                return False
            b64 = base64.b64encode(data).decode()
            lines = ["import ubinascii, uhashlib", "f=open('main.py','wb')"]
            lines += ["f.write(ubinascii.a2b_base64('%s'))" % b64[i:i + 600] for i in range(0, len(b64), 600)]
            lines += ["f.close()",
                      "h=uhashlib.sha256(open('main.py','rb').read()); print('CAMSHA', ubinascii.hexlify(h.digest()).decode())"]
            out = b""
            for k, ln in enumerate(lines):
                s.write(ln + "\r\n"); out += s.read_for(0.12)
                self.st["progress"] = 10 + int(80 * k / len(lines))
            out += s.read_for(2, b"CAMSHA ") + s.read_for(0.4)
            got = re.search(rb"CAMSHA ([0-9a-f]{64})", out)
            if not got or got.group(1).decode() != sha:
                log("相機讀回比對不一致", "warn"); return False
            s.write("import machine; machine.soft_reset()\r\n")
            time.sleep(0.3)
            return True
        finally:
            s.close()

    def via_ide_protocol(self, port, data, sha):
        s = Serial(port, 12000000)
        try:
            s.write(bytes([0x30, 0x06, 0, 0, 0, 0]))
            time.sleep(1.0)
            self.st["progress"] = 30
            b64 = base64.b64encode(data).decode()
            script = ("import ubinascii, uhashlib, machine\n"
                      "d=ubinascii.a2b_base64('%s')\n"
                      "f=open('main.py','wb'); f.write(d); f.close()\n"
                      "machine.soft_reset()\n" % b64).encode()
            s.write(bytes([0x30, 0x05]) + len(script).to_bytes(4, "little"))
            time.sleep(0.05)
            for i in range(0, len(script), 512):
                s.write(script[i:i + 512])
            self.st["progress"] = 80
            time.sleep(3)
        finally:
            s.close()
        time.sleep(2)
        port2 = find_port(CAM_IDS) or port
        s = Serial(port2)
        try:
            time.sleep(1.5)
            for _ in range(3):
                s.write("V\n")
                out = s.read_for(1.2, b"#V,")
                if ("#V," + MANIFEST["cam"]).encode() in out:
                    return True
        finally:
            s.close()
        return False

    def via_disk(self, data):
        drive = None
        for L in "DEFGHIJKLMNOPQRSTUVWXYZ":
            if os.path.exists(L + ":\\.openmv_disk"):
                drive = L; break
        if not drive:
            self.set("error", msg="相機沒有回應。請拔插相機的 USB 線", progress=None)
            log("相機寫入失敗：沒有回應，也找不到相機的隨身碟", "err")
            return
        with open(drive + ":\\main.py", "wb") as f:
            f.write(data); f.flush(); os.fsync(f.fileno())
        subprocess.run(["powershell", "-NoProfile", "-Command", "Write-VolumeCache -DriveLetter " + drive],
                       creationflags=NO_WINDOW, check=False)
        self.set("replug", msg="請把相機的 USB 線拔掉，等 3 秒再插回去", progress=None)
        log("程式已寫入相機的隨身碟，請拔插相機讓它生效", "warn")
        end = time.time() + 600
        while find_port(CAM_IDS) and time.time() < end:
            time.sleep(0.5)
        while not find_port(CAM_IDS) and time.time() < end:
            time.sleep(0.5)
        time.sleep(4)

R4DEV = R4()
CAM = Camera()
_last_seen = time.time() + 40

class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def send(self, code, body=b"", ctype="application/json; charset=utf-8", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        global _last_seen
        _last_seen = max(_last_seen, time.time())
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            self.send(200, open(res("dashboard", "index.html"), "rb").read(), "text/html; charset=utf-8")
        elif u.path == "/api/ping":
            self.send(200, json.dumps({"app": APP_ID, "ver": APP_VER}).encode())
        elif u.path == "/api/state":
            since = int(q.get("since", ["0"])[0])
            with _log_lock:
                logs = [e for e in _log if e["id"] > since]
            body = {"ver": APP_VER, "r4": dict(R4DEV.st), "cam": dict(CAM.st),
                    "want": {"r4": MANIFEST["r4"], "cam": MANIFEST["cam"]}, "logs": logs}
            self.send(200, json.dumps(body, ensure_ascii=False).encode())
        elif u.path == "/api/frame":
            after = int(q.get("after", ["0"])[0])
            with CAM.cond:
                if not CAM.frame or CAM.frame[0] <= after:
                    CAM.cond.wait(1.0)
                fr = CAM.frame
            if fr and fr[0] > after:
                self.send(200, fr[1], "image/jpeg",
                          {"X-Id": str(fr[0]), "X-Vals": ",".join(map(str, fr[2]))})
            else:
                self.send(204)
        else:
            self.send(404, b"{}")

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            body = {}
        cmd = str(body.get("cmd", ""))[:200].replace("\n", " ")
        if u.path == "/api/r4":
            if R4DEV.st["state"] != "ready":
                return self.send(409, json.dumps({"err": "R4 沒有連線"}, ensure_ascii=False).encode())
            R4DEV.cmdq.put(cmd)
        elif u.path == "/api/cam":
            if CAM.st["state"] != "ready":
                return self.send(409, json.dumps({"err": "相機沒有連線"}, ensure_ascii=False).encode())
            CAM.cmdq.put(cmd)
        elif u.path == "/api/flash":
            dev = R4DEV if body.get("target") == "r4" else CAM
            if not dev.busy():
                dev.confirm = True
        else:
            return self.send(404, b"{}")
        self.send(200, b"{}")

class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = False

def shell_folder(name, fallback):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as k:
            return os.path.expandvars(winreg.QueryValueEx(k, name)[0])
    except OSError:
        return fallback

def shortcut_paths():
    desktop = os.environ.get("RG_TEST_DESKTOP") or shell_folder("Desktop", os.path.join(os.environ["USERPROFILE"], "Desktop"))
    start = os.path.join(os.environ["APPDATA"], r"Microsoft\Windows\Start Menu\Programs")
    return [os.path.join(desktop, APP_NAME + ".lnk"), os.path.join(start, APP_NAME + ".lnk")]

UNINSTALL_KEY = "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\" + APP_ID

def install():
    if not getattr(sys, "frozen", False):
        return
    os.makedirs(INSTALL_DIR, exist_ok=True)
    me = os.path.abspath(sys.executable)
    if me.lower() != INSTALLED_EXE.lower():
        try:
            shutil.copy2(me, INSTALLED_EXE)
        except OSError:
            pass
    ps = ("$w=New-Object -ComObject WScript.Shell; foreach($p in $env:LNKS.Split('|')){"
          "$s=$w.CreateShortcut($p);$s.TargetPath=$env:TGT;$s.WorkingDirectory=$env:WD;"
          "$s.IconLocation=$env:TGT+',0';$s.Save()}")
    lnks = shortcut_paths()
    for p in lnks:
        os.makedirs(os.path.dirname(p), exist_ok=True)
    if not all(os.path.exists(p) for p in lnks):
        env = dict(os.environ, LNKS="|".join(lnks), TGT=INSTALLED_EXE, WD=INSTALL_DIR)
        subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
                       env=env, creationflags=NO_WINDOW, check=False)
    if os.environ.get("RG_TEST_DESKTOP"):
        return
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY) as k:
            for name, val in [("DisplayName", APP_NAME), ("DisplayVersion", APP_VER),
                              ("Publisher", APP_ID), ("DisplayIcon", INSTALLED_EXE),
                              ("InstallLocation", INSTALL_DIR),
                              ("UninstallString", '"%s" --uninstall' % INSTALLED_EXE)]:
                winreg.SetValueEx(k, name, 0, winreg.REG_SZ, val)
            winreg.SetValueEx(k, "NoModify", 0, winreg.REG_DWORD, 1)
            winreg.SetValueEx(k, "NoRepair", 0, winreg.REG_DWORD, 1)
    except OSError:
        pass

def uninstall():
    for p in shortcut_paths():
        try:
            os.remove(p)
        except OSError:
            pass
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY)
    except OSError:
        pass
    subprocess.Popen('cmd /c ping -n 3 127.0.0.1 >nul & rmdir /s /q "%s"' % INSTALL_DIR,
                     creationflags=NO_WINDOW, cwd=os.environ.get("TEMP", "C:\\"))
    ctypes.windll.user32.MessageBoxW(None, APP_NAME + " 已解除安裝。", APP_NAME, 0x40)

def edge_path():
    for base in (os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                 os.environ.get("ProgramFiles", r"C:\Program Files"),
                 os.environ.get("LOCALAPPDATA", "")):
        p = os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe")
        if os.path.exists(p):
            return p
    return None

def open_ui():
    url = "http://127.0.0.1:%d/" % PORT
    if os.environ.get("RG_NO_BROWSER"):
        return
    edge = edge_path()
    if edge:
        subprocess.Popen([edge, "--app=" + url, "--window-size=1480,940", "--no-first-run"],
                         creationflags=NO_WINDOW)
    else:
        os.startfile(url)

def already_running():
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/api/ping" % PORT, timeout=1.5) as r:
            return json.loads(r.read()).get("app") == APP_ID
    except Exception:
        return False

def main():
    if "--uninstall" in sys.argv:
        uninstall(); return
    if already_running():
        open_ui(); return
    try:
        srv = Server(("127.0.0.1", PORT), Handler)
    except OSError:
        ctypes.windll.user32.MessageBoxW(None, "連接埠 %d 被別的程式占用，請重新開機後再試。" % PORT, APP_NAME, 0x10)
        return
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        install()
    except Exception as e:
        log("安裝捷徑時發生問題：%r" % (e,), "warn")
    log("控制台啟動（v%s）" % APP_VER)
    R4DEV.start(); CAM.start()
    open_ui()
    while True:
        time.sleep(2)
        if time.time() - _last_seen > 20 and not R4DEV.busy() and not CAM.busy():
            os._exit(0)

if __name__ == "__main__":
    main()

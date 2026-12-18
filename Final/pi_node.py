import asyncio
import json
import threading
import time
import cv2
import RPi.GPIO as GPIO
import websockets
from flask import Flask, Response

# === 硬體設定（對應 BCM 編號）===
CLK_PIN = 23  # 物理 Pin 16
DIO_PIN = 24  # 物理 Pin 18
HTTP_PORT = 5000
WS_PORT = 8765
FRAME_WIDTH = 640
FRAME_HEIGHT = 480
JPEG_QUALITY = 75

# 七段顯示器字元編碼表（A=0x01 ... G=0x40, 冒號=0x80）
SEGMENTS = {
    "0": 0x3F, "1": 0x06, "2": 0x5B, "3": 0x4F, "4": 0x66,
    "5": 0x6D, "6": 0x7D, "7": 0x07, "8": 0x7F, "9": 0x6F,
    " ": 0x00, "-": 0x40,
    "A": 0x77, "b": 0x7C, "C": 0x39, "d": 0x5E, "E": 0x79,
    "F": 0x71, "G": 0x3D, "H": 0x76, "I": 0x06, "L": 0x38,
    "n": 0x54, "o": 0x5C, "O": 0x3F, "P": 0x73, "r": 0x50,
    "S": 0x6D, "t": 0x78, "U": 0x3E, "y": 0x6E,
}


def encode_char(ch: str) -> int:
    if ch in SEGMENTS:
        return SEGMENTS[ch]
    if ch.upper() in SEGMENTS:
        return SEGMENTS[ch.upper()]
    if ch.lower() in SEGMENTS:
        return SEGMENTS[ch.lower()]
    return 0x00


class TM1637:
    def __init__(self, clk_pin: int, dio_pin: int, brightness: int = 3):
        self.clk = clk_pin
        self.dio = dio_pin
        self.brightness = max(0, min(7, brightness))
        self._delay = 0.00002
        self._lock = threading.Lock()

        GPIO.setwarnings(False)
        GPIO.setmode(GPIO.BCM)
        GPIO.setup(self.clk, GPIO.OUT, initial=GPIO.LOW)
        GPIO.setup(self.dio, GPIO.OUT, initial=GPIO.LOW)

    def _start(self):
        GPIO.output(self.dio, GPIO.HIGH)
        GPIO.output(self.clk, GPIO.HIGH)
        time.sleep(self._delay)
        GPIO.output(self.dio, GPIO.LOW)
        time.sleep(self._delay)
        GPIO.output(self.clk, GPIO.LOW)
        time.sleep(self._delay)

    def _stop(self):
        GPIO.output(self.clk, GPIO.LOW)
        time.sleep(self._delay)
        GPIO.output(self.dio, GPIO.LOW)
        time.sleep(self._delay)
        GPIO.output(self.clk, GPIO.HIGH)
        time.sleep(self._delay)
        GPIO.output(self.dio, GPIO.HIGH)
        time.sleep(self._delay)

    def _write_byte(self, val: int):
        for _ in range(8):
            GPIO.output(self.clk, GPIO.LOW)
            time.sleep(self._delay)
            GPIO.output(self.dio, GPIO.HIGH if (val & 1) else GPIO.LOW)
            time.sleep(self._delay)
            GPIO.output(self.clk, GPIO.HIGH)
            time.sleep(self._delay)
            val >>= 1
        # 放開 DIO 讀取 ACK 脈衝，完成後切回輸出低電位避免毛刺
        GPIO.output(self.clk, GPIO.LOW)
        GPIO.setup(self.dio, GPIO.IN, pull_up_down=GPIO.PUD_UP)
        time.sleep(self._delay)
        GPIO.output(self.clk, GPIO.HIGH)
        time.sleep(self._delay)
        GPIO.output(self.clk, GPIO.LOW)
        GPIO.setup(self.dio, GPIO.OUT, initial=GPIO.LOW)

    def show_text(self, text: str, colon: bool = False, brightness: int = None):
        if brightness is not None:
            self.brightness = max(0, min(7, int(brightness)))
        padded = text[:4].ljust(4)
        segs = [encode_char(ch) for ch in padded]
        if colon:
            segs[1] |= 0x80

        with self._lock:
            self._start()
            self._write_byte(0x40)  # 自動位址遞增
            self._stop()

            self._start()
            self._write_byte(0xC0)  # 從第 0 位開始寫入
            for seg in segs:
                self._write_byte(seg)
            self._stop()

            self._start()
            self._write_byte(0x88 | self.brightness)
            self._stop()

    def clear(self):
        self.show_text("    ", colon=False)


class DisplayController:
    """管理常駐狀態與暫時警示閃爍，避免高頻重刷 GPIO。"""
    def __init__(self, tm: TM1637):
        self.tm = tm
        self._lock = threading.Lock()
        self._normal = ("HI  ", False, 3)
        self._alert_text = None
        self._alert_blink = False
        self._alert_until = 0.0
        self._last_rendered = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def set_normal(self, text: str, colon: bool = False, brightness: int = 3):
        with self._lock:
            self._normal = (text, colon, brightness)

    def trigger_overlay(self, text: str, duration: float = 2.0, blink: bool = False):
        with self._lock:
            self._alert_text = text
            self._alert_blink = blink
            self._alert_until = time.monotonic() + duration

    def _loop(self):
        while not self._stop.is_set():
            now = time.monotonic()
            with self._lock:
                if now < self._alert_until and self._alert_text is not None:
                    if self._alert_blink:
                        show = (int(now * 4) % 2) == 0
                        target = (self._alert_text if show else "    ", False, 6)
                    else:
                        target = (self._alert_text, False, 5)
                else:
                    target = self._normal

            if target != self._last_rendered:
                self.tm.show_text(*target)
                self._last_rendered = target
            time.sleep(0.08)

    def close(self):
        self._stop.set()
        self._thread.join(timeout=1.0)
        self.tm.clear()


class CameraBroadcaster:
    """單一擷取執行緒同時供應給瀏覽器與電腦端，避免裝置鎖定衝突。"""
    def __init__(self):
        self.latest_jpeg = None
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self.source_name = "none"
        self._picam = None
        self._cap = None
        self._init_camera()
        self._thread = threading.Thread(target=self._capture_loop, daemon=True)
        self._thread.start()

    def _init_camera(self):
        # 優先嘗試 CSI 排線鏡頭（Picamera2），失敗則自動切換至 USB 鏡頭
        try:
            from picamera2 import Picamera2
            picam = Picamera2()
            cfg = picam.create_preview_configuration(
                main={"size": (FRAME_WIDTH, FRAME_HEIGHT), "format": "RGB888"}
            )
            picam.configure(cfg)
            picam.start()
            self._picam = picam
            self.source_name = "picamera2 (CSI)"
            print(f"[CAM] 使用 {self.source_name}")
            return
        except Exception as e:
            print(f"[CAM] 未啟用 Picamera2（{e}），改試 USB 鏡頭...")

        cap = cv2.VideoCapture(0)
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, FRAME_WIDTH)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, FRAME_HEIGHT)
        if not cap.isOpened():
            raise RuntimeError("找不到可用的 CSI 或 USB 鏡頭，請檢查排線與權限。")
        self._cap = cap
        self.source_name = "OpenCV VideoCapture(0) (USB)"
        print(f"[CAM] 使用 {self.source_name}")

    def _capture_loop(self):
        encode_params = [int(cv2.IMWRITE_JPEG_QUALITY), JPEG_QUALITY]
        while not self._stop.is_set():
            frame = None
            if self._picam is not None:
                # Picamera2 的 RGB888 記憶體排列對應 OpenCV BGR，若紅藍顛倒請補 cvtColor
                frame = self._picam.capture_array()
            elif self._cap is not None:
                ok, frm = self._cap.read()
                if ok:
                    frame = frm

            if frame is None:
                time.sleep(0.05)
                continue

            ok, buf = cv2.imencode(".jpg", frame, encode_params)
            if ok:
                with self._cond:
                    self.latest_jpeg = buf.tobytes()
                    self._cond.notify_all()
            time.sleep(0.02)

    def stream_generator(self):
        last_sent = None
        while not self._stop.is_set():
            with self._cond:
                self._cond.wait(timeout=1.0)
                data = self.latest_jpeg
            if data is None or data is last_sent:
                continue
            last_sent = data
            yield (
                b"--frame\r\n"
                b"Content-Type: image/jpeg\r\n\r\n" + data + b"\r\n"
            )

    def close(self):
        self._stop.set()
        self._thread.join(timeout=1.0)
        if self._picam is not None:
            self._picam.stop()
        if self._cap is not None:
            self._cap.release()


tm = TM1637(CLK_PIN, DIO_PIN, brightness=3)
display = DisplayController(tm)
camera = CameraBroadcaster()
app = Flask(__name__)


@app.route("/")
def index():
    return (
        f"<h3>Pi Desktop Commander Node ({camera.source_name})</h3>"
        "<img src='/video' style='max-width:100%; border:1px solid #ccc;' />"
    )


@app.route("/video")
def video_feed():
    return Response(
        camera.stream_generator(),
        mimetype="multipart/x-mixed-replace; boundary=frame",
    )


async def ws_handler(websocket):
    peer = websocket.remote_address
    print(f"[WS] 電腦端已連線：{peer}")
    try:
        async for raw in websocket:
            try:
                msg = json.loads(raw)
                text = str(msg.get("text", "    "))
                colon = bool(msg.get("colon", False))
                brightness = int(msg.get("brightness", 3))
                duration = float(msg.get("duration", 0))
                blink = bool(msg.get("blink", False))

                if duration > 0:
                    display.trigger_overlay(text, duration=duration, blink=blink)
                else:
                    display.set_normal(text, colon=colon, brightness=brightness)
            except Exception as e:
                print(f"[WS] 指令格式錯誤：{e}")
    except websockets.ConnectionClosed:
        print(f"[WS] 連線關閉：{peer}")


def run_ws_server():
    async def _main():
        async with websockets.serve(ws_handler, "0.0.0.0", WS_PORT):
            print(f"[WS] 控制埠監聽中：0.0.0.0:{WS_PORT}")
            await asyncio.Future()

    asyncio.run(_main())


if __name__ == "__main__":
    try:
        threading.Thread(target=run_ws_server, daemon=True).start()
        print(f"[HTTP] 影像串流：http://0.0.0.0:{HTTP_PORT}/video")
        app.run(host="0.0.0.0", port=HTTP_PORT, threaded=True, use_reloader=False)
    except KeyboardInterrupt:
        print("\n[SYS] 正在安全關閉...")
    finally:
        camera.close()
        display.close()
        GPIO.cleanup()
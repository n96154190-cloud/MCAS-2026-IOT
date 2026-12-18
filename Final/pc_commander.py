import asyncio
import ctypes
import datetime
import json
import math
import os
import queue
import sys
import threading
import time
import urllib.request
import cv2
import mediapipe as mp
from mediapipe.tasks import python as mp_tasks
from mediapipe.tasks.python import vision
import numpy as np
import psutil
import pyautogui
import websockets

# === 連線與參數設定 ===
PI_IP = "192.168.137.190"  # 對應你在 Pi 執行 hostname -I 得到的 IP
STREAM_URL = f"http://{PI_IP}:5000/video"
WS_URL = f"ws://{PI_IP}:8765"

LOCK_ENABLED = False      # 測試穩定後再改為 True 啟用離席鎖屏
AWAY_LOCK_SEC = 30.0      # 無人臉持續幾秒後鎖屏
PRIVACY_HOLD_SEC = 0.4    # 多張人臉持續幾秒觸發隱私盾
PRIVACY_COOLDOWN = 8.0    # 避免 Win+D 反覆彈回
GESTURE_HOLD_SEC = 0.4    # 手勢確認停留時間
PEACE_KEY = "nexttrack"   # 改成 "right" 可用於簡報翻頁
POMODORO_SEC = 25 * 60

# === MediaPipe Tasks 官方模型檔（首次執行自動下載到程式同層目錄）===
MODEL_DIR = os.path.dirname(os.path.abspath(__file__))
HAND_MODEL_PATH = os.path.join(MODEL_DIR, "hand_landmarker.task")
FACE_MODEL_PATH = os.path.join(MODEL_DIR, "blaze_face_short_range.tflite")
HAND_MODEL_URL = (
    "https://storage.googleapis.com/mediapipe-models/hand_landmarker/"
    "hand_landmarker/float16/1/hand_landmarker.task"
)
FACE_MODEL_URL = (
    "https://storage.googleapis.com/mediapipe-models/face_detector/"
    "blaze_face_short_range/float16/1/blaze_face_short_range.tflite"
)

# 21 個手部關鍵點連線（直接用 OpenCV 繪製，不依賴 mp.solutions.drawing_utils）
HAND_CONNECTIONS = [
    (0, 1), (1, 2), (2, 3), (3, 4),          # 拇指
    (0, 5), (5, 6), (6, 7), (7, 8),          # 食指
    (5, 9), (9, 10), (10, 11), (11, 12),     # 中指
    (9, 13), (13, 14), (14, 15), (15, 16),   # 無名指
    (13, 17), (17, 18), (18, 19), (19, 20),  # 小指
    (0, 17),                                 # 手掌側邊
]


def ensure_model(path: str, url: str):
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return
    print(f"[MODEL] 正在下載模型：{os.path.basename(path)} ...")
    try:
        urllib.request.urlretrieve(url, path)
        print(f"[MODEL] 下載完成：{path}")
    except Exception as e:
        if os.path.exists(path):
            os.remove(path)
        raise RuntimeError(
            f"模型下載失敗（{e}）。請確認電腦有連網，或手動下載放到：\n{path}\n來源：{url}"
        ) from e


class WindowsVolume:
    """封裝 pycaw（兼容新舊版本屬性差異），失敗時自動退回媒體鍵。"""
    def __init__(self):
        self.ep = None
        if sys.platform != "win32":
            return
        try:
            from ctypes import cast, POINTER
            from comtypes import CLSCTX_ALL
            from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

            speakers = AudioUtilities.GetSpeakers()
            if hasattr(speakers, "EndpointVolume"):
                self.ep = speakers.EndpointVolume
            else:
                interface = speakers.Activate(
                    IAudioEndpointVolume._iid_, CLSCTX_ALL, None
                )
                self.ep = cast(interface, POINTER(IAudioEndpointVolume))
        except Exception as e:
            print(f"[AUDIO] pycaw 未啟用（{e}），音量將改用媒體快捷鍵。")

    def step(self, delta: float):
        if self.ep is not None:
            cur = self.ep.GetMasterVolumeLevelScalar()
            nxt = max(0.0, min(1.0, cur + delta))
            self.ep.SetMasterVolumeLevelScalar(nxt, None)
            pct = int(round(nxt * 100))
            return f"U{pct:3d}"
        pyautogui.press("volumeup" if delta > 0 else "volumedown")
        return "U UP" if delta > 0 else "U dn"

    def toggle_mute(self):
        if self.ep is not None:
            muted = bool(self.ep.GetMute())
            self.ep.SetMute(not muted, None)
            if not muted:
                return "oFF "
            pct = int(round(self.ep.GetMasterVolumeLevelScalar() * 100))
            return f"U{pct:3d}"
        pyautogui.press("volumemute")
        return "oFF "


class LatestFrameReader:
    """背景持續讀流並只保留最新影格，消除 OpenCV 內部緩衝延遲。"""
    def __init__(self, url: str):
        self.url = url
        self._lock = threading.Lock()
        self._frame = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop.is_set():
            cap = cv2.VideoCapture(self.url)
            if not cap.isOpened():
                print(f"[CAM] 無法連線串流 {self.url}，2 秒後重試...")
                time.sleep(2.0)
                continue
            print("[CAM] 已接上 Pi 影像串流。")
            while not self._stop.is_set():
                ok, frm = cap.read()
                if not ok:
                    print("[CAM] 串流中斷，準備重連...")
                    break
                with self._lock:
                    self._frame = frm
            cap.release()
            time.sleep(1.0)

    def read(self):
        with self._lock:
            return None if self._frame is None else self._frame.copy()

    def close(self):
        self._stop.set()
        self._thread.join(timeout=1.0)


class PiDisplayClient:
    """非同步 WebSocket 背景派送執行緒，避免網路抖動卡住視覺迴圈。"""
    def __init__(self, url: str):
        self.url = url
        self._q = queue.Queue(maxsize=12)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def send(self, payload: dict):
        try:
            if self._q.full():
                self._q.get_nowait()
            self._q.put_nowait(payload)
        except (queue.Empty, queue.Full):
            pass

    def _run(self):
        async def _worker():
            while not self._stop.is_set():
                try:
                    async with websockets.connect(self.url, ping_interval=10) as ws:
                        print(f"[WS] 已連線至 Pi 控制端：{self.url}")
                        while not self._stop.is_set():
                            try:
                                msg = self._q.get_nowait()
                            except queue.Empty:
                                await asyncio.sleep(0.05)
                                continue
                            await ws.send(json.dumps(msg))
                except Exception as e:
                    print(f"[WS] 等待連線／重連（{e}）...")
                    await asyncio.sleep(2.0)

        asyncio.run(_worker())

    def close(self):
        self._stop.set()
        self._thread.join(timeout=1.0)


def _dist(a, b) -> float:
    return math.hypot(a.x - b.x, a.y - b.y)


def classify_gesture(lm):
    """以關鍵點相對距離判斷手勢，不受左右手或鏡像翻轉影響。"""
    wrist = lm[0]
    thumb_up = _dist(lm[4], lm[17]) > _dist(lm[3], lm[17]) * 1.12
    idx_up = _dist(wrist, lm[8]) > _dist(wrist, lm[6]) * 1.15
    mid_up = _dist(wrist, lm[12]) > _dist(wrist, lm[10]) * 1.15
    rng_up = _dist(wrist, lm[16]) > _dist(wrist, lm[14]) * 1.15
    pnk_up = _dist(wrist, lm[20]) > _dist(wrist, lm[18]) * 1.15

    if thumb_up and idx_up and mid_up and rng_up and pnk_up:
        return "PALM"
    if not thumb_up and not idx_up and not mid_up and not rng_up and not pnk_up:
        return "FIST"
    if idx_up and mid_up and not rng_up and not pnk_up:
        return "PEACE"
    if idx_up and not mid_up and not rng_up and not pnk_up:
        return "INDEX"
    if idx_up and mid_up and rng_up and not pnk_up:
        return "THREE"
    return None


def draw_hand(frame, hlm):
    h, w = frame.shape[:2]
    pts = [(int(lm.x * w), int(lm.y * h)) for lm in hlm]
    for a, b in HAND_CONNECTIONS:
        cv2.line(frame, pts[a], pts[b], (255, 255, 255), 2)
    for x, y in pts:
        cv2.circle(frame, (x, y), 4, (0, 200, 255), -1)


def draw_face(frame, det):
    bb = det.bounding_box
    cv2.rectangle(
        frame,
        (bb.origin_x, bb.origin_y),
        (bb.origin_x + bb.width, bb.origin_y + bb.height),
        (0, 255, 0),
        2,
    )


def main():
    ensure_model(HAND_MODEL_PATH, HAND_MODEL_URL)
    ensure_model(FACE_MODEL_PATH, FACE_MODEL_URL)

    hand_options = vision.HandLandmarkerOptions(
        base_options=mp_tasks.BaseOptions(model_asset_path=HAND_MODEL_PATH),
        running_mode=vision.RunningMode.VIDEO,
        num_hands=1,
        min_hand_detection_confidence=0.65,
        min_tracking_confidence=0.6,
    )
    face_options = vision.FaceDetectorOptions(
        base_options=mp_tasks.BaseOptions(model_asset_path=FACE_MODEL_PATH),
        running_mode=vision.RunningMode.VIDEO,
        min_detection_confidence=0.6,
    )

    hand_landmarker = vision.HandLandmarker.create_from_options(hand_options)
    face_detector = vision.FaceDetector.create_from_options(face_options)

    pyautogui.FAILSAFE = True
    volume = WindowsVolume()
    reader = LatestFrameReader(STREAM_URL)
    pi_disp = PiDisplayClient(WS_URL)

    # 狀態變數
    privacy_enabled = True
    pomodoro_end = None
    multi_face_since = None
    last_privacy_fire = 0.0
    no_face_since = None
    away_locked = False

    cur_gesture = None
    gesture_since = 0.0
    discrete_fired = False
    last_vol_step = 0.0
    last_telemetry_sent = 0.0
    last_ts_ms = -1
    status_note = "READY"

    print("[SYS] 快捷鍵：t=切換番茄鐘  p=隱私盾開關  q=退出")
    try:
        while True:
            frame = reader.read()
            if frame is None:
                time.sleep(0.05)
                continue

            now = time.monotonic()
            ts_ms = max(last_ts_ms + 1, int(now * 1000))
            last_ts_ms = ts_ms

            frame = cv2.flip(frame, 1)
            rgb = np.ascontiguousarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
            mp_image = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)

            # 1) 人臉偵測（防肩窺＋離席鎖屏）
            face_res = face_detector.detect_for_video(mp_image, ts_ms)
            face_count = len(face_res.detections) if face_res.detections else 0

            if face_res.detections:
                for det in face_res.detections:
                    draw_face(frame, det)

            if face_count >= 2 and privacy_enabled:
                if multi_face_since is None:
                    multi_face_since = now
                elif (
                    now - multi_face_since >= PRIVACY_HOLD_SEC
                    and now - last_privacy_fire >= PRIVACY_COOLDOWN
                ):
                    last_privacy_fire = now
                    status_note = "PRIVACY SHIELD!"
                    pi_disp.send({"text": "ALrt", "blink": True, "duration": 3.0})
                    pyautogui.hotkey("win", "d")
                    multi_face_since = None
            else:
                multi_face_since = None

            if face_count == 0:
                if no_face_since is None:
                    no_face_since = now
                elif (
                    LOCK_ENABLED
                    and not away_locked
                    and now - no_face_since >= AWAY_LOCK_SEC
                ):
                    away_locked = True
                    status_note = "AWAY LOCK"
                    pi_disp.send({"text": "IdLE", "duration": 4.0})
                    if sys.platform == "win32":
                        ctypes.windll.user32.LockWorkStation()
            else:
                no_face_since = None
                away_locked = False

            # 2) 手勢偵測
            hand_res = hand_landmarker.detect_for_video(mp_image, ts_ms)
            detected = None
            if hand_res.hand_landmarks:
                hlm = hand_res.hand_landmarks[0]
                draw_hand(frame, hlm)
                detected = classify_gesture(hlm)

            if detected != cur_gesture:
                cur_gesture = detected
                gesture_since = now
                discrete_fired = False
            elif detected is not None and now - gesture_since >= GESTURE_HOLD_SEC:
                if detected == "INDEX" and now - last_vol_step >= 0.45:
                    last_vol_step = now
                    label = volume.step(+0.06)
                    status_note = f"VOL + ({label.strip()})"
                    pi_disp.send({"text": label, "duration": 1.2})
                elif detected == "THREE" and now - last_vol_step >= 0.45:
                    last_vol_step = now
                    label = volume.step(-0.06)
                    status_note = f"VOL - ({label.strip()})"
                    pi_disp.send({"text": label, "duration": 1.2})
                elif not discrete_fired:
                    discrete_fired = True
                    if detected == "PALM":
                        pyautogui.press("playpause")
                        status_note = "PLAY / PAUSE"
                        pi_disp.send({"text": "PLAy", "duration": 1.5})
                    elif detected == "PEACE":
                        pyautogui.press(PEACE_KEY)
                        status_note = f"KEY: {PEACE_KEY}"
                        pi_disp.send({"text": "nESt", "duration": 1.2})
                    elif detected == "FIST":
                        label = volume.toggle_mute()
                        status_note = f"MUTE ({label.strip()})"
                        pi_disp.send({"text": label, "duration": 1.5})

            # 3) 定期派送副螢幕狀態（每 0.5 秒檢查一次）
            if now - last_telemetry_sent >= 0.5:
                last_telemetry_sent = now
                if pomodoro_end is not None:
                    remain = int(max(0, pomodoro_end - now))
                    if remain == 0:
                        pi_disp.send({"text": "d0nE", "blink": True, "duration": 4.0})
                        pomodoro_end = None
                    else:
                        mm, ss = divmod(remain, 60)
                        pi_disp.send(
                            {"text": f"{mm:02d}{ss:02d}", "colon": (remain % 2 == 0)}
                        )
                else:
                    slot = int(now // 4) % 3
                    if slot == 0:
                        dt = datetime.datetime.now()
                        pi_disp.send(
                            {
                                "text": dt.strftime("%H%M"),
                                "colon": (dt.second % 2 == 0),
                            }
                        )
                    elif slot == 1:
                        cpu = int(round(psutil.cpu_percent(interval=None)))
                        pi_disp.send({"text": f"C{cpu:3d}", "colon": False})
                    else:
                        ram = int(round(psutil.virtual_memory().percent))
                        pi_disp.send({"text": f"r{ram:3d}", "colon": False})

            # 預覽視窗疊加資訊
            hud = f"Faces:{face_count}  Gesture:{detected or '-'}  Shield:{'ON' if privacy_enabled else 'OFF'}"
            cv2.putText(frame, hud, (10, 26), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 0), 2)
            cv2.putText(frame, status_note, (10, 54), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 215, 255), 2)
            cv2.imshow("PC AI Commander (t:Pomodoro p:Shield q:Quit)", frame)

            key = cv2.waitKey(1) & 0xFF
            if key == ord("q"):
                break
            elif key == ord("p"):
                privacy_enabled = not privacy_enabled
                status_note = f"SHIELD {'ON' if privacy_enabled else 'OFF'}"
            elif key == ord("t"):
                if pomodoro_end is None:
                    pomodoro_end = now + POMODORO_SEC
                    status_note = "POMODORO 25:00"
                    pi_disp.send({"text": "2500", "colon": True, "duration": 1.0})
                else:
                    pomodoro_end = None
                    status_note = "TELEMETRY MODE"

    finally:
        reader.close()
        pi_disp.close()
        hand_landmarker.close()
        face_detector.close()
        cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
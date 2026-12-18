# Pi + PC 雙機協作 AI 桌面指揮官（實體副螢幕與無接觸控制）

本專案將 Raspberry Pi 4 Model B（8GB RAM）作為「獨立攝影機＋4 位數實體副螢幕」，透過區域網路將影像串流送至 Windows 電腦執行 MediaPipe 手勢與人臉辨識，並雙向同步系統狀態至實體 TM1637 七段顯示器。只需 4 條母對母杜邦線即可完成硬體接線，免麵包板、免電阻。

---

## 系統架構

| 節點 | 角色 | 主要技術 |
| :--- | :--- | :--- |
| Raspberry Pi 4B（邊緣端） | 擷取鏡頭影像、驅動 TM1637 顯示器 | `picamera2` / `OpenCV`、Flask MJPEG 串流（Port `5000`）、WebSocket Server（Port `8765`）、純 Python `RPi.GPIO` TM1637 驅動 |
| Windows 11 電腦（運算端） | MediaPipe 視覺推論、控制音量/媒體/隱私遮罩 | MediaPipe Tasks API（`HandLandmarker`、`FaceDetector`）、`pyautogui`、`pycaw`、`psutil`、WebSocket Client |

---

## 硬體需求與接線

### 準備器材
- Raspberry Pi 4 Model B（8GB RAM，作業系統：Raspberry Pi OS / Debian Trixie）
- CSI 排線鏡頭或 USB 鏡頭（不佔用杜邦線）
- **4 針 TM1637** 四位數七段顯示器模組（背面標示 `CLK`、`DIO`、`VCC`、`GND`）
- 母對母杜邦線 × 4
- Windows 11 電腦（需與樹莓派處於同一區域網路）

### TM1637 接線表（接在 Pi 4B 40-pin 排針）

| TM1637 腳位 | Pi 物理腳位 | 對應 BCM / 功能 | 說明 |
| :--- | :--- | :--- | :--- |
| `VCC` | Pin 17 | `3V3 power` | 建議優先使用 3.3V，讓邏輯電位維持在 GPIO 安全範圍 |
| `GND` | Pin 14 | `Ground` | 緊鄰 GPIO 23 上方 |
| `CLK` | Pin 16 | `GPIO 23` | 時脈訊號 |
| `DIO` | Pin 18 | `GPIO 24` | 資料訊號 |

> 若為高壓版藍/白光模組接 3.3V 後不亮或過暗，請先確認接線無誤後再評估供電方式。若使用 CSI 排線鏡頭，請務必斷電後再插入 `CAMERA` 插槽（靠近 3.5mm 音源孔與 HDMI 之間），切勿誤插 `DISPLAY`。

---

## 檔案結構

Raspberry Pi 端（範例路徑 `~/lab/MCAS-2026-IOT/Final`）：
- `pi_node.py` — 啟動 MJPEG 影像串流、WebSocket 控制埠與 TM1637 顯示控制器

Windows 電腦端（範例路徑 `C:\Users\ALHC\Desktop\final`）：
- `pc_commander.py` — 讀取串流、執行手勢與人臉辨識、控制系統並回傳顯示指令
- `hand_landmarker.task`（首次執行自動下載）
- `blaze_face_short_range.tflite`（首次執行自動下載）

---

## 環境安裝

### 1. Raspberry Pi 端（Debian Trixie）

先查詢並記下 Pi 的區網 IP（例如 Windows 行動熱點網段 `192.168.137.190`）：

```bash
hostname -I
```

建立可繼承系統套件的虛擬環境（避開 PEP 668 `externally-managed-environment` 限制），並使用相容 Trixie 的 `python3-rpi-lgpio` 與 `python3-opencv`：

```bash
sudo apt install -y python3-rpi-lgpio python3-venv python3-picamera2 python3-opencv
python3 -m venv --system-site-packages ~/pi_env
source ~/pi_env/bin/activate
pip install flask websockets
```

驗證套件皆可正常匯入（應印出 `OK`）：

```bash
python3 -c "import flask, websockets, cv2, RPi.GPIO, picamera2; print('OK')"
```

### 2. Windows 電腦端（PowerShell）

```powershell
pip install opencv-python mediapipe pyautogui psutil websockets pycaw comtypes
```

開啟 `pc_commander.py`，將 `PI_IP` 修改為實際查到的樹莓派 IP：

```python
PI_IP = "192.168.137.190"
```

---

## 啟動方式

1. **啟動 Raspberry Pi 端**
   ```bash
   source ~/pi_env/bin/activate
   cd ~/lab/MCAS-2026-IOT/Final
   python3 pi_node.py
   ```
   （也可不手動 `activate`，直接執行 `~/pi_env/bin/python3 pi_node.py`。）啟動後 TM1637 會先顯示 `HI`。

2. **確認影像串流**
   在電腦瀏覽器開啟 `http://<PI_IP>:5000`，確認鏡頭方向與亮度正常。

3. **啟動 Windows 電腦端**
   首次執行需保持連網以下載兩個 MediaPipe Tasks 模型檔：
   ```powershell
   cd C:\Users\ALHC\Desktop\final
   python pc_commander.py
   ```
   終端機顯示 `[WS] 已連線至 Pi 控制端` 且 TM1637 開始輪播時間 / CPU / RAM，即代表連線成功。

---

## 操作說明

### 手勢控制（單手追蹤，需維持 0.4 秒防誤觸）

| 代號 | 手勢比法 | 電腦動作 | TM1637 顯示 | 觸發模式 |
| :--- | :--- | :--- | :--- | :--- |
| `PALM` | 五指全張開（含大拇指） | 播放 / 暫停媒體（`playpause`） | `PLAy`（1.5 秒） | 單次觸發（需放下或換手勢重置） |
| `FIST` | 五指全握緊（含大拇指） | 靜音切換 | `oFF ` 或 `U`＋音量（1.5 秒） | 單次觸發（需放下或換手勢重置） |
| `INDEX` | 比 1（食指伸直，未檢查拇指） | 音量 +6% | `U`＋音量百分比（無 `pycaw` 則 `U UP`） | 按住每 0.45 秒連發 |
| `THREE` | 比 3（食/中/無名指伸直，未檢查拇指） | 音量 -6% | `U`＋音量百分比（無 `pycaw` 則 `U dn`） | 按住每 0.45 秒連發 |
| `PEACE` | 比 2（食/中指伸直，未檢查拇指） | 下一首（`nexttrack`，可改 `"right"` 翻簡報） | `nESt`（1.2 秒） | 單次觸發（需放下或換手勢重置） |

手勢判定採關鍵點相對距離比值，不受左右手或畫面鏡像影響：
- 大拇指：`dist(4, 17) > dist(3, 17) * 1.12`
- 其餘四指：`dist(指尖, 0) > dist(PIP 中關節, 0) * 1.15`（對應指尖 `8/12/16/20` 與關節 `6/10/14/18`）

### 人臉安全機制
- **防肩窺隱私盾（預設開啟）**：偵測到 2 張人臉以上持續 0.4 秒 → 執行 `Win + D` 縮回桌面，TM1637 閃爍 `ALrt`（3 秒），冷卻時間 8 秒。
- **離席自動鎖屏（預設關閉）**：將 `LOCK_ENABLED` 改為 `True` 後，無人臉持續 30 秒 → 鎖定 Windows 工作站，TM1637 顯示 `IdLE`（4 秒）。

### 常駐副螢幕輪播與預覽視窗快捷鍵
- 常駐模式每 4 秒輪播：**時間（`HH:MM`） → CPU（`C XX`） → RAM（`r XX`）**
- 預覽視窗快捷鍵：
  - `t`：切換 25 分鐘番茄鐘倒數（結束閃爍 `d0nE`） / 常駐輪播模式
  - `p`：開啟 / 關閉防肩窺隱私盾
  - `q`：結束程式

---

## 常見設定（`pc_commander.py`）

| 參數 | 預設值 | 說明 |
| :--- | :--- | :--- |
| `PI_IP` | `"192.168.137.190"` | 樹莓派區網 IP |
| `LOCK_ENABLED` | `False` | 是否啟用離席自動鎖屏 |
| `AWAY_LOCK_SEC` | `30.0` | 判定離席鎖屏秒數 |
| `PRIVACY_HOLD_SEC` | `0.4` | 多人臉觸發隱私盾持續秒數 |
| `PRIVACY_COOLDOWN` | `8.0` | 隱私盾觸發冷卻秒數 |
| `GESTURE_HOLD_SEC` | `0.4` | 手勢確認停留秒數 |
| `PEACE_KEY` | `"nexttrack"` | 比 2 對應按鍵（簡報可改 `"right"`） |
| `POMODORO_SEC` | `1500` | 番茄鐘倒數秒數（25 分鐘） |

---

## 疑難排解

- **`error: externally-managed-environment`**
  請勿直接對系統執行 `pip3 install`，改用 `python3 -m venv --system-site-packages ~/pi_env` 虛擬環境安裝。
- **`ModuleNotFoundError: No module named 'cv2'`**
  確認 Pi 終端機提示字元前方有出現 `(pi_env)`；若仍缺套件，請先執行 `sudo apt install -y python3-opencv`。
- **Debian Trixie 安裝 `python3-rpi.gpio` 移除 `python3-rpi-lgpio`**
  在 Debian Trixie 上請改裝回 `sudo apt install -y python3-rpi-lgpio`（保留相同 `import RPi.GPIO` 介面）。
- **`AttributeError: module 'mediapipe' has no attribute 'solutions'`**
  本版 `pc_commander.py` 已改採 MediaPipe Tasks API（`HandLandmarker` 與 `FaceDetector`），不依賴舊版 `mp.solutions`。
- **影像紅藍顏色顛倒**
  若使用 `picamera2` 出現偏藍畫面，在 `pi_node.py` 的 `capture_array()` 後加入 `frame = cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)`。
- **顯示器不亮或亂碼**
  檢查 `CLK`（Pin 16）與 `DIO`（Pin 18）是否接反，並確認杜邦線接點牢固後重新執行 `pi_node.py`。
- **電腦無法連線 Port `5000` / `8765`**
  確認兩台裝置在同一個區域網路並更新 `PI_IP`；若 Pi 有啟用 `ufw` 防火牆，可執行 `sudo ufw allow 5000,8765/tcp` 放行。
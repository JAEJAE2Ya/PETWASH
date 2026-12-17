"""실제 카메라 판정 프로그램: 페트병 오염 판정 → MQTT 전송 + 학습용 사진 수집

YOLOv7 모델(OpenVINO .xml, Colab 노트북 train_yolov7_pet.ipynb 가 만든 export/*.xml)로
컨베이어 위 페트병을 clean(오염없음) / contaminated(이물질) 로 판정한다.
전처리·후처리·RealSense 코드는 pet_yolov7/realtime_detect.py 에서 가져왔다.

하는 일
  1. 프레임마다 병을 검출하고, 앞 프레임의 박스와 이어 붙여 병마다 번호(bottle_id)를 준다 (추적).
     병끼리 겹치지 않는다는 전제(컨베이어 진동으로 분리)의 단순한 추적이다.
  2. 병이 판정선을 지나면, 그 병이 찍힌 프레임들의 점수를 평균 내서 한 번 판정한다.
     → MQTT petwash/camera/result 로 보낸다. 서버가 배치 집계에 쓰고, 제어 장치도 같은 토픽을 구독하면 된다.
  3. 학습용 사진을 모은다.
       주기       : 5초마다 1장 (병이 없는 화면은 건너뜀)
       헷갈린 병  : 평균 점수 < 0.6 (신뢰도 낮음) 이거나, 프레임별 판정이 바뀌어 적은 쪽이 30% 이상 (판정 바뀜)
                    → 그 병이 가장 애매하게 찍힌 프레임 1장
     사진은 먼저 이 PC의 data/camera_spool/ 에 저장하고, 별도 스레드가 서버(/api/images)로 올린 뒤 지운다.
     서버가 꺼져 있으면 쌓아 두었다가 다시 보낸다. 판정·전송은 사진 업로드를 기다리지 않는다.

설치 (PET 폴더에서, 한 번만)
  .\\.venv\\Scripts\\python.exe -m pip install -r requirements-camera.txt

실행 (PET 폴더에서)
  .\\.venv\\Scripts\\python.exe -m device.camera_client --model <모델 경로>\\yolov7_tiny_pet.xml --source 0
    --source  : 0, 1, ... (카메라 번호) / realsense (Intel RealSense 컬러, pyrealsense2 필요)
                / 영상 파일 / 사진 폴더 또는 *.jpg 패턴 (시험용, 파일 이름 끝의 숫자 순서로 읽음)
    --line    : 판정선. x:0.5 = 화면 가로 50% 위치의 세로선 (기본값, 병이 좌↔우로 지나갈 때), y:0.5 = 가로선
    --device  : GPU / CPU / NPU / AUTO (생략하면 GPU, 없으면 CPU)
    --no-show : 화면 없이 실행. 화면이 있으면 q 또는 Esc 로 종료
  .env 의 CAMERA_MODEL(모델 경로), SERVER_URL, MQTT_HOST, MQTT_PORT 를 기본값으로 쓴다.
"""
import argparse
import json
import logging
import os
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import cv2
import numpy as np
import paho.mqtt.client as mqtt
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

logging.basicConfig(level=logging.INFO, format="%(asctime)s cam %(levelname)s %(message)s")
log = logging.getLogger("cam")

MQTT_HOST = os.getenv("MQTT_HOST", "localhost")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
TOPIC_CAMERA = "petwash/camera/result"
TOPIC_BATCH = "petwash/control/batch"

LABELS = ("clean", "contaminated")  # 시스템에서 쓰는 이름 (모델의 dirty = contaminated)
COLORS = {"clean": (0, 200, 0), "contaminated": (0, 0, 255)}  # BGR


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def ipv4_localhost(url: str) -> str:
    """Windows 에서 localhost 는 IPv6(::1) 부터 시도한다. 서버(uvicorn 기본값)는 127.0.0.1 에만 열려 있어서
    요청마다 약 2초씩 늦어지므로 localhost 는 127.0.0.1 로 바꿔 쓴다."""
    p = urllib.parse.urlsplit(url)
    if p.hostname == "localhost":
        p = p._replace(netloc=p.netloc.replace("localhost", "127.0.0.1", 1))
    return urllib.parse.urlunsplit(p)


# ---------------------------------------------------------------------------
# 검출 (pet_yolov7/realtime_detect.py 의 letterbox·NMS 규칙과 같음)
# ---------------------------------------------------------------------------
def letterbox(img, new_hw, color=(114, 114, 114)):
    """비율을 유지한 채 (H, W) 안에 맞추고 남는 곳은 회색으로 채운다."""
    h, w = img.shape[:2]
    H, W = new_hw
    r = min(H / h, W / w)
    nw, nh = int(round(w * r)), int(round(h * r))
    if (nw, nh) != (w, h):
        img = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_LINEAR)
    dw, dh = (W - nw) / 2, (H - nh) / 2
    top, bottom = int(round(dh - 0.1)), int(round(dh + 0.1))
    left, right = int(round(dw - 0.1)), int(round(dw + 0.1))
    img = cv2.copyMakeBorder(img, top, bottom, left, right, cv2.BORDER_CONSTANT, value=color)
    return img, r, (left, top)


def preprocess(frame_bgr, new_hw):
    """BGR 프레임 -> (1, 3, H, W) float32 RGB 0~1."""
    img, r, pad = letterbox(frame_bgr, new_hw)
    x = img[:, :, ::-1].transpose(2, 0, 1)
    x = np.ascontiguousarray(x, dtype=np.float32)
    x /= 255.0
    return x[None], r, pad


def nms(boxes, scores, iou_thres):
    x1, y1, x2, y2 = boxes.T
    areas = (x2 - x1) * (y2 - y1)
    order = scores.argsort()[::-1]
    keep = []
    while order.size:
        i = order[0]
        keep.append(i)
        rest = order[1:]
        iw = np.clip(np.minimum(x2[i], x2[rest]) - np.maximum(x1[i], x1[rest]), 0, None)
        ih = np.clip(np.minimum(y2[i], y2[rest]) - np.maximum(y1[i], y1[rest]), 0, None)
        inter = iw * ih
        iou = inter / (areas[i] + areas[rest] - inter + 1e-9)
        order = rest[iou <= iou_thres]
    return np.array(keep, dtype=np.int64)


def postprocess(pred, r, pad, orig_hw, idx, conf_thres=0.35, iou_thres=0.45):
    """pred: (N, 5+nc) = [cx, cy, w, h, objectness, 클래스 확률...] (모델 입력 픽셀 기준)
    idx : (clean 클래스 번호, dirty 클래스 번호)

    반환: (M, 7) = [x1, y1, x2, y2, clean 점수, contaminated 점수, 높은 쪽 점수] (원본 프레임 픽셀 기준)
    점수 = objectness x 클래스 확률 (YOLOv7 과 같음).
    NMS 는 클래스 구분 없이 한다. 같은 병이 한 프레임에서 clean·dirty 박스 두 개로 나오면 추적이 꼬이기 때문이다.
    """
    empty = np.zeros((0, 7), dtype=np.float32)
    pred = pred[pred[:, 4] > conf_thres]
    if not len(pred):
        return empty
    sc = (pred[:, 5:] * pred[:, 4:5])[:, list(idx)]
    best = sc.max(1)
    m = best > conf_thres
    pred, sc, best = pred[m], sc[m], best[m]
    if not len(pred):
        return empty
    boxes = np.empty((len(pred), 4), dtype=np.float32)
    boxes[:, 0] = pred[:, 0] - pred[:, 2] / 2
    boxes[:, 1] = pred[:, 1] - pred[:, 3] / 2
    boxes[:, 2] = pred[:, 0] + pred[:, 2] / 2
    boxes[:, 3] = pred[:, 1] + pred[:, 3] / 2
    keep = nms(boxes, best, iou_thres)
    boxes, sc, best = boxes[keep], sc[keep], best[keep]
    # letterbox 되돌리기 -> 원본 좌표
    boxes[:, [0, 2]] -= pad[0]
    boxes[:, [1, 3]] -= pad[1]
    boxes /= r
    h, w = orig_hw
    boxes[:, [0, 2]] = boxes[:, [0, 2]].clip(0, w)
    boxes[:, [1, 3]] = boxes[:, [1, 3]].clip(0, h)
    return np.concatenate([boxes, sc, best[:, None]], 1).astype(np.float32)


def load_names(model_path):
    meta = Path(model_path).with_suffix(".json")
    if meta.exists():
        try:
            return list(json.loads(meta.read_text(encoding="utf-8"))["names"])
        except (KeyError, ValueError):
            pass
    return ["clean", "dirty"]


def default_device():
    import openvino as ov

    return "GPU" if "GPU" in ov.Core().available_devices else "CPU"


class Detector:
    """OpenVINO 로 YOLOv7 모델을 실행한다 (입력 크기가 고정된 모델만)."""

    def __init__(self, model_path, device="CPU", conf_thres=0.35, iou_thres=0.45, cache_dir=None):
        import openvino as ov

        core = ov.Core()
        if cache_dir:
            Path(cache_dir).mkdir(parents=True, exist_ok=True)
            core.set_property({"CACHE_DIR": str(cache_dir)})  # GPU/NPU 컴파일 결과 재사용
        model = core.read_model(str(model_path))
        ps = model.input(0).get_partial_shape()
        if ps.is_dynamic:
            raise ValueError("입력 크기가 고정된 모델이 필요합니다 (Colab export 단계에서 고정됨).")
        _, _, H, W = [d.get_length() for d in ps]
        self.input_hw = (H, W)
        t0 = time.perf_counter()
        self.compiled = core.compile_model(model, device, {"PERFORMANCE_HINT": "LATENCY"})
        self.compile_sec = time.perf_counter() - t0
        self.request = self.compiled.create_infer_request()
        self.output = self.compiled.output(0)
        names = load_names(model_path)
        self.idx = (names.index("clean") if "clean" in names else 0,
                    names.index("dirty") if "dirty" in names else 1)
        self.name = Path(model_path).name
        self.device = device
        self.conf_thres, self.iou_thres = conf_thres, iou_thres

    def __call__(self, frame_bgr):
        x, r, pad = preprocess(frame_bgr, self.input_hw)
        pred = self.request.infer({0: x})[self.output][0]
        return postprocess(pred, r, pad, frame_bgr.shape[:2], self.idx, self.conf_thres, self.iou_thres)


# ---------------------------------------------------------------------------
# 추적: 프레임마다 나온 박스를 같은 병끼리 이어 붙인다
# ---------------------------------------------------------------------------
def iou_matrix(a, b):
    """a (N,4), b (M,4) 박스 사이의 IoU (N, M)"""
    x1 = np.maximum(a[:, None, 0], b[None, :, 0])
    y1 = np.maximum(a[:, None, 1], b[None, :, 1])
    x2 = np.minimum(a[:, None, 2], b[None, :, 2])
    y2 = np.minimum(a[:, None, 3], b[None, :, 3])
    inter = np.clip(x2 - x1, 0, None) * np.clip(y2 - y1, 0, None)
    area_a = (a[:, 2] - a[:, 0]) * (a[:, 3] - a[:, 1])
    area_b = (b[:, 2] - b[:, 0]) * (b[:, 3] - b[:, 1])
    return inter / (area_a[:, None] + area_b[None, :] - inter + 1e-9)


def center(box):
    return np.array([(box[0] + box[2]) / 2, (box[1] + box[3]) / 2])


class Track:
    """추적 중인 병 1개"""

    def __init__(self, bottle_id, box):
        self.bottle_id = bottle_id
        self.box = box
        self.missed = 0          # 연속으로 못 찾은 프레임 수
        self.scores = []         # 프레임마다 (clean 점수, contaminated 점수)
        self.side = None         # 판정선 기준 어느 쪽에 있는지 (-1 / +1)
        self.decided = False
        self.worst_margin = float("inf")  # 가장 애매했던 프레임의 두 점수 차
        self.worst = None        # 그 프레임: (원본 프레임, 프레임 속 박스 목록, 시각)


class Tracker:
    """앞 프레임의 박스와 겹치는 정도(IoU)로 같은 병을 찾고, 안 겹치면 가까운 병(중심 거리)으로 찾는다."""

    def __init__(self, new_id, iou_thres=0.2, max_missed=8, max_dist=0.75):
        self.new_id = new_id          # 새 병 번호를 만드는 함수
        self.iou_thres = iou_thres
        self.max_missed = max_missed  # 이만큼 연속으로 안 보이면 화면을 벗어난 것으로 본다
        self.max_dist = max_dist      # 중심 거리 기준: 박스 대각선 길이의 몇 배까지 같은 병으로 보나
        self.tracks: list[Track] = []

    def update(self, boxes):
        """boxes (M,4) -> (박스마다 대응하는 Track 목록, 이번에 사라진 Track 목록)"""
        assigned = [None] * len(boxes)
        used = set()
        if self.tracks and len(boxes):
            tb = np.array([t.box for t in self.tracks])
            iou = iou_matrix(tb, boxes)
            pairs = sorted(((iou[i, j], i, j) for i in range(len(tb)) for j in range(len(boxes))
                            if iou[i, j] >= self.iou_thres), reverse=True)
            for _, i, j in pairs:
                if i not in used and assigned[j] is None:
                    assigned[j] = self.tracks[i]
                    used.add(i)
            for j in range(len(boxes)):  # IoU 로 못 찾은 박스: 가까운 병
                if assigned[j] is not None:
                    continue
                cj, best = center(boxes[j]), None
                for i, t in enumerate(self.tracks):
                    if i in used:
                        continue
                    d = float(np.linalg.norm(center(t.box) - cj))
                    limit = self.max_dist * float(np.hypot(t.box[2] - t.box[0], t.box[3] - t.box[1]))
                    if d <= limit and (best is None or d < best[0]):
                        best = (d, i)
                if best:
                    assigned[j] = self.tracks[best[1]]
                    used.add(best[1])
        matched = set(used)
        for i, t in enumerate(self.tracks):
            if i not in matched:
                t.missed += 1
        for j in range(len(boxes)):
            if assigned[j] is None:
                assigned[j] = Track(self.new_id(), boxes[j])
                self.tracks.append(assigned[j])
            else:
                assigned[j].box = boxes[j]
                assigned[j].missed = 0
        gone = [t for t in self.tracks if t.missed > self.max_missed]
        self.tracks = [t for t in self.tracks if t.missed <= self.max_missed]
        return assigned, gone


# ---------------------------------------------------------------------------
# 학습용 사진: data/camera_spool/ 에 먼저 저장 → 서버로 업로드 → 지움
# ---------------------------------------------------------------------------
def post_multipart(url, fields, file_field, filename, data, timeout=5.0):
    """multipart/form-data POST (표준 라이브러리만 사용). 2xx 가 아니면 urllib.error.HTTPError"""
    boundary = uuid.uuid4().hex
    body = bytearray()
    for name, value in fields.items():
        body += (f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n').encode()
        body += value.encode("utf-8") + b"\r\n"
    body += (f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
             "Content-Type: image/jpeg\r\n\r\n").encode()
    body += data + b"\r\n" + f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(url, data=bytes(body), method="POST",
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status


class Uploader:
    """학습용 사진: 먼저 이 PC 의 spool 폴더에 저장(저장 스레드) → 서버로 올리고 지움(업로드 스레드).
    판정 루프는 사진을 대기열에 넣기만 하고 기다리지 않는다.
    종료할 때 대기열의 사진은 모두 spool 에 저장한다. 서버에 못 올린 사진은 남아 있다가 다음 실행 때 올라간다.
    json 파일을 사진보다 나중에 쓰므로, json 이 있으면 사진도 다 쓴 것이다."""

    RETRY_S = 5.0

    def __init__(self, server_url, spool_dir, jpeg_quality=95):
        self.url = server_url.rstrip("/") + "/api/images"
        self.spool = Path(spool_dir)
        self.spool.mkdir(parents=True, exist_ok=True)
        self.quality = jpeg_quality
        self.q = queue.Queue(maxsize=100)
        self.wake = threading.Event()      # 새 사진이 spool 에 들어오면 업로드 스레드를 깨운다
        self.stopping = threading.Event()
        self.lock = threading.Lock()
        self.server_down = False
        self.uploaded = 0
        self.pending = sum(1 for _ in self.spool.glob("*.json"))  # 아직 서버에 없는 사진 (이전 실행분 포함)
        self.writer = threading.Thread(target=self._write_loop, name="spool-writer", daemon=True)
        self.sender = threading.Thread(target=self._send_loop, name="uploader", daemon=True)

    def start(self):
        self.writer.start()
        self.sender.start()

    def _count(self, n):
        with self.lock:
            self.pending = max(0, self.pending + n)

    def put(self, image_id, frame, meta) -> bool:
        try:
            self.q.put_nowait((image_id, frame, meta))
        except queue.Full:
            log.warning("사진 저장 대기열이 가득 차서 %s 를 건너뜁니다", image_id)
            return False
        self._count(+1)
        return True

    def _write_loop(self):
        while True:
            item = self.q.get()
            if item is None:  # close() 가 넣은 끝 표시: 앞의 사진은 모두 저장됨
                return
            try:
                self.write_spool(*item)
                self.wake.set()
            except Exception:  # 디스크 오류 등: 이 사진만 건너뛰고 계속
                log.exception("사진 저장 실패: %s", item[0])
                self._count(-1)

    def _send_loop(self):
        while not self.stopping.is_set():
            self.wake.clear()
            try:
                ok = self.upload_all()
            except Exception:
                log.exception("사진 업로드 중 오류")
                ok = False
            if ok:
                self.wake.wait(1.0)
            else:
                self.stopping.wait(self.RETRY_S)  # 서버가 꺼져 있으면 5초 뒤 다시

    def close(self, timeout=30.0):
        """대기열의 사진을 모두 spool 에 저장하고, timeout 초 안에서 남은 사진을 올린다"""
        self.q.put(None)
        self.writer.join()
        self.stopping.set()
        self.sender.join()
        try:
            self.upload_all(deadline=time.monotonic() + timeout)
        except Exception:
            log.exception("사진 업로드 중 오류")

    def write_spool(self, image_id, frame, meta):
        ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, self.quality])
        if not ok:
            raise RuntimeError("JPEG 변환 실패")
        (self.spool / f"{image_id}.jpg").write_bytes(buf.tobytes())
        (self.spool / f"{image_id}.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")

    def upload_all(self, deadline=None) -> bool:
        """spool 의 사진을 오래된 것부터 올린다. 서버에 못 올리면 False.
        평소에는 종료 요청이 오면 멈추고, 종료 단계에서는 deadline 까지 올린다."""
        for meta_path in sorted(self.spool.glob("*.json")):
            if deadline is None and self.stopping.is_set():
                return True
            if deadline is not None and time.monotonic() > deadline:
                return True
            jpg = meta_path.with_suffix(".jpg")
            if not jpg.exists():
                meta_path.unlink(missing_ok=True)
                self._count(-1)
                continue
            meta = json.dumps(json.loads(meta_path.read_text(encoding="utf-8")))  # 전송은 ASCII JSON
            try:
                post_multipart(self.url, {"meta": meta}, "file", jpg.name, jpg.read_bytes())
            except urllib.error.HTTPError as e:
                if 400 <= e.code < 500:  # 다시 보내도 안 되는 사진 → rejected 폴더로 옮겨 두고 다음 것
                    detail = e.read().decode("utf-8", "replace")[:300]
                    log.error("서버가 사진 %s 를 거부했습니다 (%d): %s", jpg.name, e.code, detail)
                    rejected = self.spool / "rejected"
                    rejected.mkdir(exist_ok=True)
                    jpg.replace(rejected / jpg.name)
                    meta_path.replace(rejected / meta_path.name)
                    self._count(-1)
                    continue
                return self._failed(f"HTTP {e.code}")
            except (urllib.error.URLError, OSError) as e:
                return self._failed(str(getattr(e, "reason", e)))
            jpg.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            self.uploaded += 1
            self._count(-1)
            if self.server_down:
                self.server_down = False
                log.info("서버 연결 복구: 쌓인 사진을 다시 올립니다")
        return True

    def _failed(self, reason) -> bool:
        if not self.server_down:
            log.warning("서버에 사진을 올리지 못했습니다 (%s). %d초마다 다시 시도하고, 그동안 %s 에 쌓아 둡니다",
                        reason, self.RETRY_S, self.spool)
            self.server_down = True
        return False


# ---------------------------------------------------------------------------
# 입력 (카메라 / RealSense / 영상 파일 / 사진 폴더)
# ---------------------------------------------------------------------------
class FolderCapture:
    """사진 폴더나 *.jpg 패턴을 영상처럼 읽는다 (시험용). 파일 이름 끝의 숫자(프레임 번호) 순서로 읽는다."""

    def __init__(self, source, fps):
        p = Path(source)
        files = sorted(p.glob("*.jpg")) if p.is_dir() else sorted(p.parent.glob(p.name))

        def key(f):
            nums = re.findall(r"\d+", f.stem)
            return (int(nums[-1]) if nums else -1, f.name)

        self.files = sorted(files, key=key)
        if not self.files:
            sys.exit(f"사진을 찾을 수 없습니다: {source}")
        self.i = 0
        self.fps = fps
        log.info("사진 %d장을 영상처럼 읽습니다 (%s fps 기준)", len(self.files), fps)

    def read(self):
        while self.i < len(self.files):
            f = self.files[self.i]
            self.i += 1
            # cv2.imread 는 Windows 에서 한글 경로를 못 읽으므로 바이트로 읽어 디코딩한다
            img = cv2.imdecode(np.fromfile(str(f), dtype=np.uint8), cv2.IMREAD_COLOR)
            if img is not None:
                return True, img
        return False, None

    def get(self, prop):
        return self.fps if prop == cv2.CAP_PROP_FPS else 0.0

    def release(self):
        pass


class RealSenseCapture:
    """Intel RealSense 컬러 영상을 cv2.VideoCapture 처럼 읽는다 (pyrealsense2 필요). 깊이 스트림은 쓰지 않는다."""

    def __init__(self, size=(1920, 1080), fps=30, serial=None):
        try:
            import pyrealsense2 as rs
        except ImportError:
            sys.exit("pyrealsense2 가 없습니다. 설치: .venv\\Scripts\\python -m pip install pyrealsense2")
        if len(rs.context().query_devices()) == 0:
            sys.exit("RealSense 카메라를 찾을 수 없습니다. USB 3 포트에 연결됐는지 확인하세요.")
        self.pipeline = rs.pipeline()
        cfg = rs.config()
        if serial:
            cfg.enable_device(serial)
        w, h = size
        cfg.enable_stream(rs.stream.color, w, h, rs.format.bgr8, fps)
        try:
            profile = self.pipeline.start(cfg)
        except RuntimeError as e:
            sys.exit(f"RealSense 컬러 영상을 시작할 수 없습니다 ({w}x{h} {fps}fps): {e}")
        vsp = profile.get_stream(rs.stream.color).as_video_stream_profile()
        self.width, self.height, self.fps = vsp.width(), vsp.height(), vsp.fps()
        log.info("RealSense 컬러 %dx%d %dfps", self.width, self.height, self.fps)
        self.opened = True

    def read(self):
        try:
            frames = self.pipeline.wait_for_frames(5000)
        except RuntimeError:
            return False, None
        color = frames.get_color_frame()
        if not color:
            return False, None
        return True, np.asanyarray(color.get_data()).copy()  # SDK 버퍼는 다음 프레임에 덮어써지므로 복사

    def get(self, prop):
        return {cv2.CAP_PROP_FPS: self.fps}.get(prop, 0.0)

    def release(self):
        if self.opened:
            self.pipeline.stop()
            self.opened = False


def open_source(args):
    """(입력, 저장된 영상·사진인지) 를 돌려준다. 저장된 입력은 프레임 번호로 시간을 센다."""
    src = args.source
    if src.lower().startswith("realsense"):
        serial = src.split(":", 1)[1] if ":" in src else None
        return RealSenseCapture(tuple(args.cam_size), args.cam_fps, serial), False
    if src.isdigit():
        idx = int(src)
        cap = cv2.VideoCapture(idx, cv2.CAP_DSHOW) if sys.platform == "win32" else cv2.VideoCapture(idx)
        if not cap.isOpened():
            cap = cv2.VideoCapture(idx)
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, args.cam_size[0])
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, args.cam_size[1])
        if not cap.isOpened():
            sys.exit(f"카메라를 열 수 없습니다: {src}")
        return cap, False
    if "*" in src or Path(src).is_dir():
        return FolderCapture(src, args.fps), True
    cap = cv2.VideoCapture(src)
    if not cap.isOpened():
        sys.exit(f"영상을 열 수 없습니다: {src}")
    return cap, True


def parse_line(spec):
    """'y:0.5' -> (1, 0.5) / 'x:0.3' -> (0, 0.3)"""
    m = re.fullmatch(r"([xy]):(0?\.\d+|1(\.0*)?|0)", spec.strip().lower())
    if not m:
        raise argparse.ArgumentTypeError("판정선은 y:0.5 또는 x:0.5 처럼 씁니다 (0~1 비율)")
    return (1 if m.group(1) == "y" else 0), float(m.group(2))


# ---------------------------------------------------------------------------
# 판정 프로그램
# ---------------------------------------------------------------------------
class CameraClient:
    def __init__(self, args):
        self.args = args
        self.session = datetime.now().strftime("%Y%m%d-%H%M%S")  # 병 번호·사진 번호 앞부분
        self.n_bottles = 0
        self.last_decision_ts = None
        self.batch_id = None  # 서버에서 진행 중인 배치 (start/stop 명령으로 따라간다)
        self.stats = {"clean": 0, "contaminated": 0, "confused": 0, "periodic": 0, "dropped": 0, "unsent": 0}
        self.line_axis, self.line_pos = args.line

        device = args.device or default_device()
        self.detector = Detector(args.model, device, args.conf, args.iou, args.cache_dir)
        log.info("모델: %s  입력: %dx%d  장치: %s (컴파일 %.1fs)", self.detector.name,
                 self.detector.input_hw[1], self.detector.input_hw[0], device, self.detector.compile_sec)
        self.tracker = Tracker(self.new_bottle_id, max_missed=args.max_missed)
        self.uploader = Uploader(args.server, args.spool, args.jpeg_quality)

        self.mqtt_connected = False
        self.mqtt_fail_logged = False
        self.closing = False  # 종료 중에는 연결 끊김을 경고하지 않는다
        self.last_publish = None
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"petwash-camera-{self.session}")
        self.client.on_connect = self._on_connect
        self.client.on_connect_fail = self._on_connect_fail
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message

    def new_bottle_id(self) -> str:
        self.n_bottles += 1
        return f"P{self.session}-{self.n_bottles:05d}"

    def decision_ts(self) -> str:
        """판정 시각. 한 프레임에서 병 여러 개가 판정되면 시각이 같아지고, InfluxDB 는 시각·태그가 같은 점을
        하나로 합쳐 버리므로 앞 판정보다 1µs 씩 늦춰 겹치지 않게 한다."""
        t = datetime.now(timezone.utc)
        if self.last_decision_ts is not None and t <= self.last_decision_ts:
            t = self.last_decision_ts + timedelta(microseconds=1)
        self.last_decision_ts = t
        return t.isoformat()

    # ---- MQTT: 판정 전송, 배치 시작/종료 수신 ----
    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            log.error("MQTT 연결 실패: %s", reason_code)
            return
        self.mqtt_connected = True
        self.mqtt_fail_logged = False
        log.info("MQTT 연결됨 (%s:%d)", MQTT_HOST, MQTT_PORT)
        client.subscribe(TOPIC_BATCH, qos=1)

    def _on_connect_fail(self, client, userdata):
        if not self.mqtt_fail_logged:  # 재시도마다 찍지 않고 한 번만
            log.warning("MQTT 브로커(%s:%d)에 연결할 수 없습니다. 판정은 계속하지만 전송되지 않습니다 (자동 재시도)",
                        MQTT_HOST, MQTT_PORT)
            self.mqtt_fail_logged = True

    def _on_disconnect(self, client, userdata, flags, reason_code, properties):
        self.mqtt_connected = False
        if not self.closing:
            log.warning("MQTT 연결 끊김: %s (자동 재연결 시도)", reason_code)

    def _on_message(self, client, userdata, msg):
        try:
            m = json.loads(msg.payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if m.get("action") == "start":
            self.batch_id = m.get("batch_id")
            log.info("배치 시작: %s", self.batch_id)
        elif m.get("action") == "stop":
            log.info("배치 종료: %s", self.batch_id)
            self.batch_id = None

    def fetch_current_batch(self):
        """시작할 때 서버에 진행 중인 배치를 물어본다 (이미 시작된 배치를 놓치지 않게)"""
        try:
            with urllib.request.urlopen(self.args.server.rstrip("/") + "/api/state", timeout=3) as resp:
                batch = json.loads(resp.read().decode("utf-8")).get("batch")
        except (urllib.error.URLError, OSError, ValueError) as e:
            log.warning("서버에서 진행 중 배치를 가져오지 못했습니다 (%s). 다음 배치 시작 명령부터 따라갑니다", e)
            return
        if batch and batch.get("status") == "진행 중":
            self.batch_id = batch["batch_id"]
            log.info("진행 중인 배치: %s", self.batch_id)
        else:
            log.info("진행 중인 배치가 없습니다. 판정은 batch_id 없이 보냅니다")

    # ---- 병 판정 ----
    def decide(self, t: Track):
        """판정선을 지난 병: 프레임 점수 평균으로 한 번 판정 → MQTT 전송, 헷갈리면 사진 저장"""
        t.decided = True
        s = np.array(t.scores, dtype=np.float32)
        mean = s.mean(0)
        li = int(mean.argmax())
        label, conf = LABELS[li], float(mean[li])
        per_frame = s.argmax(1)
        flips = int((per_frame[1:] != per_frame[:-1]).sum())
        minority = float(min((per_frame == 0).sum(), (per_frame == 1).sum()) / len(per_frame))
        reasons = []
        if conf < self.args.low_conf:
            reasons.append("신뢰도 낮음")
        if minority >= self.args.flip_ratio:
            reasons.append("판정 바뀜")
        confused = "+".join(reasons) or None
        msg = {
            "ts": self.decision_ts(), "batch_id": self.batch_id, "label": label, "confidence": round(conf, 3),
            "bottle_id": t.bottle_id,
            "clean_score": round(float(mean[0]), 3), "contaminated_score": round(float(mean[1]), 3),
            "frames": len(s), "flips": flips, "minority_pct": round(minority * 100, 1),
            "confused": confused, "model": self.detector.name,
        }
        info = self.client.publish(TOPIC_CAMERA, json.dumps(msg, ensure_ascii=False), qos=1)
        if info.rc == mqtt.MQTT_ERR_SUCCESS:
            self.last_publish = info
        else:  # 브로커 연결이 없으면 보내지 못한다 (지난 판정은 실시간 제어에 쓸모가 없으므로 다시 보내지 않음)
            self.stats["unsent"] += 1
        self.stats[label] += 1
        if confused and t.worst is not None:
            frame, dets, ts = t.worst
            self.save_image(f"{t.bottle_id}-q", frame, dets, ts, confused, t.bottle_id)
            self.stats["confused"] += 1
        t.worst = None  # 프레임 복사본 메모리 해제
        log.info("병 %s: %s %.2f (프레임 %d, 바뀜 %d회)%s", t.bottle_id, label, conf, len(s), flips,
                 f" / 헷갈림: {confused}" if confused else "")

    def save_image(self, image_id, frame, dets, ts, reason, bottle_id):
        h, w = frame.shape[:2]
        self.uploader.put(image_id, frame, {
            "image_id": image_id, "ts": ts, "batch_id": self.batch_id, "reason": reason,
            "bottle_id": bottle_id, "width": w, "height": h, "model": self.detector.name, "detections": dets,
        })

    @staticmethod
    def det_info(d, t: Track) -> dict:
        return {
            "bottle_id": t.bottle_id, "label": LABELS[int(d[5] > d[4])], "score": round(float(d[6]), 3),
            "clean_score": round(float(d[4]), 3), "contaminated_score": round(float(d[5]), 3),
            "box": [round(float(v), 1) for v in d[:4]],
        }

    # ---- 메인 루프 ----
    def run(self):
        args = self.args
        self.fetch_current_batch()
        self.client.connect_async(MQTT_HOST, MQTT_PORT, keepalive=30)
        self.client.loop_start()  # 브로커가 끊겨도 자동 재연결
        self.uploader.start()
        cap, recorded = open_source(args)
        fps = cap.get(cv2.CAP_PROP_FPS) or args.fps
        frame_no, next_periodic = 0, 0.0
        fps_ema, t_prev = None, time.perf_counter()
        log.info("판정선 %s=%.2f, 사진: %.0f초마다 + 헷갈린 병 (점수 < %.2f 또는 바뀜 >= %.0f%%)",
                 "y" if self.line_axis else "x", self.line_pos, args.save_interval, args.low_conf,
                 args.flip_ratio * 100)
        try:
            while True:
                ok, frame = cap.read()
                if not ok:
                    break
                frame_no += 1
                # 저장된 영상·사진은 처리 속도와 상관없이 프레임 번호로 시간을 센다
                now = frame_no / fps if recorded else time.monotonic()
                ts = now_iso()
                dets = self.detector(frame)
                tracks, gone = self.tracker.update(dets[:, :4])
                self.stats["dropped"] += sum(1 for t in gone if not t.decided)  # 판정선을 안 지나고 사라진 병
                det_list = [self.det_info(d, t) for d, t in zip(dets, tracks)]
                line_px = self.line_pos * frame.shape[0 if self.line_axis else 1]
                for d, t in zip(dets, tracks):
                    if t.decided:
                        continue
                    t.scores.append((float(d[4]), float(d[5])))
                    margin = abs(float(d[4]) - float(d[5]))
                    if margin < t.worst_margin:
                        t.worst_margin = margin
                        t.worst = (frame.copy(), det_list, ts)
                    side = 1 if center(d[:4])[self.line_axis] >= line_px else -1
                    if t.side is not None and side != t.side:
                        self.decide(t)
                    t.side = side
                if len(dets) and now >= next_periodic:
                    self.save_image(f"{self.session}-{frame_no:07d}-p", frame, det_list, ts, "주기", None)
                    self.stats["periodic"] += 1
                    next_periodic = now + args.save_interval

                if not args.no_show:
                    t_now = time.perf_counter()
                    fps_now = 1.0 / max(t_now - t_prev, 1e-6)
                    t_prev = t_now
                    fps_ema = fps_now if fps_ema is None else 0.9 * fps_ema + 0.1 * fps_now
                    if self.show(frame, dets, tracks, line_px, fps_ema):
                        break
        except KeyboardInterrupt:
            log.info("종료 요청")
        finally:
            cap.release()
            cv2.destroyAllWindows()
            self.shutdown()

    def show(self, frame, dets, tracks, line_px, fps) -> bool:
        """판정 화면. q/Esc 를 누르면 True"""
        view = frame.copy()
        h, w = view.shape[:2]
        lw = max(2, round((h + w) / 2 * 0.003))
        for d, t in zip(dets, tracks):
            label = LABELS[int(d[5] > d[4])]
            p1, p2 = (int(d[0]), int(d[1])), (int(d[2]), int(d[3]))
            cv2.rectangle(view, p1, p2, COLORS[label], lw, cv2.LINE_AA)
            text = f"{t.bottle_id[-5:]} {label[:5]} {d[6]:.2f}" + (" OK" if t.decided else "")
            cv2.putText(view, text, (p1[0], max(p1[1] - 8, 20)), cv2.FONT_HERSHEY_SIMPLEX, lw / 3,
                        COLORS[label], max(lw - 1, 1), cv2.LINE_AA)
        if self.line_axis:
            cv2.line(view, (0, int(line_px)), (w, int(line_px)), (0, 255, 255), lw)
        else:
            cv2.line(view, (int(line_px), 0), (int(line_px), h), (0, 255, 255), lw)
        s = self.stats
        hud = [f"FPS {fps:4.1f}  batch {self.batch_id or '-'}  MQTT {'OK' if self.mqtt_connected else 'X'}",
               f"clean {s['clean']}  contaminated {s['contaminated']}  confused {s['confused']}",
               f"saved {s['periodic'] + s['confused']}  upload pending {self.uploader.pending}"]
        for i, line in enumerate(hud):
            y = 40 + i * 36
            cv2.putText(view, line, (10, y), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (0, 0, 0), 5, cv2.LINE_AA)
            cv2.putText(view, line, (10, y), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (255, 255, 255), 2, cv2.LINE_AA)
        if self.args.display_width and w > self.args.display_width:
            k = self.args.display_width / w
            view = cv2.resize(view, None, fx=k, fy=k, interpolation=cv2.INTER_AREA)
        cv2.imshow("PETWASH camera (q: quit)", view)
        key = cv2.waitKey(1) & 0xFF
        return key == 27 or (key < 128 and chr(key).lower() == "q")

    def shutdown(self):
        s = self.stats
        log.info("판정 %d병 (clean %d, contaminated %d), 헷갈린 병 %d, 판정선 전에 사라진 병 %d",
                 s["clean"] + s["contaminated"], s["clean"], s["contaminated"], s["confused"], s["dropped"])
        if s["unsent"]:
            log.warning("MQTT 브로커 연결이 없어 보내지 못한 판정: %d병", s["unsent"])
        log.info("사진 저장 %d장 (주기 %d, 헷갈림 %d). 서버로 올리는 중...",
                 s["periodic"] + s["confused"], s["periodic"], s["confused"])
        self.uploader.close(timeout=30)
        if self.uploader.pending:
            log.warning("서버에 못 올린 사진 %d장이 %s 에 남아 있습니다 (다음 실행 때 올라갑니다)",
                        self.uploader.pending, self.uploader.spool)
        else:
            log.info("사진 업로드 완료 (이번 실행 %d장)", self.uploader.uploaded)
        if self.last_publish is not None:
            try:
                self.last_publish.wait_for_publish(timeout=3)  # 마지막 판정이 브로커에 도착할 때까지
            except (RuntimeError, ValueError):
                pass
        self.closing = True
        self.client.disconnect()
        self.client.loop_stop()


def main():
    ap = argparse.ArgumentParser(description="PETWASH 카메라 판정 프로그램 (판정 → MQTT, 학습용 사진 → 서버)")
    ap.add_argument("--model", default=os.getenv("CAMERA_MODEL"),
                    help="Colab 이 만든 OpenVINO 모델 .xml (같은 이름의 .json 에 클래스 이름). 기본값: .env 의 CAMERA_MODEL")
    ap.add_argument("--source", default="0", help="카메라 번호 / realsense[:시리얼] / 영상 파일 / 사진 폴더나 *.jpg 패턴")
    ap.add_argument("--device", help="CPU / GPU / NPU / AUTO (생략하면 GPU, 없으면 CPU)")
    ap.add_argument("--conf", type=float, default=0.35, help="검출 점수 기준")
    ap.add_argument("--iou", type=float, default=0.45, help="NMS IoU 기준")
    ap.add_argument("--line", type=parse_line, default="x:0.5", help="판정선 (x:0.5 = 가로 50%% 위치 세로선, y:0.5 = 가로선)")
    ap.add_argument("--save-interval", type=float, default=5.0, help="주기 사진 간격(초)")
    ap.add_argument("--low-conf", type=float, default=0.6, help="헷갈림 기준 1: 평균 점수가 이보다 낮으면")
    ap.add_argument("--flip-ratio", type=float, default=0.3, help="헷갈림 기준 2: 적은 쪽 판정 프레임 비율이 이 이상이면")
    ap.add_argument("--max-missed", type=int, default=8, help="이만큼 연속으로 안 보이면 병이 화면을 벗어난 것으로 본다(프레임)")
    ap.add_argument("--server", default=os.getenv("SERVER_URL", "http://127.0.0.1:8000"), help="PETWASH 서버 주소")
    ap.add_argument("--spool", default=str(ROOT / "data" / "camera_spool"), help="업로드 전 사진을 쌓아 두는 폴더")
    ap.add_argument("--jpeg-quality", type=int, default=95)
    ap.add_argument("--cam-size", type=int, nargs=2, metavar=("W", "H"), default=(1920, 1080), help="카메라 해상도")
    ap.add_argument("--cam-fps", type=int, default=30, help="RealSense 프레임률")
    ap.add_argument("--fps", type=float, default=10.0, help="사진 폴더를 읽을 때 1초로 칠 프레임 수")
    ap.add_argument("--display-width", type=int, default=1280, help="화면 표시 폭 (0 = 원본)")
    ap.add_argument("--no-show", action="store_true", help="화면 없이 실행")
    ap.add_argument("--cache-dir", default=str(ROOT / "data" / "ov_cache"), help="OpenVINO 컴파일 캐시 폴더")
    args = ap.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if not args.model:
        ap.error("--model 을 지정하거나 .env 에 CAMERA_MODEL 을 넣으세요")
    if not Path(args.model).exists():
        ap.error(f"모델 파일이 없습니다: {args.model}")
    if not (0 < args.low_conf < 1 and 0 < args.flip_ratio <= 0.5 and args.save_interval > 0):
        ap.error("--low-conf 는 0~1, --flip-ratio 는 0~0.5, --save-interval 은 0보다 커야 합니다")
    args.server = ipv4_localhost(args.server)
    CameraClient(args).run()


if __name__ == "__main__":
    main()

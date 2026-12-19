"""
camera.py - face detection + recognition for Srijana, using the ESP32-CAM or a laptop / USB webcam.
NEW: keeps the latest picture so Srijana can show it to Gemini ("what is this?").

Install:   pip install opencv-python numpy requests
The two model files download AUTOMATICALLY the first time the camera starts
(needs internet once, about 40 MB). They are saved next to this file.

Faces are saved in the "faces" folder as photos named after the person
(faces/Rabin.jpg). You can add them by hand, or press the "Add face" button in Srijana
while the person looks at the camera. Only add people who agree to it. Face data stays on this laptop.

Test on its own:  python camera.py   (press q in the window to quit)
"""
import os
import re
import socket
import threading
import time
import urllib.request

import cv2
import numpy as np
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
DETECTOR = os.path.join(HERE, "face_detection_yunet_2023mar.onnx")
RECOGNIZER = os.path.join(HERE, "face_recognition_sface_2021dec.onnx")
FACES_DIR = os.path.join(HERE, "faces")
UNKNOWN_DIR = os.path.join(HERE, "unknown_faces")   # photos of faces that are not saved (security log)
UNKNOWN_EVERY = 4.0      # save at most one unknown-face photo every N seconds
UNKNOWN_KEEP = 200       # keep only the newest N photos
BASE = "https://github.com/opencv/opencv_zoo/raw/main/models/"
MODEL_URLS = {
    DETECTOR: BASE + "face_detection_yunet/face_detection_yunet_2023mar.onnx",
    RECOGNIZER: BASE + "face_recognition_sface/face_recognition_sface_2021dec.onnx",
}
# ESP32-CAM address used by "python camera.py". Empty ("") = laptop webcam.
CAM_URL = "http://srijana-cam.local/capture"
HINT_IPS = ["10.211.62.52"]   # main ESP32 IP: the camera is searched on the same Wi-Fi network

FOUND_HOST = {"v": ""}   # where the ESP32-CAM was really found (srijana.py reads this for camlight / camfan / flash)

MATCH = 0.363        # cosine score above this = same person (lower = more matches, more mistakes)
COSINE = getattr(cv2, "FaceRecognizerSF_FR_COSINE", 0)


def ensure_models(log=print):
    """Download the two model files if they are missing."""
    for path, url in MODEL_URLS.items():
        if os.path.exists(path) and os.path.getsize(path) > 100_000:
            continue
        log(f"camera: downloading {os.path.basename(path)} ...")
        tmp = path + ".part"
        try:
            urllib.request.urlretrieve(url, tmp)
            if os.path.getsize(tmp) < 100_000:
                raise RuntimeError("the downloaded file is too small")
            os.replace(tmp, path)
        except Exception as e:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise RuntimeError(f"could not download {os.path.basename(path)} ({e}). "
                               f"Download it by hand from {url} into {HERE}")


def read_image(path):
    return cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)


def clean_name(name):
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name or "").strip(" .")[:30]


def _is_cam(host, timeout=1.0):
    """True if http://host/status answers like the ESP32-CAM sketch (its JSON has "camlight")."""
    try:
        r = requests.get(f"http://{host}/status", timeout=(timeout, 2))
        return r.status_code == 200 and "camlight" in r.text
    except Exception:
        return False


def find_cam(url, hint_ips=(), log=print):
    """Return the host (name or IP) where the ESP32-CAM answers, or "".
    1) the address you configured, 2) its .local name resolved to an IP,
    3) a scan of the Wi-Fi network that the main ESP32 is on (same first three numbers)."""
    m = re.match(r"https?://([^/:]+)", url or "")
    host = m.group(1) if m else ""
    if host:
        if _is_cam(host, 2):
            return host
        try:                                           # Windows is often slow/unreliable with ".local" names
            ip = socket.gethostbyname(host)
            if ip != host and _is_cam(ip, 2):
                return ip
        except OSError:
            pass
    log("camera: not found at the configured address - scanning the Wi-Fi network ...")
    from concurrent.futures import ThreadPoolExecutor
    prefixes = []
    for ip in hint_ips or ():
        if ip and re.match(r"^\d+\.\d+\.\d+\.\d+$", ip):
            prefixes.append(ip.rsplit(".", 1)[0])
    if host and re.match(r"^\d+\.\d+\.\d+\.\d+$", host):
        prefixes.append(host.rsplit(".", 1)[0])
    for prefix in dict.fromkeys(prefixes):
        candidates = [f"{prefix}.{i}" for i in range(1, 255)]
        with ThreadPoolExecutor(max_workers=64) as ex:
            for candidate, ok in zip(candidates, ex.map(lambda h: _is_cam(h, 0.7), candidates)):
                if ok:
                    return candidate
    return ""


class HttpCam:
    """Reads pictures from the ESP32-CAM (http://<ip>/capture). Works like cv2.VideoCapture."""

    def __init__(self, url):
        self.url, self.s = url, requests.Session()

    def isOpened(self):
        try:
            return self.s.get(self.url, timeout=5).status_code == 200
        except Exception:
            return False

    def read(self):
        for _ in range(6):                       # a few missed pictures are fine
            try:
                r = self.s.get(self.url, timeout=4)
                img = cv2.imdecode(np.frombuffer(r.content, np.uint8), cv2.IMREAD_COLOR)
                if img is not None:
                    return True, img
            except Exception:
                pass
            time.sleep(0.3)
        return False, None

    def release(self):
        self.s.close()


class FaceCamera:
    """Runs the camera in a background thread.
    on_change(names)  is called when the list of visible people changes ("Unknown" = face not saved).
    on_status(text)   is called with "downloading", "loading", "on", "off" or "error: ...".
    """

    def __init__(self, on_change=None, on_status=None, index=0, every=None, hold=3.0, preview=False, fallback=None, hint_ips=None, on_unknown=None):
        """index    = a webcam number (0, 1, ...) or the ESP32-CAM address "http://<ip>/capture"
        fallback = webcam number to use if the ESP32-CAM does not answer (None = no fallback)
        every    = look for faces in every Nth picture (default: every picture for the ESP32-CAM, because it is
                   slow (about 1 picture a second), every 3rd picture for a normal webcam)"""
        self.on_change, self.on_status = on_change, on_status
        self.on_unknown = on_unknown        # called with the saved photo path when an unknown face is stored
        self.last_unknown = 0.0
        self.index, self.hold, self.preview, self.fallback = index, hold, preview, fallback
        self.hint_ips = hint_ips or []
        self.every = every if every else (1 if isinstance(index, str) else 3)
        self.source = ""                    # what is being used: "ESP32-CAM" or "webcam N"
        self.seen = {}                      # name -> last time seen
        self.known = {}                     # name -> face fingerprint
        self.stop_flag = threading.Event()
        self.thread = None
        self.failed = False
        self.request = None                 # pending "add face" request
        self.frame = None                   # NEW: latest camera picture

    # ---------- control ----------
    def start(self):
        self.failed = False
        self.stop_flag.clear()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_flag.set()

    def running(self):
        return self.thread is not None and self.thread.is_alive()

    def present(self):
        """People seen during the last `hold` seconds (stops flicker when a face is missed for a frame)."""
        now = time.time()
        return sorted(n for n, t in list(self.seen.items()) if now - t < self.hold)

    def snapshot(self, max_side=768):
        """NEW: latest camera picture as a small JPEG (small = fast upload to Gemini)."""
        f = self.frame
        if f is None:
            return None
        h, w = f.shape[:2]
        s = max_side / max(h, w)
        if s < 1:
            f = cv2.resize(f, (int(w * s), int(h * s)))
        ok, buf = cv2.imencode(".jpg", f, [cv2.IMWRITE_JPEG_QUALITY, 85])
        return buf.tobytes() if ok else None

    def enroll(self, name, timeout=8):
        """Save the face that is in front of the camera right now under `name`. Returns (ok, message)."""
        name = clean_name(name)
        if not name or name.lower() == "unknown":
            return False, "Please type a proper name."
        if not self.running() or self.request is not None:
            return False, "Turn the camera on first (and wait for it to say watching)."
        req = {"name": name, "done": threading.Event(), "result": None}
        self.request = req
        if not req["done"].wait(timeout):
            self.request = None
            return False, "The camera did not answer in time. Try again."
        return req["result"]

    # ---------- helpers ----------
    def _status(self, text):
        if self.on_status:
            self.on_status(text)

    def _faces(self, img):
        h, w = img.shape[:2]
        self.detector.setInputSize((w, h))
        _, faces = self.detector.detect(img)
        return [] if faces is None else list(faces)

    def _embed(self, img, face):
        return self.recognizer.feature(self.recognizer.alignCrop(img, face))

    def _who(self, feature):
        best, name = MATCH, "Unknown"
        for n, f in list(self.known.items()):
            score = self.recognizer.match(feature, f, COSINE)
            if score > best:
                best, name = score, n
        return name

    def _save_unknown(self, frame, face):
        """Store a photo of an unknown face (throttled) and tell srijana.py."""
        now = time.time()
        if now - self.last_unknown < UNKNOWN_EVERY:
            return
        self.last_unknown = now
        try:
            os.makedirs(UNKNOWN_DIR, exist_ok=True)
            stamp = time.strftime("%Y%m%d_%H%M%S")
            ok, buf = cv2.imencode(".jpg", frame)
            if not ok:
                return
            path = os.path.join(UNKNOWN_DIR, f"unknown_{stamp}.jpg")
            buf.tofile(path)
            x, y, w, h = face[:4].astype(int)
            m = int(0.3 * max(w, h))                               # a little margin around the face
            crop = frame[max(0, y - m):y + h + m, max(0, x - m):x + w + m]
            ok, cbuf = cv2.imencode(".jpg", crop) if crop.size else (False, None)
            if ok:
                cbuf.tofile(os.path.join(UNKNOWN_DIR, f"unknown_{stamp}_face.jpg"))
            files = sorted(f for f in os.listdir(UNKNOWN_DIR) if f.lower().endswith(".jpg"))
            for old in files[:-UNKNOWN_KEEP]:
                try:
                    os.remove(os.path.join(UNKNOWN_DIR, old))
                except OSError:
                    pass
            if self.on_unknown:
                self.on_unknown(path)
        except Exception as e:
            print("camera: could not save unknown face:", e, flush=True)

    def _load(self):
        self._status("downloading")
        ensure_models()
        self._status("loading")
        self.detector = cv2.FaceDetectorYN.create(DETECTOR, "", (320, 320), 0.8)
        self.recognizer = cv2.FaceRecognizerSF.create(RECOGNIZER, "")
        self.known = {}
        os.makedirs(FACES_DIR, exist_ok=True)
        for file in sorted(os.listdir(FACES_DIR)):
            if not file.lower().endswith((".jpg", ".jpeg", ".png")):
                continue
            img = read_image(os.path.join(FACES_DIR, file))
            faces = self._faces(img) if img is not None else []
            if faces:
                biggest = max(faces, key=lambda f: f[2] * f[3])
                self.known[os.path.splitext(file)[0]] = self._embed(img, biggest)
            else:
                print("camera: no face found in", file)
        print("camera: known faces:", ", ".join(self.known) or "none")

    def _do_enroll(self, req, frame, faces):
        try:
            if not faces:
                req["result"] = (False, "I can't see a face. Look straight at the camera and try again.")
            elif len(faces) > 1:
                req["result"] = (False, "I see more than one face. Only the person to add should be in front of the camera.")
            elif faces[0][2] < 90:
                req["result"] = (False, "Move closer to the camera and try again.")
            else:
                name = req["name"]
                self.known[name] = self._embed(frame, faces[0])
                os.makedirs(FACES_DIR, exist_ok=True)
                ok, buf = cv2.imencode(".jpg", frame)
                buf.tofile(os.path.join(FACES_DIR, name + ".jpg"))
                self.seen.pop("Unknown", None)
                req["result"] = (True, f"Saved {name}'s face. I will recognise them from now on.")
        except Exception as e:
            req["result"] = (False, f"Could not save the face: {e}")
        finally:
            self.request = None
            req["done"].set()

    def _webcam(self, index):
        self.source = f"webcam {index}"
        return cv2.VideoCapture(index, cv2.CAP_DSHOW) if os.name == "nt" else cv2.VideoCapture(index)

    # ---------- main loop ----------
    def _run(self):
        cam = None
        try:
            self._load()
            cam = None
            if isinstance(self.index, str):          # a web address = the ESP32-CAM
                self._status("searching")
                host = find_cam(self.index, self.hint_ips, log=lambda m: print(m, flush=True))
                if host:
                    FOUND_HOST["v"] = host
                    print(f"camera: ESP32-CAM found at {host}", flush=True)
                    url = f"http://{host}/capture"
                else:
                    url = self.index
                cam = HttpCam(url)
                if cam.isOpened():
                    self.source = "ESP32-CAM"
                else:
                    cam.release()
                    cam = None
                    if self.fallback is None:
                        raise RuntimeError("could not open the camera (is the ESP32-CAM on and on the same Wi-Fi?)")
                    print("camera: the ESP32-CAM did not answer - using the laptop webcam instead", flush=True)
                    self.every = 3
                    cam = self._webcam(self.fallback)
            else:
                cam = self._webcam(self.index)
            if not cam.isOpened():
                raise RuntimeError("could not open the camera")
            print(f"camera: using {self.source}", flush=True)
            self._status("on")
            count, last, boxes = 0, None, []
            while not self.stop_flag.is_set():
                ok, frame = cam.read()
                if not ok:
                    raise RuntimeError("the camera stopped sending pictures")
                count += 1
                self.frame = frame                                         # NEW: keep the latest picture
                if count % self.every == 0 or self.request is not None:   # check every few frames to stay fast
                    faces = self._faces(frame)
                    if self.request is not None:
                        self._do_enroll(self.request, frame, faces)
                    boxes = []
                    for f in faces:
                        name = self._who(self._embed(frame, f))
                        self.seen[name] = time.time()
                        if name == "Unknown":
                            self._save_unknown(frame, f)
                        x, y, w, h = f[:4].astype(int)
                        boxes.append((x, y, w, h, name))
                    now = self.present()
                    if now != last:
                        last = now
                        if self.on_change:
                            self.on_change(now)
                if self.preview:
                    for x, y, w, h, name in boxes:
                        cv2.rectangle(frame, (x, y), (x + w, y + h), (0, 200, 0), 2)
                        cv2.putText(frame, name, (x, y - 8), cv2.FONT_HERSHEY_SIMPLEX,
                                    0.7, (0, 200, 0), 2)
                    cv2.imshow("Srijana camera - " + self.source + " (q to close)", frame)
                    if cv2.waitKey(1) & 0xFF == ord("q"):
                        break
                else:
                    time.sleep(0.01 if isinstance(self.index, str) else 0.1)   # webcam: ~10 pictures/s is plenty; saves CPU
        except Exception as e:
            self.failed = True
            print(f"camera ERROR: {type(e).__name__}: {e}", flush=True)
            self._status(f"error: {type(e).__name__}: {e}")
        finally:
            if cam is not None:
                cam.release()
            if self.preview:
                cv2.destroyAllWindows()
            req = self.request
            if req is not None:
                req["result"] = (False, "The camera stopped.")
                req["done"].set()
                self.request = None
            self.seen.clear()
            self.frame = None
            if self.on_change:
                self.on_change([])
            if not self.failed:
                self._status("off")


if __name__ == "__main__":
    fc = FaceCamera(on_change=lambda n: print("I can see:", n or "no one"),
                    on_status=lambda s: print("status:", s), preview=True,
                    index=CAM_URL if CAM_URL else 0,
                    fallback=None, hint_ips=HINT_IPS)
    fc.start()
    while fc.running():
        time.sleep(0.2)
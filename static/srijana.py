"""
Srijana - bilingual (English / Nepali) voice assistant with push-to-talk, a face-recognising camera
and a visual explainer ("show it something and it explains it").

Extra install for Nepali voice output:   pip install gTTS
Extra install for the smooth animations: pip install pillow
Extra install for voice recognition:     pip install sherpa-onnx numpy   (keep voice_id.py in the same folder)
Extra install for the camera:            pip install opencv-python numpy (keep camera.py in the same folder;
                                         the two face models download by themselves the first time,
                                         faces are saved in the "faces" folder)
(English voice still uses pyttsx3, Nepali voice needs internet.)

SPEED-UPS in this version:
  * the English voice engine stays running in the background (no 1-2 s start-up per reply)
  * Gemini answers without the "thinking" delay and with a short output limit
  * voice identification runs at the same time as speech recognition
  * the "what is this?" question is answered with ONE Gemini call (picture + question)
"""
import atexit
import html
import json
import math
import os
import queue
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import datetime
import tkinter as tk
import webbrowser
import urllib.parse
import requests
import pyttsx3
import speech_recognition as sr
import customtkinter as ctk
from PIL import Image, ImageDraw, ImageFilter, ImageTk
from google import genai
from google.genai import types
import voice_id
import esp_audio
import esp_find
import miniaudio
import extras

# The camera is optional. If OpenCV or camera.py is missing, everything else still works.
try:
    import camera
    CAMERA_ERROR = ""
except Exception as _e:
    camera = None
    CAMERA_ERROR = f"{type(_e).__name__}: {_e}"

# ================= CONFIGURATION =================
ESP_IP = "10.211.62.52"   # main ESP32 (mic, speaker, display, GPS, beeper, lights, fan). Empty = simulate
ESP_CAM_IP = ""   # no ESP32-CAM: the laptop camera is used
AUTO_FIND_ESP = True      # True = find the ESP32 boards by themselves when the hotspot changes their IP address
MIC_SOURCE = "laptop"     # "esp"    = INMP441 microphone on the main ESP32 only
                          # "cam"    = INMP441 microphone on the ESP32-CAM only
                          # "laptop" = laptop / USB microphone only
                          # "auto"   = main ESP32 mic, else ESP32-CAM mic, else the laptop microphone
MIC_DEVICE_INDEX = None    # laptop microphone number. None = Windows default. Run  python mic_test.py  to find the right number
USE_ESP_SPEAKER = False   # True = Srijana talks through the ESP32 speaker instead of the laptop speaker
BEEP_ON_UNKNOWN = True    # beep when the camera sees a face that is not saved
MODELS = ["gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-2.5-flash-lite", "gemini-2.5-flash"]
DEFAULT_CITY = "Pokhara"  # fallback if no location can be found
MIN_ENERGY = 150
LOCATION_REFRESH = 120    # seconds between location updates
USE_ESP_GPS = True        # use the GPS module on the ESP32 (falls back to Windows / IP if there is no fix)
MANUAL_LOCATION = (28.211228, 83.978777)    # (lat, lon) to force a fixed position, or None = automatic
PTT_MAX_SECONDS = 30      # longest push-to-talk recording
MAX_REPLY_TOKENS = 600    # room for tool calls; replies are still kept short by the prompt
FAST_ENGLISH_VOICE = True # False = old method (new voice program for every reply: slower but safest)

# Camera settings
CAMERA_SOURCE = "laptop"  # "esp"    = ESP32-CAM only
                          # "laptop" = laptop / USB webcam only
                          # "auto"   = ESP32-CAM if it answers, otherwise the laptop webcam
LAPTOP_CAMERA_INDEX = 0   # 0 = first webcam, 1 = second webcam (try 1 for an external USB camera)
ESP_CAM_URL = f"http://{ESP_CAM_IP}/capture" if ESP_CAM_IP else ""
FACE_LIGHT_ON = True      # turn the study light on when a person appears in front of the camera
FACE_LIGHT_OFF_AFTER = 20 # turn it off again when nobody has been in view for this many seconds (0 = never turn it off)
USE_FACE_AS_SPEAKER = True  # if the voice is not recognised, use the face's name (match your enrolled voice names)
AUTO_START_CAMERA = True  # start the camera (and download the face models the first time) when Srijana opens

# Security
SECURITY_ARMED = True     # True = an unknown face / a call for help sets off the alarm (button "Armed" switches it)
UNKNOWN_CONFIRM = 6       # the unknown face must be seen this many times ...
UNKNOWN_WINDOW = 30       # ... within this many seconds (stops false alarms from one bad frame)
UNKNOWN_CONFIRM_SECONDS = 1.5   # an unknown face must stay in view this long before the alarm starts (stops one-frame mistakes)
UNKNOWN_ALARM_WITH_KNOWN = True  # True = alarm even if a saved person is also in view; False = only when no saved person is in view
ALARM_KEY = ""            # same as ALARM_KEY in the main ESP32 sketch ("" = none)

# Speech recognition language codes
LANGS = {"en": "en-IN", "ne": "ne-NP"}
SPEECH_LANG = "en-IN / ne-NP"

# Wake words: English and Nepali
WAKE_EN = re.compile(r"^hey\s+(?:sh?rijana|sirjana)\b")
WAKE_NE = re.compile(r"^(?:हे|हेय|ए|ऐ)\s*(?:श्रीजना|सृजना|सिर्जना|श्रिजना|स्रिजना)")
DEV = re.compile(r"[\u0900-\u097F]")     # Devanagari characters
LAT = re.compile(r"[A-Za-z]")

try:
    client = genai.Client(http_options=types.HttpOptions(timeout=20000))   # 20 s limit: it can no longer hang forever
except Exception:
    client = genai.Client()
rec = sr.Recognizer()
rec.operation_timeout = 8      # the Google speech service can no longer hang forever
rec.pause_threshold = 0.6
rec.non_speaking_duration = 0.4
rec.dynamic_energy_threshold = False
ui = queue.Queue()


mic_choice = {"v": None, "t": 0}


def _port_open(host, port):
    try:
        socket.create_connection((host, port), timeout=1.5).close()
        return True
    except OSError:
        return False


def cam_host():
    return (camera.FOUND_HOST["v"] if camera else "") or ESP_CAM_IP


def esp_mic_reachable():
    return bool(ESP_IP) and _port_open(ESP_IP, 81)


def cam_mic_reachable():
    h = cam_host()
    return bool(h) and _port_open(h, 84)


def new_mic():
    """Returns the microphone to use, following MIC_SOURCE (see the settings at the top)."""
    if MIC_SOURCE == "laptop":
        return sr.Microphone(device_index=MIC_DEVICE_INDEX)
    if MIC_SOURCE == "esp":
        return esp_audio.EspMic(ESP_IP) if ESP_IP else sr.Microphone(device_index=MIC_DEVICE_INDEX)
    if MIC_SOURCE == "cam":
        return esp_audio.EspMic(cam_host(), 84) if cam_host() else sr.Microphone(device_index=MIC_DEVICE_INDEX)
    # "auto": main ESP32 mic, then ESP32-CAM mic, then the laptop mic (looked for again every 30 s)
    now = time.time()
    if mic_choice["v"] not in ("esp", "cam") and now - mic_choice["t"] > 30:
        mic_choice["t"] = now
        found = "esp" if esp_mic_reachable() else "cam" if cam_mic_reachable() else "laptop"
        if found != mic_choice["v"]:
            print(f"microphone: using the {dict(esp='main ESP32 INMP441', cam='ESP32-CAM INMP441', laptop='laptop')[found]} microphone", flush=True)
        mic_choice["v"] = found
    if mic_choice["v"] == "esp":
        return esp_audio.EspMic(ESP_IP)
    if mic_choice["v"] == "cam":
        return esp_audio.EspMic(cam_host(), 84)
    return sr.Microphone(device_index=MIC_DEVICE_INDEX)


def esp_watchdog():
    """Phone hotspots change IP addresses. If the main ESP32 stops answering, look for it again."""
    global ESP_IP
    while True:
        try:
            if not (ESP_IP and esp_find.is_board("main", ESP_IP, 2.0)):
                ip = esp_find.find("main", ESP_IP, log=lambda m: print(m, flush=True))
                if ip and ip != ESP_IP:
                    print(f"main ESP32 is now at {ip} (was {ESP_IP or 'unknown'})", flush=True)
                    ESP_IP = ip
                    mic_choice["v"], mic_choice["t"] = None, 0
                    ui.put(("__ESP__", True))
        except Exception as e:
            print("ESP32 search error:", e, flush=True)
        time.sleep(15)


if AUTO_FIND_ESP:
    print("Looking for the ESP32 on the Wi-Fi...", flush=True)
    ESP_IP = esp_find.find("main", ESP_IP, log=lambda m: print(m, flush=True)) or ESP_IP


histories = {}                          # one conversation per speaker (None = unknown)
enrolling = {"active": False}
mic_lock = threading.Lock()
job = {"id": 0}                         # Stop increases this; older work is then dropped
light = {"on": False}
listening = {"on": True}
stats = {"commands": 0, "start": time.time()}
lang_mode = {"v": "auto"}               # auto | english | nepali
ptt = {"active": False}
ptt_stop = threading.Event()
net_warn = {"t": 0}
cam = {"obj": None, "names": [], "status": "off"}   # camera object, the people it sees, its status
alarm = {"on": False, "type": "", "why": "", "t": 0}
armed = {"on": SECURITY_ARMED}
unknown_hits = []                       # times an unknown face was stored recently

# Current position (updated by update_location)
place = {"lat": None, "lon": None, "name": DEFAULT_CITY, "source": "default", "time": 0}

SYSTEM = (
    "You are Srijana, a friendly voice assistant. Keep answers to 1-3 "
    "short sentences. Use tools for the light, weather, location, date/time, and the camera. "
    "If no city is given for weather, use the user's current location. "
    "Never mix languages in one reply. "
    "Only change a light, fan or device when the user clearly asks. Use the device \"all\" only when the user says all / every / everything. Never turn anything off by yourself. "
    "When explaining something shown to the camera you may use up to 4 short sentences. "
    "When a recognised speaker tells you something lasting about themselves or how they "
    "want to be answered, save it with remember_fact. "
    "For current facts or news, use web_search. To send an email or Telegram message, call send_email or send_telegram, "
    "read the draft back, and call confirm_send only after the user says yes."
)

# One language per reply, chosen from what the user spoke
LANG_RULES = {
    "en": ("LANGUAGE RULE: The user is speaking English. Reply ONLY in English. "
           "Never use Nepali or any Devanagari characters, even if earlier messages were Nepali."),
    "ne": ("LANGUAGE RULE: The user is speaking Nepali. Reply ONLY in Nepali using Devanagari script "
           "(नेपाली). Do not reply in English. Translate tool results (weather, time, place names, "
           "light status) into Nepali and write place names in Devanagari. Keep it short and easy to speak."),
}
RETRY = {
    "en": "Please answer again, ONLY in English, with no Nepali or Devanagari characters.",
    "ne": "कृपया फेरि उत्तर दिनुहोस्, केवल नेपाली भाषामा (देवनागरी लिपिमा), अंग्रेजी प्रयोग नगरी।",
}
YES = {"en": "Yes?", "ne": "हजुर?"}
NOTHING = {"en": "Sorry, I have nothing to say.", "ne": "माफ गर्नुहोस्, मसँग भन्नको लागि केही छैन।"}
TOO_MANY = {"en": "Sorry, that took too many steps.", "ne": "माफ गर्नुहोस्, यसमा धेरै चरण लाग्यो।"}
ERR = {"en": "Sorry, something went wrong.", "ne": "माफ गर्नुहोस्, केही समस्या आयो।"}

TOOLS = [types.Tool(function_declarations=[
    {"name": "control_light",
     "description": "Turn the LED light on or off, toggle it, or check its state.",
     "parameters": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["on", "off", "toggle", "status"]}},
         "required": ["action"]}},
    {"name": "control_device",
     "description": "Turn a device on or off. Devices: study, bedroom, kitchen, hall, porch, garden, desk (lights), "
                    "fan, motor, camlight (light on the camera board), camfan (fan on the camera board), "
                    "flash (camera flash LED), buzzer (beeper), all (every light and the fan).",
     "parameters": {"type": "object", "properties": {
         "name": {"type": "string", "enum": ["study", "bedroom", "kitchen", "hall", "porch", "garden", "desk",
                                              "fan", "motor", "camlight", "camfan", "flash", "buzzer", "all"]},
         "action": {"type": "string", "enum": ["on", "off", "toggle", "status"]}},
         "required": ["name", "action"]}},
    {"name": "get_weather",
     "description": "Get the current weather for a city. Leave city empty to use the user's current location.",
     "parameters": {"type": "object", "properties": {"city": {"type": "string"}}}},
    {"name": "get_location",
     "description": "Get the user's current physical location (place name and GPS coordinates).",
     "parameters": {"type": "object", "properties": {}}},
    {"name": "get_datetime", "description": "Get the current local date and time.",
     "parameters": {"type": "object", "properties": {}}},
    {"name": "see_faces",
     "description": "Say who is currently visible in front of the camera (known people by name).",
     "parameters": {"type": "object", "properties": {}}},
    {"name": "look_at_camera",       # NEW: visual explainer
     "description": "Look through the camera and explain whatever the user is showing or holding "
                    "(objects, text, plants, food, devices, scenes). Use when they ask what something is.",
     "parameters": {"type": "object", "properties": {"question": {"type": "string"}}}},
    {"name": "open_site",
     "description": "Open a social media platform or a search on it in the user's browser. "
                    "Platforms: youtube, reddit, x, instagram, facebook, tiktok, linkedin, whatsapp, "
                    "telegram, mastodon, bluesky, github.",
     "parameters": {"type": "object", "properties": {
         "platform": {"type": "string"}, "query": {"type": "string"}},
         "required": ["platform"]}},
    {"name": "youtube_search", "description": "Search YouTube and read back the top videos.",
     "parameters": {"type": "object", "properties": {"query": {"type": "string"}},
                    "required": ["query"]}},
    {"name": "reddit_top", "description": "Read the top posts of a subreddit.",
     "parameters": {"type": "object", "properties": {"subreddit": {"type": "string"}},
                    "required": ["subreddit"]}},
    {"name": "mastodon_trending", "description": "Read currently trending posts on Mastodon.",
     "parameters": {"type": "object", "properties": {}}},
    {"name": "remember_fact",
     "description": "Save a lasting fact or preference about the person speaking now.",
     "parameters": {"type": "object", "properties": {"fact": {"type": "string"}},
                    "required": ["fact"]}},
    {"name": "forget_me",
     "description": "Erase what is remembered about the person speaking now. Set voice_too to also "
                    "delete their voice profile.",
     "parameters": {"type": "object", "properties": {"voice_too": {"type": "boolean"}}}},
])]

TOOLS = TOOLS + extras.DECLARATIONS      # web search, Gmail, Telegram, WhatsApp

# ================= BACKEND & TOOLS =================
LED_STATES = {"Listening": "listening", "Recording...": "listening", "Thinking...": "thinking",
              "Speaking...": "speaking", "Mic Muted": "idle"}
led_queue = queue.Queue()


def set_led(status):
    led_queue.put(LED_STATES.get(status, "idle"))


def led_worker():
    while True:
        state = led_queue.get()
        while not led_queue.empty():
            state = led_queue.get()
        if not ESP_IP:
            print("LED:", state)
            continue
        try:
            requests.get(f"http://{ESP_IP}/state/{state}", timeout=2)
            ui.put(("__ESP__", True))
        except Exception as e:
            ui.put(("__ESP__", False))
            print("Status LED error:", e)


def heartbeat_worker():
    # Keeps the ESP32 watchdog happy while this program is running
    while True:
        if ESP_IP:
            try:
                requests.get(f"http://{ESP_IP}/ping", timeout=2)
                if alarm["on"]:         # the ESP32 ignores this if it is already ringing
                    requests.get(f"http://{ESP_IP}/alarm", params={"type": alarm["type"], "why": alarm["why"]}, timeout=2)
            except Exception:
                pass
        time.sleep(2)


def send_idle():
    # Turn the status LEDs off when the program closes
    if ESP_IP:
        try:
            requests.get(f"http://{ESP_IP}/state/idle", timeout=1)
        except Exception:
            pass


atexit.register(send_idle)   # runs when the window closes or Ctrl+C is pressed


def apply_light(action):
    if action == "on":
        light["on"] = True
    elif action == "off":
        light["on"] = False
    elif action == "toggle":
        light["on"] = not light["on"]
    ui.put(("__LIGHT__", light["on"]))


def control_light(action):
    if alarm["on"]:
        return "The alarm is on. Disarm it first."
    if not ESP_IP:
        apply_light(action)
        return f"(simulated) Light is {'on' if light['on'] else 'off'}."
    try:
        res = requests.get(f"http://{ESP_IP}/{action}", timeout=5).text or "Done."
        apply_light(action)
        ui.put(("__ESP__", True))
        return res
    except Exception as e:
        ui.put(("__ESP__", False))
        return f"Could not reach the light: {e}"


def control_device(name, action):
    name = (name or "").lower()
    if alarm["on"]:
        return "The alarm is on. Disarm it first."
    cam_host = (camera.FOUND_HOST["v"] if camera else "") or ESP_CAM_IP     # where the camera was really found
    ip = cam_host if name in ("camlight", "camfan", "flash") else ESP_IP
    if not ip:
        return "(simulated) " + name + " " + action
    try:
        res = requests.get(f"http://{ip}/device", params={"name": name, "action": action}, timeout=5).text
        if name in ("study", "all"):
            apply_light(action if action in ("on", "off", "toggle") else "status")
        ui.put(("__ESP__", True))
        return res
    except Exception as e:
        return f"Could not reach the device: {e}"


def beep(n=1, ms=120):
    if ESP_IP:
        threading.Thread(target=lambda: _get(f"http://{ESP_IP}/beep", {"n": n, "ms": ms}), daemon=True).start()


def oled_text(msg):
    """Show a short message on the ESP32 display."""
    if ESP_IP and msg:
        threading.Thread(target=lambda: _get(f"http://{ESP_IP}/text", {"msg": msg[:150]}), daemon=True).start()


def _get(url, params):
    try:
        requests.get(url, params=params, timeout=3)
    except Exception:
        pass


# ================= SECURITY ALARM =================
HELP_STRONG = re.compile(r"\b(emergency|sound the alarm|trigger the alarm|security alert|call for help|call the police)\b"
                         r"|आपतकालीन|बचाउ\s*बचाउ|मद्दत\s*चाहियो", re.I)
HELP_SHORT = re.compile(r"\b(help|help me|help!|i need help|someone help)\b", re.I)


def is_help(text):
    t = (text or "").strip()
    n = len(t.split())
    if n <= 6 and HELP_STRONG.search(t):          # a real call for help is short
        return True
    return n <= 3 and bool(HELP_SHORT.search(t))   # "help me" yes, "help me write an email" no


def sys_push(**params):
    """Tell the ESP32 display what the laptop is doing (cam / voice / ai text)."""
    if ESP_IP:
        threading.Thread(target=lambda: _get(f"http://{ESP_IP}/sys", params), daemon=True).start()


def _cam_all_off():
    h = cam_host()
    if not h:
        return
    for n in ("camlight", "camfan", "flash"):
        try:
            requests.get(f"http://{h}/device", params={"name": n, "action": "off"}, timeout=3)
        except Exception:
            pass


def trigger_alarm(kind, why):
    """kind = "intruder" or "help". Everything goes off and the ESP32 beeper sounds until you press Disarm."""
    first = not alarm["on"]
    if kind == "intruder" and alarm["type"] == "help":
        kind = "help"                         # a help call is not downgraded
    alarm.update(on=True, type=kind, why=why, t=alarm["t"] if not first else time.time())
    if not first:
        return
    stop_speaking()
    light["on"] = False
    ui.put(("__LIGHT__", False))
    ui.put(("__ALARM__", (kind, why)))
    ui.put(("System", f"ALARM ({kind}): {why}. All lights and devices are off. Press Disarm to stop it."))

    def task():
        if ESP_IP:
            for _ in range(4):                # try a few times in case Wi-Fi blinks
                try:
                    requests.get(f"http://{ESP_IP}/alarm", params={"type": kind, "why": why}, timeout=3)
                    break
                except Exception:
                    time.sleep(0.5)
        else:
            print("ALARM (simulated):", kind, why)
        _cam_all_off()
    threading.Thread(target=task, daemon=True).start()


def disarm_alarm():
    if not alarm["on"]:
        return
    ok = not ESP_IP
    for _ in range(4):
        if not ESP_IP:
            break
        try:
            requests.get(f"http://{ESP_IP}/alarm", params={"type": "off", "key": ALARM_KEY}, timeout=3)
            ok = True
            break
        except Exception:
            time.sleep(0.5)
    if not ok:
        ui.put(("System", "Could not reach the ESP32 to switch the beeper off. Try again."))
        return
    alarm.update(on=False, type="", why="")
    unknown_hits.clear()
    ui.put(("__ALARM__", None))
    ui.put(("System", "Alarm disarmed. Lights and devices stay off until you turn them on."))


def on_unknown_face(path):
    """Camera thread: an unknown face was just photographed and saved."""
    ui.put(("System", f"Camera: unknown face saved ({os.path.basename(path)})."))
    return                                    # the alarm is now started by check_unknown() while the face is in view
    cobj = cam["obj"]
    if known_faces():                         # a saved person is in view: not an intruder
        unknown_hits.clear()
        return
    now = time.time()
    unknown_hits[:] = [t for t in unknown_hits if now - t < UNKNOWN_WINDOW]
    unknown_hits.append(now)
    if len(unknown_hits) >= UNKNOWN_CONFIRM:
        trigger_alarm("intruder", "unknown face")


def toggle_armed():
    armed["on"] = not armed["on"]
    unknown_hits.clear()
    on = armed["on"]
    armed_btn.configure(text="🛡 Armed" if on else "🛡 Off", fg_color="#16a34a" if on else "#374151",
                        hover_color="#15803d" if on else "#4b5563")
    ui.put(("System", "Security is " + ("armed: unknown faces set off the alarm." if on else "OFF: unknown faces are only saved.")))


def sys_worker():
    """Every few seconds tell the ESP32 display which parts are working."""
    while True:
        if ESP_IP:
            st = cam["status"]
            camtxt = "on" if st == "on" else "ERROR" if st.startswith("error") else "off" if st == "off" else "start"
            sys_push(cam=camtxt, voice="ok" if voice_id.ready() else "off")
        time.sleep(5)


# ================= CAMERA / FACES =================
def known_faces():
    return [n for n in cam["names"] if n != "Unknown"]


def face_name():
    # Name of a recognised person in front of the camera (used when the voice is not recognised)
    if USE_FACE_AS_SPEAKER:
        k = known_faces()
        return k[0] if k else None
    return None


def check_unknown(names):
    """Unknown face in view -> alarm (beeper keeps beeping, all lights off). Face gone -> alarm stops by itself."""
    if not armed["on"]:
        return
    if "Unknown" in names:
        cobj = cam["obj"]
        if alarm["on"] or not (cobj and cobj.known):          # no saved faces yet: everyone would look unknown
            return
        if not UNKNOWN_ALARM_WITH_KNOWN and known_faces():
            return

        def confirm():
            time.sleep(UNKNOWN_CONFIRM_SECONDS)
            if (armed["on"] and not alarm["on"] and "Unknown" in cam["names"]
                    and (UNKNOWN_ALARM_WITH_KNOWN or not known_faces())):
                trigger_alarm("intruder", "unknown face")
        threading.Thread(target=confirm, daemon=True).start()
    elif alarm["on"] and alarm["type"] == "intruder" and alarm["why"] == "unknown face":
        ui.put(("System", "The unknown person is gone: switching the beeper off."))
        threading.Thread(target=disarm_alarm, daemon=True).start()


face_light = {"auto": False, "seen": time.time()}     # auto = the light was switched on by the camera


def face_light_on():
    """A person appeared: switch the light on (only remembered as 'automatic' if it was off before)."""
    if light["on"] or alarm["on"]:
        return
    control_light("on")
    if light["on"]:
        face_light["auto"] = True


def face_light_worker():
    """Nobody in front of the camera for a while -> switch off the light that the camera switched on."""
    while True:
        time.sleep(1)
        try:
            if not light["on"]:
                face_light["auto"] = False
            if camera_running() and cam["names"]:
                face_light["seen"] = time.time()
            elif (FACE_LIGHT_OFF_AFTER > 0 and face_light["auto"] and light["on"] and not alarm["on"]
                  and camera_running() and time.time() - face_light["seen"] >= FACE_LIGHT_OFF_AFTER):
                face_light["auto"] = False
                control_light("off")
                ui.put(("System", "Nobody around: light switched off."))
        except Exception as e:
            print("face light error:", e, flush=True)


def on_faces(names):
    # Called from the camera thread whenever the list of visible people changes
    old = set(cam["names"])
    cam["names"] = names
    ui.put(("__CAM__", ", ".join(names) if names else "no one"))
    check_unknown(names)
    for n in names:
        if n in old or alarm["on"]:
            continue
        if n == "Unknown":
            ui.put(("System", "Camera: I see a face I don't know. Press ➕ Face to save it (the person must agree)."))
            oled_text("Unknown face")
            if BEEP_ON_UNKNOWN:
                beep(2, 100)
            if FACE_LIGHT_ON and not armed["on"]:       # with security armed, an unknown person sets off the alarm instead
                threading.Thread(target=face_light_on, daemon=True).start()
        else:
            ui.put(("System", f"Camera: I can see {n}."))
            oled_text(f"Hello {n}!")
            if FACE_LIGHT_ON:
                threading.Thread(target=face_light_on, daemon=True).start()


def on_cam_status(s):
    print("camera status:", s, flush=True)
    cam["status"] = s
    if s.startswith("error"):
        ui.put(("System", f"Camera {s}"))
        ui.put(("__CAM__", "error"))
    else:
        ui.put(("__CAM__", {"downloading": "downloading models…", "loading": "loading…", "searching": "finding ESP32-CAM…",
                            "on": "watching", "off": "off"}.get(s, s)))
    if s == "off" or s.startswith("error"):
        ui.put(("__CAMBTN__", False))


def camera_running():
    return bool(cam["obj"] and cam["obj"].running())


def see_faces():
    if not camera_running():
        return "The camera is off."
    names = cam["names"]
    if not names:
        return "I can't see anyone right now."
    known = [n for n in names if n != "Unknown"]
    parts = []
    if known:
        parts.append("I can see " + ", ".join(known) + ".")
    if "Unknown" in names:
        parts.append("There is also a person I don't know.")
    return " ".join(parts)


def start_camera():
    if camera is None:
        ui.put(("System", f"Camera not available ({CAMERA_ERROR}). Easiest fix: close Srijana and start it with "
                          f"'python run_srijana.py'. Or run: \"{sys.executable}\" -m pip install opencv-python numpy"))
        return
    if camera_running():
        return
    if CAMERA_SOURCE == "laptop" or not ESP_CAM_URL:
        index, fallback = LAPTOP_CAMERA_INDEX, None
    elif CAMERA_SOURCE == "esp":
        index, fallback = ESP_CAM_URL, None
    else:                                   # auto: ESP32-CAM first, laptop webcam if it does not answer
        index, fallback = ESP_CAM_URL, LAPTOP_CAMERA_INDEX
    cam["obj"] = camera.FaceCamera(on_change=on_faces, on_status=on_cam_status, index=index, fallback=fallback,
                                   hint_ips=[ESP_IP], on_unknown=on_unknown_face)
    cam["obj"].start()
    cam_btn.configure(text="📷 ON", fg_color="#10b981", hover_color="#059669")


def toggle_camera():
    print("camera button pressed; module loaded:", camera is not None, flush=True)
    if camera_running():
        cam["obj"].stop()
    else:
        start_camera()


def add_face():
    # Saves the face in front of the camera under a name. Only do this with the person's agreement.
    if not camera_running():
        ui.put(("System", "Turn the camera on first (📷), then press ➕ Face."))
        return
    dialog = ctk.CTkInputDialog(
        text="Name of the person looking at the camera.\nOnly add someone who agrees to it.",
        title="Add face")
    name = dialog.get_input()
    if not name or not name.strip():
        return
    ui.put(("System", "Look straight at the camera…"))

    def task():
        ok, msg = cam["obj"].enroll(name)
        ui.put(("System", msg))
    threading.Thread(target=task, daemon=True).start()


atexit.register(lambda: cam["obj"].stop() if cam["obj"] else None)


# ================= VISUAL EXPLAINER (NEW) =================
# "What is this?" + the camera picture -> ONE Gemini call. Fast, and works in English and Nepali.
SHOW = re.compile(r"\b(what(?:'s| is| are) (?:this|that|these|those|it)|what am i (?:holding|showing)|"
                  r"explain (?:this|that|it)|look at|identify this|tell me about this|"
                  r"can you see this|what do you see)\b|यो के हो|यसको बारेमा|हेर", re.I)

VISION_SYSTEM = (
    "You are Srijana. The picture is what the user is showing to the camera. Identify the main object "
    "and explain it simply: what it is, what it is used for, and one interesting fact. Maximum 4 short "
    "sentences, easy to say aloud. If it is text, read or summarise it. If it is a plant, animal, device "
    "or food, say what it is and any useful tip. Never identify a real person from their face; "
    "you may describe what they are doing. If the picture is too dark or unclear, say so.")


def describe_view(text, lang, history=None):
    """One fast Gemini call with the camera picture. Returns the explanation or an error sentence."""
    if not camera_running():
        return "The camera is off. Turn it on with the camera button first."
    jpg = cam["obj"].snapshot()
    if not jpg:
        return "I can't get a picture from the camera yet."
    parts = [types.Part.from_bytes(data=jpg, mime_type="image/jpeg"),
             types.Part(text=text or "Explain what I am showing you.")]
    cfg = types.GenerateContentConfig(
        system_instruction=VISION_SYSTEM + " " + LANG_RULES[lang],
        max_output_tokens=MAX_REPLY_TOKENS,
        thinking_config=types.ThinkingConfig(thinking_budget=0))
    contents = list(history or []) + [types.Content(role="user", parts=parts)]
    return generate(cfg, contents).text or NOTHING[lang]


# ================= LOCATION / GPS =================
# Order tried: ESP32 GPS module -> Windows Location Service -> IP lookup (approximate)
def _gps_from_esp():
    if not ESP_IP or not USE_ESP_GPS:
        return None
    d = requests.get(f"http://{ESP_IP}/gps", timeout=3).json()
    if d.get("valid") and d.get("lat") is not None:
        return float(d["lat"]), float(d["lon"]), "ESP32 GPS"
    return None


WIN_LOC_SCRIPT = (
    "Add-Type -AssemblyName System.Device; "
    "$w = New-Object System.Device.Location.GeoCoordinateWatcher("
    "[System.Device.Location.GeoPositionAccuracy]::High); "
    "$null = $w.TryStart($false, [TimeSpan]::FromSeconds(8)); "
    "$c = $w.Position.Location; "
    "if ($c.IsUnknown) { exit 1 }; "
    "Write-Output ($c.Latitude.ToString([cultureinfo]::InvariantCulture) + ',' + "
    "$c.Longitude.ToString([cultureinfo]::InvariantCulture))"
)


def _gps_from_windows():
    # Uses the built-in Windows Location Service through PowerShell (no pip package needed).
    # Needs Settings > Privacy & security > Location turned on (and desktop apps allowed).
    if os.name != "nt":
        return None
    r = subprocess.run(["powershell", "-NoProfile", "-Command", WIN_LOC_SCRIPT],
                       capture_output=True, text=True, timeout=20,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    out = r.stdout.strip()
    if r.returncode != 0 or "," not in out:
        raise RuntimeError("Windows location unavailable (is Location turned on?)")
    lat, lon = (float(x) for x in out.split(","))
    return lat, lon, "Windows location"


def _gps_from_ip():
    try:
        d = requests.get("https://ipapi.co/json/", timeout=5).json()
        return float(d["latitude"]), float(d["longitude"]), "IP (approximate)"
    except Exception:
        d = requests.get("https://ipwho.is/", timeout=5).json()
        return float(d["latitude"]), float(d["longitude"]), "IP (approximate)"


def _reverse_geocode(lat, lon):
    r = requests.get("https://nominatim.openstreetmap.org/reverse",
                     params={"lat": lat, "lon": lon, "format": "jsonv2", "zoom": 16},
                     headers={"User-Agent": "srijana-assistant/1.0"}, timeout=8).json()
    a = r.get("address", {})
    parts = [a.get("suburb") or a.get("neighbourhood") or a.get("road"),
             a.get("city") or a.get("town") or a.get("village") or a.get("municipality"),
             a.get("state"), a.get("country")]
    return ", ".join(p for p in parts if p) or r.get("display_name", "Unknown place")


def update_location(force=False):
    # Cached so we don't hammer the services (Nominatim allows ~1 request/second)
    if not force and place["lat"] is not None and time.time() - place["time"] < LOCATION_REFRESH:
        return place
    if MANUAL_LOCATION:
        lat, lon = MANUAL_LOCATION
        try:
            name = _reverse_geocode(lat, lon)
        except Exception:
            name = f"{lat:.4f}, {lon:.4f}"
        place.update(lat=lat, lon=lon, name=name, source="manual", time=time.time())
        ui.put(("__PLACE__", dict(place)))
        return place
    for getter in (_gps_from_esp, _gps_from_windows, _gps_from_ip):
        try:
            res = getter()
            if not res:
                continue
            lat, lon, src = res
            try:
                name = _reverse_geocode(lat, lon)
            except Exception:
                name = f"{lat:.4f}, {lon:.4f}"
            place.update(lat=lat, lon=lon, name=name, source=src, time=time.time())
            ui.put(("__PLACE__", dict(place)))
            return place
        except Exception as e:
            print(f"{getter.__name__} failed:", e)
    return place


def get_location():
    p = update_location(force=True)
    if p["lat"] is None:
        return f"I couldn't determine your position. Defaulting to {DEFAULT_CITY}."
    return (f"You are near {p['name']} (lat {p['lat']:.5f}, lon {p['lon']:.5f}), "
            f"source: {p['source']}.")


def location_context():
    if place["lat"] is None:
        return f"The user lives in {DEFAULT_CITY}."
    return (f"The user's current location is {place['name']} "
            f"({place['lat']:.4f}, {place['lon']:.4f}).")


def location_worker():
    while True:
        update_location(force=True)
        time.sleep(LOCATION_REFRESH)


# ================= WEATHER / TIME =================
WMO = {0: ("☀", "Clear sky"), 1: ("🌤", "Mostly clear"), 2: ("⛅", "Partly cloudy"),
       3: ("☁", "Overcast"), 45: ("🌫", "Fog"), 48: ("🌫", "Fog"),
       51: ("🌦", "Drizzle"), 53: ("🌦", "Drizzle"), 55: ("🌦", "Drizzle"),
       61: ("🌧", "Rain"), 63: ("🌧", "Rain"), 65: ("🌧", "Heavy rain"),
       71: ("❄", "Snow"), 73: ("❄", "Snow"), 75: ("❄", "Heavy snow"),
       80: ("🌦", "Showers"), 81: ("🌧", "Showers"), 82: ("🌧", "Heavy showers"),
       95: ("⛈", "Thunderstorm"), 96: ("⛈", "Thunderstorm"), 99: ("⛈", "Thunderstorm")}


def weather_data(city=None):
    # No city given -> use the current GPS/location; otherwise look the city up
    lat = lon = name = None
    if not city:
        update_location()
        if place["lat"] is not None:
            lat, lon = place["lat"], place["lon"]
            name = place["name"].split(",")[0]
        else:
            city = DEFAULT_CITY
    if city:
        g = requests.get("https://geocoding-api.open-meteo.com/v1/search",
                         params={"name": city, "count": 1}, timeout=10).json()
        if not g.get("results"):
            raise ValueError(f"Couldn't find {city}.")
        p = g["results"][0]
        lat, lon, name = p["latitude"], p["longitude"], p["name"]
    w = requests.get("https://api.open-meteo.com/v1/forecast", params={
        "latitude": lat, "longitude": lon,
        "current": "temperature_2m,wind_speed_10m,weather_code"}, timeout=10).json()["current"]
    icon, desc = WMO.get(w["weather_code"], ("🌡", "Unknown"))
    return name, w["temperature_2m"], w["wind_speed_10m"], icon, desc


def get_weather(city=None):
    try:
        name, t, wind, _, desc = weather_data(city)
        return f"{name}: {t}°C, {desc}, wind {wind} km/h."
    except Exception as e:
        return f"Weather lookup failed: {e}"


def get_datetime():
    return datetime.datetime.now().strftime("%A, %d %B %Y, %I:%M %p")


# ================= SITES / SOCIAL =================
SITES = {
    "youtube": ("https://www.youtube.com/", "https://www.youtube.com/results?search_query={}"),
    "reddit": ("https://www.reddit.com/", "https://www.reddit.com/search/?q={}"),
    "x": ("https://x.com/", "https://x.com/search?q={}"),
    "twitter": ("https://x.com/", "https://x.com/search?q={}"),
    "instagram": ("https://www.instagram.com/", None),
    "facebook": ("https://www.facebook.com/", "https://www.facebook.com/search/top?q={}"),
    "tiktok": ("https://www.tiktok.com/", "https://www.tiktok.com/search?q={}"),
    "linkedin": ("https://www.linkedin.com/", "https://www.linkedin.com/search/results/all/?keywords={}"),
    "whatsapp": ("https://web.whatsapp.com/", None),
    "telegram": ("https://web.telegram.org/", None),
    "mastodon": ("https://mastodon.social/explore", None),
    "bluesky": ("https://bsky.app/", "https://bsky.app/search?q={}"),
    "github": ("https://github.com/", "https://github.com/search?q={}"),
}


def open_site(platform, query=""):
    home, search = SITES.get((platform or "").lower().strip(), (None, None))
    if not home:
        return f"I don't know the platform {platform}."
    url = search.format(urllib.parse.quote(query)) if (query and search) else home
    webbrowser.open(url)
    return f"Opened {platform}" + (f" for {query}." if query and search else ".")


def youtube_search(query):
    key = os.environ.get("YOUTUBE_API_KEY")
    if not key:
        return "Set the YOUTUBE_API_KEY environment variable to search YouTube."
    try:
        r = requests.get("https://www.googleapis.com/youtube/v3/search", params={
            "part": "snippet", "q": query, "type": "video", "maxResults": 5, "key": key},
            timeout=10).json()
        items = [f"{i['snippet']['title']} by {i['snippet']['channelTitle']}"
                 for i in r.get("items", [])]
        return "; ".join(items) or "No videos found."
    except Exception as e:
        return f"YouTube search failed: {e}"


def reddit_top(subreddit):
    try:
        r = requests.get(f"https://www.reddit.com/r/{subreddit.strip('/ ')}/top.json",
                         params={"limit": 5, "t": "day"},
                         headers={"User-Agent": "srijana-assistant/1.0"}, timeout=10)
        r.raise_for_status()
        posts = [c["data"]["title"] for c in r.json()["data"]["children"]]
        return "; ".join(posts) or "No posts found."
    except Exception as e:
        return f"Reddit lookup failed (it may block anonymous requests): {e}"


def mastodon_trending():
    try:
        r = requests.get("https://mastodon.social/api/v1/trends/statuses",
                         params={"limit": 5}, timeout=10).json()
        out = []
        for p in r:
            text = html.unescape(re.sub(r"<[^>]+>", " ", p.get("content", "")))
            out.append(f"{p['account']['display_name'] or p['account']['acct']}: {text.strip()[:140]}")
        return " | ".join(out) or "Nothing trending."
    except Exception as e:
        return f"Mastodon lookup failed: {e}"


def run_tool(name, args, speaker=None):
    r = extras.run(name, args, speaker)
    if r is not None:
        return r
    if name in ("remember_fact", "forget_me"):
        if not speaker:
            return "I don't recognise this voice, so nothing was changed. Add it with the Voices button."
        if name == "remember_fact":
            ok = voice_id.remember(speaker, args.get("fact", ""))
        elif args.get("voice_too"):
            ok = voice_id.delete(speaker)
            histories.pop(speaker, None)
        else:
            ok = voice_id.forget_facts(speaker)
            histories.pop(speaker, None)
        return "Done." if ok else "Nothing was changed."
    if name == "control_device":
        return control_device(args.get("name", ""), args.get("action", "status"))
    if name == "control_light":
        return control_light(args.get("action", "status"))
    if name == "get_weather":
        return get_weather(args.get("city"))
    if name == "get_location":
        return get_location()
    if name == "get_datetime":
        return get_datetime()
    if name == "see_faces":
        return see_faces()
    if name == "look_at_camera":                 # NEW: the main model rewrites this in the user's language
        return describe_view(args.get("question", ""), "en")
    if name == "open_site":
        return open_site(args.get("platform"), args.get("query", ""))
    if name == "youtube_search":
        return youtube_search(args.get("query", ""))
    if name == "reddit_top":
        return reddit_top(args.get("subreddit", "all"))
    if name == "mastodon_trending":
        return mastodon_trending()
    return "Unknown tool."


# ================= LANGUAGE HELPERS =================
def set_lang_mode(value):
    lang_mode["v"] = {"Auto": "auto", "English": "english", "Nepali": "nepali"}.get(value, "auto")
    ui.put(("System", f"Language mode: {value}"))


def mode_codes():
    return {"english": ["en"], "nepali": ["ne"]}.get(lang_mode["v"], ["en", "ne"])


def resolve_lang(text, hint=None):
    """Which language should Srijana answer in? Forced mode wins, otherwise go by script."""
    mode = lang_mode["v"]
    if mode == "english":
        return "en"
    if mode == "nepali":
        return "ne"
    if DEV.search(text or ""):
        return "ne"
    if LAT.search(text or ""):
        return "en"
    return hint or "en"


def wrong_script(reply, lang):
    dev, lat = len(DEV.findall(reply)), len(LAT.findall(reply))
    if lang == "en":
        return dev > 0
    return dev < lat


# ================= GEMINI =================
use_thinking = {"v": True}      # switched off automatically if a model rejects the setting


good_model = {"v": None}        # the model that worked last time is tried first


def generate(cfg, history):
    last = None
    first = good_model["v"]
    order = ([first] if first else []) + [m for m in MODELS if m != first]
    for model in order:
        for i in range(2):
            c = cfg
            if not use_thinking["v"] and getattr(cfg, "thinking_config", None) is not None:
                c = cfg.model_copy(update={"thinking_config": None})
            try:
                resp = client.models.generate_content(model=model, contents=history, config=c)
                good_model["v"] = model
                return resp
            except Exception as e:
                last = e
                msg = str(e)
                if (("400" in msg or "INVALID_ARGUMENT" in msg or "thinking" in msg.lower())
                        and use_thinking["v"] and getattr(cfg, "thinking_config", None) is not None):
                    use_thinking["v"] = False        # the "no thinking" setting is not accepted: stop sending it
                    print("Gemini rejected thinking_config; continuing without it.")
                    continue
                if "503" in msg or "UNAVAILABLE" in msg or "timed out" in msg.lower() or "timeout" in msg.lower():
                    time.sleep(0.4 * (i + 1))
                    continue
                print(f"Gemini model {model} failed: {msg[:160]}", flush=True)
                if good_model["v"] == model:
                    good_model["v"] = None
                break                                # 404 / 429 / 403 / anything else: try the next model
    raise last


extras.generate = generate


def model_turn(cfg, lang, history, speaker, turn):
    for _ in range(5):
        resp = generate(cfg, history)
        if turn != job["id"]:           # stopped: don't run any more tools
            return ""
        if not resp.candidates or resp.candidates[0].content is None:
            return NOTHING[lang]
        content = resp.candidates[0].content
        history.append(content)
        calls = [p.function_call for p in (content.parts or []) if p.function_call]
        if not calls:
            return resp.text or NOTHING[lang]
        results = [types.Part.from_function_response(
            name=c.name, response={"result": run_tool(c.name, dict(c.args or {}), speaker)}) for c in calls]
        history.append(types.Content(role="user", parts=results))
    return TOO_MANY[lang]


def speaker_context(speaker):
    if not speaker:
        return "The speaker's voice is not recognised; do not guess their name."
    known = "; ".join(voice_id.facts(speaker)) or "nothing yet"
    return (f"The person speaking is {speaker}. Address them by name now and then. "
            f"Remembered about {speaker}: {known}.")


def ask(text, lang, speaker, turn):
    extras.state["last_text"] = text
    # NEW fast path: "what is this?" + camera on -> a single Gemini call with the picture
    if SHOW.search(text) and camera_running():
        hist = histories.setdefault(speaker, [])
        reply = describe_view(text, lang, hist)
        if turn == job["id"]:                      # keep text only, so no pictures pile up in memory
            hist.append(types.Content(role="user", parts=[types.Part(text="[showed something to the camera] " + text)]))
            hist.append(types.Content(role="model", parts=[types.Part(text=reply)]))
        return reply

    history = list(histories.setdefault(speaker, []))   # copy, saved only if not stopped
    start = len(history)
    history.append(types.Content(role="user", parts=[types.Part(text=text)]))
    cfg = types.GenerateContentConfig(
        system_instruction=SYSTEM + " " + LANG_RULES[lang] + " " + location_context() + " " + speaker_context(speaker),
        tools=TOOLS,
        max_output_tokens=MAX_REPLY_TOKENS,
        thinking_config=types.ThinkingConfig(thinking_budget=0),     # no "thinking" delay
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True))
    reply = model_turn(cfg, lang, history, speaker, turn)
    if turn == job["id"] and wrong_script(reply, lang):      # model slipped into the wrong language: ask once more
        history.append(types.Content(role="user", parts=[types.Part(text=RETRY[lang])]))
        reply = model_turn(cfg, lang, history, speaker, turn)
    if turn == job["id"]:
        histories.setdefault(speaker, []).extend(history[start:])
    return reply


# ================= SPEECH OUTPUT =================
def _play_mp3(path, turn):
    import ctypes
    if os.name != "nt":
        raise RuntimeError("Nepali playback is only supported on Windows")
    mci = ctypes.windll.winmm.mciSendStringW
    mci("close srijana_tts", None, 0, None)
    if mci(f'open "{path}" type mpegvideo alias srijana_tts', None, 0, None) != 0:
        raise RuntimeError("could not open the audio file")
    mci("play srijana_tts", None, 0, None)
    mode = ctypes.create_unicode_buffer(32)
    while turn == job["id"]:
        mci("status srijana_tts mode", mode, 32, None)
        if mode.value != "playing":
            break
        time.sleep(0.05)
    mci("close srijana_tts", None, 0, None)


def speak_nepali(text, turn):
    try:
        from gtts import gTTS
    except ImportError:
        ui.put(("System", "Nepali voice needs:  pip install gTTS"))
        return
    fd, path = tempfile.mkstemp(suffix=".mp3")
    os.close(fd)
    try:
        gTTS(text=text, lang="ne").save(path)
        if turn == job["id"]:
            if USE_ESP_SPEAKER and ESP_IP:
                esp_audio.play(path, ESP_IP, lambda: turn != job["id"])
            else:
                _play_mp3(path, turn)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


# English voice: ONE small helper program that stays running (pre-warmed), so replies start instantly.
# Stop kills it and a fresh one is started in the background.
TTS_SERVER = ("import sys, json, pyttsx3\n"
              "print('ready', flush=True)\n"
              "for line in sys.stdin:\n"
              "    try:\n"
              "        e = pyttsx3.init()\n"
              "        t, p = json.loads(line); e.save_to_file(t, p) if p else e.say(t)\n"
              "        e.runAndWait(); e.stop()\n"
              "        del e\n"
              "    except Exception as ex:\n"
              "        print('TTS error:', ex, file=sys.stderr, flush=True)\n"
              "    print('done', flush=True)\n")
tts = {"proc": None}
tts_lock = threading.Lock()


def _tts_start():
    with tts_lock:
        p = tts["proc"]
        if p is None or p.poll() is not None:
            tts["proc"] = subprocess.Popen(
                [sys.executable, "-c", TTS_SERVER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                text=True, encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _tts_stop():
    p = tts["proc"]
    if p is not None and p.poll() is None:
        p.kill()


atexit.register(_tts_stop)


OLD_TTS_SCRIPT = ("import sys, pyttsx3; e = pyttsx3.init(); "
                  "e.say(sys.stdin.buffer.read().decode('utf-8')); e.runAndWait()")


def speak_english_old(text, turn):
    p = subprocess.Popen([sys.executable, "-c", OLD_TTS_SCRIPT], stdin=subprocess.PIPE,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    p.stdin.write(text.encode("utf-8"))
    p.stdin.close()
    while p.poll() is None:
        if turn != job["id"]:
            p.kill()
        time.sleep(0.05)
    if p.returncode != 0 and turn == job["id"]:
        raise RuntimeError("the English voice could not play")


def speak_english(text, turn):
    if not FAST_ENGLISH_VOICE:
        return speak_english_old(text, turn)
    _tts_start()
    p = tts["proc"]
    wav = ""
    if USE_ESP_SPEAKER and ESP_IP:
        fd, wav = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
    try:
        p.stdin.write(json.dumps([text, wav]) + "\n")
        p.stdin.flush()
    except Exception:
        threading.Thread(target=_tts_start, daemon=True).start()
        raise RuntimeError("the English voice could not play")
    done = threading.Event()
    got = {}

    def reader():
        # first line is "ready" (only once, after start-up); wait for "done"
        while True:
            line = p.stdout.readline()
            if line.strip() == "done" or line == "":
                got["line"] = line
                break
        done.set()

    threading.Thread(target=reader, daemon=True).start()
    while not done.is_set():
        if turn != job["id"]:                 # Stop pressed: kill, then restart ready for next time
            p.kill()
            threading.Thread(target=_tts_start, daemon=True).start()
            return
        time.sleep(0.03)
    if got.get("line", "") == "" and turn == job["id"]:
        threading.Thread(target=_tts_start, daemon=True).start()
        raise RuntimeError("the English voice could not play")
    if wav:
        try:
            if turn == job["id"]:
                esp_audio.play(wav, ESP_IP, lambda: turn != job["id"])
        finally:
            try:
                os.remove(wav)
            except OSError:
                pass


def stop_speaking():
    job["id"] += 1


def speak(text, lang="en", turn=None):
    turn = job["id"] if turn is None else turn
    if turn != job["id"]:
        return
    ui.put(("__STATUS__", "Speaking..."))
    try:
        if lang == "ne":
            speak_nepali(text, turn)
        else:
            speak_english(text, turn)
    except Exception as ex:
        ui.put(("System", f"Speech error: {ex}"))
    finally:
        if not ptt["active"] and turn == job["id"]:
            _idle_status()


def who_is(audio):
    # Voice first; if the voice is not recognised, fall back to the face on the camera
    try:
        name, score = voice_id.identify(audio)
        print(f"Voice match: {name} ({score:.2f})")
        return name or face_name()
    except Exception as e:
        print("Voice ID error:", e)
        return face_name()


def handle(text, lang=None, speaker=None, turn=None):
    turn = job["id"] if turn is None else turn
    if turn != job["id"]:
        return
    lang = resolve_lang(text, lang)
    stats["commands"] += 1
    ui.put((f"You · {speaker}" if speaker else "You", text))
    if is_help(text):                     # "help me" / "emergency" -> alarm, no chat reply
        trigger_alarm("help", "help requested by voice")
        return
    ui.put(("__STATUS__", "Thinking..."))
    sys_push(ai=text.encode("ascii", "ignore").decode().strip()[:18] or "request")
    result = {}

    def think():
        try:
            result["reply"] = ask(text, lang, speaker, turn)
        except Exception as e:
            result["error"] = e

    worker = threading.Thread(target=think, daemon=True)
    worker.start()
    t_start = time.time()
    while worker.is_alive():
        if turn != job["id"]:
            return                       # stopped: don't wait for the answer
        if time.time() - t_start > 45:
            result["error"] = TimeoutError("the AI took too long to answer")
            break
        worker.join(0.05)
    if turn != job["id"]:
        return
    if "error" in result:
        ui.put(("System", f"Error: {result['error']}"))
    sys_push(ai="")
    reply = result.get("reply") or ERR[lang]
    ui.put(("Srijana", reply))
    if lang == "en":                      # the small display cannot show Nepali letters
        oled_text(reply)
    speak(reply, lang, turn)


# ================= SPEECH INPUT =================
def transcribe(audio, codes):
    """Recognise the same audio in each language (in parallel). Returns {code: result}."""
    out = {}

    def work(c):
        try:
            out[c] = rec.recognize_google(audio, language=LANGS[c], show_all=True)
        except sr.RequestError as e:
            out[c] = e
        except Exception:
            out[c] = None

    threads = [threading.Thread(target=work, args=(c,), daemon=True) for c in codes]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    errs = [v for v in out.values() if isinstance(v, sr.RequestError)]
    if errs and len(errs) == len(out) and time.time() - net_warn["t"] > 30:
        net_warn["t"] = time.time()
        ui.put(("System", f"Speech service unreachable: {errs[0]}"))
    return out


def pick_transcript(out):
    """Choose the most believable transcript. Returns (lang_code, text) or (None, '')."""
    best = None
    for c in ("en", "ne"):
        res = out.get(c)
        if not isinstance(res, dict):
            continue
        alts = res.get("alternative") or []
        if not alts:
            continue
        text = (alts[0].get("transcript") or "").strip()
        if not text:
            continue
        conf = alts[0].get("confidence", 0.5)
        has_dev = bool(DEV.search(text))
        if has_dev != (c == "ne"):      # wrong script for that recogniser -> distrust
            conf *= 0.5
        if best is None or conf > best[0]:
            best = (conf, c, text)
    return (best[1], best[2]) if best else (None, "")


def find_wake(out):
    """Look for 'Hey Srijana' / 'हे सिर्जना'. Returns (confidence, command, lang_hint) or None."""
    best = None
    for res in out.values():
        if not isinstance(res, dict):
            continue
        for alt in (res.get("alternative") or [])[:3]:
            heard = (alt.get("transcript") or "").lower().strip()
            for pat, hint in ((WAKE_EN, "en"), (WAKE_NE, "ne")):
                m = pat.match(heard)
                if m:
                    conf = alt.get("confidence", 0.5)
                    cand = (conf, heard[m.end():].strip(" ,.।?"), hint)
                    if best is None or cand[0] > best[0]:
                        best = cand
    return best


def wait_for_wake(src):
    while listening["on"] and not ptt["active"] and not enrolling["active"]:
        try:
            audio = rec.listen(src, timeout=1, phrase_time_limit=5)     # short = faster Google calls
        except sr.WaitTimeoutError:
            continue
        if ptt["active"] or not listening["on"]:
            return None
        out = transcribe(audio, mode_codes())
        print("Heard:", out)
        found = find_wake(out)
        if found:
            return found + (audio,)
    return None


def followup(wake_speaker=None):
    # After a bare "Hey Srijana": capture the next sentence as the command
    try:
        with new_mic() as src:
            audio = rec.listen(src, timeout=6, phrase_time_limit=10)
    except sr.WaitTimeoutError:
        return
    who = {}
    t = threading.Thread(target=lambda: who.update(n=who_is(audio)), daemon=True)   # voice ID in parallel
    t.start()
    code, text = pick_transcript(transcribe(audio, mode_codes()))
    t.join(4)
    if text:
        handle(text, code, who.get("n") or wake_speaker)


def listen_loop():
    calibrated = False
    while True:
        if not listening["on"] or ptt["active"] or enrolling["active"]:
            time.sleep(0.2)
            continue
        try:
            with mic_lock, new_mic() as src:
                if not calibrated:
                    ui.put(("System", "Calibrating mic, stay quiet for 2 seconds..."))
                    rec.adjust_for_ambient_noise(src, duration=2)
                    rec.energy_threshold = max(rec.energy_threshold, MIN_ENERGY)
                    print("Mic threshold:", int(rec.energy_threshold))
                    calibrated = True
                    set_led("Listening")
                    ui.put(("System", "Say “Hey Srijana” / “हे सिर्जना”, hold the talk button, or type below."))
                found = wait_for_wake(src)
            if found:
                _, cmd, hint, audio = found
                speaker = who_is(audio)
                ui.put(("System", "Wake word detected"))
                beep(1, 60)
                if cmd:
                    handle(cmd, hint, speaker)
                else:
                    lang = resolve_lang("", hint)
                    yes = f"{YES[lang].rstrip('?')} {speaker}?" if speaker else YES[lang]
                    ui.put(("Srijana", yes))
                    speak(yes, lang)
                    followup(speaker)
        except Exception as e:
            ui.put(("System", f"Mic error: {type(e).__name__} {e}"))
            time.sleep(2)


# ================= PUSH TO TALK =================
def _idle_status():
    ui.put(("__STATUS__", "Listening" if listening["on"] else "Mic Muted"))


def ptt_worker():
    audio, dur = None, 0.0
    try:
        with new_mic() as src:
            frames, t0 = [], time.time()
            while not ptt_stop.is_set() and time.time() - t0 < PTT_MAX_SECONDS:
                frames.append(src.stream.read(src.CHUNK))
            if frames:
                audio = sr.AudioData(b"".join(frames), src.SAMPLE_RATE, src.SAMPLE_WIDTH)
                dur = len(frames) * src.CHUNK / src.SAMPLE_RATE
    except Exception as e:
        ui.put(("System", f"Mic error: {type(e).__name__} {e}"))
    finally:
        ptt["active"] = False
        ui.put(("__PTT__", False))

    if audio is None or dur < 0.4:
        ui.put(("System", "Hold the button while you speak."))
        _idle_status()
        return
    ui.put(("__STATUS__", "Thinking..."))
    turn = job["id"]
    who = {}
    t = threading.Thread(target=lambda: who.update(n=who_is(audio)), daemon=True)   # voice ID in parallel
    t.start()
    code, text = pick_transcript(transcribe(audio, mode_codes()))
    t.join(4)
    if turn != job["id"]:
        return
    if not text:
        ui.put(("System", "Sorry, I didn't catch that. Please try again."))
        _idle_status()
        return
    handle(text, code, who.get("n"), turn)


def ptt_press(event=None):
    if ptt["active"] or enrolling["active"]:
        return
    ptt["active"] = True
    ptt_stop.clear()
    stop_speaking()
    ptt_btn.configure(fg_color="#ef4444", hover_color="#ef4444", text=PTT_REC)
    ui.put(("__STATUS__", "Recording..."))
    threading.Thread(target=ptt_worker, daemon=True).start()


def ptt_release(event=None):
    if ptt["active"]:
        ptt_stop.set()


# ================= VOICE PROFILES =================
voice_status = {"error": "still loading"}


def load_voices():
    print("Loading voice recognition...", flush=True)
    try:
        voice_id.load()
        voice_status["error"] = ""
        msg = "Voice recognition ready. Known voices: " + (", ".join(voice_id.names()) or "none")
    except Exception as e:
        voice_status["error"] = f"{type(e).__name__}: {e}"
        msg = "Voice recognition off: " + voice_status["error"]
    print(msg.encode("ascii", "replace").decode(), flush=True)
    ui.put(("System", msg))


def say(text):
    ui.put(("Srijana", text))
    speak(text, "en")


def enroll_worker(name):
    prints = []
    try:
        with mic_lock:                   # waits until the wake-word listener lets go of the mic
            say(f"Hi {name}. I will record you three times. Talk for about five seconds each time, "
                "in English or Nepali.")
            for _ in range(6):
                if len(prints) == 3:
                    break
                say(f"Sample {len(prints) + 1}. Speak now.")
                ui.put(("__STATUS__", "Recording..."))
                try:
                    with new_mic() as src:
                        audio = rec.listen(src, timeout=8, phrase_time_limit=10)
                except sr.WaitTimeoutError:
                    continue
                v = voice_id.embed(audio, min_speech=2.5)
                if v is None:
                    say("That was too short. Please say a longer sentence.")
                else:
                    prints.append(v)
        if len(prints) == 3:
            voice_id.enroll(name, prints)
            say(f"Thank you {name}. I will remember your voice.")
        else:
            say("I could not get three samples, so nothing was saved.")
    except Exception as e:
        ui.put(("System", f"Voice setup failed: {type(e).__name__} {e}"))
    finally:
        enrolling["active"] = False
        _idle_status()


def start_enroll(name):
    name = " ".join(name.split())[:30]
    if not name:
        return
    if not voice_id.ready():
        ui.put(("System", f"Voice recognition is not working: {voice_status['error']}"))
        return
    if enrolling["active"] or ptt["active"] or ui_state["key"] in ("thinking", "speaking"):
        ui.put(("System", "Please wait until Srijana is free."))
        return
    enrolling["active"] = True
    threading.Thread(target=enroll_worker, args=(name,), daemon=True).start()


def open_voices():
    win = ctk.CTkToplevel(root)
    win.title("Voices")
    win.geometry("320x400")
    win.configure(fg_color=BG)
    win.transient(root)
    box = ctk.CTkEntry(win, placeholder_text="Your name", height=36)
    box.pack(fill="x", padx=16, pady=(16, 6))

    def add():
        name = box.get()
        if name.strip():
            win.destroy()
            start_enroll(name)

    ctk.CTkButton(win, text="Record my voice", command=add).pack(fill="x", padx=16)
    rows = ctk.CTkScrollableFrame(win, fg_color=CARD)
    rows.pack(fill="both", expand=True, padx=16, pady=16)

    def remove(name, row):
        voice_id.delete(name)
        histories.pop(name, None)
        row.destroy()

    for name in voice_id.names():
        row = ctk.CTkFrame(rows, fg_color=CARD2)
        row.pack(fill="x", pady=3)
        ctk.CTkLabel(row, text=name).pack(side="left", padx=10)
        ctk.CTkButton(row, text="Delete", width=60, fg_color="#7f1d1d", hover_color="#991b1b",
                      command=lambda n=name, r=row: remove(n, r)).pack(side="right", padx=6, pady=4)


# ================= ANIMATED UI =================
BG, CARD, CARD2, LINE = "#0f1117", "#181b24", "#222632", "#2a2f3d"
TEXT, MUTE, AMBER = "#f3f4f6", "#9ca3af", "#fbbf24"
STATES = {
    "listening": ("#10b981", "Listening", "Say “Hey Srijana” or hold the talk button"),
    "recording": ("#ef4444", "Recording…", "Release the button when you're done"),
    "thinking": ("#f59e0b", "Thinking…", "Working on your request…"),
    "speaking": ("#3b82f6", "Speaking…", "Srijana is replying"),
    "muted": ("#6b7280", "Mic muted", "Wake word off – hold the talk button or type"),
}
LABEL_TO_STATE = {"Listening": "listening", "Recording...": "recording", "Thinking...": "thinking",
                  "Speaking...": "speaking", "Mic Muted": "muted"}
ui_state = {"key": "listening", "col": STATES["listening"][0]}
PTT_IDLE = "🎤  Hold to talk  (F2)"
PTT_REC = "🔴  Recording… release to send"


def mix(a, b, t):
    t = max(0.0, min(1.0, t))
    ca = [int(a[i:i + 2], 16) for i in (1, 3, 5)]
    cb = [int(b[i:i + 2], 16) for i in (1, 3, 5)]
    return "#%02x%02x%02x" % tuple(int(x + (y - x) * t) for x, y in zip(ca, cb))


ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")
root = ctk.CTk()
root.title("Srijana")
root.geometry("1020x800")
root.minsize(920, 720)
root.configure(fg_color=BG)
root.grid_columnconfigure(0, weight=3)
root.grid_columnconfigure(1, weight=2)
root.grid_rowconfigure(1, weight=0)
root.grid_rowconfigure(2, weight=1)

F = "Segoe UI"
S = ctk.ScalingTracker.get_widget_scaling(root)   # Windows display scaling (1.25, 1.5 ...)
SS = 2                                            # draw at 2x, then shrink = smooth edges


def font(size, weight="normal", **kw):
    return ctk.CTkFont(family=F, size=size, weight=weight, **kw)


def card(parent, **kw):
    return ctk.CTkFrame(parent, fg_color=CARD, corner_radius=16, **kw)


# --- Header ---
header = card(root, height=58)
header.grid(row=0, column=0, columnspan=2, sticky="ew", padx=16, pady=(16, 8))
header.pack_propagate(False)
ctk.CTkLabel(header, text="SRIJANA", font=font(19, "bold"), text_color=TEXT).pack(side="left", padx=18)

badge = ctk.CTkFrame(header, fg_color=CARD2, corner_radius=20)
badge.pack(side="right", padx=(6, 16), pady=11)
status_dot = ctk.CTkLabel(badge, text="●", font=font(12), text_color=STATES["listening"][0])
status_dot.pack(side="left", padx=(12, 4))
status_text = ctk.CTkLabel(badge, text="Listening", font=font(12, "bold"), text_color="#d1d5db")
status_text.pack(side="left", padx=(0, 14))

esp_badge = ctk.CTkFrame(header, fg_color=CARD2, corner_radius=20)
esp_badge.pack(side="right", pady=11)
esp_lbl = ctk.CTkLabel(esp_badge, text="📡 ESP32 · " + ("checking" if ESP_IP else "simulated"),
                       font=font(12, "bold"), text_color="#d1d5db")
esp_lbl.pack(padx=14)

# Camera badge (shows who the camera sees)
cam_badge = ctk.CTkFrame(header, fg_color=CARD2, corner_radius=20)
cam_badge.pack(side="right", padx=(0, 6), pady=11)
cam_lbl = ctk.CTkLabel(cam_badge, text="📷 Camera · off", font=font(12, "bold"), text_color="#d1d5db")
cam_lbl.pack(padx=14)

# Alarm badge (only shown while the alarm is ringing)
alarm_badge = ctk.CTkFrame(header, fg_color="#7f1d1d", corner_radius=20)
alarm_lbl = ctk.CTkLabel(alarm_badge, text="🚨 ALARM", font=font(12, "bold"), text_color="#fecaca")
alarm_lbl.pack(padx=14)

ctk.CTkButton(header, text="⟳ Refresh", width=92, height=32, corner_radius=16,
              fg_color=CARD2, hover_color="#323846", font=font(12, "bold"),
              command=lambda: refresh_ui()).pack(side="right", padx=(6, 0), pady=13)

ctk.CTkButton(header, text="👤 Voices", width=92, height=32, corner_radius=16,
              fg_color=CARD2, hover_color="#323846", font=font(12, "bold"),
              command=lambda: open_voices()).pack(side="right", padx=(6, 0), pady=13)


class LangSlider(tk.Canvas):
    """Animated pill slider: Auto / English / Nepali. Click a side or drag the thumb."""
    OPTIONS = [("Auto", "#2563eb"), ("English", "#10b981"), ("Nepali", "#8b5cf6")]

    def __init__(self, parent, command=None, width=228, height=38):
        width, height = round(width * S), round(height * S)
        self.PAD = 4 * S
        super().__init__(parent, width=width, height=height, bg=CARD,
                         highlightthickness=0, cursor="hand2")
        self.w, self.h, self.command = width, height, command
        self.seg = (width - 2 * self.PAD) / len(self.OPTIONS)
        self.index, self.pos, self.color = 0, 0.0, self.OPTIONS[0][1]
        self.hover, self._down, self._drag, self._job = None, None, False, None
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<B1-Motion>", self._move)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<Motion>", self._hover_move)
        self.bind("<Leave>", self._hover_leave)
        self._draw()

    # --- drawing ---
    def _pill(self, x1, y1, x2, y2, fill):
        box = [v * 3 for v in (x1, y1, x2, y2)]
        self._pen.rounded_rectangle(box, radius=(box[3] - box[1]) / 2, fill=fill)

    def _draw(self):
        self.delete("all")
        p, h, w, seg = self.PAD, self.h, self.w, self.seg
        img = Image.new("RGB", (w * 3, h * 3), CARD)
        self._pen = ImageDraw.Draw(img)
        self._pill(0, 0, w, h, LINE)                  # border
        self._pill(S, S, w - S, h - S, CARD2)         # track
        if self.hover is not None and self.hover != round(self.pos):
            hx = p + self.hover * seg
            self._pill(hx + 2, p + 1, hx + seg - 2, h - p - 1, mix(CARD2, "#ffffff", 0.07))
        x = p + max(0.0, min(len(self.OPTIONS) - 1, self.pos)) * seg
        self._pill(x - 2 * S, p - 2 * S, x + seg + 2 * S, h - p + 2 * S, mix(CARD2, self.color, 0.35))
        self._pill(x, p, x + seg, h - p, self.color)                                      # thumb
        self._photo = ImageTk.PhotoImage(img.reduce(3))
        self.create_image(0, 0, image=self._photo, anchor="nw")
        for i, (name, _) in enumerate(self.OPTIONS):
            d = min(1.0, abs(self.pos - i))
            self.create_text(p + seg * i + seg / 2, h / 2, text=name,
                             fill=mix("#ffffff", "#9ca3af", d), font=(F, 11, "bold"))

    # --- animation ---
    def _cancel(self):
        if self._job is not None:
            self.after_cancel(self._job)
            self._job = None

    def _step(self):
        t = min(1.0, (time.time() - self._t0) / 0.24)
        e = 1 - (1 - t) ** 3                          # ease-out
        self.pos = self._a0 + (self._a1 - self._a0) * e
        self.color = mix(self._c0, self._c1, e)
        self._draw()
        self._job = self.after(12, self._step) if t < 1 else None

    def select(self, i):
        i = max(0, min(len(self.OPTIONS) - 1, i))
        changed = i != self.index
        self.index = i
        self._cancel()
        self._t0, self._a0, self._c0 = time.time(), self.pos, self.color
        self._a1, self._c1 = float(i), self.OPTIONS[i][1]
        self._step()
        if changed and self.command:
            self.command(self.OPTIONS[i][0])

    # --- mouse ---
    def _seg_at(self, x):
        return max(0, min(len(self.OPTIONS) - 1, int((x - self.PAD) // self.seg)))

    def _press(self, e):
        self._down, self._drag = e.x, False
        self._cancel()

    def _move(self, e):
        if self._down is None:
            return
        if abs(e.x - self._down) > 4:
            self._drag = True
        if self._drag:
            self.pos = max(0.0, min(len(self.OPTIONS) - 1.0, (e.x - self.PAD - self.seg / 2) / self.seg))
            lo = int(self.pos)
            hi = min(lo + 1, len(self.OPTIONS) - 1)
            self.color = mix(self.OPTIONS[lo][1], self.OPTIONS[hi][1], self.pos - lo)
            self._draw()

    def _release(self, e):
        if self._down is None:
            return
        target = round(self.pos) if self._drag else self._seg_at(e.x)
        self._down, self._drag = None, False
        self.select(target)

    def _hover_move(self, e):
        if self._down is None:
            h = self._seg_at(e.x)
            if h != self.hover:
                self.hover = h
                if self._job is None:
                    self._draw()

    def _hover_leave(self, e):
        self.hover = None
        if self._job is None and self._down is None:
            self._draw()


# --- Stage (animated orb + push to talk) ---
stage = card(root)
stage.grid(row=1, column=0, sticky="nsew", padx=(16, 8), pady=(0, 8))
CW, CH = 420, 312
orb = tk.Canvas(stage, width=round(CW * S), height=round(CH * S), bg=CARD, highlightthickness=0)
orb.pack(expand=True, pady=(8, 4))
BARS = 26

ptt_row = ctk.CTkFrame(stage, fg_color="transparent")
ptt_row.pack(pady=(0, 14))
ptt_btn = ctk.CTkButton(ptt_row, text=PTT_IDLE, width=230, height=46, corner_radius=23,
                        fg_color="#2563eb", hover_color="#1d4ed8", font=font(14, "bold"))
ptt_btn.pack(side="left")
lang_seg = LangSlider(ptt_row, command=set_lang_mode)
lang_seg.pack(side="left", padx=(12, 0))
ptt_btn.bind("<ButtonPress-1>", ptt_press)
ptt_btn.bind("<ButtonRelease-1>", ptt_release)
root.bind("<KeyPress-F2>", ptt_press)
root.bind("<KeyRelease-F2>", ptt_release)


def _orb_sprites():
    """Soft glow, round mask and 3D shading, built once and reused every frame."""
    n = 512
    glow = Image.new("L", (n, n), 0)
    ImageDraw.Draw(glow).ellipse([96, 96, n - 96, n - 96], fill=150)
    glow = glow.filter(ImageFilter.GaussianBlur(40))
    disc = Image.new("L", (n, n), 0)
    ImageDraw.Draw(disc).ellipse([2, 2, n - 3, n - 3], fill=255)
    shade = Image.new("L", (n, n), 0)
    pen = ImageDraw.Draw(shade)
    for i in range(60):                      # highlight towards the top left
        f = i / 59
        r, c = 235 * (1 - 0.92 * f), 256 - 80 * f
        pen.ellipse([c - r, c - r, c + r, c + r], fill=int(165 * f ** 1.3))
    return glow, disc, shade.filter(ImageFilter.GaussianBlur(14))


GLOW, DISC, SHADE = _orb_sprites()
AH = 282                                     # height of the animated picture
orb_size = (round(CW * S), round(AH * S))
orb_photo = ImageTk.PhotoImage(Image.new("RGB", orb_size, CARD))
orb.create_image(0, 0, image=orb_photo, anchor="nw")
orb_label = orb.create_text(CW / 2 * S, 228 * S, font=(F, 20, "bold"))
orb_hint = orb.create_text(CW / 2 * S, 296 * S, fill=MUTE, font=(F, 11))
anim = {"t": time.time(), "scale": 1.0, "bars": [4.0] * BARS, "text": None}


def draw_orb(t):
    key = ui_state["key"]
    target, label, hint = STATES[key]
    dt = min(0.1, t - anim["t"])
    anim["t"] = t
    ease = 1 - math.exp(-dt * 12)            # same speed at any frame rate
    ui_state["col"] = col = mix(ui_state["col"], target, 1 - math.exp(-dt * 8))

    wanted = {"listening": 1 + 0.05 * math.sin(t * 2.6), "recording": 1 + 0.07 * abs(math.sin(t * 7)),
              "thinking": 1 + 0.06 * math.sin(t * 6), "speaking": 1 + 0.08 * abs(math.sin(t * 9))}.get(key, 1)
    anim["scale"] += (wanted - anim["scale"]) * min(1.0, ease * 2)

    k = S * SS                               # design units -> drawing pixels
    img = Image.new("RGB", (orb_size[0] * SS, orb_size[1] * SS), CARD)
    pen = ImageDraw.Draw(img)
    cx, cy, base = CW / 2 * k, 106 * k, 48 * k
    R = base * anim["scale"]

    def circle(r):
        return [cx - r, cy - r, cx + r, cy + r]

    g = int(R * 2.2) * 2
    img.paste(col, (int(cx - g / 2), int(cy - g / 2)), GLOW.resize((g, g)))
    if key in ("listening", "speaking", "recording"):      # ripples
        period = 2.4 if key == "listening" else 1.2
        for i in range(3):
            ph = ((t / period) + i / 3) % 1
            pen.ellipse(circle(base + (8 + ph * 44) * k), outline=mix(CARD, col, (1 - ph) * 0.8),
                        width=max(1, round(2 * k)))
    if key == "thinking":
        for off in (0, 180):
            start = (t * 320 + off) % 360
            pen.arc(circle(R + 18 * k), start, start + 95, fill=col, width=round(4 * k))

    d = int(R) * 2                                         # shaded sphere
    ball = Image.composite(Image.new("RGB", SHADE.size, "#ffffff"),
                           Image.new("RGB", SHADE.size, col), SHADE).resize((d, d))
    img.paste(ball, (int(cx - d / 2), int(cy - d / 2)), DISC.resize((d, d)))

    for i in range(BARS):                                  # waveform
        if key == "listening":
            h = 5 + 10 * (0.5 + 0.5 * math.sin(t * 3 + i * 0.5))
        elif key == "recording":
            h = 6 + 24 * abs(math.sin(t * 10 + i * 0.6)) * (0.5 + 0.5 * math.sin(i * 0.9 + t * 3))
        elif key == "speaking":
            h = 6 + 28 * abs(math.sin(t * 8 + i * 0.7)) * (0.6 + 0.4 * math.sin(i * 1.3))
        elif key == "thinking":
            h = 5 + 9 * abs(math.sin(t * 2.2 + i * 0.35))
        else:
            h = 4
        anim["bars"][i] += (h - anim["bars"][i]) * min(1.0, ease * 2.5)
        h = anim["bars"][i] * k
        x = cx + (i - (BARS - 1) / 2) * 14 * k
        pen.rounded_rectangle([x - 2.5 * k, 261 * k - h / 2 - 2 * k, x + 2.5 * k, 261 * k + h / 2 + 2 * k],
                              radius=2.5 * k, fill=col)

    orb_photo.paste(img.reduce(SS))
    orb.itemconfigure(orb_label, text=label, fill=col)
    if anim["text"] != hint:
        anim["text"] = hint
        orb.itemconfigure(orb_hint, text=hint)


# --- Side column ---
side = ctk.CTkFrame(root, fg_color="transparent")
side.grid(row=1, column=1, sticky="nsew", padx=(8, 16), pady=(0, 8))
side.grid_columnconfigure(0, weight=1)

clock_card = card(side)
clock_card.grid(row=0, column=0, sticky="ew", pady=(0, 8))
time_lbl = ctk.CTkLabel(clock_card, text="--:--", font=font(42, "normal"), text_color=TEXT)
time_lbl.pack(pady=(10, 0))
date_lbl = ctk.CTkLabel(clock_card, text="", font=font(13), text_color=MUTE)
date_lbl.pack(pady=(0, 10))

led_card = card(side)
led_card.grid(row=1, column=0, sticky="ew", pady=(0, 8))
bulb = tk.Canvas(led_card, width=round(64 * S), height=round(64 * S), bg=CARD, highlightthickness=0)
bulb.pack(side="left", padx=(14, 8), pady=10)
led_info = ctk.CTkFrame(led_card, fg_color="transparent")
led_info.pack(side="left", pady=10)
led_txt = ctk.CTkLabel(led_info, text="Light is off", font=font(15, "bold"), text_color=TEXT)
led_txt.pack(anchor="w")
ctk.CTkLabel(led_info, text="LED · ESP32", font=font(11), text_color=MUTE).pack(anchor="w")


def quick_toggle_light():
    def task():
        ui.put(("System", control_light("toggle")))
    threading.Thread(target=task, daemon=True).start()


led_switch = ctk.CTkSwitch(led_card, text="", width=52, progress_color=AMBER, command=quick_toggle_light)
led_switch.pack(side="right", padx=16)


bulb_photo = ImageTk.PhotoImage(Image.new("RGB", (round(64 * S), round(64 * S)), CARD))
bulb.create_image(0, 0, image=bulb_photo, anchor="nw")
bulb_state = {"drawn": None}


def draw_bulb(t):
    on = light["on"]
    frame = int(t * 20) if on else "off"      # redraw only when something changes
    if frame == bulb_state["drawn"]:
        return
    bulb_state["drawn"] = frame
    k = S * 3
    size = round(64 * S) * 3
    img = Image.new("RGB", (size, size), CARD)
    pen = ImageDraw.Draw(img)

    def box(*v):
        return [n * k for n in v]

    if on:
        pulse = 0.5 + 0.5 * math.sin(t * 3)
        for i in range(8):
            r = 29 - i * 1.7 + pulse * 2
            pen.ellipse(box(32 - r, 28 - r, 32 + r, 28 + r), fill=mix(CARD, AMBER, 0.06 + 0.045 * i))
    pen.ellipse(box(16, 12, 48, 44), fill=AMBER if on else CARD2,
                outline="#fde68a" if on else LINE, width=round(2 * k))
    pen.rounded_rectangle(box(24, 46, 40, 54), radius=2 * k, fill="#d1d5db" if on else MUTE)
    bulb_photo.paste(img.reduce(3))


wx_card = card(side)
wx_card.grid(row=2, column=0, sticky="ew", pady=(0, 8))
wx_icon = ctk.CTkLabel(wx_card, text="⛅", font=ctk.CTkFont(size=38))
wx_icon.pack(side="left", padx=(16, 10), pady=10)
wx_box = ctk.CTkFrame(wx_card, fg_color="transparent")
wx_box.pack(side="left", pady=10)
wx_temp = ctk.CTkLabel(wx_box, text="--°C", font=font(24), text_color=TEXT)
wx_temp.pack(anchor="w")
wx_desc = ctk.CTkLabel(wx_box, text="loading…", font=font(12), text_color=MUTE)
wx_desc.pack(anchor="w")
loc_lbl = ctk.CTkLabel(wx_box, text="📍 locating…", font=font(10), text_color=MUTE)
loc_lbl.pack(anchor="w")


def fetch_weather():
    try:
        ui.put(("__WEATHER__", weather_data()))   # uses current location
    except Exception as e:
        ui.put(("__WEATHER__", e))


def refresh_weather():
    threading.Thread(target=fetch_weather, daemon=True).start()
    root.after(600000, refresh_weather)


stat_card = card(side)
stat_card.grid(row=3, column=0, sticky="ew")
stat_card.grid_columnconfigure((0, 1), weight=1)
stat_vals = {}
for n, (key, title) in enumerate([("up", "Uptime"), ("cmd", "Commands"),
                                  ("thr", "Mic threshold"), ("lang", "Language")]):
    box = ctk.CTkFrame(stat_card, fg_color=CARD2, corner_radius=10)
    box.grid(row=n // 2, column=n % 2, padx=8, pady=6, sticky="ew")
    v = ctk.CTkLabel(box, text="–", font=font(16, "bold"), text_color=TEXT)
    v.pack(pady=(6, 0))
    ctk.CTkLabel(box, text=title, font=font(10), text_color=MUTE).pack(pady=(0, 6))
    stat_vals[key] = v
stat_vals["lang"].configure(text="EN · NE")

# --- Chat ---
chat_card = card(root)
chat_card.grid(row=2, column=0, columnspan=2, sticky="nsew", padx=16, pady=(0, 16))
chat_card.grid_rowconfigure(0, weight=1)
chat_card.grid_columnconfigure(0, weight=1)
chat_scroll = ctk.CTkScrollableFrame(chat_card, fg_color="#13161f", corner_radius=12,
                                     scrollbar_button_color=LINE, height=140)
chat_scroll.grid(row=0, column=0, sticky="nsew", padx=10, pady=(10, 6))


def add_message_bubble(who, msg):
    if who == "System":
        ctk.CTkLabel(chat_scroll, text=msg, font=font(12, slant="italic"), text_color=MUTE,
                     wraplength=700).pack(pady=4)
    else:
        is_user = who.startswith("You")
        row = ctk.CTkFrame(chat_scroll, fg_color="transparent")
        row.pack(fill="x", pady=4, padx=4)
        b = ctk.CTkFrame(row, fg_color="#2563eb" if is_user else "#1e222d", corner_radius=14)
        b.pack(side="right" if is_user else "left", padx=(80, 4) if is_user else (4, 80))
        ctk.CTkLabel(b, text=who, font=font(11, "bold"),
                     text_color="#bfdbfe" if is_user else "#60a5fa").pack(anchor="w", padx=14, pady=(7, 0))
        ctk.CTkLabel(b, text=msg, font=font(13), text_color="#ffffff" if is_user else "#e5e7eb",
                     wraplength=520, justify="left").pack(anchor="w", padx=14, pady=(2, 9))
    chat_scroll.update_idletasks()
    chat_scroll._parent_canvas.yview_moveto(1.0)


def run_async(text):
    threading.Thread(target=handle, args=(text,), daemon=True).start()


chips = ctk.CTkFrame(chat_card, fg_color="transparent")
chips.grid(row=1, column=0, sticky="ew", padx=10)
for label, q in [("💡 Light on", "Turn the light on"), ("🌑 Light off", "Turn the light off"),
                 ("🕒 Time", "What time is it?"), ("🌤 Weather", "What's the weather here?"),
                 ("📍 Where am I", "Where am I?"), ("👀 Who is here", "Who do you see?"),
                 ("😄 Joke", "Tell me a short joke")]:
    ctk.CTkButton(chips, text=label, height=28, width=90, corner_radius=14, fg_color=CARD2,
                  hover_color="#323846", font=font(12, "bold"),
                  command=lambda q=q: run_async(q)).pack(side="left", padx=(0, 6), pady=4)


def clear_chat():
    for w in chat_scroll.winfo_children():
        w.destroy()
    histories.clear()
    ui.put(("System", "Conversation cleared."))


ctk.CTkButton(chips, text="🗑 Clear", height=28, width=80, corner_radius=14, fg_color=CARD2,
              hover_color="#3b262a", text_color="#fca5a5", font=font(12, "bold"),
              command=clear_chat).pack(side="right", pady=4)

dock = ctk.CTkFrame(chat_card, fg_color="transparent")
dock.grid(row=2, column=0, sticky="ew", padx=10, pady=(0, 10))
entry = ctk.CTkEntry(dock, placeholder_text="Ask Srijana anything... / केही सोध्नुहोस्...", height=40,
                     corner_radius=10, border_width=0, fg_color=CARD2, text_color="#f9fafb", font=font(13))
entry.pack(side="left", fill="x", expand=True, padx=(0, 6))


def send_typed(event=None):
    t = entry.get().strip()
    if t:
        entry.delete(0, "end")
        run_async(t)


def set_state(key):
    ui_state["key"] = key
    status_text.configure(text=STATES[key][1].rstrip("…"))
    status_dot.configure(text_color=STATES[key][0])


def toggle_mic():
    # Mutes the always-on wake word only; the push-to-talk button keeps working
    listening["on"] = not listening["on"]
    on = listening["on"]
    mic_btn.configure(text="🎙 ON" if on else "🔇 OFF", fg_color="#10b981" if on else "#374151",
                      hover_color="#059669" if on else "#4b5563")
    set_state("listening" if on else "muted")
    set_led("Listening" if on else "Mic Muted")


def sync_esp():
    # Re-read the real light state from the ESP32 and update the online badge
    if not ESP_IP:
        ui.put(("__LIGHT__", light["on"]))
        return
    try:
        led = requests.get(f"http://{ESP_IP}/status", timeout=3).json()["led"]
        light["on"] = bool(led)
        ui.put(("__LIGHT__", light["on"]))
        ui.put(("__ESP__", True))
    except Exception:
        ui.put(("__ESP__", False))


def refresh_ui():
    # Chat
    for w in chat_scroll.winfo_children():
        w.destroy()
    histories.clear()
    stats["commands"] = 0
    entry.delete(0, "end")

    # Status orb and LEDs (don't interrupt a reply that is in progress)
    if ui_state["key"] in ("listening", "muted"):
        set_state("listening" if listening["on"] else "muted")
        set_led("Listening" if listening["on"] else "Mic Muted")

    # Side cards
    wx_desc.configure(text="refreshing…")
    loc_lbl.configure(text="📍 locating…")
    esp_lbl.configure(text="📡 ESP32 · " + ("checking" if ESP_IP else "simulated"),
                      text_color="#d1d5db")
    threading.Thread(target=sync_esp, daemon=True).start()
    threading.Thread(target=lambda: (update_location(force=True), fetch_weather()), daemon=True).start()
    ui.put(("System", "Refreshed."))


def stop_all(event=None):
    stop_speaking()
    if not ptt["active"]:
        _idle_status()


root.bind("<Escape>", stop_all)
entry.bind("<Return>", send_typed)
ctk.CTkButton(dock, text="Send", width=72, height=40, corner_radius=10, fg_color="#2563eb",
              hover_color="#1d4ed8", font=font(13, "bold"), command=send_typed).pack(side="left", padx=4)
mic_btn = ctk.CTkButton(dock, text="🎙 ON", width=78, height=40, corner_radius=10, fg_color="#10b981",
                        hover_color="#059669", font=font(13, "bold"), command=toggle_mic)
mic_btn.pack(side="left", padx=(4, 0))
# Camera on/off button
cam_btn = ctk.CTkButton(dock, text="📷 OFF", width=78, height=40, corner_radius=10, fg_color="#374151",
                        hover_color="#4b5563", font=font(13, "bold"), command=toggle_camera)
cam_btn.pack(side="left", padx=(8, 0))
ctk.CTkButton(dock, text="➕ Face", width=78, height=40, corner_radius=10, fg_color="#7c3aed",
              hover_color="#6d28d9", font=font(13, "bold"), command=add_face).pack(side="left", padx=(8, 0))
# NEW: one-click visual explainer
ctk.CTkButton(dock, text="🔍 Explain", width=88, height=40, corner_radius=10, fg_color="#0ea5e9",
              hover_color="#0284c7", font=font(13, "bold"),
              command=lambda: run_async("What am I showing you? Explain it.")).pack(side="left", padx=(8, 0))
ctk.CTkButton(dock, text="⏹ Stop", width=82, height=40, corner_radius=10, fg_color="#dc2626",
              hover_color="#b91c1c", font=font(13, "bold"), command=stop_all).pack(side="left", padx=(8, 0))
armed_btn = ctk.CTkButton(dock, text="🛡 Armed" if armed["on"] else "🛡 Off", width=82, height=40, corner_radius=10,
                          fg_color="#16a34a" if armed["on"] else "#374151",
                          hover_color="#15803d" if armed["on"] else "#4b5563", font=font(13, "bold"), command=toggle_armed)
armed_btn.pack(side="left", padx=(8, 0))
ctk.CTkButton(dock, text="🆘 Help", width=72, height=40, corner_radius=10, fg_color="#b45309",
              hover_color="#92400e", font=font(13, "bold"),
              command=lambda: trigger_alarm("help", "help button pressed")).pack(side="left", padx=(8, 0))
ctk.CTkButton(dock, text="🔕 Disarm", width=84, height=40, corner_radius=10, fg_color="#475569",
              hover_color="#334155", font=font(13, "bold"),
              command=lambda: threading.Thread(target=disarm_alarm, daemon=True).start()).pack(side="left", padx=(8, 0))


# --- Loops ---
FPS = 60
if os.name == "nt":                          # Windows timers are too coarse for 60 fps by default
    import ctypes
    ctypes.windll.winmm.timeBeginPeriod(1)
    atexit.register(ctypes.windll.winmm.timeEndPeriod, 1)


def animate():
    start = time.perf_counter()
    if root.state() != "iconic":             # no drawing while minimised
        t = time.time()
        draw_orb(t)
        draw_bulb(t)
    spent = time.perf_counter() - start
    root.after(max(4, int((1 / FPS - spent) * 1000)), animate)


def set_text(label, text):
    if label.cget("text") != text:           # avoids needless redraws
        label.configure(text=text)


def tick():
    now = datetime.datetime.now()
    sep = ":" if now.microsecond < 500000 else " "
    set_text(time_lbl, now.strftime(f"%H{sep}%M"))
    set_text(date_lbl, now.strftime("%A, %d %B %Y"))
    s = int(time.time() - stats["start"])
    set_text(stat_vals["up"], f"{s // 60}:{s % 60:02d}")
    set_text(stat_vals["cmd"], str(stats["commands"]))
    set_text(stat_vals["thr"], str(int(rec.energy_threshold)))
    root.after(250, tick)


def poll():
    for _ in range(50):
        if ui.empty():
            break
        who, msg = ui.get()
        if who == "__STATUS__":
            set_state(LABEL_TO_STATE.get(msg, "listening"))
            set_led(msg)
        elif who == "__PTT__":
            ptt_btn.configure(fg_color="#2563eb", hover_color="#1d4ed8", text=PTT_IDLE)
        elif who == "__LIGHT__":
            led_txt.configure(text="Light is on" if msg else "Light is off")
            led_switch.select() if msg else led_switch.deselect()
        elif who == "__ESP__":
            esp_lbl.configure(text="📡 ESP32 · " + ("online" if msg else "offline"),
                              text_color="#d1d5db" if msg else "#fca5a5")
        elif who == "__CAM__":
            cam_lbl.configure(text=f"📷 Camera · {msg}",
                              text_color="#fca5a5" if msg == "error" else "#d1d5db")
        elif who == "__CAMBTN__":
            cam_btn.configure(text="📷 OFF", fg_color="#374151", hover_color="#4b5563")
        elif who == "__ALARM__":
            if msg:
                alarm_lbl.configure(text=f"🚨 {msg[0].upper()} ALARM")
                alarm_badge.pack(side="right", padx=(0, 6), pady=11)
            else:
                alarm_badge.pack_forget()
        elif who == "__PLACE__":
            loc_lbl.configure(text=f"📍 {msg['name'][:38]} · {msg['source']}")
        elif who == "__WEATHER__":
            if isinstance(msg, Exception):
                wx_desc.configure(text="weather unavailable")
            else:
                name, temp, wind, icon, desc = msg
                wx_icon.configure(text=icon)
                wx_temp.configure(text=f"{temp}°C")
                wx_desc.configure(text=f"{name} · {desc} · {wind} km/h")
        else:
            add_message_bubble(who, msg)
    root.after(100, poll)


threading.Thread(target=led_worker, daemon=True).start()
threading.Thread(target=heartbeat_worker, daemon=True).start()
if AUTO_FIND_ESP:
    threading.Thread(target=esp_watchdog, daemon=True).start()
threading.Thread(target=location_worker, daemon=True).start()
threading.Thread(target=sys_worker, daemon=True).start()
threading.Thread(target=face_light_worker, daemon=True).start()
if FAST_ENGLISH_VOICE:
    threading.Thread(target=_tts_start, daemon=True).start()      # pre-warm the English voice
threading.Thread(target=listen_loop, daemon=True).start()
load_voices()
refresh_weather()
animate()
tick()
poll()
if AUTO_START_CAMERA and camera is not None:
    root.after(1500, start_camera)
root.mainloop()

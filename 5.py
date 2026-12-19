"""
run_srijana.py - one-command launcher for Srijana.

Run it with ANY Python:      python run_srijana.py
It will:
  1. find a Python that works with all of Srijana's libraries (3.13, 3.12 or 3.11 are the safest;
     3.14 / 3.15 are too new for some of them),
  2. install every missing package into THAT Python (so "No module named ..." cannot happen
     because pip and Srijana used different Pythons),
  3. start srijana.py with it.

Other options:   python run_srijana.py --check    (only check / install, do not start Srijana)
                 python run_srijana.py --dry      (only show what is missing, install nothing)
"""
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SAFE = [(3, 13), (3, 12), (3, 11)]            # versions all of Srijana's libraries support
OPTIONAL = {"cv2"}                             # Srijana still runs without these (camera is optional)
PACKAGES = [                                   # (import name, pip name)
    ("numpy", "numpy"),
    ("cv2", "opencv-python"),
    ("requests", "requests"),
    ("pyttsx3", "pyttsx3"),
    ("speech_recognition", "SpeechRecognition"),
    ("pyaudio", "pyaudio"),
    ("customtkinter", "customtkinter"),
    ("PIL", "pillow"),
    ("gtts", "gTTS"),
    ("google.genai", "google-genai"),
    ("sherpa_onnx", "sherpa-onnx"),
    ("miniaudio", "miniaudio"),
]


def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True)


def version_of(cmd):
    try:
        out = run(cmd + ["-c", "import sys; print(sys.version_info[0], sys.version_info[1])"]).stdout.split()
        return int(out[0]), int(out[1])
    except Exception:
        return None


def candidates():
    if os.name == "nt" and shutil.which("py"):
        for v in ("3.13", "3.12", "3.11"):
            yield ["py", f"-{v}"]
    else:
        for v in ("3.13", "3.12", "3.11"):
            path = shutil.which(f"python{v}")
            if path:
                yield [path]


def pick_python():
    here = (sys.version_info[0], sys.version_info[1])
    if here in SAFE:
        return [sys.executable], here
    for cmd in candidates():
        v = version_of(cmd)
        if v in SAFE:
            return cmd, v
    return [sys.executable], here


def can_import(cmd, module):
    return run(cmd + ["-c", f"import {module}"]).returncode == 0


def pip_install(cmd, name):
    print(f"\n--- installing {name} ---", flush=True)
    return subprocess.run(cmd + ["-m", "pip", "install", "--upgrade", name]).returncode == 0


def missing(cmd):
    return [(m, p) for m, p in PACKAGES if not can_import(cmd, m)]


def main():
    dry = "--dry" in sys.argv
    check_only = dry or "--check" in sys.argv
    cmd, ver = pick_python()
    print(f"Using Python {ver[0]}.{ver[1]}:  {' '.join(cmd)}")
    if ver not in SAFE:
        print("\nWARNING: this Python is too new for some of Srijana's libraries and no 3.13 / 3.12 / 3.11 was found.")
        print("Install Python 3.13 from https://www.python.org/downloads/ (64-bit), then run this file again.\n")

    if not dry:
        run(cmd + ["-m", "pip", "install", "--upgrade", "pip"])
        if ver >= (3, 13) and not can_import(cmd, "audioop"):
            pip_install(cmd, "audioop-lts")        # Python 3.13 removed audioop; SpeechRecognition needs it

    todo = missing(cmd)
    if not todo:
        print("All packages are installed.")
    elif dry:
        print("Missing:", ", ".join(p for _, p in todo))
    else:
        for module, pip_name in todo:
            pip_install(cmd, pip_name)
        todo = missing(cmd)
        if todo:
            print("\nStill missing after install:")
            for module, pip_name in todo:
                print(f"  - {pip_name}")
            if any(p == "pyaudio" for _, p in todo):
                print("  (pyaudio tip: run   pip install pipwin   then   pipwin install pyaudio)")

    blockers = [p for m, p in missing(cmd) if m not in OPTIONAL]
    if check_only:
        return 1 if blockers else 0
    if blockers:
        print("\nSrijana cannot start until these are installed:", ", ".join(blockers))
        print("Copy the error text above and send it for help.")
        return 1
    if not os.path.exists(os.path.join(HERE, "voice_id.py")):
        print("\nWARNING: voice_id.py is not in this folder; srijana.py imports it.")
    if not can_import(cmd, "cv2"):
        print("\nNote: OpenCV is not installed, so the camera will be off. Everything else will work.")
    print("\nStarting Srijana...\n", flush=True)
    return subprocess.run(cmd + [os.path.join(HERE, "srijana.py")], cwd=HERE).returncode


if __name__ == "__main__":
    sys.exit(main())

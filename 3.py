"""
esp_audio.py - lets Srijana use the ESP32's INMP441 microphone and its speaker.
Install:  pip install miniaudio
Mic:      EspMic(ip)        works like speech_recognition's Microphone()
Speaker:  play(path, ip)    sends a wav/mp3 file to the ESP32 amplifier (port 82)
"""
import socket
import time

import speech_recognition as sr

RATE = 16000


class _Stream:
    def __init__(self, sock):
        self.sock = sock

    def read(self, frames):
        need, buf = frames * 2, b""
        while len(buf) < need:
            part = self.sock.recv(need - len(buf))
            if not part:
                return b""
            buf += part
        return buf


class EspMic(sr.AudioSource):
    def __init__(self, ip, port=81):
        self.ip, self.port = ip, port
        self.SAMPLE_RATE, self.SAMPLE_WIDTH, self.CHUNK = RATE, 2, 1024
        self.stream, self.sock = None, None

    def __enter__(self):
        last = None
        for _ in range(8):                       # the ESP32 may still be closing the last connection
            try:
                self.sock = socket.create_connection((self.ip, self.port), timeout=4)
                self.sock.settimeout(4)
                self.stream = _Stream(self.sock)
                return self
            except OSError as e:
                last = e
                time.sleep(0.4)
        raise RuntimeError(f"cannot reach the ESP32 microphone at {self.ip}:{self.port} ({last})")

    def __exit__(self, *a):
        try:
            self.sock.close()
        except Exception:
            pass
        self.stream = self.sock = None


def play(path, ip, should_stop=lambda: False, port=82):
    """Play an audio file (wav or mp3) on the ESP32 speaker."""
    import miniaudio
    snd = miniaudio.decode_file(path, output_format=miniaudio.SampleFormat.SIGNED16,
                                nchannels=1, sample_rate=RATE)
    pcm = snd.samples.tobytes()
    with socket.create_connection((ip, port), timeout=5) as s:
        step = 2048
        for i in range(0, len(pcm), step):
            if should_stop():
                return
            s.sendall(pcm[i:i + step])           # the ESP32 plays at the right speed; sendall waits for it
        time.sleep(0.3)

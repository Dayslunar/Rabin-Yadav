"""
esp_find.py - finds Srijana's ESP32 boards on the Wi-Fi, even when a phone hotspot changes their IP address.

Both sketches answer http://<ip>/whoami:   main board -> "srijana-main"     ESP32-CAM -> "srijana-cam"

    find("main", last_ip)  -> IP address of the board, or "" if it was not found
    is_board("main", ip)   -> True if that address really is the board

Order of search: 1) the last known address, 2) the board's .local name, 3) a scan of the Wi-Fi network
(the same network as the last known address, then the networks this computer is on).
"""
import re
import socket
from concurrent.futures import ThreadPoolExecutor

import requests

# kind -> (answer of /whoami, .local name)
BOARDS = {
    "main": ("srijana-main", "srijana.local"),
    "cam": ("srijana-cam", "srijana-cam.local"),
}
IP_RE = re.compile(r"^\d+\.\d+\.\d+\.\d+$")


def is_board(kind, host, timeout=1.0):
    """True if http://host/whoami answers with this board's name."""
    if not host:
        return False
    try:
        r = requests.get(f"http://{host}/whoami", timeout=(timeout, 2))
        return r.status_code == 200 and r.text.strip() == BOARDS[kind][0]
    except Exception:
        return False


def _local_prefixes():
    """First three numbers of this computer's own network(s), e.g. '192.168.1'."""
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))                    # no data is sent; this only picks the right network card
        ips.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        ips += socket.gethostbyname_ex(socket.gethostname())[2]
    except OSError:
        pass
    out = []
    for ip in ips:
        if IP_RE.match(ip) and not ip.startswith(("127.", "169.254.")):
            p = ip.rsplit(".", 1)[0]
            if p not in out:
                out.append(p)
    return out


def find(kind, last_ip="", log=print):
    """Return the IP address of the board, or "" if it cannot be found."""
    if kind not in BOARDS:
        return ""
    if last_ip and is_board(kind, last_ip, 2.0):
        return last_ip
    name = BOARDS[kind][1]
    try:                                               # the board's own name (works if mDNS works on this computer)
        ip = socket.gethostbyname(name)
        if is_board(kind, ip, 2.0):
            return ip
    except OSError:
        pass

    prefixes = []
    if last_ip and IP_RE.match(last_ip):
        prefixes.append(last_ip.rsplit(".", 1)[0])
    for p in _local_prefixes():
        if p not in prefixes:
            prefixes.append(p)
    if not prefixes:
        return ""
    log(f"looking for the {kind} ESP32 on the Wi-Fi ({', '.join(p + '.x' for p in prefixes)}) ...")
    for prefix in prefixes:
        candidates = [f"{prefix}.{i}" for i in range(1, 255)]
        with ThreadPoolExecutor(max_workers=64) as ex:
            for host, ok in zip(candidates, ex.map(lambda h: is_board(kind, h, 0.7), candidates)):
                if ok:
                    return host
    return ""


if __name__ == "__main__":
    for k in BOARDS:
        print(k, "->", find(k) or "not found")

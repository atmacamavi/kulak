#!/usr/bin/env python3
"""ptt_keys — çekirdek seviyesi klavye kısayolları (evdev katmanı).

Fiziksel klavyeden:
  Ctrl+Alt+T → TOGGLE: tty1'deyken tty2'ye (terminal), değilken tty1'e döner.
  Ctrl+Alt+Q → tty1'e (kiosk) döndürür (yedek).
  Ctrl+Alt+K BASILI → telsiz açılır (kulak dinler);
  bırakınca → kayıt biter, kulak duyar ve işler (bas-konuş).
Tarayıcıdan/Wayland'dan bağımsız, evdev katmanında çalışır.
Root olarak systemd birimiyle koşar (örnek: kulak-keys.service).
"""
import glob
import os
import select
import struct
import subprocess
import time
import urllib.request

EV_KEY = 1
KEY_Q = 16
KEY_K = 37
KEY_T = 20
CTRLS = {29, 97}        # KEY_LEFTCTRL, KEY_RIGHTCTRL
ALTS = {56, 100}        # KEY_LEFTALT, KEY_RIGHTALT (AltGr)
IZLENEN = CTRLS | ALTS | {KEY_Q, KEY_T, KEY_K}
KULAK_URL = os.environ.get("KULAK_URL", "http://127.0.0.1:8898")

basili: set = set()
telsiz = False          # Ctrl+Alt+K basılı → kayıt açık


def aktif_vt() -> str:
    """Şu an ekranda olan konsol (ör. 'tty2'); okunamazsa tty1 varsayılır."""
    try:
        with open("/sys/class/tty/tty0/active") as f:
            return f.read().strip()
    except OSError:
        return "tty1"


def log(mesaj: str) -> None:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "keys.log"), "a") as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {mesaj}\n")


def kulak_post(yol: str) -> None:
    """Kulak servisine HTTP komutu (bas-konuş)."""
    try:
        req = urllib.request.Request(KULAK_URL + yol, data=b"", method="POST")
        urllib.request.urlopen(req, timeout=3)
    except Exception as e:
        log(f"kulak {yol} hatası: {e}")


def klavye_mi(path: str) -> bool:
    """KEY_T bitini destekleyen cihazlar klavye sayılır (fare/güç tuşu elenir)."""
    try:
        ad = os.path.basename(path)
        with open(f"/sys/class/input/{ad}/device/capabilities/key") as f:
            kelimeler = f.read().split()
        if not kelimeler:
            return False
        return int(kelimeler[-1], 16) & (1 << KEY_T) != 0
    except (OSError, ValueError):
        return False


def main() -> None:
    global telsiz
    fds = {}
    for yol in glob.glob("/dev/input/event*"):
        if klavye_mi(yol):
            try:
                fds[os.open(yol, os.O_RDONLY)] = yol
            except OSError:
                pass
    log(f"başladı — {len(fds)} klavye dinleniyor: {list(fds.values())}")
    if not fds:
        raise SystemExit("klavye bulunamadı")

    while True:
        okunur, _, _ = select.select(list(fds), [], [])
        for fd in okunur:
            try:
                veri = os.read(fd, 256)
            except OSError:
                continue
            for off in range(0, len(veri) - len(veri) % 24, 24):
                _, _, tip, kod, deger = struct.unpack("llHHi", veri[off:off + 24])
                if tip != EV_KEY or kod not in IZLENEN:
                    continue
                if kod in CTRLS or kod in ALTS:
                    if deger:
                        basili.add(kod)
                    else:
                        basili.discard(kod)
                    ad = {29: "LCtrl", 97: "RCtrl", 56: "LAlt", 100: "RAlt/AltGr"}[kod]
                    log(f"{ad} {'basılı' if deger else 'bırakıldı'}")
                    # modifier bırakılırsa telsiz kapanır (kaçak kayıt kalmasın)
                    if not deger and telsiz:
                        telsiz = False
                        log("modifier bırakıldı → telsiz kapandı")
                        kulak_post("/bitir")
                if kod == KEY_K:
                    if deger == 1 and not telsiz and (basili & CTRLS) and (basili & ALTS):
                        telsiz = True
                        log("Ctrl+Alt+K basılı → TELSİZ AÇILDI (dinliyor)")
                        kulak_post("/basla")
                    elif deger == 0 and telsiz:
                        telsiz = False
                        log("Ctrl+Alt+K bırakıldı → telsiz kapandı, kayıt işleniyor")
                        kulak_post("/bitir")
                if kod == KEY_T and deger == 1:
                    log(f"T basıldı — modifier durumu: ctrl={bool(basili & CTRLS)} alt={bool(basili & ALTS)}")
                    if (basili & CTRLS) and (basili & ALTS):
                        vt = aktif_vt()
                        hedef = "1" if vt != "tty1" else "2"
                        log(f"Ctrl+Alt+T yakalandı → {vt} → chvt {hedef} (toggle)")
                        try:
                            subprocess.run(["chvt", hedef], timeout=5, check=True)
                        except Exception as e:
                            log(f"chvt hata: {e}")
                if kod == KEY_Q and deger == 1:
                    log(f"Q basıldı — modifier durumu: ctrl={bool(basili & CTRLS)} alt={bool(basili & ALTS)}")
                    if (basili & CTRLS) and (basili & ALTS):
                        log("Ctrl+Alt+Q yakalandı → tty1 (kiosk)")
                        try:
                            subprocess.run(["chvt", "1"], timeout=5, check=True)
                        except Exception as e:
                            log(f"chvt hata: {e}")


if __name__ == "__main__":
    main()

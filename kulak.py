#!/usr/bin/env python3
"""kulak — bas-konuş (telsiz) ses girişi. Herhangi bir ajanın kulağı.

  Fiziksel Ctrl+Alt+K → bas: kayıt başlar, yüz dinlemeye geçer
  Fiziksel Ctrl+Alt+K → tekrar bas: kayıt biter, metin chat'e akar.

Tasarım kararı: sürekli dinleme YOK. Bu dizüstünün mikrofonu
sabit bir elektriksel tıslama üretiyor; sürekli VAD ya kaçırır ya yanlış
tetikler. Giriş, kullanıcının bilinçli kontrolünde.

HTTP uçları (yalnız 127.0.0.1:8898):
  POST /toggle  kaydı başlat / bitir (anahtar davranış)
  POST /basla   kaydı başlat
  POST /bitir   kaydı bitir + işle
  GET  /durum   mevcut kulak durumu

Akış: kayıt → yerel temizleme → qwen3-asr-flash ASR (dashscope, Türkçe yerli;
yedek: Mistral Voxtral) → köprü /hermes-events {sesli_soz} → chat.js ekranı
+ Hermes cevabı + TTS.

SESLENİŞ / wake-word: yapılandırılan uyandırma kelimesi denince
dinleme penceresi açılır. Tespit TAMAMEN YEREL (Vosk small-tr, gramatik
tanıyıcı — cihaz dışına ses çıkmaz); sadece pencere kaydı bulut ASR'a gider.
Sessizlik tespitiyle kendiliğinden kapanır → temizle → ASR → chat + TTS.
Bas-konuş (Ctrl+Alt+K) aynen durur — ikisi birlikte yaşar.
TTS bekçisi: köprü durumu 'konuş' iken wake dinlenmez (kendi sesini duymasın).

ASR notu (2026-08-16): Mistral Voxtral Türkçe'yi RESMİ olarak desteklemiyor
(dil listesi: ar,en,de,es,fr,hi,it,nl,pt,zh,ru,ko,ja) — Türkçe sözü Arap
alfabesiyle yazıyordu. qwen3-asr-flash 52 dil destekler, LID ile Türkçe'yi
kusursuz döker. Kanıt: hoparlör→mik→ASR loopback testi kelimesi kelimesine.
"""
import array
import io
import json
import math
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
import wave
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ─── yapılandırma ─────────────────────────────────────────────
# NOT: plughw:0,0 ÖLÜ — bu dizüstünde mikrofon sadece PipeWire
# (default) yolundan geliyor (2026-08-15 ton testi kanıtladı).
KAYIT_CIHAZI = os.environ.get("KULAK_DEVICE", "default")
ORNEKLEME = 16000
KARE_BAYT = int(ORNEKLEME * 0.030) * 2            # 30ms kare, s16 mono
MAX_KAYIT_S = 30.0
MIN_KAYIT_S = 0.4
# ─── ASR yapılandırma ─────────────────────────────────────────
# Taşınabilir taban: KULAK_HOME env > betiğin kendi dizini
KULAK_HOME = os.environ.get(
    "KULAK_HOME", os.path.dirname(os.path.abspath(__file__)))
ANAHTAR_DOSYASI = os.environ.get(
    "KULAK_KEYS_FILE", os.path.join(KULAK_HOME, "stt_keys.txt"))
SAHA_KEYS = os.environ.get(
    "KULAK_POOL_KEYS", os.path.expanduser("~/.hermes/saha_keys.env"))
DASHSCOPE_MM_URL = ("https://dashscope.aliyuncs.com/api/v1/services/"
                    "aigc/multimodal-generation/generation")
KOPRU = os.environ.get("KULAK_BRIDGE_URL", "http://127.0.0.1:8899")
KULAK_PORT = int(os.environ.get("KULAK_PORT", "8898"))
LOG_PATH = os.path.join(KULAK_HOME, "kulak.log")
TMP_DIR = "/tmp/kulak_tmp"
os.makedirs(TMP_DIR, exist_ok=True)
TELEMETRI_S = 30.0


LOG_MAX = 2_000_000  # ~2MB üstü .1'e devir (sonsuz büyüme yok)


def log(msg: str) -> None:
    satir = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > LOG_MAX:
            try:
                os.replace(LOG_PATH, LOG_PATH + ".1")
            except OSError:
                pass
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(satir + "\n")
    except OSError:
        pass
    print(satir, flush=True)


def rms(veri: bytes) -> float:
    a = array.array("h")
    a.frombytes(veri)
    if not a:
        return 0.0
    return math.sqrt(sum(x * x for x in a) / len(a))


def mikrofon_ac():
    return subprocess.Popen(
        ["arecord", "-D", KAYIT_CIHAZI, "-q", "-t", "raw",
         "-f", "S16_LE", "-r", str(ORNEKLEME), "-c", "1"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )


# ─── durum ────────────────────────────────────────────────────
durum = {"kayit": False, "baslama": 0.0, "tampon": [], "tepe": 0.0}
kilit = threading.Lock()


def yuz_durumu(hook: str) -> None:
    """Köprüye sentetik olay → yüz animasyonu (dinliyor/bos)."""
    try:
        istek = json.dumps({"hook_event_name": hook}).encode()
        req = urllib.request.Request(
            KOPRU + "/hermes-events", data=istek,
            headers={"Content-Type": "application/json"},
        )
        urllib.request.urlopen(req, timeout=3)
    except Exception:
        pass


# ─── ses işleme ───────────────────────────────────────────────
def guclendir(pcm: bytes) -> bytes:
    """Zayıf kaydı yerelde yükselt — tepe ~24000'e ölçekle (tamamen yerel)."""
    a = array.array("h")
    a.frombytes(pcm)
    if not a:
        return pcm
    tepe = max(abs(x) for x in a)
    if tepe <= 0 or tepe >= 24000:
        return pcm
    kazanc = 24000 / tepe
    b = array.array("h", (int(max(-32767, min(32767, x * kazanc))) for x in a))
    return b.tobytes()


def wav_yap(pcm: bytes) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(ORNEKLEME)
        w.writeframes(pcm)
    return buf.getvalue()


def temizle(pcm: bytes) -> bytes:
    """Konuşmayı temizle: bant-geçiren (100-4000Hz) + loudnorm.

    Bu dizüstünün mikrofonu sabit bir elektriksel tıslama üretir
    (enerjinin ~%46'sı 4-8kHz bandında). ASR temiz sinyal ister.
    """
    ham = os.path.join(TMP_DIR, f"ham_{int(time.time() * 1000)}.wav")
    ciki = os.path.join(TMP_DIR, f"temiz_{int(time.time() * 1000)}.wav")
    try:
        with open(ham, "wb") as f:
            f.write(wav_yap(pcm))
        subprocess.run(
            ["ffmpeg", "-y", "-i", ham,
             "-af", "highpass=f=100,lowpass=f=4000,afftdn=nf=-28,"
                    "loudnorm=I=-14:TP=-1:LRA=11",
             "-ar", str(ORNEKLEME), "-ac", "1", ciki],
            timeout=30, check=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        with wave.open(ciki, "rb") as w:
            return w.readframes(w.getnframes())
    except Exception as e:
        log(f"temizleme başarısız (ham pcm ile devam): {e}")
        return pcm
    finally:
        for p in (ham, ciki):
            try:
                os.unlink(p)
            except OSError:
                pass


# ─── bulut ASR (Mistral Voxtral, anahtar rotasyonu) ──────────
def anahtarlar() -> list:
    try:
        with open(ANAHTAR_DOSYASI, encoding="utf-8") as f:
            ciftler = [satir.strip().split("\t") for satir in f if satir.strip()]
        return [k for s, k in ciftler if s == "mistral"]
    except OSError:
        return []


def _saha_qwen_keys() -> list:
    try:
        with open(SAHA_KEYS, encoding="utf-8") as f:
            for satir in f:
                if satir.startswith("QWEN_KEYS="):
                    return [k.strip() for k in satir.split("=", 1)[1].strip().split(",") if k.strip()]
    except OSError:
        pass
    return []


def _qwen3_asr(key: str, wav: bytes) -> str:
    """qwen3-asr-flash — Türkçe yerli destek, LID açık, kelimesi kelimesine."""
    import base64 as _b64
    b64 = _b64.b64encode(wav).decode()
    payload = {
        "model": "qwen3-asr-flash",
        "input": {"messages": [
            {"role": "system", "content": [{"text": ""}]},
            {"role": "user", "content": [{"audio": f"data:audio/wav;base64,{b64}"}]},
        ]},
        "parameters": {
            "result_format": "message",
            "asr_options": {"enable_lid": True, "enable_itn": False},
        },
    }
    req = urllib.request.Request(
        DASHSCOPE_MM_URL,
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {key}",
                 "Content-Type": "application/json"},
    )
    r = urllib.request.urlopen(req, timeout=90)
    d = json.loads(r.read().decode())
    out = d.get("output", {}).get("choices", [{}])[0].get("message", {})
    if out.get("content"):
        return out["content"][0].get("text", "").strip()
    return ""


_sira = 0
_sira_qwen = 0


def tanimla(wav: bytes) -> str:
    """Önce qwen3-asr-flash (Türkçe yerli), başaramazsa Mistral Voxtral yedeği."""
    global _sira_qwen
    qkeys = _saha_qwen_keys()
    for i in range(len(qkeys)):
        k = qkeys[(_sira_qwen + i) % len(qkeys)] if qkeys else None
        if not k:
            break
        try:
            metin = _qwen3_asr(k, wav)
            if metin:
                _sira_qwen = (_sira_qwen + i + 1) % len(qkeys)
                log(f"asr: qwen3-asr-flash başardı ({len(metin)} karakter)")
                return metin
            log("asr: qwen3 boş döndü — sıradaki anahtar")
        except Exception as e:
            log(f"asr qwen anahtar başarısız ({k[:10]}...): {str(e)[:100]}")
    log("asr: qwen3 tükendi — Mistral Voxtral yedeğine düşülüyor")
    return _mistral_fallback(wav)


def _mistral_fallback(wav: bytes) -> str:
    """Eski Voxtral yolu (Türkçe'de güvenilmez ama sıfır maliyetli yedek)."""
    global _sira
    keys = anahtarlar()
    if not keys:
        log("uyarı: stt_keys.txt boş/okunamıyor")
        return ""
    for i in range(len(keys)):
        k = keys[(_sira + i) % len(keys)]
        try:
            metin = _mistral_asr(k, wav)
            _sira = (_sira + i + 1) % len(keys)
            return metin
        except Exception as e:
            log(f"asr mistral anahtar başarısız ({k[:10]}...): {str(e)[:100]}")
    return ""


def _mistral_asr(key: str, wav: bytes) -> str:
    b = "----atmacakulak"
    govde = (
        f"--{b}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n"
        "voxtral-mini-latest\r\n"
        f"--{b}\r\nContent-Disposition: form-data; name=\"file\"; "
        f"filename=\"ses.wav\"\r\nContent-Type: audio/wav\r\n\r\n"
    ).encode() + wav + f"\r\n--{b}--\r\n".encode()
    req = urllib.request.Request(
        "https://api.mistral.ai/v1/audio/transcriptions",
        data=govde,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": f"multipart/form-data; boundary={b}",
        },
    )
    r = urllib.request.urlopen(req, timeout=60)
    return json.loads(r.read().decode()).get("text", "").strip()


# ─── söz → köprü (chat.js ekranlar, Hermes cevaplar, TTS seslendirir) ──
def soz_gonder(metin: str) -> bool:
    istek = json.dumps(
        {"hook_event_name": "sesli_soz", "metin": metin}
    ).encode()
    req = urllib.request.Request(
        KOPRU + "/hermes-events", data=istek,
        headers={"Content-Type": "application/json"},
    )
    try:
        urllib.request.urlopen(req, timeout=5)
        return True
    except Exception as e:
        log(f"sesli söz köprüye iletilemedi: {e}")
        return False


# ─── kayıt işleme ─────────────────────────────────────────────
def _duyur_duyamadim() -> None:
    """ASR boş/çöp döndüyse sessiz kalma — kısa TTS ile geri bildirim ver.
    (2026-08-16: kullanıcı 'dinliyor ama cevap yok' hissediyordu.)"""
    try:
        istek = json.dumps({"hook_event_name": "sesli_duyamadim"}).encode()
        req = urllib.request.Request(
            KOPRU + "/hermes-events", data=istek,
            headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=3)
    except Exception:
        pass


def kaydi_isle(pcm: bytes, tepe: float) -> None:
    sure = len(pcm) / (ORNEKLEME * 2)
    if sure < MIN_KAYIT_S:
        log(f"kayıt çok kısa ({sure:.1f}s) — yok sayıldı")
        return
    wav = wav_yap(temizle(pcm))
    log(f"kayıt işleniyor: {sure:.1f}s (mikrofon tepe rms {tepe:.0f}, temizlendi)")
    metin = tanimla(wav)
    if not metin:
        ad = os.path.join(KULAK_HOME, f"kulak_dbg_{int(time.time())}.wav")
        try:
            with open(ad, "wb") as f:
                f.write(wav)
            log(f"ses anlaşılamadı — kayıt saklandı: {ad}")
        except OSError:
            log("ses anlaşılamadı")
        _duyur_duyamadim()
        return
    log(f"duyulan: {metin[:140]}")
    if _cop_mu(metin):
        log("duyulan metin çöp (gürültü dökümü) — gönderilmedi")
        _duyur_duyamadim()
        return
    if _sadece_wake_mi(metin):
        log("duyulan sadece uyandırma kelimesi — yankı filtresi (gönderilmedi)")
        return
    if soz_gonder(metin):
        log("söz köprüye aktı → chat + TTS")


def _cop_mu(metin: str) -> bool:
    """Gürültünün ASR dökümünü ele: tek karakter, salt noktalama,
    ya da Türkçe alfabesinde hiç harf içermeyen çıktılar (ör. '对。')."""
    import re as _re
    temiz = _re.sub(r"\s+", "", metin)
    if len(temiz) < 2:
        return True
    if not _re.search(r"[A-Za-zçğıöşüÇĞİÖŞÜ]", temiz):
        return True
    return False


def _sadece_wake_mi(metin: str) -> bool:
    """Duyulan metin yalnız uyandırma kelimesinden ibaretse True.
    'Atmaca.' deyip susunca kelimenin kendisi köprüye gitmesin —
    yankı filtresi (boşuna API çağrısı + anlamsız cevap önlemi)."""
    import re as _re
    parcalar = _re.sub(r"[^\w\s]", "", metin.lower()).split()
    wake_tabani = set()
    for w in WAKE_KELIMELER:
        w = w.strip()
        if not w or w == "[unk]":
            continue
        wake_tabani.add(w)
        wake_tabani.update(w.split())
    return bool(parcalar) and all(p in wake_tabani for p in parcalar)


# ─── SESLENİŞ / wake-word: "Atmaca" → dinleme penceresi ─────
# Tespit TAMAMEN YEREL: Vosk small-tr, sadece uyandırma kelimesini
# tanıyan gramatik mod. Cihaz dışına tek bayt ses çıkmaz; pencere
# kaydı kapanınca normal bulut ASR akışı (tanimla) çalışır.
# TTS bekçisi: köprü durumu 'konuş' iken wake dinlenmez — Atmaca
# kendi sesini duyup kendini uyandırmasın.
try:
    from vosk import Model, KaldiRecognizer, SetLogLevel
    SetLogLevel(-1)
    VOSK_MODEL_YOL = os.environ.get(
        "KULAK_VOSK_MODEL", os.path.join(KULAK_HOME, "models", "vosk-tr"))
    _vosk_model = Model(VOSK_MODEL_YOL)
    VOSK_HAZIR = True
except Exception as _vosk_hata:  # model yoksa sesleniş kapalı, PTT yaşar
    _vosk_model = None
    VOSK_HAZIR = False
    log(f"vosk yüklenemedi (sesleniş kapalı): {_vosk_hata}")

WAKE_AKTIF = VOSK_HAZIR
WAKE_KELIMELER = (os.environ.get(
    "KULAK_WAKE_WORDS", "atmaca,admaca,at maca").split(",")
    + ["[unk]"])
PENCERE_SESSIZLIK_S = 2.0    # konuşma başladıktan sonra sessizlik → kapan
                             # (2026-08-16: 1.4→2.0 — kullanıcı düşünmek için
                             # duraksayınca pencere erken kapanıp sözü kesiyordu)
PENCERE_BEKLEME_S = 7.0      # tetikten sonra hiç ses gelmezse kapan
PENCERE_MAX_S = 30.0
PENCERE_SOGUMA_S = 0.6       # kapanış sonrası yeni tetiğe kısa körlük
                             # (2026-08-16: 1.2→0.6 — wake gecikmesi şikâyeti)
ON_TAMPON_KARE = 60          # ~1.8sn: tetik öncesi söz pencereye dahil olsun
SESSIZLIK_CARPAN = 2.0       # eşik = max(900, gürültü tabanı × çarpan)

_pencere = {"aktif": False, "tampon": [], "son_ses": 0.0, "bas": 0.0,
            "tepe": 0.0, "ses_var": False}
_on_tampon = deque(maxlen=ON_TAMPON_KARE)
_son_kapanis = 0.0
_gurultu_tabani = 600.0
_kopru_cache = {"durum": "", "ts": 0.0}
_sagirlar = {"tts": False, "tts_ts": 0.0, "chime": False, "chime_ts": 0.0}
SAGIR_TTS_ASIM_S = 360.0     # push bayrağı tazeleme koruması (köprü ölürse
SAGIR_CHIME_ASIM_S = 30.0    # mikrofon sonsuza dek sağırlaşmasın)
_wake_taniyici = None


def _wake_taniyici_yap():
    if not VOSK_HAZIR:
        return None
    t = KaldiRecognizer(_vosk_model, ORNEKLEME)
    t.SetGrammar(json.dumps(WAKE_KELIMELER))
    return t


def _sagirim(kaynak: str = "hepsi") -> bool:
    """TTS/chime çalıyor mu — mikrofon Atmaca'nın kendi sesini duymasın.
    Köprü push ile anında bildirir (/sagirlar); köprü /durum yoklaması
    1.5sn'de bir teyit eder (push kaybına karşı emniyet)."""
    simdi = time.time()
    if kaynak in ("hepsi", "tts") and _sagirlar["tts"] \
            and simdi - _sagirlar["tts_ts"] < SAGIR_TTS_ASIM_S:
        return True
    if kaynak in ("hepsi", "chime") and _sagirlar["chime"] \
            and simdi - _sagirlar["chime_ts"] < SAGIR_CHIME_ASIM_S:
        return True
    return False


def kopru_konusuyor() -> bool:
    """Köprü /durum 'konuş' mu? (TTS çalıyor). 1.5s önbellekli.
    Emniyet: durum 6+ dk boyunca 'konuş' kalırsa bayat sayılır —
    TTS bitip durum sıfırlanmasa bile wake sonsuza dek sağırlaşmaz."""
    simdi = time.time()
    if simdi - _kopru_cache["ts"] < 1.5:
        konusuyor = _kopru_cache["durum"] == "konuş"
    else:
        try:
            with urllib.request.urlopen(KOPRU + "/durum", timeout=1) as r:
                d = json.loads(r.read().decode())
            _kopru_cache.update(durum=d.get("durum", ""), ts=simdi)
            # TTS sağırlık bayrağını yoklamayla mutabakatla
            # (push kaybolsa bile en geç 1.5sn'de düzelir)
            _sagirlar["tts"] = bool(d.get("tts"))
            _sagirlar["tts_ts"] = simdi
        except Exception:
            _kopru_cache["ts"] = simdi  # köprü yoksa bekçiye takılma
        konusuyor = _kopru_cache["durum"] == "konuş"
    if konusuyor:
        if _kopru_cache.get("konusma_bas") is None:
            _kopru_cache["konusma_bas"] = simdi
        if simdi - _kopru_cache["konusma_bas"] > 360:
            return False  # bayat durum — bekçiyi aş
    else:
        _kopru_cache["konusma_bas"] = None
    return konusuyor


def pencere_ac(kaynak: str) -> None:
    """Wake tetiği → dinleme penceresi. Tetik öncesi ~1.8sn ön-tampon
    da pencereye dahil edilir ki hızlı söylenen söz kaçmasın."""
    _pencere.update(aktif=True, tampon=list(_on_tampon), son_ses=time.time(),
                    bas=time.time(), tepe=0.0, ses_var=False)
    log(f"SESLENİŞ duyuldu ({kaynak}) → dinleme penceresi açık "
        f"(ön-tampon {len(_on_tampon)} kare)")
    yuz_durumu("dinle_basla")
    # Faz 10: chime — "duydum, dinliyorum" geri bildirimi (arka planda)
    threading.Thread(target=_chime_iste, daemon=True).start()


def _chime_iste() -> None:
    try:
        req = urllib.request.Request(KOPRU + "/chime", data=b"", method="POST")
        urllib.request.urlopen(req, timeout=3)
    except Exception:
        pass


def pencere_kapat(sebep: str) -> None:
    """Pencere kapanır; konuşma varsa ASR akışına düşer."""
    global _son_kapanis
    _pencere["aktif"] = False
    _son_kapanis = time.time()
    yuz_durumu("dinle_bitir")
    tampon = _pencere["tampon"]
    tepe = _pencere["tepe"]
    ses_var = _pencere["ses_var"]
    _pencere["tampon"] = []
    if sebep == "tts":
        # Atmaca konuşmaya başladı — kayıt çöpe: kendi sesi ASR'e
        # girerse geri-besleme ilmiği başlar (15:27:34 vakası).
        log(f"sesleniş penceresi kapandı ({sebep}) — kayıt atıldı "
            f"(Atmaca konuşuyor, ilmek önlemi)")
        return
    if not tampon:
        return
    esik = max(900.0, _gurultu_tabani * SESSIZLIK_CARPAN)
    if not ses_var or tepe < esik:
        log(f"sesleniş penceresi kapandı ({sebep}) — konuşma duyulmadı "
            f"(tepe {tepe:.0f} < eşik {esik:.0f})")
        return
    pcm = b"".join(tampon)
    log(f"sesleniş penceresi kapandı ({sebep}) — "
        f"{len(pcm) / (ORNEKLEME * 2):.1f}s işleniyor")
    threading.Thread(target=kaydi_isle, args=(pcm, tepe), daemon=True).start()


def basla() -> None:
    with kilit:
        if durum["kayit"]:
            return
        durum.update(kayit=True, baslama=time.time(), tampon=[], tepe=0.0)
    log("KAYIT BAŞLADI (bas-konuş)")
    yuz_durumu("dinle_basla")


def bitir() -> None:
    with kilit:
        if not durum["kayit"]:
            return
        durum["kayit"] = False
        pcm = b"".join(durum["tampon"])
        tepe = durum["tepe"]
        durum["tampon"] = []
    log("kayıt bırakıldı")
    yuz_durumu("dinle_bitir")
    threading.Thread(target=kaydi_isle, args=(pcm, tepe), daemon=True).start()


def degistir() -> str:
    with kilit:
        kayit = durum["kayit"]
    if kayit:
        bitir()
        return "bitirildi"
    basla()
    return "basladi"


# ─── HTTP uçları ──────────────────────────────────────────────
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _json(self, kod: int, nesne: dict) -> None:
        govde = json.dumps(nesne, ensure_ascii=False).encode()
        self.send_response(kod)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(govde)))
        self.end_headers()
        self.wfile.write(govde)

    def do_GET(self):
        if self.path == "/durum":
            with kilit:
                kayit = durum["kayit"]
                sure = time.time() - durum["baslama"] if kayit else 0.0
            self._json(200, {"kayit": kayit, "sure": round(sure, 1)})
        else:
            self._json(404, {"hata": "yok"})

    def do_POST(self):
        if self.path == "/toggle":
            self._json(200, {"sonuc": degistir()})
        elif self.path == "/basla":
            basla()
            self._json(200, {"tamam": True})
        elif self.path == "/bitir":
            bitir()
            self._json(200, {"tamam": True})
        elif self.path == "/sagirlar":
            # Köprü push: TTS/chime çalıyor mu (geri-besleme ilmiği önlemi)
            n = int(self.headers.get("Content-Length") or 0)
            try:
                p = json.loads(self.rfile.read(n) or b"{}")
                simdi = time.time()
                if "tts" in p:
                    _sagirlar["tts"] = bool(p["tts"])
                    _sagirlar["tts_ts"] = simdi
                if "chime" in p:
                    _sagirlar["chime"] = bool(p["chime"])
                    _sagirlar["chime_ts"] = simdi
                self._json(200, {"tamam": True, "sagirlar": dict(_sagirlar)})
            except Exception as e:
                self._json(400, {"hata": str(e)})
        else:
            self._json(404, {"hata": "yok"})


# ─── ana döngü ────────────────────────────────────────────────
def _wake_isle(veri: bytes, seviye: float) -> None:
    """Boştayken uyandırma kelimesi dinle; pencere açıkken konuşma yakala.

    GECİKME TAMİRİ (2026-08-16, kullanıcı): eski kod Vosk'un uç-nokta
    kararını (AcceptWaveform) bekliyordu — 'Atmaca' kelimesi partial'da
    ANINDA görünmesine rağmen sonuç ancak ~1sn uç-sessizlikten sonra
    düşüyordu. Şimdi partial'da tetik: kelime duyulur duyulmaz pencere açılır.
    GERİ-BESLEME TAMİRİ: TTS/chime çalarken kareler yutulur (Atmaca kendi
    sesini duyup kendini tetiklemesin — 15:27:34 log kanıtı)."""
    global _wake_taniyici, _gurultu_tabani
    if not WAKE_AKTIF or _vosk_model is None:
        return
    simdi = time.time()

    # ── pencere AÇIK: konuşmayı yakala, sessizlikte kapat ──
    if _pencere["aktif"]:
        if _sagirim("tts"):
            # Atmaca konuşmaya başladı → pencereyi sessizce kapat,
            # kaydı çöpe at (kendi sesini ASR'e sokma — ilmiği kes)
            pencere_kapat("tts")
            return
        if _sagirim("chime"):
            # Zil karelerini yut — kayda girip ASR'de çöp üretmesin
            # (15:26:52 '啊。' vakası). Pencere açık kalır.
            return
        _pencere["tampon"].append(veri)
        esik = max(900.0, _gurultu_tabani * SESSIZLIK_CARPAN)
        if seviye > esik:
            _pencere["son_ses"] = simdi
            _pencere["ses_var"] = True
            if seviye > _pencere["tepe"]:
                _pencere["tepe"] = seviye
        gecen = simdi - _pencere["bas"]
        if _pencere["ses_var"] and simdi - _pencere["son_ses"] > PENCERE_SESSIZLIK_S:
            pencere_kapat("sessizlik")
        elif not _pencere["ses_var"] and gecen > PENCERE_BEKLEME_S:
            pencere_kapat("bekleme")
        elif gecen > PENCERE_MAX_S:
            pencere_kapat("kapak")
        return

    # ön-tampon her karede beslenir (pencere kapalıyken)
    _on_tampon.append(veri)

    # ── pencere kapalı: PTT basılıysa ya da TTS konuşuyorsa dinleme ──
    # kopru_konusuyor() ayrıca /durum yoklamasını yürütür: push kaybolursa
    # sağırlık bayrağı en geç 1.5sn'de mutabakatla düzelir.
    with kilit:
        ptt_acik = durum["kayit"]
    if ptt_acik or kopru_konusuyor() or _sagirim("tts"):
        if _wake_taniyici is not None:
            _wake_taniyici.Reset()  # sağır kareler tanıyıcıya bulaşmasın
        return
    # soğuma: kapanış sonrası kısa körlük (yankı/çift tetik önlemi)
    if simdi - _son_kapanis < PENCERE_SOGUMA_S:
        return

    # ── wake kelimesi tanıma (tamamen yerel) ──
    if _wake_taniyici is None:
        _wake_taniyici = _wake_taniyici_yap()
        if _wake_taniyici is None:
            return
    # sessizlikte tanıyıcıyı besleme (gürültü tabanı güncelle)
    if seviye < max(700.0, _gurultu_tabani * 1.5):
        _gurultu_tabani += (seviye - _gurultu_tabani) * 0.02
    # Enerji kapısı (2026-08-16 gevşetildi 1.3→1.2): zayıf 'Atmaca'
    # seslenişleri kapıda ölüp algılamayı geciktiriyordu; gramatik
    # tanıyıcı + partial tetik yanlış tetiğe karşı zaten koruma.
    if seviye < max(450.0, _gurultu_tabani * 1.2):
        return

    # KAREYİ BESLE + partial'da ANINDA tetik (uç-nokta beklenmez)
    bitti = _wake_taniyici.AcceptWaveform(veri)
    try:
        if bitti:
            metin = (json.loads(_wake_taniyici.Result()).get("text") or "").strip()
        else:
            metin = (json.loads(_wake_taniyici.PartialResult())
                     .get("partial") or "").strip()
    except (json.JSONDecodeError, ValueError):
        metin = ""
    if metin and any(k in metin for k in WAKE_KELIMELER if k != "[unk]"):
        _wake_taniyici.Reset()  # tetik sonrası temiz sayfa (yankı önlemi)
        pencere_ac(f"partial '{metin}'")


def main():
    mod = "bas-konuş + sesleniş (wake)" if WAKE_AKTIF else "bas-konuş (vosk yok)"
    log(f"kulak açıldı — {mod}")
    srv = ThreadingHTTPServer(("127.0.0.1", KULAK_PORT), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    while True:
        mik = None
        try:
            mik = mikrofon_ac()
            telemetri_bas = time.time()
            pencere_tepe = 0.0
            while True:
                veri = mik.stdout.read(KARE_BAYT)
                if not veri:
                    raise OSError("arecord kapandı")
                seviye = rms(veri)
                if seviye > pencere_tepe:
                    pencere_tepe = seviye
                if time.time() - telemetri_bas >= TELEMETRI_S:
                    with kilit:
                        k = durum["kayit"]
                    log(f"telemetri: tepe rms={pencere_tepe:.0f} kayıt={'açık' if k else 'kapalı'}")
                    telemetri_bas = time.time()
                    pencere_tepe = 0.0
                with kilit:
                    if durum["kayit"]:
                        durum["tampon"].append(veri)
                        if seviye > durum["tepe"]:
                            durum["tepe"] = seviye
                        asildi = time.time() - durum["baslama"] > MAX_KAYIT_S
                    else:
                        asildi = False
                if asildi:
                    log("kayıt kapağı aşıldı — kendiliğinden bitirildi")
                    bitir()
                # Faz 9: sesleniş katmanı (boşta wake dinle, pencerede yakala)
                _wake_isle(veri, seviye)
        except Exception as e:
            log(f"mikrofon hatası: {e} — 2sn sonra yeniden")
            time.sleep(2)
        finally:
            if mik:
                try:
                    mik.terminate()
                    mik.wait(timeout=3)
                except Exception:
                    mik.kill()


if __name__ == "__main__":
    main()

"""Kurgu Paneli'nin kurgu tarafı: kaydı hazırlar, paneldeki müdahaleleri uygular, videoyu çıkarır.

  kurgu.py kur                                  konuşma tanımayı kurar (bir kez, ~/Kurgu Paneli/.venv)
  kurgu.py panel [--dil tr|en]                  paneli başlatır ve tarayıcıda açar
  kurgu.py hazirla <video|ses> [--ad AD] [--dil tr] [--model small] [--sessizlik 0.7]
  kurgu.py metin <iş>                           konuşmayı cümle cümle, kaynak zamanıyla yazar
  kurgu.py kes <iş> <baş_ms> <son_ms> "<neden>" bir aralığı keser (kaynak zamanı)
  kurgu.py efekt <iş> <tik|pop|gecis|ding|dosya> <kaynak_ms> [--ad AD] [--db 0]
  kurgu.py uygula <iş>                          bekleyen kesim, efekt ve altyazı müdahalelerini işler
  kurgu.py cikar <iş>                           out/<iş>.mp4 dosyasını çıkarır

Bütün zamanlar kaynak kaydın milisaniyesidir. Kaynak dosya hiç değiştirilmez.
"""
from __future__ import annotations

import argparse
import array
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import wave
import webbrowser
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import panel as P  # noqa: E402

SR = 48000
EFEKTLER = {
    "tik": ("Tık", "sine=f=1900:d=0.05,afade=t=out:d=0.05,volume=0.5"),
    "pop": ("Pop", "aevalsrc='0.5*sin(2*PI*(320*t+1400*t*t))*exp(-28*t)':d=0.16"),
    "gecis": ("Geçiş", "anoisesrc=d=0.45:c=pink:a=0.6,bandpass=f=900:w=900,afade=t=in:d=0.2,afade=t=out:st=0.2:d=0.25"),
    "ding": ("Ding", "aevalsrc='0.28*(sin(2*PI*1320*t)+0.5*sin(2*PI*2640*t))*exp(-6*t)':d=0.9"),
}


def dur(mesaj):
    raise SystemExit(mesaj)


def ff(*arg, cwd=None):
    r = subprocess.run(["ffmpeg", "-y", "-hide_banner", *map(str, arg)], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode:
        dur("ffmpeg hatası:\n" + r.stderr[-1500:])
    return r.stderr


def oku(yol, yok=None):
    return json.loads(yol.read_text(encoding="utf-8")) if yol.is_file() else yok


def yaz(yol, veri):
    P.write_json_atomic(yol, veri)


def is_bul(a):
    d = P.resolve_job_dir_cli(Path(a.jobs), a.is_adi)
    return d or dur(f"İş bulunamadı: {a.is_adi}")


# ---------- kesim listesi ----------
def kesim(d):
    c = P.parse_cut_map(oku(d / "work" / "cut_map.json")) or dur("work/cut_map.json yok; önce hazirla çalıştır")
    return [list(x) for x in c["kept"]], c["cuts"], c["kaynak_ms"]


def kesim_yaz(d, kalan, eski, sure, neden="Elle kesildi"):
    """Kalan aralıkları yazar. Eski kesimlerin nedeni korunur; yeni kesilen yer kendi nedenini alır."""
    kalan = [list(x) for x in P.merge_intervals(kalan)] or dur("Bütün kayıt kesilemez")
    bos = P.subtract_intervals([(0, sure)], [tuple(x) for x in kalan])
    kes = []
    for a, b in bos:
        ic = [(max(a, x), min(b, y), n) for x, y, n in eski if min(b, y) > max(a, x)]
        yeni = [(x, y, neden) for x, y in P.subtract_intervals([(a, b)], P.merge_intervals([(x, y) for x, y, _ in ic]))]
        kes += [k for k in sorted(ic + yeni) if k[1] - k[0] > 0]
    yaz(d / "work" / "cut_map.json", {
        "kept": [[a / 1000, b / 1000] for a, b in kalan], "cut": [[a / 1000, b / 1000, n] for a, b, n in kes]})
    sahneleri_kur(d, kalan)


def kurguda(kalan, ms):
    """kaynak ms -> kurgu ms (kesilmiş yerdeyse sonraki parçanın başı)"""
    p = 0
    for a, b in kalan:
        if ms < a:
            return p
        if ms <= b:
            return p + ms - a
        p += b - a
    return p


def sahneleri_kur(d, kalan):
    plan = oku(d / "work" / "plan.json")
    if not plan:
        return
    plan = sorted(plan, key=lambda s: s["kaynak_ms"])
    t = [0] + [kurguda(kalan, s["kaynak_ms"]) for s in plan[1:]] + [sum(b - a for a, b in kalan)]
    yaz(d / "work" / "sahneler.json", [
        {"sahne": s["ad"], "bas": t[i] / 1000, "son": t[i + 1] / 1000, "metin": s.get("aciklama", "")}
        for i, s in enumerate(plan) if t[i + 1] > t[i]])


# ---------- komutlar ----------
def venv_python():
    k = P.DEFAULT_JOBS_DIR / ".venv"
    return k / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def k_kur(a):
    k = P.DEFAULT_JOBS_DIR / ".venv"
    if not venv_python().is_file():
        subprocess.run([sys.executable, "-m", "venv", str(k)], check=True)
    subprocess.run([str(venv_python()), "-m", "pip", "install", "--quiet", "faster-whisper"], check=True)
    print("Konuşma tanıma kuruldu:", k)


def k_panel(a):
    def acik():
        with socket.socket() as s:
            s.settimeout(0.3)
            return s.connect_ex(("127.0.0.1", a.port)) == 0
    if not acik():
        Path(a.jobs).mkdir(parents=True, exist_ok=True)
        ek = {"creationflags": 0x00000008 | 0x00000200} if os.name == "nt" else {"start_new_session": True}
        subprocess.Popen([sys.executable, str(Path(P.__file__).resolve()), "--jobs", a.jobs, "--port", str(a.port)],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **ek)
        for _ in range(40):
            if acik():
                break
            time.sleep(0.2)
        else:
            dur("Panel başlamadı")
    url = f"http://127.0.0.1:{a.port}/" + (f"?dil={a.dil}" if a.dil else "")
    if not a.tarayicisiz:
        webbrowser.open(url)
    print("Panel:", url)


TANI = r"""
import sys, json, subprocess
import numpy as np
from faster_whisper import WhisperModel
m = WhisperModel(sys.argv[2], device="cpu", compute_type="int8")
# sesi ffmpeg çözer: faster-whisper'ın kendi çözücüsü yeni PyAV ile çalışmıyor
ses = np.frombuffer(subprocess.run(["ffmpeg", "-v", "error", "-i", sys.argv[1], "-ac", "1", "-ar", "16000", "-f", "f32le", "-"], capture_output=True, check=True).stdout, "float32")
seg, _ = m.transcribe(ses, language=None if sys.argv[3] == "oto" else sys.argv[3], word_timestamps=True, condition_on_previous_text=False)
w = [{"span": {"start": round(x.start * 1000), "end": round(x.end * 1000)}, "text": x.word.strip()} for s in seg for x in s.words if x.word.strip()]
json.dump({"engine": "faster-whisper/" + sys.argv[2], "words": w}, open(sys.argv[4], "w", encoding="utf-8"), ensure_ascii=False, indent=1)
"""


def sessizler(yol, en_az):
    """Sessiz aralıklar (ms). Eşik kaydın kendi gürültüsüne ve konuşma düzeyine göre belirlenir."""
    with wave.open(str(yol)) as f:
        s = array.array("h", f.readframes(f.getnframes()))
    adim = SR // 50
    db = []
    for i in range(0, len(s), adim):
        p = s[i:i + adim:6]
        db.append(10 * math.log10(sum(v * v for v in p) / len(p) + 1))
    sira = sorted(db)
    esik = min(sira[len(sira) // 10] + 10, sira[len(sira) * 8 // 10] - 16)
    ara = [(i * 20, i * 20 + 20) for i, v in enumerate(db) if v < esik]
    kume = []
    for x, y in ara:                       # 60 ms'den kısa tıkırtı sessizliği bölmez
        if kume and x - kume[-1][1] <= 60:
            kume[-1][1] = y
        else:
            kume.append([x, y])
    return [(x, y) for x, y in kume if y - x >= en_az]


def k_hazirla(a):
    k = Path(a.kaynak).expanduser().resolve()
    if not k.is_file():
        dur(f"Dosya yok: {k}")
    for arac in ("ffmpeg", "ffprobe"):
        shutil.which(arac) or dur(f"{arac} bulunamadı; önce ffmpeg kur")
    pr = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(k)], capture_output=True, text=True, encoding="utf-8").stdout or "{}")
    akis = pr.get("streams", [])
    if not any(s["codec_type"] == "audio" for s in akis):
        dur("Kayıtta ses yok; panel konuşma üzerinden kesim yapar")
    v = next((s for s in akis if s["codec_type"] == "video" and not s.get("disposition", {}).get("attached_pic")), None)
    ad = re.sub(r"[^A-Za-z0-9_-]+", "-", (a.ad or k.stem).translate(str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU"))).strip("-") or "video"
    d = Path(a.jobs) / f"{date.today():%Y-%m}_{ad}"
    if (d / "work" / "cut_map.json").exists():
        dur(f"Bu iş zaten var, üzerine yazılmadı: {d}\nBaşka bir --ad ver.")
    w = d / "work"
    w.mkdir(parents=True, exist_ok=True)
    (d / "out").mkdir(exist_ok=True)
    bilgi = {"kaynak": str(k), "video": bool(v)}
    if v:
        pay, payda = map(int, (v.get("avg_frame_rate") or "30/1").split("/"))
        fps = pay / payda if payda and pay else 30
        bilgi["fps"] = min(60, max(24, round(fps)))
    yaz(w / "is.json", bilgi)
    P.cli_durum(d, "dinle", "Kaydını dinliyorum")
    # aresample=async: ses videodan geç başlıyorsa ya da boşluk varsa zaman kaymasın
    ff("-i", k, "-map", "0:a:0", "-vn", "-af", "aresample=async=1:first_pts=0,highpass=f=70,loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000",
       "-ac", 1, "-ar", SR, "-c:a", "pcm_s16le", w / "temiz.wav")
    if a.kelimeler:
        shutil.copyfile(a.kelimeler, w / "word_timestamps.json")
    else:
        py = a.tani_python or (str(venv_python()) if venv_python().is_file() else dur("Konuşma tanıma kurulu değil. Önce: kurgu.py kur"))
        r = subprocess.run([py, "-X", "utf8", "-c", TANI, str(w / "temiz.wav"), a.model, a.dil, str(w / "word_timestamps.json")])
        if r.returncode:
            dur("Konuşma tanıma başarısız")
    with wave.open(str(w / "temiz.wav")) as f:
        sure = round(f.getnframes() * 1000 / SR)
    kel = P.load_words(d) or []
    kes = []
    if a.sessizlik > 0:
        for x, y in sessizler(w / "temiz.wav", a.sessizlik * 1000):
            if any(x < z["start"] and z["end"] < y for z in kel):   # fısıltı gibi kısık söz varsa dokunma
                continue
            u, z = (0 if x == 0 else x + 180), (sure if y >= sure - 5 else y - 140)
            if z - u > 80:
                kes.append((u, z, f"sessizlik {(y - x) / 1000:.2f} sn".replace(".", ",")))
    kesim_yaz(d, P.subtract_intervals([(0, sure)], [(x, y) for x, y, _ in kes]), kes, sure)
    satirlari_kur(d, kel)
    P.cli_durum(d, "kes", "Sessizlikleri kestim, sıra tekrarlarda")
    print(f"İş hazır: {d}\nSüre {sure / 1000:.1f} sn, {len(kes)} sessizlik kesildi, {len(kel)} kelime")


def satirlari_kur(d, kel):
    grup, c = [], []
    for i, w in enumerate(kel):
        c.append(w)
        n = kel[i + 1] if i + 1 < len(kel) else None
        if (not n or w["text"][-1] in ".?!…" or n["start"] - w["end"] > 450
                or sum(len(x["text"]) + 1 for x in c) + len(n["text"]) > 34):
            grup.append(c)
            c = []
    yaz(d / "work" / "altyazi.json", {"satirlar": [
        {"id": f"a{i + 1}", "kaynak_bas_ms": g[0]["start"], "kaynak_son_ms": max(g[-1]["end"], g[0]["start"] + 200),
         "metin": " ".join(x["text"] for x in g)} for i, g in enumerate(grup)]})


def k_metin(a):
    d = is_bul(a)
    kalan, _, _ = kesim(d)
    c = []
    kel = P.load_words(d) or []
    for i, w in enumerate(kel):
        if not c and i and w["start"] - kel[i - 1]["end"] > 1200:
            bos = [(max(x, kel[i - 1]["end"]), min(y, w["start"])) for x, y in kalan]
            if (n := sum(y - x for x, y in bos if y > x)) > 900:
                print(f"{kel[i - 1]['end']}-{w['start']} [söz yok ama ses var, {n / 1000:.1f} sn duruyor]")
        c.append(w)
        if i + 1 == len(kel) or w["text"][-1] in ".?!…" or kel[i + 1]["start"] - w["end"] > 700:
            orta = (c[0]["start"] + c[-1]["end"]) / 2
            var = any(x <= orta <= y for x, y in kalan)
            print(f"{c[0]['start']}-{c[-1]['end']}{'' if var else ' [KESİK]'} {' '.join(x['text'] for x in c)}")
            c = []


def k_kes(a):
    d = is_bul(a)
    kalan, eski, sure = kesim(d)
    if not 0 <= a.bas < a.son <= sure:
        dur(f"Aralık 0-{sure} içinde olmalı")
    kesim_yaz(d, P.subtract_intervals([tuple(x) for x in kalan], [(a.bas, a.son)]), eski, sure, a.neden)
    print("Kesildi:", a.bas, a.son, a.neden)


def k_efekt(a):
    d = is_bul(a)
    w = d / "work"
    (w / "efekt").mkdir(exist_ok=True)
    f = w / "efektler.json"
    veri = oku(f, {"anlatim_kazanc_db": 0, "efektler": []})
    if a.ses in EFEKTLER:
        ad, kaynak = EFEKTLER[a.ses]
        giris, kok = ["-f", "lavfi", "-i", kaynak], a.ses
    else:
        s = Path(a.ses).expanduser()
        s.is_file() or dur(f"Ses yok: {a.ses} (hazırlar: {', '.join(EFEKTLER)})")
        ad, giris, kok = s.stem, ["-i", s], "ses"
    n = 1 + max([int(m[1]) for e in veri["efektler"] if (m := re.search(r"-(\d+)$", e["id"]))], default=0)
    kimlik = f"{kok}-{n}"
    ff(*giris, "-vn", "-ac", 1, "-ar", SR, "-c:a", "pcm_s16le", w / "efekt" / f"{kimlik}.wav")
    veri["efektler"].append({"id": kimlik, "ad": a.ad or ad, "dosya": f"efekt/{kimlik}.wav", "kaynak_ms": a.kaynak_ms, "kazanc_db": a.db})
    yaz(f, veri)
    print("Efekt eklendi:", kimlik)


def k_uygula(a):
    d = is_bul(a)
    w = d / "work"
    kalan_is = 0
    for m in P.get_pending_interventions(d):
        if m["tur"] == "kurgu":
            _, eski, sure = kesim(d)
            kesim_yaz(d, [tuple(x) for x in m["kalan"]], eski, sure)
        elif m["tur"] in ("efekt", "altyazi"):
            f, dizi = (w / "efektler.json", "efektler") if m["tur"] == "efekt" else (w / "altyazi.json", "satirlar")
            veri = oku(f, {dizi: []})
            hedef = next((x for x in veri[dizi] if x["id"] == m["hedef"]), None)
            if hedef is None:
                P.cli_bitti(d, m["id"], "yapilamadi", "Bu parça artık yok")
                continue
            hedef.update(m["degisim"])
            yaz(f, veri)
        else:
            kalan_is += 1
            print("SENİN İŞİN:", m["id"], "|", m.get("metin") or m.get("ozet", ""), "|", json.dumps({k: m[k] for k in ("sahne", "kaynak_ms", "degisim") if k in m}, ensure_ascii=False))
            continue
        P.cli_bitti(d, m["id"], "uygulandi", "Uygulandı")
    print(f"Bitti. Elle bakılacak madde: {kalan_is}")


def zaman(ms):
    s = max(0, round(ms / 10))
    return f"{s // 360000}:{s // 6000 % 60:02d}:{s // 100 % 60:02d}.{s % 100:02d}"


def ass_yaz(d, kalan, en, boy):
    kel = P.load_words(d) or []
    ic = lambda w: any(a <= (w["start"] + w["end"]) / 2 <= b for a, b in kalan)
    satir = []
    for z in (oku(d / "work" / "altyazi.json", {}) or {}).get("satirlar", []):
        if z.get("kapali"):
            continue
        a, b, metin = kurguda(kalan, z["kaynak_bas_ms"]), kurguda(kalan, z["kaynak_son_ms"]), z["metin"]
        g = [w for w in kel if z["kaynak_bas_ms"] - 5 <= w["start"] < z["kaynak_son_ms"]]
        if g and " ".join(w["text"] for w in g) == metin:      # metin değişmediyse kesilen kelimeleri yazma
            metin = " ".join(w["text"] for w in g if ic(w))
        if b - a >= 80 and metin.strip():
            satir.append([a, b, metin])
    for x, y in zip(satir, satir[1:]):
        x[1] = min(max(x[1], x[0] + 300) + 250, max(y[0], x[0] + 80))
    boyut = round(min(en, boy) * (0.058 if boy > en else 0.05))
    temiz = lambda s: s.replace("\\", "/").replace("{", "(").replace("}", ")").replace("\n", "\\N")
    (d / "work" / "alt.ass").write_text(
        f"[Script Info]\nScriptType: v4.00+\nPlayResX: {en}\nPlayResY: {boy}\nWrapStyle: 0\n\n[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: A,Arial,{boyut},&H00FFFFFF,&H00FFFFFF,&H00101010,&H80000000,-1,0,0,0,100,100,0,0,1,{boyut / 18:.1f},0,2,{en // 12},{en // 12},{round(boy * (0.2 if boy > en else 0.07))},1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        + "".join(f"Dialogue: 0,{zaman(a)},{zaman(b)},A,,0,0,0,,{temiz(m)}\n" for a, b, m in satir), encoding="utf-8")


def topla(x):
    """Dengeli toplama: ffmpeg yüzlerce terimi yan yana yazınca ifadeyi çözemiyor."""
    return x[0] if len(x) == 1 else f"({topla(x[:len(x) // 2])}+{topla(x[len(x) // 2:])})"


def k_cikar(a):
    d = is_bul(a)
    w = d / "work"
    bilgi = oku(w / "is.json") or dur("work/is.json yok")
    kalan, _, _ = kesim(d)
    P.cli_durum(d, "render", "Videoyu çıkarıyorum")
    # anlatım: kalan parçalar, ek yerlerinde 10 ms yumuşatma
    with wave.open(str(w / "temiz.wav")) as f:
        s = array.array("h", f.readframes(f.getnframes()))
    n = SR // 100
    with wave.open(str(w / "ses_kurgu.wav"), "wb") as f:
        f.setparams((1, 2, SR, 0, "NONE", ""))
        for x, y in kalan:
            p = s[x * SR // 1000:y * SR // 1000]
            for i in range(min(n, len(p) // 2)):
                p[i] = p[i] * i // n
                p[-1 - i] = p[-1 - i] * i // n
            f.writeframes(p.tobytes())
    ef = [e for e in (oku(w / "efektler.json", {}) or {}).get("efektler", []) if not e.get("kapali")]
    top = sum(y - x for x, y in kalan)
    ef = [e for e in ef if kurguda(kalan, e["kaynak_ms"]) < top]
    giris = ["-i", "ses_kurgu.wav"]
    fz = []
    for i, e in enumerate(ef):
        giris += ["-i", e["dosya"]]
        fz.append(f"[{i + 1}:a]volume={e.get('kazanc_db', 0)}dB,aresample={SR},adelay={kurguda(kalan, e['kaynak_ms'])}:all=1[e{i}]")
    fz.append("[0:a]" + "".join(f"[e{i}]" for i in range(len(ef))) + f"amix=inputs={len(ef) + 1}:duration=first:normalize=0,alimiter=limit=0.89:level=false:latency=1[a]")
    ff(*giris, "-filter_complex", ";".join(fz), "-map", "[a]", "-ac", 2, "-c:a", "pcm_s16le", "karisim.wav", cwd=w)
    # görüntü: kareler kurgu zamanına göre seçilir, uzun videoda ses kaymaz
    if bilgi["video"]:
        Path(bilgi["kaynak"]).is_file() or dur(f"Kaynak video yerinde değil: {bilgi['kaynak']}")
        fps = bilgi["fps"]
        c = ff("-ss", 0, "-i", bilgi["kaynak"], "-map", "0:v:0", "-frames:v", 1, "-vf", "showinfo", "-f", "null", "-")
        en, boy = map(int, re.search(r"showinfo.* s:(\d+)x(\d+)", c).groups())
        sec, p, son = [], 0, -1
        for x, y in kalan:
            f0, f1 = round(p * fps / 1000), round((p + y - x) * fps / 1000)
            p += y - x
            if f1 > f0:
                b = max(round(x * fps / 1000), son + 1)
                son = b + f1 - f0 - 1
                sec.append(f"between(n,{b},{son})")
        gir = ["-i", bilgi["kaynak"]]
        vf = f"fps={fps}:start_time=0,select='{topla(sec)}',setpts=N/{fps}/TB"
    else:
        en, boy, fps = 1080, 1920, 30
        gir, vf = ["-f", "lavfi", "-i", f"color=c=0x14181B:s={en}x{boy}:r={fps}:d={top / 1000}"], "null"
    en, boy = en // 2 * 2, boy // 2 * 2
    vf += f",crop={en}:{boy}:0:0"
    if not a.altyazisiz:
        ass_yaz(d, kalan, en, boy)
        vf += ",ass=alt.ass"
    cikti = d / "out" / f"{d.name}.mp4"
    gecici = d / "work" / "cikti.mp4"
    ff(*gir, "-i", "karisim.wav", "-filter_complex", f"[0:v:0]{vf},format=yuv420p[v]", "-map", "[v]", "-map", "1:a", "-r", fps,
       "-c:v", "libx264", "-preset", "veryfast", "-crf", 19, "-c:a", "aac", "-b:a", "192k", "-t", f"{top / 1000:.3f}", "-movflags", "+faststart", gecici.name, cwd=w)
    os.replace(gecici, cikti)
    P.cli_durum(d, "kontrol", "Video hazır, seni bekliyorum")
    print("Video:", cikti)


def main():
    for x in (sys.stdout, sys.stderr):
        x.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--jobs", default=str(P.DEFAULT_JOBS_DIR), help="iş klasörlerinin yeri (varsayılan: ~/Kurgu Paneli)")
    alt = ap.add_subparsers(dest="komut", required=True)
    alt.add_parser("kur")
    p = alt.add_parser("panel"); p.add_argument("--port", type=int, default=P.DEFAULT_PORT); p.add_argument("--tarayicisiz", action="store_true"); p.add_argument("--dil", choices=["tr", "en"], help="panelin dili; boşsa tarayıcının diline uyar")
    p = alt.add_parser("hazirla"); p.add_argument("kaynak"); p.add_argument("--ad"); p.add_argument("--dil", default="tr", help="tr, en, … veya oto")
    p.add_argument("--model", default="small"); p.add_argument("--sessizlik", type=float, default=0.7, help="bundan uzun sessizlik kesilir; 0 kapatır")
    p.add_argument("--kelimeler", help="hazır word_timestamps.json"); p.add_argument("--tani-python", help="faster-whisper kurulu başka bir Python")
    p = alt.add_parser("kes"); p.add_argument("is_adi"); p.add_argument("bas", type=int); p.add_argument("son", type=int); p.add_argument("neden")
    p = alt.add_parser("efekt"); p.add_argument("is_adi"); p.add_argument("ses"); p.add_argument("kaynak_ms", type=int); p.add_argument("--ad"); p.add_argument("--db", type=float, default=0)
    for k in ("metin", "uygula", "cikar"):
        p = alt.add_parser(k); p.add_argument("is_adi")
        if k == "cikar":
            p.add_argument("--altyazisiz", action="store_true")
    a = ap.parse_args()
    a.jobs = str(Path(a.jobs).expanduser().resolve())
    globals()["k_" + a.komut](a)


if __name__ == "__main__":
    main()

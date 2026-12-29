# Kurgu Paneli

**Claude videonu kurgular, sen zaman çizelgesinden canlı müdahale edersin.**
[English](README.md) · **Türkçe**

Kaydını verirsin. Claude sessizlikleri ve tekrarları keser, altyazıyı yazar, videoyu çıkarır. Sen tarayıcıda açılan panelde ne kestiğini görür,
kesileni geri alır, jiletle böler, siler, sesleri taşır, kısar, altyazıyı düzeltir, not bırakırsın. Claude bunları uygular.

Her şey kendi bilgisayarında çalışır: panel yalnız `127.0.0.1` adresini dinler, kaydın bir yere yüklenmez.
Claude konuşmanın yazıya dökülmüş hâlini okur.

## Kurulum

1. [Python 3.10+](https://www.python.org/downloads/) ve [ffmpeg](https://ffmpeg.org/download.html) kurulu olsun.
   Windows: `winget install Gyan.FFmpeg` · Mac: `brew install ffmpeg`
2. Claude Code'da sırayla yaz:
   ```
   /plugin marketplace add bitiriciEGE/kurgu-paneli
   /plugin install kurgu-paneli@kurgu-paneli
   ```
3. Yeni bir oturum aç ve yaz: **"Şu videoyu kurgula ve paneli aç: `<dosya yolu>`"**

İlk seferde Claude konuşma tanımayı (faster-whisper) kurmak için senden izin ister.

## Kullanım

| Panelde | Nasıl |
|---|---|
| Oynat / durdur | Boşluk |
| Böl | Jilet (B), sonra klibe tıkla |
| Sil | Seç, Delete |
| Kesileni geri al | Soldaki listede "Geri al" |
| Efekti taşı, kıs, kapat | Sürükle · üstündeki çizgiyi çek · Delete |
| Altyazıyı düzelt | Çift tıkla |
| Not bırak | M |
| Geri al | Ctrl+Z |

Bitince Claude'a "değiştirdim" yaz; videoyu yeniden çıkarır. Dosyalar `Kurgu Paneli` klasöründe (kullanıcı klasörünün içinde) durur, asıl kaydın değişmez.

**Dil:** Panel Türkçe ve İngilizcedir. Sağ üstteki **EN / TR** düğmesiyle değiştirirsin.

**Sınırlar:** Kayıtta konuşma olmalı. Yalnız ses verirsen düz zemin üzerinde altyazılı video çıkar.

Lisans: MIT. Testler: `python -m unittest discover tests`

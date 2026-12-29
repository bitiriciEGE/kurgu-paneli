# Dosya biçimleri
İş klasörü: `work/` (kurgucu yazar), `panel/` (panel yazar), `out/` (MP4; panel son uygun videoyu oynatır).

| Dosya | İçerik |
|---|---|
| `work/temiz.wav` | Paneldeki anlatım sesi, kaynakla aynı süre |
| `work/word_timestamps.json` | `{"words":[{"span":{"start":ms,"end":ms},"text":"…"}]}` |
| `work/cut_map.json` | `{"kept":[[sn,sn]],"cut":[[sn,sn,"neden"]]}` |
| `work/plan.json` | `[{"ad","kaynak_ms","aciklama"}]`; `sahneler.json` bundan üretilir |
| `work/efektler.json` | `{"anlatim_kazanc_db":0,"efektler":[{"id","ad","dosya":"efekt/x.wav","kaynak_ms","kazanc_db","kapali"}]}` |
| `work/altyazi.json` | `{"satirlar":[{"id","kaynak_bas_ms","kaynak_son_ms","metin","kapali"}]}` |
| `work/taslaklar.json` | `{"kareler":[{"id","sahne":"<sahne adı>","dosya":"taslak/x.jpg"}]}`; kişi panelde onaylar ya da düzeltme yazar |

`id`: `[A-Za-z0-9_-]{1,40}`. `dosya` yalnız `work/` içinde olabilir.
Kendi çizdiğin sahneler varsa: uzun çizimden önce taslak kare koy; ses veya altyazı değişince sahneyi yeniden çizme, yalnız değişen sahneyi çiz.

Bekleyen maddeler (`panel.py oku <iş>`): `kurgu` (`kalan`: yeni kalan aralıklar), `efekt`, `altyazi`, `taslak` (`degisim`: değişen alanlar), `not` (`metin`, varsa `kaynak_ms`).

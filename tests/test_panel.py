from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import struct
import tempfile
import threading
import unittest
import urllib.parse
import wave
from pathlib import Path
from typing import Any

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "kurgu-paneli" / "scripts"))
import panel


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def write_dummy_wav(path: Path, n_frames: int = 2000, sample_val: int = 0) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(8000)
        wf.writeframes(struct.pack("<" + "h" * n_frames, *([sample_val] * n_frames)))
    return path.read_bytes()


def write_float32_wav(
    path: Path,
    duration_ms: int = 1250,
    sample_rate: int = 8000,
    channels: int = 1,
) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    block_align = channels * 4
    byte_rate = sample_rate * block_align
    n_frames = int(round(sample_rate * duration_ms / 1000.0))
    fmt_chunk = b"fmt " + struct.pack("<IHHIIHH", 16, 3, channels, sample_rate, byte_rate, block_align, 32)
    junk_chunk = b"JUNK" + struct.pack("<I", 5) + b"12345\x00"
    data_payload = struct.pack("<f", 0.25) * (n_frames * channels)
    data_chunk = b"data" + struct.pack("<I", len(data_payload)) + data_payload
    riff_size = 4 + len(fmt_chunk) + len(junk_chunk) + len(data_chunk)
    raw = b"RIFF" + struct.pack("<I", riff_size) + b"WAVE" + fmt_chunk + junk_chunk + data_chunk
    path.write_bytes(raw)
    return raw


def run_cli(args: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = panel.main(args)
    return rc, out.getvalue(), err.getvalue()


class KurguPaneliTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.jobs_root = Path(self._tmp.name) / "jobs"
        self.jobs_root.mkdir(parents=True, exist_ok=True)
        self.server = panel.create_server(jobs_root=self.jobs_root, port=0, quiet=True)
        self.port = self.server.server_port
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=3)
        self._tmp.cleanup()

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        req_headers = {"Host": f"127.0.0.1:{self.port}"}
        if headers:
            req_headers.update(headers)
        try:
            conn.request(method, path, body=body, headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, raw
        finally:
            conn.close()

    def _get_json(
        self,
        path: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], Any]:
        status, resp_headers, raw = self._request("GET", path, headers=headers)
        data = json.loads(raw.decode("utf-8")) if raw else None
        return status, resp_headers, data

    def _post_json(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], Any]:
        h = {
            "Content-Type": "application/json",
            "Origin": f"http://127.0.0.1:{self.port}",
        }
        if headers:
            h.update(headers)
        raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        status, resp_headers, raw = self._request("POST", path, body=raw_body, headers=h)
        data = json.loads(raw.decode("utf-8")) if raw else None
        return status, resp_headers, data

    def _sample_words(self) -> dict[str, Any]:
        return {
            "words": [
                {"span": {"start": 1000, "end": 1400}, "text": "Merhaba"},
                {"span": {"start": 1450, "end": 1900}, "text": "bugün"},
                {"span": {"start": 1950, "end": 2400}, "text": "başlıyoruz."},
                # silence cut at 2500..3500
                {"span": {"start": 3600, "end": 4000}, "text": "Şimdi"},
                {"span": {"start": 4050, "end": 4450}, "text": "ikinci"},
                {"span": {"start": 4500, "end": 4900}, "text": "kısım."},
                # multi-sentence cut at 5000..12000 (3 sentences)
                {"span": {"start": 5200, "end": 5600}, "text": "Birinci"},
                {"span": {"start": 5650, "end": 6000}, "text": "cümle."},
                {"span": {"start": 6500, "end": 6900}, "text": "İkinci"},
                {"span": {"start": 6950, "end": 7400}, "text": "soru"},
                {"span": {"start": 7450, "end": 7800}, "text": "mu?"},
                {"span": {"start": 8400, "end": 8900}, "text": "Üçüncü"},
                {"span": {"start": 8950, "end": 9500}, "text": "harika!"},
                # kept after 12000
                {"span": {"start": 12200, "end": 12700}, "text": "Son"},
                {"span": {"start": 12750, "end": 13200}, "text": "kısım"},
                {"span": {"start": 13250, "end": 13800}, "text": "bitti."},
            ]
        }

    # 1. İki cut_map biçimi aynı kaynak milisaniyelerini, temel_kalan, kelimeler ve kesimleri verir; /api/geri-al kalktı.
    def test_01_cut_map_formats_and_sentence_splitting(self) -> None:
        job_a = self.jobs_root / "2026-12_Bicim-A"
        job_b = self.jobs_root / "2026-12_Bicim-B"

        write_json(job_a / "work" / "hizala" / "word_timestamps.json", self._sample_words())
        write_json(
            job_a / "work" / "cut_map.json",
            {
                "kept": [[0.0, 2.5], [3.5, 5.0], [12.0, 14.0]],
                "cut": [
                    [2.5, 3.5, "sessizlik 1.0 sn"],
                    [5.0, 12.0, "yedek kayıtlar"],
                ],
            },
        )

        write_json(job_b / "work" / "word_timestamps.json", self._sample_words())
        write_json(
            job_b / "work" / "cut_map.json",
            {
                "source": "kayit_studyo.wav",
                "source_ms": 14000,
                "edit_ms": 6000,
                "kept": [
                    {"source": {"start": 0, "end": 2500}, "edit": {"start": 0, "end": 2500}},
                    {"source": {"start": 3500, "end": 5000}, "edit": {"start": 2500, "end": 4000}},
                    {"source": {"start": 12000, "end": 14000}, "edit": {"start": 4000, "end": 6000}},
                ],
                "cuts": [
                    {"source": {"start": 2500, "end": 3500}, "neden": "sessizlik 1.0 sn"},
                    {"source": {"start": 5000, "end": 12000}, "neden": "yedek kayıtlar"},
                ],
            },
        )

        st_a, _, data_a = self._get_json("/api/is?ad=2026-12_Bicim-A")
        st_b, _, data_b = self._get_json("/api/is?ad=2026-12_Bicim-B")
        self.assertEqual(st_a, 200)
        self.assertEqual(st_b, 200)

        self.assertEqual(data_a["baslik"], "Bicim A")
        self.assertEqual(data_b["baslik"], "Bicim B")
        self.assertEqual(data_a["kaynak_ms"], 14000)
        self.assertEqual(data_b["kaynak_ms"], 14000)
        self.assertEqual(data_a["kurgu_ms"], 6000)
        self.assertEqual(data_b["kurgu_ms"], 6000)
        self.assertEqual(data_a["temel_kalan"], [[0, 2500], [3500, 5000], [12000, 14000]])
        self.assertEqual(data_a["temel_kalan"], data_b["temel_kalan"])
        self.assertEqual(data_a["kalan"], data_a["temel_kalan"])
        self.assertEqual(data_a["kurgu_durum"], "yok")
        self.assertIsNone(data_a["son_kurgu"])
        self.assertEqual(data_a["kelimeler"], data_b["kelimeler"])
        self.assertEqual(data_a["kelimeler"][0], [1000, 1400, "Merhaba"])
        self.assertEqual(data_a["kesimler"], data_b["kesimler"])

        kesimler = data_a["kesimler"]
        self.assertEqual(len(kesimler), 4)
        self.assertEqual(kesimler[0]["tur"], "sessizlik")
        self.assertEqual(kesimler[0]["id"], "kesim:2500-3500")
        self.assertEqual(kesimler[0]["once"], "Merhaba bugün başlıyoruz.")
        self.assertEqual(kesimler[0]["sonra"], "Şimdi ikinci kısım.")

        cumleler = [k for k in kesimler if k["tur"] == "cumle"]
        self.assertEqual(len(cumleler), 3)
        self.assertEqual(cumleler[0]["metin"], "Birinci cümle.")
        self.assertEqual(cumleler[0]["bas_ms"], 5120)
        self.assertEqual(cumleler[0]["son_ms"], 6120)
        self.assertEqual(cumleler[1]["metin"], "İkinci soru mu?")
        self.assertEqual(cumleler[2]["metin"], "Üçüncü harika!")

        # /api/geri-al removed in v2
        st_old, _, _ = self._post_json(
            "/api/geri-al",
            {"ad": "2026-12_Bicim-A", "id": "kesim:5120-6120"},
        )
        self.assertEqual(st_old, 404)

    # 2. /api/kurgu: doğrulama (çakışan, ters, sınır dışı, <80 ms -> 400); tek bekleyen madde;
    #    ikinci değişiklik kimliği yeniler; temele dönünce madde silinir; işlenmiş geçmiş kalır.
    def test_02_kurgu_validation_lifecycle_and_revert(self) -> None:
        ad = "2026-12_Kurgu"
        job_dir = self.jobs_root / ad
        write_json(job_dir / "work" / "word_timestamps.json", self._sample_words())
        write_json(
            job_dir / "work" / "cut_map.json",
            {
                "kept": [[0.0, 2.5], [3.5, 5.0], [12.0, 14.0]],
                "cut": [
                    [2.5, 3.5, "sessizlik 1.0 sn"],
                    [5.0, 12.0, "yedek kayıtlar"],
                ],
            },
        )

        # Invalid lists must return 400 with short Turkish error
        invalid_cases: list[Any] = [
            [[0, 2500], [2400, 4000]],       # overlapping
            [[3500, 5000], [0, 2500]],       # out of order
            [[2500, 1000]],                  # reversed
            [[1000, 1000]],                  # zero length
            [[-10, 1000]],                   # negative bound
            [[0, 14001]],                    # beyond kaynak_ms
            [[0, 79]],                       # shorter than 80 ms
            [[0.5, 1000]],                   # float
            [[False, 1000]],                 # bool
            "not-a-list",                    # wrong type
        ]
        for bad in invalid_cases:
            st, _, body = self._post_json("/api/kurgu", {"ad": ad, "kalan": bad})
            self.assertEqual(st, 400, f"Expected 400 for {bad!r}, got {st}")
            self.assertIn("hata", body)
            self.assertTrue(isinstance(body["hata"], str) and len(body["hata"]) > 0)

        # Adjacent split clips (a.son == b.bas) ARE valid
        split_kalan = [[0, 1200], [1200, 2500], [3500, 5000], [12000, 14000]]
        st1, _, data1 = self._post_json("/api/kurgu", {"ad": ad, "kalan": split_kalan})
        self.assertEqual(st1, 200)
        self.assertEqual(data1["kurgu_durum"], "bekliyor")
        self.assertEqual(data1["kalan"], split_kalan)

        mud_path = job_dir / "panel" / "mudahale.json"
        mud1 = json.loads(mud_path.read_text(encoding="utf-8"))
        self.assertEqual(mud1["surum"], 1)
        self.assertEqual(len(mud1["maddeler"]), 1)
        first_id = mud1["maddeler"][0]["id"]
        self.assertEqual(first_id, "kurgu:1")
        self.assertEqual(mud1["maddeler"][0]["tur"], "kurgu")
        self.assertEqual(len(mud1["maddeler"][0]["temel"]), 12)

        # Second edit replaces pending kurgu with new surum id; still only 1 kurgu item
        edited_kalan = [[0, 2500], [3500, 5000], [5120, 6120], [12000, 14000]]
        st2, _, data2 = self._post_json("/api/kurgu", {"ad": ad, "kalan": edited_kalan})
        self.assertEqual(st2, 200)
        self.assertEqual(data2["kurgu_durum"], "bekliyor")
        self.assertEqual(data2["kurgu_ms"], 7000)

        mud2 = json.loads(mud_path.read_text(encoding="utf-8"))
        self.assertEqual(mud2["surum"], 2)
        self.assertEqual(len(mud2["maddeler"]), 1)
        self.assertEqual(mud2["maddeler"][0]["id"], "kurgu:2")
        self.assertNotEqual(mud2["maddeler"][0]["id"], first_id)

        # Reverting back to temel_kalan deletes pending kurgu item
        temel = [[0, 2500], [3500, 5000], [12000, 14000]]
        st3, _, data3 = self._post_json("/api/kurgu", {"ad": ad, "kalan": temel})
        self.assertEqual(st3, 200)
        self.assertEqual(data3["kurgu_durum"], "yok")
        self.assertEqual(data3["kalan"], temel)

        mud3 = json.loads(mud_path.read_text(encoding="utf-8"))
        self.assertEqual(mud3["surum"], 3)
        self.assertEqual(mud3["maddeler"], [])

        # Processed kurgu stays in history when a new kurgu edit arrives
        st4, _, _ = self._post_json("/api/kurgu", {"ad": ad, "kalan": edited_kalan})
        self.assertEqual(st4, 200)
        rc, _, _ = run_cli(["bitti", str(job_dir), "kurgu:4", "uygulandi", "Uygulandı"])
        self.assertEqual(rc, 0)

        st5, _, _ = self._post_json("/api/kurgu", {"ad": ad, "kalan": [[0, 2500], [12000, 14000]]})
        self.assertEqual(st5, 200)
        mud5 = json.loads(mud_path.read_text(encoding="utf-8"))
        ids = [m["id"] for m in mud5["maddeler"]]
        self.assertEqual(ids, ["kurgu:4", "kurgu:5"])

    # 3. oku özet + kalan: JSON'u verir; bitti sonrası boş; cut_map değişince uyarı satırı.
    def test_03_oku_bitti_and_cut_map_change_warning(self) -> None:
        ad = "2026-12_Oku"
        job_dir = self.jobs_root / ad
        write_json(job_dir / "work" / "word_timestamps.json", self._sample_words())
        write_json(
            job_dir / "work" / "cut_map.json",
            {
                "kept": [[0.0, 2.5], [3.5, 5.0], [12.0, 14.0]],
                "cut": [
                    [2.5, 3.5, "sessizlik 1.0 sn"],
                    [5.0, 12.0, "yedek kayıtlar"],
                ],
            },
        )

        # Delete [1000, 2500] ("Merhaba bugün başlıyoruz."), tiny 20ms trim on [3520, 5000] (<40ms ignored),
        # restore [5120, 6120] ("Birinci cümle.")
        new_kalan = [[0, 1000], [3520, 5000], [5120, 6120], [12000, 14000]]
        st, _, data = self._post_json("/api/kurgu", {"ad": ad, "kalan": new_kalan})
        self.assertEqual(st, 200)
        kurgu_id = data["kurgu_id"]
        self.assertEqual(kurgu_id, "kurgu:1")

        # Verify ozet includes restored & deleted, and omits <40ms diff
        ozet = data["kurgu_ozet"]
        self.assertEqual(len(ozet), 2)
        self.assertIn("geri alındı", ozet[0])
        self.assertIn("Birinci cümle.", ozet[0])
        self.assertIn("silindi", ozet[1])
        self.assertIn("Merhaba", ozet[1])
        for line in ozet:
            self.assertNotIn("3,50", line)

        # CLI oku prints id, ozet lines, and final "kalan: [...]" JSON
        rc, out, _ = run_cli(["oku", str(job_dir)])
        self.assertEqual(rc, 0)
        out_lines = [ln for ln in out.strip().splitlines() if ln.strip()]
        self.assertIn(kurgu_id, out_lines[0])
        self.assertIn("Birinci cümle.", out)
        self.assertIn("Merhaba", out)
        self.assertNotIn("Dikkat: kesim listesi bu müdahaleden sonra değişti.", out)
        self.assertTrue(out_lines[-1].startswith("kalan: "))
        parsed_kalan = json.loads(out_lines[-1].split("kalan: ", 1)[1])
        self.assertEqual(parsed_kalan, new_kalan)

        # CLI durum updates durum.json and prints pending interventions
        rc, out_d, _ = run_cli(["durum", str(job_dir), "sahneler", "Sahneler kuruluyor"])
        self.assertEqual(rc, 0)
        self.assertIn(kurgu_id, out_d)
        self.assertIn("kalan: ", out_d)

        # If cut_map.json changes while kurgu is pending, oku prints warning line
        write_json(
            job_dir / "work" / "cut_map.json",
            {
                "kept": [[0.0, 2.5], [3.5, 5.2], [12.0, 14.0]],
                "cut": [[2.5, 3.5, "sessizlik"], [5.2, 12.0, "yedek"]],
            },
        )
        rc, out_warn, _ = run_cli(["oku", str(job_dir)])
        self.assertEqual(rc, 0)
        self.assertIn("Dikkat: kesim listesi bu müdahaleden sonra değişti.", out_warn)

        # CLI bitti marks kurgu applied -> oku empty, API kurgu_durum=yok + son_kurgu + ETag 304
        rc, _, _ = run_cli(["bitti", str(job_dir), kurgu_id, "uygulandi", "Yeni kesimler uygulandı"])
        self.assertEqual(rc, 0)

        rc, out_after, _ = run_cli(["oku", str(job_dir)])
        self.assertEqual(rc, 0)
        self.assertEqual(out_after.strip(), "Bekleyen müdahale yok.")

        st_get, hdrs, state_after = self._get_json(f"/api/is?ad={ad}")
        self.assertEqual(st_get, 200)
        self.assertIn("etag", hdrs)
        self.assertEqual(state_after["kurgu_durum"], "yok")
        self.assertEqual(state_after["son_kurgu"]["id"], kurgu_id)
        self.assertEqual(state_after["son_kurgu"]["sonuc"], "uygulandi")
        self.assertEqual(state_after["son_kurgu"]["aciklama"], "Yeni kesimler uygulandı")

        st_304, _, _ = self._request("GET", f"/api/is?ad={ad}", headers={"If-None-Match": hdrs["etag"]})
        self.assertEqual(st_304, 304)

    # 4. Sahne notu ve an notu (kaynak_ms, genel fallback); vazgeç; uygulanmış madde silinemez.
    def test_04_not_add_cancel_point_note_and_applied_immutable(self) -> None:
        ad = "2026-12_Notlar"
        job_dir = self.jobs_root / ad
        write_json(job_dir / "work" / "cut_map.json", {"kept": [[0.0, 10.0]], "cut": []})
        write_json(
            job_dir / "work" / "sahneler.json",
            [
                {"sahne": "hook", "bas": 0.0, "son": 5.0, "metin": "Giriş cümlesi."},
                {"sahne": "olay", "bas": 5.0, "son": 10.0, "metin": "Olay anlatımı."},
            ],
        )

        # Validation
        st_empty, _, _ = self._post_json("/api/not", {"ad": ad, "sahne": "hook", "metin": "   "})
        self.assertEqual(st_empty, 400)
        st_long, _, _ = self._post_json("/api/not", {"ad": ad, "sahne": "hook", "metin": "a" * 501})
        self.assertEqual(st_long, 400)
        st_bad_ms, _, _ = self._post_json(
            "/api/not", {"ad": ad, "sahne": "hook", "metin": "Test", "kaynak_ms": -5}
        )
        self.assertEqual(st_bad_ms, 400)

        # Add scene note + point note
        st1, _, data1 = self._post_json("/api/not", {"ad": ad, "sahne": "hook", "metin": "İlk not"})
        self.assertEqual(st1, 200)
        st2, _, data2 = self._post_json(
            "/api/not",
            {"ad": ad, "sahne": "hook", "metin": "An notu", "kaynak_ms": 2300},
        )
        self.assertEqual(st2, 200)

        hook_notes = data2["sahneler"][0]["notlar"]
        self.assertEqual(len(hook_notes), 2)
        note1_id = hook_notes[0]["id"]
        note2_id = hook_notes[1]["id"]
        self.assertEqual(hook_notes[1]["kaynak_ms"], 2300)
        self.assertEqual(len(data2["notlar"]), 2)

        # Cancel note 1
        st_cancel, _, data3 = self._post_json("/api/vazgec", {"ad": ad, "id": note1_id})
        self.assertEqual(st_cancel, 200)
        self.assertEqual(len(data3["sahneler"][0]["notlar"]), 1)
        self.assertEqual(data3["sahneler"][0]["notlar"][0]["id"], note2_id)

        # Mark note 2 as applied -> immutable (409)
        rc, _, _ = run_cli(["bitti", str(job_dir), note2_id, "uygulandi", "Not uygulandı"])
        self.assertEqual(rc, 0)
        st_block, _, err = self._post_json("/api/vazgec", {"ad": ad, "id": note2_id})
        self.assertEqual(st_block, 409)
        self.assertIn("hata", err)

        # Job without scenes: point note without explicit sahne falls back to "genel"
        ad_ns = "2026-12_Sahnesiz"
        dir_ns = self.jobs_root / ad_ns
        write_json(dir_ns / "work" / "cut_map.json", {"kept": [[0.0, 5.0]], "cut": []})
        st_g, _, data_g = self._post_json(
            "/api/not", {"ad": ad_ns, "sahne": "", "metin": "Genel an notu", "kaynak_ms": 1500}
        )
        self.assertEqual(st_g, 200)
        self.assertEqual(len(data_g["notlar"]), 1)
        self.assertEqual(data_g["notlar"][0]["sahne"], "genel")
        self.assertEqual(data_g["notlar"][0]["kaynak_ms"], 1500)

    # 5. Sahne kurgu->kaynak çevirisi iki cut_map biçiminde de doğru; temiz.wav önceliği; süresi uymayan ses atlanır.
    def test_05_scene_edit_to_source_and_audio_priority(self) -> None:
        # Format A: kept = [1000..3000] (edit 0..2000), [5000..8000] (edit 2000..5000)
        # Scene 1: edit [0, 2000] -> source [1000, 3000]
        # Scene 2: edit [2000, 5000] -> source [5000, 8000] (boundary seam must map start->5000, prev end->3000)
        # Scene 3 (mid-span): edit [500, 3500] -> source [1500, 6500]
        ad_a = "2026-12_SahneA"
        dir_a = self.jobs_root / ad_a
        write_json(
            dir_a / "work" / "cut_map.json",
            {"kept": [[1.0, 3.0], [5.0, 8.0]], "cut": [[0.0, 1.0, "baş"], [3.0, 5.0, "ara"]]},
        )
        write_json(
            dir_a / "work" / "sahneler.json",
            [
                {"sahne": "s1", "bas": 0.0, "son": 2.0, "metin": "Bir"},
                {"sahne": "s2", "bas": 2.0, "son": 5.0, "metin": "İki"},
                {"sahne": "s3", "bas": 0.5, "son": 3.5, "metin": "Üç"},
            ],
        )

        # Format B: exact same intervals
        ad_b = "2026-12_SahneB"
        dir_b = self.jobs_root / ad_b
        write_json(
            dir_b / "work" / "cut_map.json",
            {
                "source": "kayit_studyo.wav",
                "source_ms": 8000,
                "edit_ms": 5000,
                "kept": [
                    {"source": {"start": 1000, "end": 3000}, "edit": {"start": 0, "end": 2000}},
                    {"source": {"start": 5000, "end": 8000}, "edit": {"start": 2000, "end": 5000}},
                ],
                "cuts": [
                    {"source": {"start": 0, "end": 1000}, "neden": "baş"},
                    {"source": {"start": 3000, "end": 5000}, "neden": "ara"},
                ],
            },
        )
        write_json(
            dir_b / "storyboard_final.json",
            {
                "scenes": [
                    {"id": "s1", "edit": {"start": 0, "end": 2000}, "voice": "Bir"},
                    {"id": "s2", "edit": {"start": 2000, "end": 5000}, "voice": "İki"},
                    {"id": "s3", "edit": {"start": 500, "end": 3500}, "voice": "Üç"},
                ]
            },
        )

        st_a, _, data_a = self._get_json(f"/api/is?ad={ad_a}")
        st_b, _, data_b = self._get_json(f"/api/is?ad={ad_b}")
        self.assertEqual(st_a, 200)
        self.assertEqual(st_b, 200)

        for data in (data_a, data_b):
            scenes = data["sahneler"]
            self.assertEqual((scenes[0]["kaynak_bas_ms"], scenes[0]["kaynak_son_ms"]), (1000, 3000))
            self.assertEqual((scenes[1]["kaynak_bas_ms"], scenes[1]["kaynak_son_ms"]), (5000, 8000))
            self.assertEqual((scenes[2]["kaynak_bas_ms"], scenes[2]["kaynak_son_ms"]), (1500, 6500))

        # temiz.wav priority over cut_map.source and ham48.wav (kaynak_ms = 8000 -> 8s * 8000Hz = 64000 frames)
        temiz_bytes = write_dummy_wav(dir_b / "work" / "temiz.wav", n_frames=64000, sample_val=111)
        write_dummy_wav(dir_b / "work" / "kayit_studyo.wav", n_frames=64000, sample_val=222)
        write_dummy_wav(dir_b / "work" / "ham48.wav", n_frames=64000, sample_val=333)

        st_ses, _, ses_bytes = self._request("GET", f"/api/ses?ad={ad_b}")
        self.assertEqual(st_ses, 200)
        self.assertEqual(ses_bytes, temiz_bytes)

        # Wrong-duration temiz.wav (2s vs 8s kaynak_ms) is skipped in favor of matching ham48.wav
        write_dummy_wav(dir_a / "work" / "temiz.wav", n_frames=16000, sample_val=444)  # 2s -> mismatch!
        ham_bytes = write_dummy_wav(dir_a / "work" / "ham48.wav", n_frames=64000, sample_val=555)  # 8s -> match!

        st_ses_a, _, ses_bytes_a = self._request("GET", f"/api/ses?ad={ad_a}")
        self.assertEqual(st_ses_a, 200)
        self.assertEqual(ses_bytes_a, ham_bytes)

        # If ONLY mismatched audio exists, ses is False and /api/ses -> 404
        ad_bad = "2026-12_SureUymaz"
        dir_bad = self.jobs_root / ad_bad
        write_json(dir_bad / "work" / "cut_map.json", {"kept": [[0.0, 8.0]], "cut": []})
        write_dummy_wav(dir_bad / "work" / "temiz.wav", n_frames=16000)  # 2s vs 8s
        _, _, data_bad = self._get_json(f"/api/is?ad={ad_bad}")
        self.assertFalse(data_bad["ses"])
        st_404, _, _ = self._request("GET", f"/api/ses?ad={ad_bad}")
        self.assertEqual(st_404, 404)

    # 6. /api/video listede olmayan dosya 404, Range 206; güvenlik ve ses Range 206.
    def test_06_video_endpoint_security_and_range(self) -> None:
        ad = "2026-12_Guvenlik"
        job_dir = self.jobs_root / ad
        write_json(job_dir / "work" / "cut_map.json", {"kept": [[0.0, 2.0]], "cut": []})
        wav_bytes = write_dummy_wav(job_dir / "work" / "ham48.wav", n_frames=2 * 8000)

        # Videos in out/ sorted newest-first; non-mp4 ignored
        out_dir = job_dir / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        old_vid = out_dir / "eski.mp4"
        new_vid = out_dir / "yeni.mp4"
        other_file = out_dir / "notlar.txt"
        old_vid.write_bytes(b"OLD_MP4_" * 30)
        new_vid_bytes = bytes(range(256)) * 2
        new_vid.write_bytes(new_vid_bytes)
        other_file.write_text("gizli", encoding="utf-8")
        os.utime(old_vid, (1700000000, 1700000000))
        os.utime(new_vid, (1700001000, 1700001000))

        st_is, _, data_is = self._get_json(f"/api/is?ad={ad}")
        self.assertEqual(st_is, 200)
        self.assertEqual([v["ad"] for v in data_is["videolar"]], ["yeni.mp4", "eski.mp4"])

        # Valid video Range 206
        st_v, v_hdrs, v_chunk = self._request(
            "GET",
            f"/api/video?ad={ad}&dosya=yeni.mp4",
            headers={"Range": "bytes=10-59"},
        )
        self.assertEqual(st_v, 206)
        self.assertEqual(len(v_chunk), 50)
        self.assertEqual(v_chunk, new_vid_bytes[10:60])
        self.assertEqual(v_hdrs.get("content-range"), f"bytes 10-59/{len(new_vid_bytes)}")
        self.assertEqual(v_hdrs.get("accept-ranges"), "bytes")
        self.assertEqual(v_hdrs.get("content-type"), "video/mp4")

        # Out-of-bounds video Range -> 416
        st_voob, _, _ = self._request(
            "GET",
            f"/api/video?ad={ad}&dosya=yeni.mp4",
            headers={"Range": f"bytes={len(new_vid_bytes) + 5}-{len(new_vid_bytes) + 10}"},
        )
        self.assertEqual(st_voob, 416)

        # Unlisted / non-mp4 / traversal video -> 404
        for bad_name in ("yok.mp4", "notlar.txt", r"..\work\cut_map.json", "../out/yeni.mp4", ""):
            q = urllib.parse.quote(bad_name)
            st_bad_v, _, _ = self._request("GET", f"/api/video?ad={ad}&dosya={q}")
            self.assertEqual(st_bad_v, 404, f"Expected 404 for dosya={bad_name!r}")

        # Path traversal and unknown job -> 404
        traversal_q = urllib.parse.quote(r"..\..")
        st_trav, _, _ = self._get_json(f"/api/is?ad={traversal_q}")
        self.assertEqual(st_trav, 404)
        st_missing, _, _ = self._get_json("/api/is?ad=olmayan_is")
        self.assertEqual(st_missing, 404)
        st_post_trav, _, _ = self._post_json("/api/not", {"ad": r"..\..", "sahne": "hook", "metin": "x"})
        self.assertEqual(st_post_trav, 404)

        # Foreign Host / Origin -> 403, non-JSON POST -> 415
        st_host, _, _ = self._get_json("/api/isler", headers={"Host": "evil.example:4777"})
        self.assertEqual(st_host, 403)
        st_origin, _, _ = self._post_json(
            "/api/not",
            {"ad": ad, "sahne": "hook", "metin": "x"},
            headers={"Origin": "http://evil.example"},
        )
        self.assertEqual(st_origin, 403)
        st_ct, _, _ = self._request(
            "POST",
            "/api/not",
            body=b'{"ad":"x"}',
            headers={
                "Content-Type": "text/plain",
                "Origin": f"http://127.0.0.1:{self.port}",
            },
        )
        self.assertEqual(st_ct, 415)

        # Audio Range -> 206 and 416
        st_range, hdrs, chunk = self._request(
            "GET",
            f"/api/ses?ad={ad}",
            headers={"Range": "bytes=0-99"},
        )
        self.assertEqual(st_range, 206)
        self.assertEqual(len(chunk), 100)
        self.assertEqual(chunk, wav_bytes[:100])
        self.assertEqual(hdrs.get("content-range"), f"bytes 0-99/{len(wav_bytes)}")
        self.assertEqual(hdrs.get("accept-ranges"), "bytes")

        st_oob, _, _ = self._request(
            "GET",
            f"/api/ses?ad={ad}",
            headers={"Range": f"bytes={len(wav_bytes) + 10}-{len(wav_bytes) + 20}"},
        )
        self.assertEqual(st_oob, 416)

    # 7. Bozuk JSON 500 üretmez; yalnız GET yapmak iş klasöründe dosya oluşturmaz.
    def test_07_corrupt_json_safe_and_get_read_only(self) -> None:
        ad_corrupt = "2026-12_Bozuk"
        dir_corrupt = self.jobs_root / ad_corrupt
        (dir_corrupt / "work").mkdir(parents=True, exist_ok=True)
        (dir_corrupt / "panel").mkdir(parents=True, exist_ok=True)
        (dir_corrupt / "work" / "cut_map.json").write_text("{yarim kesilmis", encoding="utf-8")
        (dir_corrupt / "work" / "sahneler.json").write_text("[bozuk", encoding="utf-8")
        (dir_corrupt / "panel" / "durum.json").write_text("{bozuk", encoding="utf-8")
        (dir_corrupt / "panel" / "mudahale.json").write_text("{bozuk", encoding="utf-8")
        write_json(dir_corrupt / "work" / "word_timestamps.json", self._sample_words())

        st_list, _, jobs = self._get_json("/api/isler")
        self.assertEqual(st_list, 200)
        self.assertTrue(any(j["ad"] == ad_corrupt for j in jobs))

        st_job, _, data = self._get_json(f"/api/is?ad={ad_corrupt}")
        self.assertEqual(st_job, 200)
        self.assertEqual(data["adim"], "kes")
        self.assertTrue(data["adim_tahmin"])
        self.assertEqual(data["mesaj"], "Dosyalara göre tahmin")
        self.assertEqual(data["temel_kalan"], [])
        self.assertEqual(data["kalan"], [])
        self.assertEqual(data["kurgu_durum"], "yok")
        self.assertEqual(data["kesimler"], [])
        self.assertEqual(data["sahneler"], [])

        # Clean job without panel/: GET must NOT create any files or folders
        ad_clean = "2026-12_SaltOkunur"
        dir_clean = self.jobs_root / ad_clean
        write_json(dir_clean / "work" / "cut_map.json", {"kept": [[0.0, 5.0]], "cut": []})
        write_json(
            dir_clean / "storyboard_final.json",
            {"scenes": [{"id": "giris", "edit": {"start": 0, "end": 5000}, "voice": "Merhaba"}]},
        )

        before_tree = sorted(str(p.relative_to(dir_clean)) for p in dir_clean.rglob("*"))
        self.assertFalse((dir_clean / "panel").exists())

        st1, _, _ = self._get_json("/api/isler")
        st2, _, clean_data = self._get_json(f"/api/is?ad={ad_clean}")
        st3, _, _ = self._request("GET", f"/api/ses?ad={ad_clean}")
        st4, _, _ = self._request("GET", f"/api/video?ad={ad_clean}&dosya=yok.mp4")
        self.assertEqual(st1, 200)
        self.assertEqual(st2, 200)
        self.assertEqual(st3, 404)
        self.assertEqual(st4, 404)
        self.assertEqual(clean_data["adim"], "sahneler")
        self.assertEqual(len(clean_data["sahneler"]), 1)
        self.assertEqual(clean_data["sahneler"][0]["id"], "giris")

        after_tree = sorted(str(p.relative_to(dir_clean)) for p in dir_clean.rglob("*"))
        self.assertEqual(before_tree, after_tree)
        self.assertFalse((dir_clean / "panel").exists())

    # 8. Sürüm 3 dosyaları yokken /api/is sürüm 2 ile uyumlu; bozuk dosya, ../ yol ve kötü kimlik atlanır;
    #    sürüm 2 bekleyen maddeleri yüklenmeye devam eder.
    def test_08_v3_optional_files_malformed_and_v2_compat(self) -> None:
        ad_v2 = "2026-12_Surum2Uyum"
        dir_v2 = self.jobs_root / ad_v2
        write_json(dir_v2 / "work" / "cut_map.json", {"kept": [[0.0, 5.0]], "cut": []})
        write_json(
            dir_v2 / "panel" / "mudahale.json",
            {
                "surum": 3,
                "maddeler": [
                    {
                        "id": "kurgu:2",
                        "tur": "kurgu",
                        "kalan": [[0, 4000]],
                        "temel": panel.compute_temel_hash([(0, 5000)]),
                        "ozet": ["4,00–5,00 silindi"],
                        "zaman": "2026-12-28T10:00:00+03:00",
                    },
                    {
                        "id": "not:genel:1767000000000",
                        "tur": "not",
                        "sahne": "genel",
                        "kaynak_ms": 1200,
                        "metin": "Eski sürüm 2 notu",
                        "zaman": "2026-12-28T10:01:00+03:00",
                    },
                ],
            },
        )

        st_v2, _, data_v2 = self._get_json(f"/api/is?ad={ad_v2}")
        self.assertEqual(st_v2, 200)
        self.assertEqual(data_v2["anlatim_kazanc_db"], 0)
        self.assertEqual(data_v2["efektler"], [])
        self.assertEqual(data_v2["altyazilar"], [])
        self.assertEqual(data_v2["taslaklar"], [])
        self.assertEqual(data_v2["kurgu_durum"], "bekliyor")
        self.assertEqual(data_v2["kalan"], [[0, 4000]])
        self.assertEqual(len(data_v2["notlar"]), 1)
        self.assertEqual(data_v2["notlar"][0]["metin"], "Eski sürüm 2 notu")

        # Bozuk JSON ve tehlikeli yol/kimlik girişleri 500 üretmez ve atlanır
        ad_bad = "2026-12_V3Bozuk"
        dir_bad = self.jobs_root / ad_bad
        write_json(dir_bad / "work" / "cut_map.json", {"kept": [[0.0, 10.0]], "cut": []})
        write_dummy_wav(dir_bad / "work" / "efekt" / "iyi.wav", n_frames=4000)
        (dir_bad / "work" / "taslak").mkdir(parents=True, exist_ok=True)
        (dir_bad / "work" / "taslak" / "iyi.jpg").write_bytes(b"\xff\xd8\xff\xe0JPG")
        (dir_bad / "gizli.wav").write_bytes(b"SECRET")
        (dir_bad / "gizli.jpg").write_bytes(b"SECRET")

        write_json(
            dir_bad / "work" / "efektler.json",
            {
                "anlatim_kazanc_db": 6.5,
                "efektler": [
                    {"id": "iyi-1", "ad": "İyi", "dosya": "efekt/iyi.wav", "kaynak_ms": 1000, "kazanc_db": 0},
                    {"id": "kacis", "ad": "Kaçış", "dosya": "../gizli.wav", "kaynak_ms": 1000, "kazanc_db": 0},
                    {"id": "mutlak", "ad": "Mutlak", "dosya": "/etc/passwd.wav", "kaynak_ms": 1000, "kazanc_db": 0},
                    {"id": "yanlis-uzanti", "ad": "JSON", "dosya": "cut_map.json", "kaynak_ms": 1000, "kazanc_db": 0},
                    {"id": "kotu kimlik!", "ad": "Kötü", "dosya": "efekt/iyi.wav", "kaynak_ms": 1000, "kazanc_db": 0},
                    {"id": "a" * 41, "ad": "Uzun", "dosya": "efekt/iyi.wav", "kaynak_ms": 1000, "kazanc_db": 0},
                ],
            },
        )
        write_json(
            dir_bad / "work" / "altyazi.json",
            {
                "satirlar": [
                    {"id": "a1", "kaynak_bas_ms": 500, "kaynak_son_ms": 1500, "metin": "Geçerli satır"},
                    {"id": "../kotu", "kaynak_bas_ms": 500, "kaynak_son_ms": 1500, "metin": "Atlanmalı"},
                    {"id": "ters", "kaynak_bas_ms": 2000, "kaynak_son_ms": 1000, "metin": "Ters"},
                ]
            },
        )
        write_json(
            dir_bad / "work" / "taslaklar.json",
            {
                "kareler": [
                    {"id": "t1", "sahne": "s1", "dosya": "taslak/iyi.jpg"},
                    {"id": "t-kacis", "sahne": "s1", "dosya": "../gizli.jpg"},
                    {"id": "t-svg", "sahne": "s1", "dosya": "taslak/kotu.svg"},
                    {"id": "bad id", "sahne": "s1", "dosya": "taslak/iyi.jpg"},
                ]
            },
        )

        st_b, _, data_b = self._get_json(f"/api/is?ad={ad_bad}")
        self.assertEqual(st_b, 200)
        self.assertEqual(data_b["anlatim_kazanc_db"], 6.5)
        self.assertEqual([e["id"] for e in data_b["efektler"]], ["iyi-1"])
        self.assertEqual([a["id"] for a in data_b["altyazilar"]], ["a1"])
        self.assertEqual([t["id"] for t in data_b["taslaklar"]], ["t1"])

        # Tamamen bozuk JSON dosyaları 500 üretmez
        (dir_bad / "work" / "efektler.json").write_text("{bozuk", encoding="utf-8")
        (dir_bad / "work" / "altyazi.json").write_text("[bozuk", encoding="utf-8")
        (dir_bad / "work" / "taslaklar.json").write_text("{bozuk", encoding="utf-8")
        st_c, _, data_c = self._get_json(f"/api/is?ad={ad_bad}")
        self.assertEqual(st_c, 200)
        self.assertEqual(data_c["efektler"], [])
        self.assertEqual(data_c["altyazilar"], [])
        self.assertEqual(data_c["taslaklar"], [])

    # 9. /api/oge: float32 WAV süresi, fark alma, tek bekleyen madde, temele dönünce silinme,
    #    sınır dışı 400, oku ve bitti akışı.
    def test_09_oge_efekt_altyazi_float32_wav_oku_bitti(self) -> None:
        ad = "2026-12_OgeAkis"
        job_dir = self.jobs_root / ad
        write_json(job_dir / "work" / "cut_map.json", {"kept": [[0.0, 15.0]], "cut": []})
        write_float32_wav(job_dir / "work" / "efekt" / "su-1.wav", duration_ms=1250, sample_rate=8000)

        write_json(
            job_dir / "work" / "efektler.json",
            {
                "anlatim_kazanc_db": 8.4,
                "efektler": [
                    {"id": "su-1", "ad": "Su 1", "dosya": "efekt/su-1.wav", "kaynak_ms": 8074, "kazanc_db": 0}
                ],
            },
        )
        write_json(
            job_dir / "work" / "altyazi.json",
            {
                "satirlar": [
                    {"id": "a2", "kaynak_bas_ms": 2000, "kaynak_son_ms": 3500, "metin": "İlk metin"}
                ]
            },
        )

        st0, _, data0 = self._get_json(f"/api/is?ad={ad}")
        self.assertEqual(st0, 200)
        self.assertEqual(data0["anlatim_kazanc_db"], 8.4)
        self.assertEqual(data0["efektler"][0]["sure_ms"], 1250)

        # Sınır dışı ve hatalı değerler -> 400
        bad_payloads: list[dict[str, Any]] = [
            {"ad": ad, "tur": "bilinmeyen", "hedef": "su-1", "degisim": {}},
            {"ad": ad, "tur": "efekt", "hedef": "yok", "degisim": {"kapali": True}},
            {"ad": ad, "tur": "efekt", "hedef": "su-1", "degisim": {"kazanc_db": -31}},
            {"ad": ad, "tur": "efekt", "hedef": "su-1", "degisim": {"kazanc_db": 13}},
            {"ad": ad, "tur": "efekt", "hedef": "su-1", "degisim": {"kaynak_ms": -1}},
            {"ad": ad, "tur": "efekt", "hedef": "su-1", "degisim": {"kaynak_ms": 20000}},
            {"ad": ad, "tur": "efekt", "hedef": "su-1", "degisim": {"kapali": "evet"}},
            {"ad": ad, "tur": "altyazi", "hedef": "a2", "degisim": {"metin": "   "}},
            {"ad": ad, "tur": "altyazi", "hedef": "a2", "degisim": {"metin": "x" * 201}},
            {"ad": ad, "tur": "altyazi", "hedef": "a2", "degisim": {"kaynak_bas_ms": 2000, "kaynak_son_ms": 2150}},
        ]
        for bp in bad_payloads:
            st_err, _, err_body = self._post_json("/api/oge", bp)
            self.assertEqual(st_err, 400, f"Expected 400 for {bp!r}, got {st_err}")
            self.assertIn("hata", err_body)

        # Efekt tam durum gönder -> sunucu yalnız farkları kaydeder, tek bekleyen madde, özet biçimi doğru
        st1, _, d1 = self._post_json(
            "/api/oge",
            {
                "ad": ad,
                "tur": "efekt",
                "hedef": "su-1",
                "degisim": {"kapali": True, "kazanc_db": -6, "kaynak_ms": 8374},
            },
        )
        self.assertEqual(st1, 200)
        ef1 = d1["efektler"][0]
        self.assertTrue(ef1["kapali"])
        self.assertEqual(ef1["kazanc_db"], -6)
        self.assertEqual(ef1["kaynak_ms"], 8374)
        self.assertEqual(ef1["durum"], "bekliyor")
        self.assertEqual(ef1["temel"], {"kaynak_ms": 8074, "kazanc_db": 0, "kapali": False})

        mud_path = job_dir / "panel" / "mudahale.json"
        mud1 = json.loads(mud_path.read_text(encoding="utf-8"))
        self.assertEqual(len(mud1["maddeler"]), 1)
        self.assertEqual(mud1["maddeler"][0]["id"], "efekt:su-1:1")
        self.assertEqual(mud1["maddeler"][0]["ozet"], "Su 1 kapatıldı, −6 dB, 0,30 sn sonraya")
        self.assertEqual(
            mud1["maddeler"][0]["degisim"],
            {"kapali": True, "kazanc_db": -6, "kaynak_ms": 8374},
        )

        # İkinci değişiklik aynı hedef için tek maddeyi yeni surum kimliğiyle değiştirir
        st2, _, _ = self._post_json(
            "/api/oge",
            {
                "ad": ad,
                "tur": "efekt",
                "hedef": "su-1",
                "degisim": {"kapali": False, "kazanc_db": -6, "kaynak_ms": 8074},
            },
        )
        self.assertEqual(st2, 200)
        mud2 = json.loads(mud_path.read_text(encoding="utf-8"))
        self.assertEqual(len(mud2["maddeler"]), 1)
        self.assertEqual(mud2["maddeler"][0]["id"], "efekt:su-1:2")
        self.assertEqual(mud2["maddeler"][0]["degisim"], {"kazanc_db": -6})

        # Altyazı değişikliği + oku çıktısı
        st_az, _, d_az = self._post_json(
            "/api/oge",
            {
                "ad": ad,
                "tur": "altyazi",
                "hedef": "a2",
                "degisim": {"metin": "Yeni metin", "kapali": False, "kaynak_bas_ms": 2000, "kaynak_son_ms": 3500},
            },
        )
        self.assertEqual(st_az, 200)
        self.assertEqual(d_az["altyazilar"][0]["metin"], "Yeni metin")
        self.assertEqual(d_az["altyazilar"][0]["durum"], "bekliyor")

        rc, out, _ = run_cli(["oku", str(job_dir)])
        self.assertEqual(rc, 0)
        self.assertIn("efekt:su-1:2 | efekt | Su 1 −6 dB", out)
        self.assertIn('degisim: {"kazanc_db":-6}', out)
        self.assertIn("altyazi:a2:3 | altyazi |", out)
        self.assertIn('degisim: {"metin":"Yeni metin"}', out)

        # Altyazıyı dosyadaki değerine döndür -> bekleyen madde silinir
        st_rev, _, d_rev = self._post_json(
            "/api/oge",
            {
                "ad": ad,
                "tur": "altyazi",
                "hedef": "a2",
                "degisim": {"metin": "İlk metin", "kapali": False, "kaynak_bas_ms": 2000, "kaynak_son_ms": 3500},
            },
        )
        self.assertEqual(st_rev, 200)
        self.assertEqual(d_rev["altyazilar"][0]["durum"], "yok")

        # Kurgucu efekti uygular, dosyayı günceller ve bitti der
        write_json(
            job_dir / "work" / "efektler.json",
            {
                "anlatim_kazanc_db": 8.4,
                "efektler": [
                    {"id": "su-1", "ad": "Su 1", "dosya": "efekt/su-1.wav", "kaynak_ms": 8074, "kazanc_db": -6}
                ],
            },
        )
        rc_b, _, _ = run_cli(["bitti", str(job_dir), "efekt:su-1:2", "uygulandi", "Seviye düşürüldü"])
        self.assertEqual(rc_b, 0)

        rc_o2, out2, _ = run_cli(["oku", str(job_dir)])
        self.assertEqual(rc_o2, 0)
        self.assertEqual(out2.strip(), "Bekleyen müdahale yok.")

        _, _, d_after = self._get_json(f"/api/is?ad={ad}")
        self.assertEqual(d_after["efektler"][0]["kazanc_db"], -6)
        self.assertEqual(d_after["efektler"][0]["temel"]["kazanc_db"], -6)
        self.assertEqual(d_after["efektler"][0]["durum"], "uygulandi")

    # 10. /api/efekt Range 206, listede olmayan 404; /api/taslak aynı; kare değişince eski onay düşer.
    def test_10_efekt_taslak_endpoints_range_and_mtime_invalidation(self) -> None:
        ad = "2026-12_TaslakEfekt"
        job_dir = self.jobs_root / ad
        write_json(job_dir / "work" / "cut_map.json", {"kept": [[0.0, 10.0]], "cut": []})
        wav_bytes = write_float32_wav(job_dir / "work" / "efekt" / "fis.wav", duration_ms=500, sample_rate=8000)

        taslak_path = job_dir / "work" / "taslak" / "s2-1.jpg"
        taslak_path.parent.mkdir(parents=True, exist_ok=True)
        img_bytes_v1 = b"\xff\xd8\xff\xe0" + bytes(range(200))
        taslak_path.write_bytes(img_bytes_v1)
        os.utime(taslak_path, (1700000100, 1700000100))

        write_json(
            job_dir / "work" / "efektler.json",
            {"efektler": [{"id": "fis", "ad": "Fiş", "dosya": "efekt/fis.wav", "kaynak_ms": 2000, "kazanc_db": 0}]},
        )
        write_json(
            job_dir / "work" / "taslaklar.json",
            {"kareler": [{"id": "s2-1", "sahne": "2 Hızlı dolum", "dosya": "taslak/s2-1.jpg"}]},
        )

        # /api/efekt Range 206 + 404 unlisted
        st_ef, hdr_ef, chunk_ef = self._request(
            "GET", f"/api/efekt?ad={ad}&id=fis", headers={"Range": "bytes=0-63"}
        )
        self.assertEqual(st_ef, 206)
        self.assertEqual(chunk_ef, wav_bytes[:64])
        self.assertEqual(hdr_ef.get("content-range"), f"bytes 0-63/{len(wav_bytes)}")
        self.assertEqual(hdr_ef.get("content-type"), "audio/wav")

        st_ef404, _, _ = self._request("GET", f"/api/efekt?ad={ad}&id=olmayan")
        self.assertEqual(st_ef404, 404)

        # /api/taslak 200, Range 206, 404 unlisted
        st_ts, hdr_ts, chunk_ts = self._request(
            "GET", f"/api/taslak?ad={ad}&id=s2-1", headers={"Range": "bytes=4-33"}
        )
        self.assertEqual(st_ts, 206)
        self.assertEqual(chunk_ts, img_bytes_v1[4:34])
        self.assertEqual(hdr_ts.get("content-type"), "image/jpeg")

        st_ts404, _, _ = self._request("GET", f"/api/taslak?ad={ad}&id=olmayan")
        self.assertEqual(st_ts404, 404)

        # Taslak düzelt metinsiz 400; onay 200
        st_bad_fix, _, _ = self._post_json(
            "/api/oge", {"ad": ad, "tur": "taslak", "hedef": "s2-1", "degisim": {"karar": "duzelt", "metin": "  "}}
        )
        self.assertEqual(st_bad_fix, 400)

        st_ok, _, d_ok = self._post_json(
            "/api/oge", {"ad": ad, "tur": "taslak", "hedef": "s2-1", "degisim": {"karar": "onay"}}
        )
        self.assertEqual(st_ok, 200)
        self.assertEqual(d_ok["taslaklar"][0]["karar"], "onay")
        self.assertEqual(d_ok["taslaklar"][0]["durum"], "bekliyor")
        surum_v1 = d_ok["taslaklar"][0]["surum"]

        rc_o, out_o, _ = run_cli(["oku", str(job_dir)])
        self.assertEqual(rc_o, 0)
        self.assertIn("taslak:s2-1:1 | taslak | 2 Hızlı dolum taslağı onaylandı", out_o)
        self.assertIn('degisim: {"karar":"onay"}', out_o)

        # Onaylandıktan sonra kare dosyası güncellenince eski onay (bekleyen de işlenmiş de) düşer
        rc_b, _, _ = run_cli(["bitti", str(job_dir), "taslak:s2-1:1", "uygulandi", "Onay alındı"])
        self.assertEqual(rc_b, 0)
        _, _, d_applied = self._get_json(f"/api/is?ad={ad}")
        self.assertEqual(d_applied["taslaklar"][0]["karar"], "onay")
        self.assertEqual(d_applied["taslaklar"][0]["durum"], "uygulandi")

        img_bytes_v2 = b"\xff\xd8\xff\xe0" + bytes(reversed(range(200)))
        taslak_path.write_bytes(img_bytes_v2)
        os.utime(taslak_path, (1700000500, 1700000500))

        _, _, d_new = self._get_json(f"/api/is?ad={ad}")
        self.assertNotEqual(d_new["taslaklar"][0]["surum"], surum_v1)
        self.assertIsNone(d_new["taslaklar"][0]["karar"])
        self.assertEqual(d_new["taslaklar"][0]["durum"], "yok")

        # Bekleyen bir düzeltme varken de dosya değişirse eski bekleyen karar düşer ve oku boş döner
        st_fix, _, d_fix = self._post_json(
            "/api/oge",
            {"ad": ad, "tur": "taslak", "hedef": "s2-1", "degisim": {"karar": "duzelt", "metin": "Işık daha yumuşak"}},
        )
        self.assertEqual(st_fix, 200)
        self.assertEqual(d_fix["taslaklar"][0]["karar"], "duzelt")

        taslak_path.write_bytes(img_bytes_v1)
        os.utime(taslak_path, (1700000900, 1700000900))

        _, _, d_expired = self._get_json(f"/api/is?ad={ad}")
        self.assertIsNone(d_expired["taslaklar"][0]["karar"])
        self.assertEqual(d_expired["taslaklar"][0]["durum"], "yok")

        rc_exp, out_exp, _ = run_cli(["oku", str(job_dir)])
        self.assertEqual(rc_exp, 0)
        self.assertEqual(out_exp.strip(), "Bekleyen müdahale yok.")

    # 11. index.html içindeki window.KurguModel sürüm 3 saf işlevlerini dışa aktarır.
    def test_11_kurgu_model_exports_v3_pure_functions(self) -> None:
        html_path = Path(panel.__file__).resolve().parent / "index.html"
        html = html_path.read_text(encoding="utf-8")
        model_start = html.index("window.KurguModel = Object.freeze({")
        model_end = html.index("});", model_start)
        export_block = html[model_start:model_end]
        for fn_name in (
            "projectEffectToEdit",
            "layoutEffects",
            "projectSubtitleToEdit",
            "createUnifiedHistory",
            "pushUnifiedHistory",
            "undoUnifiedHistory",
            "redoUnifiedHistory",
            "diffSnapshots",
            "dbToGain",
            "clampEffectGain",
        ):
            self.assertIn(fn_name, export_block, f"Missing {fn_name} in window.KurguModel")


if __name__ == "__main__":
    unittest.main()

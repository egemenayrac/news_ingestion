"""news_ingestion çekirdek birim ve regresyon testleri (ağ, Oracle ve canlı LLM olmadan çalışır)."""
from __future__ import annotations

import importlib
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import ayarlar  # noqa: E402

ayarlar._GERIYE_GUN = 10   # 1_scraper ve 4_resmi_ilanlar yüklenirken tarih sormasın
from ews import llm as ews_llm  # noqa: E402
from ews import olay as ews_olay  # noqa: E402
from ews import portfoy as ews_portfoy  # noqa: E402
from ews import tablolar as ews_tablolar  # noqa: E402


def test_build_themes_strict_stems_similarity_cache_and_nan_guard(tmp_path):
    cache = ews_llm.Cache(tmp_path / "cache.jsonl")
    calls = {"ask": 0, "sim": 0}

    class FakeLLM:
        def ask(self, system, user, max_tokens=0):
            calls["ask"] += 1
            return {
                "temalar": [
                    {
                        "tema": "Rekabet Kurumu Soruşturması",
                        "aciklama": "Sektör genelinde ortak risk ve kredi baskısı oluşturan süreç",
                        "kanit_kelimeler": ["rekabet", "soruşturma"],
                        "maddeler": [0, 1, 2],
                    }
                ]
            }, "ok"

        def similarity(self, text, categories, threshold=0.5):
            calls["sim"] += 1
            # Sadece 3. madde (halüsinasyon) için çağrılır; düşük skor döner
            return {categories[0]: 0.20}

    df = pd.DataFrame([
        {
            "Şirket": 1, "Şirket_Adi": "Firma A", "Tarih": "2026-10-01",
            "Başlık": "Rekabet Kurumu Firma A hakkında soruşturma açtı", "URL": "http://ex/1",
            "LLM_Alaka": "odak", "Alinti_Dogrulandi": True, "LLM_Olay": "dava_ceza",
            "LLM_Ozet": "Rekabet soruşturması açıldı", "LLM_Alinti": "Rekabet Kurumu soruşturma başlattı.",
        },
        {
            "Şirket": 2, "Şirket_Adi": "Firma B", "Tarih": "2026-10-02",
            "Başlık": "Firma B de rekabet soruşturması kapsamında", "URL": "http://ex/2",
            "LLM_Alaka": "odak", "Alinti_Dogrulandi": True, "LLM_Olay": "dava_ceza",
            "LLM_Ozet": "Rekabet incelemesi başlatıldı", "LLM_Alinti": "Rekabet Kurumu inceleme açtı.",
        },
        {
            "Şirket": 3, "Şirket_Adi": "Firma C", "Tarih": "2026-10-03",
            "Başlık": "Firma C depo yangını sonrası üretim durdu", "URL": "http://ex/3",
            "LLM_Alaka": "odak", "Alinti_Dogrulandi": True, "LLM_Olay": "faaliyet_kesintisi",
            "LLM_Ozet": "Depo yangını nedeniyle sektör riski", "LLM_Alinti": "Yangın sebebiyle hat durdu.",
        },
    ])
    # Bilerek Firma 2'yi companies'ten eksik bırakarak NaN max() korumasını da test et
    companies = pd.DataFrame([{"Şirket": 999, "LLM_Sinyali": ews_olay.STAGE_LABEL[2]}])
    fin = pd.DataFrame(columns=["Şirket", "Toplam_Bakiye_TRY"])

    llm = FakeLLM()
    t1 = ews_portfoy.build_themes(df, companies, fin, llm, cache)
    assert len(t1) == 1
    assert t1.iloc[0]["Sirket_Sayisi"] == 2
    assert "Firma C" not in t1.iloc[0]["Sirketler"]
    assert t1.iloc[0]["En_Yuksek_Haber_Sinyali"] == ews_olay.STAGE_LABEL[1]
    assert calls["sim"] == 1

    # İkinci koşuda similarity önbellekten okunmalı (yeni çağrı olmamalı)
    t2 = ews_portfoy.build_themes(df, companies, fin, llm, cache)
    assert len(t2) == 1
    assert calls["sim"] == 1


def test_scraper_fails_fast_on_404(monkeypatch):
    scraper = importlib.import_module("1_scraper")
    attempts = {"n": 0}

    class FakeSession:
        def get(self, url, timeout=None):
            attempts["n"] += 1
            return SimpleNamespace(status_code=404, content=b"Not Found")

    monkeypatch.setattr(scraper, "get_session", lambda: FakeSession())
    assert scraper.get_content_with_retry("https://example.com/missing.xml", retries=3) == ""
    assert attempts["n"] == 1
    assert scraper.get_soup_with_retry("https://example.com/missing.html", retries=3) is None
    assert attempts["n"] == 2


def test_llm_client_uses_thread_local_session(monkeypatch):
    import threading

    client = ews_llm.LLMClient(url="https://example.local/v1/chat/completions", key="Bearer test-key")
    s_main = client._get_session()
    assert s_main is client._get_session()

    other_ids = []
    t = threading.Thread(target=lambda: other_ids.append(id(client._get_session())))
    t.start()
    t.join()
    assert other_ids[0] != id(s_main)

    called = {"session_post": 0}

    class FakeResp:
        ok = True
        status_code = 200

        def json(self):
            return {"choices": [{"finish_reason": "stop", "message": {"content": '{"alaka": "odak"}'}}]}

    def fake_post(url, **kwargs):
        called["session_post"] += 1
        assert kwargs["headers"]["Authorization"] == "Bearer test-key"
        return FakeResp()

    monkeypatch.setattr(s_main, "post", fake_post)
    obj, status = client.ask("sys", "usr")
    assert status == "ok"
    assert obj == {"alaka": "odak"}
    assert called["session_post"] == 1


def test_3_llm_dogrulama_reads_key_even_when_todo_empty(tmp_path, monkeypatch):
    mod = importlib.import_module("3_llm_dogrulama")
    key_file = tmp_path / ".llm_key.txt"
    key_file.write_text("dosya-anahtari", encoding="utf-8")
    monkeypatch.setattr(ayarlar, "LLM_API_KEY", "")
    monkeypatch.setattr(ayarlar, "KEY_FILE_PATH", key_file)
    monkeypatch.delenv("EWS_LLM_KEY", raising=False)

    assert ayarlar.get_llm_api_key(interactive=False) == "dosya-anahtari"

    captured = {}
    orig_cls = mod.LLMClient

    def spy_client(**kwargs):
        captured.update(kwargs)
        return orig_cls(**kwargs)

    monkeypatch.setattr(mod, "LLMClient", spy_client)
    monkeypatch.setattr(mod, "LLM", {"url": "https://example.local/v1/chat/completions", "key": "", "model": ""})
    monkeypatch.setattr(mod, "CACHE_PATH", tmp_path / "c.jsonl")
    monkeypatch.setattr(mod, "CIKTI_PATH", tmp_path / "out.xlsx")
    monkeypatch.setattr(mod, "DASHBOARD_PATH", tmp_path / "dash.html")
    monkeypatch.setattr(mod, "GECMIS_PATH", tmp_path / "hist.jsonl")
    monkeypatch.setattr(mod, "KONTROL_PATH", tmp_path / "chk.jsonl")
    monkeypatch.setattr(mod, "LLM_VERIFY_SSL", False)

    # Önbellekte zaten var olan tek bir eşleşme -> todo boş olacak ama key yine de okunmalı
    sample = pd.DataFrame([{
        "Tarih": "2026-10-01", "Kaynak": "Test", "Başlık": "Başlık", "URL": "http://ex/1", "Metin": "Metin",
        "Şirket": 1, "Şirket_Adi": "ABC", "Eşleşen_Alias": "ABC", "Ortak": None, "Metin_Snippet": "ABC",
        "_Anahtar": "URL::ex/1|1|5",
    }])
    cache = ews_llm.Cache(tmp_path / "c.jsonl")
    cache.put("URL::ex/1|1|5", {"alaka": "alakasiz", "alaka_gerekce": "test"})
    monkeypatch.setattr(mod, "load_matches", lambda: sample)
    monkeypatch.setattr(ews_portfoy, "load_financials", lambda: pd.DataFrame())

    mod.run()
    assert captured["key"] == "dosya-anahtari"


def test_write_excel_cleans_strings_only(tmp_path):
    out = tmp_path / "test.xlsx"
    df = pd.DataFrame({"Ad": ["A\x00B"], "Tutar": [123.45], "_gizli": ["x"]})
    written = ews_tablolar.write_excel({"Sayfa": df}, out)
    back = pd.read_excel(written, sheet_name="Sayfa")
    assert list(back.columns) == ["Ad", "Tutar"]
    assert back.iloc[0]["Ad"] == "AB"
    assert back.iloc[0]["Tutar"] == 123.45


def test_ilan_gov_tr_api_and_vkn_extraction(monkeypatch):
    from datetime import datetime, timezone

    mod = importlib.import_module("4_resmi_ilanlar")
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)

    # Hem önekli (VKN: ...) hem mahkeme üslubu (... vergi numaralı) VKN çıkarımı
    tag = mod.extract_identifiers(
        "Bursa Ticaret Sicil'de kayıtlı 1112223334 vergi numaralı ÖRNEK A.Ş. ve VKN: 1234567890 borçlu."
    )
    assert "1112223334" in tag
    assert "1234567890" in tag

    # Gerçek kişi TCKN'leri maskelenmeli, 10 haneli şirket VKN'si korunmalı
    masked = mod.mask_tckn(
        "1112223334 vergi numaralı ÖRNEK A.Ş., 11111111111 TC Kimlik numaralı Kişi ve komiser (TC. 22222222222)."
    )
    assert "1112223334" in masked
    assert "11111111111" not in masked
    assert "22222222222" not in masked
    # Etiketsiz TCKN ve 11 haneli telefon da maskelenir; 16 haneli MERSİS korunur
    bare = mod.mask_tckn("Hukukçu Ad Soyad 12345678901, Tel: 05321234567, MERSİS 0987654321098765")
    assert "12345678901" not in bare and "05321234567" not in bare
    assert "0987654321098765" in bare

    today_tr = datetime.now(timezone.utc).strftime("%d.%m.%Y")
    seen_posts = []
    seen_gets = []

    class FakeResp:
        def __init__(self, status_code, body):
            self.status_code = status_code
            self._body = body

        def json(self):
            return self._body

    class FakeSession:
        def post(self, url, json=None, headers=None, timeout=None, **kwargs):
            assert "verify" not in kwargs  # TLS ayarı session.verify'dan gelmeli
            seen_posts.append((url, json, headers))
            return FakeResp(200, {
                "success": True,
                "result": {
                    "numFound": 1,
                    "ads": [{
                        "id": 1000000,
                        "adNo": "ILN00000000",
                        "title": "Konkordato mühlet kararının ilanen tebliği",
                        "advertiserName": "ÖRNEK 2. ASLİYE TİCARET MAHKEMESİ",
                        "publishStartDate": today_tr,
                        "urlStr": "/ilan/1000000/konkordato-muhlet-karari",
                    }],
                },
            })

        def get(self, url, params=None, headers=None, timeout=None, **kwargs):
            assert "verify" not in kwargs  # TLS ayarı session.verify'dan gelmeli
            seen_gets.append((url, params, headers))
            return FakeResp(200, {
                "success": True,
                "result": {
                    "id": 1000000,
                    "content": (
                        "<p>1112223334 vergi numaralı ÖRNEK KONFEKSİYON A.Ş. ve 11111111111 TC Kimlik numaralı "
                        "kişi hakkında üç ay süre ile GEÇİCİ MÜHLET kararı verilmesine ve konkordato komiseri "
                        "(TC. 22222222222) atanmasına karar verildi.</p>"
                    ),
                },
            })

    rows = mod.fetch_ilan_gov_tr(FakeSession(), existing_urls=set(), days=10, max_pages=1)
    assert len(rows) == 1  # 4 arama teriminde aynı ilan tekilleştirilmeli
    assert len(seen_gets) == 1
    assert seen_posts[0][0] == mod.ILAN_GOV_SEARCH_API
    assert seen_posts[0][1]["keys"]["ats"] == [mod.ILAN_GOV_AD_TYPE_TEBLIGAT]
    assert seen_posts[0][2]["x-request-origin"] == "IGT-UI"
    assert seen_gets[0][0] == mod.ILAN_GOV_DETAIL_API
    assert seen_gets[0][1] == {"id": "1000000"}
    assert "[VKN: 1112223334]" in rows[0]["Başlık"]
    assert rows[0]["URL"] == "https://www.ilan.gov.tr/ilan/1000000/konkordato-muhlet-karari"
    assert "GEÇİCİ MÜHLET" in rows[0]["Metin"]
    assert "11111111111" not in rows[0]["Metin"]
    assert "22222222222" not in rows[0]["Metin"]


def test_baslat_respects_enable_resmi_ilanlar(monkeypatch):
    baslat = importlib.import_module("baslat")
    scraper = importlib.import_module("1_scraper")
    resmi = importlib.import_module("4_resmi_ilanlar")
    called = {"scraper": 0, "resmi": 0}

    monkeypatch.setattr(scraper, "run_ingestion_pipeline", lambda: called.__setitem__("scraper", called["scraper"] + 1))
    monkeypatch.setattr(resmi, "run_official_gazette_pipeline", lambda: called.__setitem__("resmi", called["resmi"] + 1))

    monkeypatch.setattr(ayarlar, "ENABLE_RESMI_ILANLAR", False)
    baslat.run_step("3")
    assert called == {"scraper": 1, "resmi": 0}

    monkeypatch.setattr(ayarlar, "ENABLE_RESMI_ILANLAR", True)
    baslat.run_step("3")
    assert called == {"scraper": 2, "resmi": 1}



"""Kurumsal Kredi Riski Erken Uyarı Sistemi (EWS) - Merkezi Ayarlar (ayarlar.py).

Bütün betikler (1_scraper, 2_sql_to_parquet, 3_llm_dogrulama, 4_resmi_ilanlar, 5_geriye_test, baslat)
sunucu adreslerini, dosya yollarını ve eşik değerlerini bu dosyadan okur.

ŞİFRE VE API ANAHTARI GÜVENLİĞİ:
  - Şifreleri ve API anahtarlarını bu dosyaya yazıp GitHub'a göndermeyin.
  - Eğer `LLM_API_KEY` veya `ORACLE_PASSWORD` boş bırakılırsa:
      1. Önce ortam değişkenlerine (`EWS_LLM_KEY`, `EWS_ORACLE_PASS`, `EWS_PROXY_USER`, `EWS_PROXY_PASS`),
      2. Sonra aynı klasördeki `.llm_key.txt` (gitignore'dadır) dosyasına bakılır,
      3. İkisi de yoksa program çalıştığında konsoldan (Spyder / terminal) Türkçe olarak sorulur.
  - Kendi bilgisayarınızda kalıcı ayar yapmak isterseniz `ayarlar_local.py` adında bir dosya oluşturup
    sadece değiştirmek istediğiniz değişkenleri içine yazabilirsiniz (`ayarlar_local.py` gitignore'dadır
    ve otomatik olarak buradaki değerlerin üzerine yazılır).
"""

from __future__ import annotations

import getpass
import os
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent

# =============================================================================
# 1. AĞ VE PROXY AYARLARI (1_scraper.py & 4_resmi_ilanlar.py)
# =============================================================================
NETWORK_MODE = "BANK"                  # "BANK" (kurumsal proxy) veya "HOME" (doğrudan internet)
PROXY_HOST = "<PROXY_HOST>:<PORT>"
PROXY_YEDEK: list = []                 # detaylı analizde ana proxy çalışmazsa denenecek yedekler ("host:port")
PROXY_BYPASS_DOMAINS = ["cnbce.com"]   # BANK modunda bile proxy'siz gidilecek siteler
LOOKBACK_DAYS = 10                     # Yalnızca haber dosyası hiç yoksa kullanılır; tarama başlangıcı çalışırken sorulur
ENABLE_RESMI_ILANLAR = True            # İlan.gov.tr konkordato/iflas taraması (hukuk onayı 24 Kasım)
SCRAPER_MAX_WORKERS = 8                # Eşzamanlı haber indirme iş parçacığı sayısı

# =============================================================================
# 2. ORACLE VERİ AMBARI (DWH) AYARLARI (2_sql_to_parquet.py)
# =============================================================================
ORACLE_HOST = "<ORACLE_HOST>"
ORACLE_PORT = 1521
ORACLE_SERVICE = "<SERVICE_NAME>"
ORACLE_USER = "<ORACLE_USER>"
ORACLE_PASSWORD = ""                   # Boş bırakın; çalıştırıldığında sorulur
ORACLE_SCHEMA = "<SEMA>"               # portfoy_tablosu tablosunun şeması
ORACLE_PARTNER_SCHEMA = "<SEMA>"       # ortaklik_tablosu tablosunun şeması
PORTFOY_SAYISI = 100                   # bakiyeye göre ilk kaç müşteri izlenir (2_sql_to_parquet); artırınca LLM yükü de artar

# Eğer aynı klasörde `portfoy_sorgusu.sql` varsa, SQL Developer'da elle çalıştırmak yerine doğrudan Python içinden
# o sorguyu çalıştırabilir veya portfoy_tablosu tablosunun kaç günlük olduğunu kontrol edebiliriz.
SORGU_TXT_PATH = ROOT_DIR / "portfoy_sorgusu.sql"
STALE_DATA_WARN_DAYS = 30              # structured_data.parquet bu günden eskiyse kullanıcı uyarılır

# =============================================================================
# 3. KURUM İÇİ LLM SERVİSİ AYARLARI (3_llm_dogrulama.py & 5_geriye_test.py)
# =============================================================================
LLM_URL = "https://<SUNUCU>/v1/chat/completions"
LLM_API_KEY = ""                       # Boş bırakılırsa .llm_key.txt'den okunur veya çalışırken sorulur
LLM_MODEL = ""                         # Kurumsal endpoint "model" alanını reddediyorsa boş bırakın
LLM_VERIFY_SSL = "windows"             # "windows" (Windows sertifika deposu), True, False veya PEM dosya yolu
LLM_TIMEOUT = 300                      # İstek zaman aşımı (saniye)
LLM_WORKERS = 1                        # Kişisel API anahtarında paralel limit 1 ise 1 yapın (429 almamak için)
LLM_RETRIES = 3                        # Geçici ağ/5xx/429 hatalarında tekrar deneme sayısı
LLM_MAX_TOKENS = 1024                  # Yanıt başına azami token
LLM_LIMIT = 0                          # 0 = tüm yeni eşleşmeleri sor; test için örn. 20

# =============================================================================
# 4. EŞLEŞTİRME VE SKORLAMA EŞİKLERİ
# =============================================================================
AGGREGATION_WINDOW_DAYS = 180          # Haber eşleştirme penceresi (son 180 gün)
ALIAS_MIN_ESLESME = 3                  # Hiçbiri kabul edilmeyen alias için çıkarma önerisi alt sınırı
ZAYIF_DSCR = 1.2                       # Altındaki DSCR "zayıf finansal" sayılır (kâr düşüşüyle birleşince Stage 2)

# Panel (7_panel.py / baslat.py -> 7): dashboard'u yerel sunucudan açar; şirket panelindeki "Detaylı analiz" bağlantısı
# bu adrese gider ve analizi başlatır. Yalnızca bu bilgisayardan erişilir. dwh_agent ile ilgisi yoktur.
PANEL_PORT = 8765
AJAN_URL = f"http://127.0.0.1:{PANEL_PORT}"

# Detaylı analiz (6_sirket_inceleme.py / baslat.py -> 6) için DWH sorgu şablonları. Analiz SQL yazamaz; yalnızca
# bunları çalıştırır, :cid incelenen şirketin müşteri numarasıyla bağlanır. DOĞRULANMADI: önce her birini SQL
# Developer'da :cid yerine bir müşteri numarası yazarak deneyin, sonra başındaki # işaretlerini kaldırın.
# Boş kalırsa notun "banka verisi" bölümü boş kalır, analiz yine çalışır.
INCELEME_SORGULARI = {
    # "ornek_sorgu": {
    #     "aciklama": "sorgunun ne getirdiği",
    #     "sql": """SELECT part_id, <KOLON> FROM <SEMA>.<TABLO> WHERE counterparty_id = :cid ORDER BY part_id""",
    # },
}

# =============================================================================
# 5. DOSYA YOLLARI — veri ve çıktılar data/ klasöründe, kod ana klasörde
# =============================================================================
DATA_DIR = ROOT_DIR / "data"
try:
    DATA_DIR.mkdir(exist_ok=True)
except OSError:
    pass
_ESKI_YERDE = []


def _veri(ad: str) -> Path:
    """data/<ad>; dosya henüz data/'ya taşınmamış ama ana klasörde duruyorsa ana klasördeki kullanılır (veri kaybı
    olmasın diye). Taşındıktan sonra kendiliğinden data/'dakine geçer."""
    yeni, eski = DATA_DIR / ad, ROOT_DIR / ad
    if not yeni.exists() and eski.exists():
        _ESKI_YERDE.append(ad)
        return eski
    return yeni


NEWS_PARQUET_PATH = _veri("news.parquet")
STRUCTURED_PARQUET_PATH = _veri("structured_data.parquet")
PORTFOLIO_CONFIG_PATH = _veri("portfolio_config.py")
CACHE_PATH = _veri("llm_cache.jsonl")
KONTROL_PATH = _veri("kontrol_etiketleri.jsonl")
GECMIS_PATH = _veri("dashboard_gecmis.jsonl")
EXCEL_OUTPUT_PATH = _veri("llm_dogrulama.xlsx")
DASHBOARD_OUTPUT_PATH = _veri("dashboard.html")
KEY_FILE_PATH = ROOT_DIR / ".llm_key.txt"     # anahtar dosyası ana klasörde kalır
if _ESKI_YERDE:
    print(f"[BİLGİ] Şu dosyalar hâlâ ana klasörde kullanılıyor; istediğinizde {DATA_DIR} klasörüne taşıyabilirsiniz: "
          + ", ".join(_ESKI_YERDE))


# =============================================================================
# 6. Yerel Override (ayarlar_local.py varsa buradaki ayarların üzerine yazar)
# =============================================================================
try:
    from ayarlar_local import *  # noqa: F401, F403
except ImportError:
    pass


# =============================================================================
# 7. Kullanıcı Dostu ("Idiot-Proof") Kimlik Bilgisi Yardımcıları
# =============================================================================
def get_llm_api_key(interactive: bool = True) -> str:
    """LLM API anahtarını sırasıyla ayarlar.py, EWS_LLM_KEY ortam değişkeni veya .llm_key.txt dosyasından okur.
    Hiçbiri yoksa ve interactive=True ise kullanıcıya konsoldan sorup .llm_key.txt'ye kaydeder."""
    if LLM_API_KEY and LLM_API_KEY.strip():
        return LLM_API_KEY.strip()
    env_key = os.getenv("EWS_LLM_KEY")
    if env_key and env_key.strip():
        return env_key.strip()
    if KEY_FILE_PATH.exists():
        saved = KEY_FILE_PATH.read_text(encoding="utf-8").strip()
        if saved:
            return saved
    if not interactive:
        return ""
    print("\n" + "=" * 70)
    print("[AYAR GEREKLİ] LLM API Anahtarı bulunamadı.")
    print("İpucu: Anahtarınız '.llm_key.txt' dosyasına kaydedilecek (Git'e yüklenmez),")
    print("böylece bir sonraki çalıştırmada tekrar girmeniz gerekmeyecek.")
    print("=" * 70)
    entered = getpass.getpass("LLM API Anahtarınızı girin (veya Enter ile geçin): ").strip()
    if entered:
        try:
            KEY_FILE_PATH.write_text(entered, encoding="utf-8")
            print("[BİLGİ] API anahtarı '.llm_key.txt' dosyasına kaydedildi.")
        except OSError:
            pass
    return entered


def get_llm_url(interactive: bool = True) -> str:
    """LLM sunucu adresi yer tutucu (<SUNUCU>) içeriyorsa kullanıcıyı uyarır ve adresi sorar."""
    url = os.getenv("EWS_LLM_URL") or LLM_URL
    if "<SUNUCU>" not in url or not interactive:
        return url
    print("\n" + "=" * 70)
    print("[AYAR GEREKLİ] `ayarlar.py` içindeki LLM_URL henüz doldurulmamış:")
    print(f"  Mevcut değer: {url}")
    print("  Örnek: https://llm.banka.com.tr/v1/chat/completions")
    print("=" * 70)
    entered = input("LLM Endpoint URL adresini girin: ").strip()
    return entered if entered else url


_GERIYE_GUN = None


def _son_haber_tarihi():
    """news.parquet'teki en yeni haberin tarihi (yoksa None)."""
    try:
        import pandas as pd
        if not NEWS_PARQUET_PATH.exists():
            return None
        t = pd.to_datetime(pd.read_parquet(NEWS_PARQUET_PATH, columns=["Tarih"])["Tarih"].astype(str).str[:10],
                           errors="coerce").max()
        return None if pd.isna(t) else t.date()
    except Exception:
        return None


def geriye_donuk_gun(interactive: bool = True) -> int:
    """Haber ve resmi ilan taramasının kaç gün geriye gideceği. Çalışma başına bir kez sorulur:
    boş = son haber tarihinden bugüne, GG.AA.YYYY = o tarihten bugüne, sayı = son N gün."""
    global _GERIYE_GUN
    if _GERIYE_GUN is not None:
        return _GERIYE_GUN
    from datetime import date, datetime, timedelta
    bugun = date.today()
    son = _son_haber_tarihi()
    varsayilan = (bugun - son).days + 1 if son else LOOKBACK_DAYS
    gun = varsayilan
    if interactive:
        ipucu = f"son haber tarihi {son:%d.%m.%Y}" if son else f"haber dosyası yok, son {LOOKBACK_DAYS} gün"
        for _ in range(3):
            try:
                cevap = input(f"\nHangi tarihten itibaren taransın? (GG.AA.YYYY ya da gün sayısı; boş = {ipucu}): ").strip()
            except EOFError:
                cevap = ""
            if not cevap:
                break
            if cevap.isdigit():
                gun = int(cevap)
                break
            for bicim in ("%d.%m.%Y", "%d/%m/%Y", "%Y-%m-%d", "%d.%m.%y"):
                try:
                    gun = (bugun - datetime.strptime(cevap, bicim).date()).days + 1
                    break
                except ValueError:
                    continue
            else:
                print("  Tarih okunamadı; örnek: 01.11.2026")
                continue
            break
    _GERIYE_GUN = max(1, int(gun))
    baslangic = bugun - timedelta(days=_GERIYE_GUN - 1)
    print(f"[BİLGİ] Tarama: {baslangic:%d.%m.%Y} - {bugun:%d.%m.%Y} ({_GERIYE_GUN} gün).")
    return _GERIYE_GUN


def get_oracle_password(interactive: bool = True) -> str:
    """Oracle şifresini ayarlar.py veya ortam değişkeninden alır; yoksa kullanıcıya sorar (dosyaya kaydetmez)."""
    if ORACLE_PASSWORD and ORACLE_PASSWORD.strip():
        return ORACLE_PASSWORD.strip()
    env_pass = os.getenv("EWS_ORACLE_PASS")
    if env_pass and env_pass.strip():
        return env_pass.strip()
    if not interactive:
        return ""
    print(f"\n[ORACLE BAĞLANTISI] Kullanıcı: {ORACLE_USER} @ {ORACLE_HOST}:{ORACLE_PORT}/{ORACLE_SERVICE}")
    return getpass.getpass("Oracle Şifresi (boş bırakırsanız bağlantı denenmez): ").strip()


def get_proxy_url(interactive: bool = True) -> str | None:
    """BANK ağ modunda kurumsal proxy URL'sini oluşturur. Yer tutucu (<PROXY_HOST>) duruyorsa doğrudan bağlanır."""
    if NETWORK_MODE.strip().upper() not in ("BANK", "BANKA"):
        return None
    host = os.getenv("EWS_PROXY_HOST") or PROXY_HOST
    if not host or "<PROXY_HOST>" in host:
        print("[BİLGİ] PROXY_HOST henüz ayarlanmamış (<PROXY_HOST>); doğrudan bağlantı kullanılacak.")
        return None
    from urllib.parse import quote
    user = os.getenv("EWS_PROXY_USER") or (input("Kurumsal Proxy Kullanıcı Adı (boş = şifresiz proxy): ").strip() if interactive else "")
    if not user:
        return f"http://{host}"
    pw = os.getenv("EWS_PROXY_PASS") or (getpass.getpass("Kurumsal Proxy Şifresi: ") if interactive else "")
    return f"http://{quote(user, safe='')}:{quote(pw, safe='')}@{host}"

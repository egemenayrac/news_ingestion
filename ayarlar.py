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
NETWORK_MODE = "HOME"                  # "BANK" (kurumsal proxy) veya "HOME" (doğrudan internet)
PROXY_HOST = "<PROXY_HOST>"
PROXY_YEDEK: list = []                # yedek proxy adresleri ("host:port")
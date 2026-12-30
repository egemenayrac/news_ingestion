"""8_haber_backtest.py - Haber sinyalinin geriye dönük testi (baslat.py -> 8).

Soru: Sistem 31.12.2025'te çalışsaydı hangi şirketlere haber alarmı (Stage 2 / 3) verirdi, bunlar 2026'da (202601-202610)
WL'ye düştü mü? baslat -> 2 ile aynı zincir (eşleştirme -> LLM alaka/olay -> alıntı kontrolü -> özne -> olay defteri ->
haber skoru) aynı kodla çalışır; farklar:
  - şirketler: canlı portföyün ilk 100'ü değil, <SEMA>.<BACKTEST_TABLOSU>'teki bütün şirketler (5_backtest önbelleği
    data/backtest_veri.parquet). Alias'lar 2_sql_to_parquet.build_companies ile (unvandan otomatik + ALIAS_RULES +
    payı %50'den büyük hakim ortaklar). Ortaklık tablosu ilk seferde Oracle'dan okunur (şifre sorulur), sonra
    data/backtest_ortaklar.parquet'ten. Tablo bugünkü ortaklığı gösterir (2025 sonundakini değil).
  - "bugün" SISTEM_TARIHI: haber penceresi o güne kadar son AGGREGATION_WINDOW_DAYS gün; tazelik de o güne göre.
    Önce haber havuzu pencereyi kapsamalı: baslat -> 3, başlangıç 01.07.2025, bitiş 31.12.2025.
  - LLM cevapları data/llm_cache_backtest.jsonl'e yazılır (canlı önbellekten ayrı). Uzun sürer; yarıda kesilirse
    tekrar çalıştırınca kaldığı yerden devam eder. LLM işi bir kez yapılır, sonraki çalıştırmalar yalnızca skorlar
    (dakikalar): skor parametreleri LLM'e tekrar sormadan denenir (Alternatifler sayfası).

Çıktı data/haber_backtest.xlsx:
  Ozet          kapsam (haberi / alarmı olan WL payı), büyüklük grubuna göre LR+ ve P(WL | haber alarmı), Gini, LR testi
  Bayes         büyüklük grubu x sinyal: önsel P(WL), P(sinyal|WL), P(sinyal|WL değil), LR+, sonsal P(WL|sinyal), %90 aralık
  Esikler       haber skoru eşik taraması: alarm, TP, recall, precision, LR+
  Birlikte      finansal skorla VEYA kuralları (canlı birleşik seviye = max(haber, finansal)), çapraz tablo,
                "haber finansal skorun üstüne bilgi ekliyor mu" testi (lojistik regresyon, olabilirlik oranı testi)
  Alternatifler skor parametrelerinin önceden belirlenmiş seçenekleri (LLM'e sormadan yeniden skorlanır)
  Olay_Tipleri  olay tipi başına WL oranı ve LR+ (OLAY_PUANI / seviye ayarı için)
  WL_Alarmli, Kacan_WL (eşleşmesi olup alarm almayan WL'lerin haberleri ve LLM kararları), Yanlis_Alarm, Sirketler, Kayitlar
"""

from __future__ import annotations

import importlib
import logging
import re
import sys
import time
from collections import Counter
from pathlib import Path

import numpy as np
import pandas as pd

ROOT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT_DIR))

import ayarlar  # noqa: E402
from ews import defter as ews_defter  # noqa: E402
from ews import olay as ews_olay  # noqa: E402
from ews import tablolar as ews_tablolar  # noqa: E402
from ews.llm import Cache, LLMClient, resolve_ssl_verify  # noqa: E402
from ews.text import normalize_text  # noqa: E402

logger = logging.getLogger("ews_llm")

SISTEM_TARIHI = "2025-12-31"   # sistemin "bugün"ü; WL penceresi 202601-202610
CACHE_PATH = ayarlar.DATA_DIR / "llm_cache_backtest.jsonl"
EXCEL_PATH = ayarlar.DATA_DIR / "haber_backtest.xlsx"
ORTAK_PATH = ayarlar.DATA_DIR / "backtest_ortaklar.parquet"   # ortaklık tablosu önbelleği (silinirse Oracle'dan yeniden okunur)
TOP_N = 200                    # bakiyede ilk TOP_N ayrı grup (canlı sistem büyük müşterileri izler)
SURE_SN = 1.8                  # eşleşme başına LLM süresi (ilk bankada çalıştırmada 1200 eşleşme 36 dk; özne/defter soruları ayrıca)
TEK_KELIME_TOP_N = 200         # tek kelimelik otomatik alias yalnızca bakiyede ilk bu kadar şirkette (bkz. eslestir)
TEK_KUCUK_PAYI = 0.2           # haberdeki geçişlerinin bu payı küçük harfle yazılan tek kelimelik alias genel kelime sayılır
ESIKLER = (0.1, 10, 25, 45, 65)   # haber skoru eşik taraması (25 = Stage 2, 65 = Stage 3)
FINANSAL_ESIK = 50             # bugünkü finansal Stage 2 eşiği (financial.py FIN_STAGE2_ESIK)
ONERILEN_ESIK = 80             # önerilen finansal skorun Stage 2 eşiği (backtest_finansal.xlsx Esik_Tablosu)
Z90 = 1.645                    # %90 güven aralığı

# Önceden belirlenmiş skor seçenekleri: veriye bakıp seçilmez, bu listeden karşılaştırılır (aşırı uyum olmasın).
# Değerler ews/defter.py sabitlerinin yerine geçer; "yalniz_kritik" HIGH ve orta seviye olayları skordan çıkarır.
ALTERNATIFLER = {
    "A mevcut": {},
    "B tazelik kısa (45/120 gün)": {"TAZELIK_TAM_GUN": 45, "TAZELIK_SIFIR_GUN": 120, "ESKI_OLAY_GUN": 45},
    "C tazelik yok (180 gün tam puan)": {"TAZELIK_TAM_GUN": 180, "TAZELIK_SIFIR_GUN": 181, "ESKI_OLAY_GUN": 180},
    "D yalnız CRITICAL olaylar": {"yalniz_kritik": True},
    "E hukuki/itibar tam puan (çarpan 1,0)": {"HUKUKI_ITIBAR_CARPANI": 1.0},
    "F orta seviye olaylar sayılmaz": {"ORTA_OLAY_PUANI": 0},
    "G yalnız en ağır olay (ek olaylar 0)": {"EK_OLAY_ORANI": 0.0},
}


# =============================================================================
# 1. Şirketler, eşleştirme, LLM (canlı zincir)
# =============================================================================
def sirketler() -> pd.DataFrame:
    """Backtest şirketleri: bugünkü ve önerilen finansal skor, WL/NPL, bakiye büyüklük grubu."""
    bt = importlib.import_module("5_backtest")
    t, _ = bt.skorla_bugunku()
    t = t[t["Finansal_Skor"].notna()].copy()
    o = bt.oner(t)
    t["Onerilen_Skor"] = bt.puanla(t, o["risk"], o["puan"])
    t["bakiye_sirasi"] = pd.to_numeric(t.get("Toplam_Bakiye_TRY"), errors="coerce").rank(ascending=False, method="first")
    t["buyukluk"] = pd.cut(t["bakiye_sirasi"], [0, TOP_N, 1000, np.inf],
                           labels=[f"İlk {TOP_N}", f"{TOP_N + 1}-1000", "1000 sonrası"]).astype(str).replace("nan", "bakiye yok")
    return t[["Şirket", "Finansal_Unvan", "buyukluk", "bakiye_sirasi", "Finansal_Skor", "Onerilen_Skor", "y", "npl"]].reset_index(drop=True)


def ortaklar(sql, ids) -> pd.DataFrame:
    """Backtest şirketlerinin ortakları (2_sql_to_parquet'in sorgusu). İlk seferde Oracle'dan okunur ve ORTAK_PATH'e
    yazılır, sonra dosyadan. Okunamazsa boş döner: eşleştirme hakim ortaksız devam eder (uyarı yazılır)."""
    if ORTAK_PATH.exists():
        return pd.read_parquet(ORTAK_PATH)
    try:
        import oracledb
        sifre = ayarlar.get_oracle_password(interactive=True)
        if not sifre:
            raise RuntimeError("Oracle şifresi girilmedi")
        id_list = [str(int(i)) for i in pd.to_numeric(pd.Series(ids), errors="coerce").dropna().unique()]
        dsn = oracledb.makedsn(ayarlar.ORACLE_HOST, ayarlar.ORACLE_PORT, service_name=ayarlar.ORACLE_SERVICE)
        with oracledb.connect(user=ayarlar.ORACLE_USER, password=sifre, dsn=dsn) as con:
            parcalar = [pd.read_sql(sql.PARTNER_QUERY.format(ids=", ".join(id_list[i:i + 1000])), con=con)
                        for i in range(0, len(id_list), 1000)]
        p = pd.concat(parcalar, ignore_index=True) if parcalar else pd.DataFrame()
        p.to_parquet(ORTAK_PATH, index=False)
        logger.info("Ortaklık tablosu: %d satır okundu, %s'e yazıldı.", len(p), ORTAK_PATH.name)
        return p
    except Exception as exc:
        logger.warning("Ortaklık tablosu okunamadı (%s); hakim ortak haberleri eşleşmeyecek.", str(exc).splitlines()[0])
        return pd.DataFrame()


def _tek(alias: str) -> bool:
    return len(normalize_text(alias).split()) == 1


def _tr_kucuk(s: str) -> str:
    return s.replace("I", "ı").replace("İ", "i").lower()


def _pencere_metinleri() -> pd.Series:
    """Eşleştirmenin kullanacağı haber penceresindeki başlık + metinler (tek kelime filtresinin sayımı için)."""
    e = ews_olay.eslestirme
    h = pd.read_parquet(e.PARQUET_PATH, columns=["Başlık", "Metin", "Tarih"])
    bas, son = e.news_window(e.AGGREGATION_WINDOW_DAYS, SISTEM_TARIHI)
    t = e.to_naive_datetime(h["Tarih"])
    h = h[(t >= bas) & (t <= son)]
    return h["Başlık"].fillna("").astype(str) + " \n " + h["Metin"].fillna("").astype(str)


def tek_kelime_filtresi(companies: dict, elle: set, metinler: pd.Series) -> None:
    """Kalan tek kelimelik alias'lardan (şirketin kendi ve hakim ortak adları) şunları çıkarır:
      - birden fazla şirkette geçenler ("UĞUR", "EGE", "ANADOLU"): hangi şirket olduğu belirsiz;
      - genel kelimeler ("YENİ", "SON", "AÇIK"): haberlerde geçişlerinin en az TEK_KUCUK_PAYI'ı küçük harfle
        ("yeni") yazılmış; özel adlar cümle ortasında küçük harfle yazılmaz.
    ALIAS_RULES'ta elle eklenenler kalır. Şirket iki kelimelik adı ve borsa koduyla eşleşmeye devam eder."""
    sahip, ad = {}, {}
    for key, c in companies.items():
        for a in c["aliases"] + [a for p in c.get("partners", []) for a in p["aliases"]]:
            n = normalize_text(a).strip()
            if _tek(a) and n not in elle:
                sahip.setdefault(n, set()).add(key)
                ad.setdefault(n, a.strip())
    if not sahip:
        return
    alt = "|".join(re.escape(n) for n in sorted(sahip, key=len, reverse=True))
    toplam = Counter(m for x in metinler for m in re.findall(rf"(?<!\w)({alt})(?!\w)", normalize_text(x)))
    kucuk_form = {_tr_kucuk(ad[n]): n for n in sahip}
    alt_k = "|".join(re.escape(k) for k in sorted(kucuk_form, key=len, reverse=True))
    kucuk = Counter(kucuk_form[m] for x in metinler for m in re.findall(rf"(?<!\w)({alt_k})(?!\w)", x))
    neden = {}
    for n, keys in sahip.items():
        if len(keys) > 1:
            neden[n] = f"{len(keys)} şirkette"
        elif toplam[n] >= 5 and kucuk[n] / toplam[n] >= TEK_KUCUK_PAYI:
            neden[n] = f"genel kelime (geçişlerin %{100 * kucuk[n] / toplam[n]:.0f}'i küçük harf)"
    for c in companies.values():
        for d in [c] + c.get("partners", []):
            d["aliases"] = [a for a in d["aliases"] if normalize_text(a).strip() not in neden]
    if neden:
        tablo = pd.DataFrame([(ad[n], toplam[n], r) for n, r in neden.items()], columns=["alias", "haber_gecisi", "neden"])
        logger.info("Tek kelime filtresi: %d alias çıkarıldı (%d birden fazla şirkette, %d genel kelime); en sık geçenler:\n%s",
                    len(neden), sum(len(sahip[n]) > 1 for n in neden), sum(len(sahip[n]) == 1 for n in neden),
                    tablo.sort_values("haber_gecisi", ascending=False).head(20).to_string(index=False))
    kalan = sorted(((toplam[n], ad[n]) for n in sahip if n not in neden), reverse=True)[:15]
    logger.info("Kalan tek kelimelik alias'lar (en sık geçen 15; yanlışsa ALIAS_RULES'a 'remove' yazın): %s",
                ", ".join(f"{a} ({k})" for k, a in kalan))


def eslestir(s: pd.DataFrame) -> pd.DataFrame:
    """Backtest şirketleri için alias'ları (hakim ortaklar dahil) kurar, canlı eşleştirmeyi SISTEM_TARIHI ile çalıştırır."""
    sql = importlib.import_module("2_sql_to_parquet")
    companies, _, _ = sql.build_companies(pd.DataFrame({"counterparty_id": s["Şirket"].to_numpy(),
                                                        "full_nm": s["Finansal_Unvan"].to_numpy()}),
                                          partners=ortaklar(sql, s["Şirket"]))
    # Unvanın tek ilk kelimesi ("YENİ", "GÜNEŞ", "ATLAS", kişi adları) 7600 şirkette haber başına onlarca yanlış eşleşme
    # üretir (ilk denemede 24 bin haberden 673 bin eşleşme). Tek kelimelik otomatik alias (şirketin ya da tüzel kişi
    # hakim ortağın) yalnızca bakiyede ilk TEK_KELIME_TOP_N şirkette kalır; kalanlardan da genel kelimeler ve birden
    # fazla şirkette geçenler çıkar (tek_kelime_filtresi). ALIAS_RULES'ta elle eklenenler hep kalır.
    elle = {normalize_text(a).strip() for r in sql.ALIAS_RULES.values() if isinstance(r, dict) for a in r.get("add", [])}
    buyuk = set(s.loc[s["bakiye_sirasi"] <= TEK_KELIME_TOP_N, "Şirket"].astype(int))
    atilan = 0
    for key, c in companies.items():
        if key in buyuk:
            continue
        for d in [c] + c.get("partners", []):
            kalan = [a for a in d["aliases"] if not _tek(a) or normalize_text(a).strip() in elle]
            atilan += len(d["aliases"]) - len(kalan)
            d["aliases"] = kalan
    logger.info("Alias: %d şirket, %d şirkette hakim ortak; ilk %d dışındaki %d tek kelimelik alias çıkarıldı.",
                len(companies), sum(1 for c in companies.values() if c.get("partners")), TEK_KELIME_TOP_N, atilan)
    tek_kelime_filtresi(companies, elle, _pencere_metinleri())
    for c in companies.values():
        if c.get("partners"):
            c["partners"] = [p for p in c["partners"] if p["aliases"]]
    ews_olay.eslestirme.set_companies(companies)
    df = ews_olay.eslestirme.run_matching(as_of=SISTEM_TARIHI)
    if df.empty:
        return df
    df = df.reset_index(drop=True)
    df["_Anahtar"] = ews_olay.pair_keys(df)
    sayim = df.groupby("Eşleşen_Alias").agg(eslesme=("Şirket", "size"), sirket=("Şirket", "nunique")).sort_values("eslesme", ascending=False)
    logger.info("En çok eşleşme getiren alias'lar (yanlış eşleşme gürültüsü burada görünür):\n%s", sayim.head(15).to_string())
    return df


def llm_calistir(df: pd.DataFrame):
    """baslat -> 2'nin LLM adımları (aynı fonksiyonlar). (kayıtlar, defterler, cevapsız soru sayısı)"""
    dog = importlib.import_module("3_llm_dogrulama")
    cache = Cache(CACHE_PATH)
    kayitlar = df.to_dict("records")
    todo = [r for r in kayitlar if r["_Anahtar"] not in cache]
    workers = max(1, int(ayarlar.LLM_WORKERS))
    if todo:
        print(f"\n{len(df)} eşleşme ({df['Şirket'].nunique()} şirket), {len(todo)} tanesi LLM'e sorulacak: tahmini "
              f"{len(todo) * SURE_SN / workers / 60:.0f} dk (+ kritik olaylara özne ve defter soruları). "
              f"Yarıda keserseniz tekrar çalıştırınca kaldığı yerden devam eder.")
        try:
            if input("Devam? [E/h]: ").strip().lower() in ("h", "hayir", "hayır", "n"):
                raise SystemExit("Durduruldu; LLM'e soru sorulmadı.")
        except EOFError:
            pass
    sorulacak = bool(todo) or any(ews_olay.ozne_gerekli(r, cache.get(r["_Anahtar"])) for r in kayitlar)
    url = ayarlar.LLM_URL if "<SUNUCU>" not in ayarlar.LLM_URL else ayarlar.get_llm_url(interactive=sorulacak)
    key = ayarlar.LLM_API_KEY or ayarlar.get_llm_api_key(interactive=sorulacak)
    if sorulacak and "<SUNUCU>" in url:
        raise SystemExit("ayarlar.py: LLM_URL ayarını doldurun.")
    llm = LLMClient(url=url, key=key, model=ayarlar.LLM_MODEL, verify=resolve_ssl_verify(ayarlar.LLM_VERIFY_SSL),
                    timeout=ayarlar.LLM_TIMEOUT, retries=ayarlar.LLM_RETRIES, max_tokens=ayarlar.LLM_MAX_TOKENS)
    t0 = time.time()
    errors = dog.ask_matches(todo, llm, cache) if todo else {}
    dog.ask_subjects(df, llm, cache)
    df = ews_olay.apply_results(df, cache, errors, getattr(ayarlar, "ELLE_ELENEN_HABERLER", ()))
    ledgers, defter_hata = ews_defter.build_ledgers(df, llm, cache, workers, bugun=SISTEM_TARIHI)
    df = ews_defter.annotate(df, ledgers)
    logger.info("LLM adımları %.0f dk sürdü.", (time.time() - t0) / 60)
    return df, ledgers, len(errors) + len(defter_hata)


# =============================================================================
# 2. Skorlama (alternatif parametrelerle, LLM'e sormadan)
# =============================================================================
def _eskit(ledgers: dict) -> None:
    bugun = pd.Timestamp(SISTEM_TARIHI)
    for evs in ledgers.values():
        for e in evs:
            e.eski = ews_defter._age_days(e.haberler[-1]["tarih"], bugun) > ews_defter.ESKI_OLAY_GUN


def skorla(df: pd.DataFrame, ledgers: dict, ayar: dict) -> pd.DataFrame:
    """ews/defter sabitlerini geçici olarak değiştirip şirket tablosunu (Haber_Skoru, LLM_Sinyali) yeniden üretir."""
    ayar = dict(ayar)
    yalniz_kritik = ayar.pop("yalniz_kritik", False)
    eski = {k: getattr(ews_defter, k) for k in ayar}
    try:
        for k, v in ayar.items():
            setattr(ews_defter, k, v)
        led = {k: [e for e in evs if e.seviye == "CRITICAL"] for k, evs in ledgers.items()} if yalniz_kritik else ledgers
        _eskit(led)
        d = df.assign(LLM_Olay_Seviyesi=df["LLM_Olay_Seviyesi"].where(df["LLM_Olay_Seviyesi"] != "MODERATE", "")) if yalniz_kritik else df
        return ews_tablolar.build_company_table(d, led, bugun=SISTEM_TARIHI)
    finally:
        for k, v in eski.items():
            setattr(ews_defter, k, v)
        _eskit(ledgers)


def birlestir(s: pd.DataFrame, sirket: pd.DataFrame, df: pd.DataFrame) -> pd.DataFrame:
    """Şirketler + şirket tablosu: haber_skoru, haber_stage (haberi olmayan 0 / 1), eşleşme sayıları."""
    d = s.copy()
    sk = sirket.set_index("Şirket")
    d["haber_skoru"] = d["Şirket"].map(sk["Haber_Skoru"]).fillna(0.0).astype(float)
    d["haber_stage"] = d["Şirket"].map(sk["LLM_Sinyali"]).map(ews_olay.STAGE_NO).fillna(1).astype(int)
    d["eslesme"] = d["Şirket"].map(df.groupby("Şirket").size()).fillna(0).astype(int)
    d["odak_haber"] = d["Şirket"].map(df[df["LLM_Alaka"] == "odak"].groupby("Şirket").size()).fillna(0).astype(int)
    for kol in ("Skor_Hesabi", "Risk_Olaylari", "En_Agir_Olay", "En_Agir_Haber", "En_Agir_Tarih", "En_Agir_URL", "En_Agir_Alinti"):
        d[kol] = d["Şirket"].map(sk[kol])
    d["alarm"], d["stage3"] = d["haber_stage"] >= 2, d["haber_stage"] == 3
    return d


# =============================================================================
# 3. Ölçüler
# =============================================================================
def _wilson(k: float, n: float, z: float = Z90):
    """Oran için Wilson güven aralığı (az gözlemde normal yaklaşımdan sağlam)."""
    if n <= 0:
        return float("nan"), float("nan")
    p = k / n
    merkez = (p + z * z / (2 * n)) / (1 + z * z / n)
    yari = z * np.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, merkez - yari), min(1.0, merkez + yari)


def kural(d: pd.DataFrame, ad: str, alarm: pd.Series) -> dict:
    """recall = TP / (TP + FN), precision = TP / (TP + FP), LR+ = P(alarm|WL) / P(alarm|WL değil)."""
    a, y, npl = alarm.fillna(False).astype(bool), d["y"], d["npl"]
    tp, n_wl, n_iyi = int(y[a].sum()), int(y.sum()), int((y == 0).sum())
    fp = int(a.sum()) - tp
    alt, ust = _wilson(tp, int(a.sum()))
    return {"kural": ad, "alarm": int(a.sum()), "wl_TP": tp, "FP": fp, "recall": tp / max(n_wl, 1),
            "precision": tp / a.sum() if a.any() else np.nan, "aralik90_alt": alt, "aralik90_ust": ust,
            "LR+": (tp / n_wl) / (fp / n_iyi) if fp and n_wl else np.nan,
            "npl_TP": int(npl[a].sum()), "npl_recall": npl[a].sum() / max(int(npl.sum()), 1)}


def bayes_tablosu(d: pd.DataFrame) -> pd.DataFrame:
    """Büyüklük grubu x sinyal: önsel P(WL), P(sinyal|WL), P(sinyal|WL değil), LR+, sonsal P(WL|sinyal) ve aralığı."""
    gruplar = [("Tümü", d)] + [(b, d[d["buyukluk"] == b]) for b in (f"İlk {TOP_N}", f"{TOP_N + 1}-1000", "1000 sonrası", "bakiye yok")
                               if (d["buyukluk"] == b).any()]
    satirlar = []
    for grup, g in gruplar:
        y = g["y"]
        for ad, s in (("eşleşen haber var", g["eslesme"] > 0), ("haber alarmı (Stage 2+)", g["alarm"]), ("haber Stage 3", g["stage3"])):
            p_wl = s[y == 1].mean() if (y == 1).any() else np.nan
            p_iyi = s[y == 0].mean() if (y == 0).any() else np.nan
            k, n = int(y[s].sum()), int(s.sum())
            alt, ust = _wilson(k, n)
            satirlar.append({"grup": grup, "sirket": len(g), "wl": int(y.sum()), "onsel_P(WL)": y.mean(), "sinyal": ad,
                             "sinyalli_sirket": n, "sinyalli_wl": k, "P(sinyal|WL)": p_wl, "P(sinyal|WL degil)": p_iyi,
                             "LR+": p_wl / p_iyi if p_iyi else np.nan, "sonsal_P(WL|sinyal)": k / n if n else np.nan,
                             "aralik90_alt": alt, "aralik90_ust": ust,
                             "P(WL|sinyal yok)": y[~s].mean() if (~s).any() else np.nan,
                             "not": "az gözlem: aralığa bakın" if k < 5 else ""})
    return pd.DataFrame(satirlar)


def ek_bilgi(d: pd.DataFrame, skor_kol: str) -> dict:
    """Haber finansal skorun üstüne bilgi ekliyor mu? logit(WL) ~ skor  vs  skor + haber alarmı + Stage 3.
    Olabilirlik oranı testi: LR = 2 (LL1 - LL0) ~ ki-kare(2), p = exp(-LR / 2)."""
    bt = importlib.import_module("5_backtest")
    y = d["y"].to_numpy(float)
    skor = d[skor_kol].fillna(0).to_numpy(float) / 100   # skoru olmayan (açık alt skorlarda verisi yok): 0 puan, alt sınır
    haber = d[["alarm", "stage3"]].to_numpy(float)

    def uydur(X):
        w = bt._lojistik(X, y, l2=0.01)
        p = np.clip(1 / (1 + np.exp(-np.clip(np.column_stack([np.ones(len(X)), X]) @ w, -30, 30))), 1e-12, 1 - 1e-12)
        return float((y * np.log(p) + (1 - y) * np.log(1 - p)).sum()), w, pd.Series(p, index=d.index)

    ll0, _, p0 = uydur(skor[:, None])
    ll1, w1, p1 = uydur(np.column_stack([skor, haber]))
    lr = max(2 * (ll1 - ll0), 0.0)
    return {"skor": skor_kol, "gini_yalniz_finansal": bt.gini(d["y"], p0), "gini_finansal_haber": bt.gini(d["y"], p1),
            "odds_orani_haber_alarmi": float(np.exp(w1[2])), "odds_orani_stage3_ek": float(np.exp(w1[3])),
            "LR_istatistigi": lr, "p_degeri": float(np.exp(-lr / 2))}


def olay_tipleri(d: pd.DataFrame, df: pd.DataFrame, ledgers: dict) -> pd.DataFrame:
    """Olay tipi başına: tipi taşıyan WL / WL olmayan şirket, LR+, WL oranı (defter olayları + odak haberdeki orta olaylar)."""
    tip_sirket: dict = {}
    for k, evs in ledgers.items():
        for e in evs:
            tip_sirket.setdefault(e.tip, set()).add(k)
    orta = df[(df["LLM_Alaka"] == "odak") & (df["LLM_Olay_Seviyesi"] == "MODERATE")]
    for tip, g in orta.groupby("LLM_Olay"):
        tip_sirket.setdefault(tip, set()).update(g["Şirket"])
    satir = []
    for tip, ks in sorted(tip_sirket.items()):
        r = kural(d, tip, d["Şirket"].isin(ks))
        seviye = ews_olay.tip_seviyesi(tip)
        satir.append({"olay_tipi": tip, "seviye": seviye or "-",
                      "puan_acik": ews_defter.OLAY_PUANI.get((seviye, True), ews_defter.ORTA_OLAY_PUANI),
                      "sirket": r["alarm"], "wl_sirket": r["wl_TP"], "wl_orani": r["precision"],
                      "aralik90_alt": r["aralik90_alt"], "aralik90_ust": r["aralik90_ust"], "LR+": r["LR+"],
                      "not": "az gözlem: aralığa bakın" if r["wl_TP"] < 5 else ""})
    return pd.DataFrame(satir).sort_values("wl_orani", ascending=False) if satir else pd.DataFrame()


# =============================================================================
# 4. Rapor
# =============================================================================
def run() -> Path:
    bt = importlib.import_module("5_backtest")
    s = sirketler()
    logger.info("Backtest şirketleri: %d (%d WL). Sistem tarihi %s.", len(s), int(s["y"].sum()), SISTEM_TARIHI)
    df = eslestir(s)
    if df.empty:
        raise SystemExit(f"{SISTEM_TARIHI} itibarıyla eşleşen haber yok: baslat -> 3 ile 01.07.2025 - 31.12.2025 haberlerini çekin.")
    df, ledgers, cevapsiz = llm_calistir(df)
    if cevapsiz:
        logger.warning("%d LLM sorusu cevapsız kaldı (o haberler alarm üretmedi); sonuçlar eksik, tekrar çalıştırın.", cevapsiz)

    d = birlestir(s, skorla(df, ledgers, {}), df)
    wl, ktr = d[d["y"] == 1], d[d["y"] == 0]
    fb, fo = d["Finansal_Skor"] >= FINANSAL_ESIK, d["Onerilen_Skor"] >= ONERILEN_ESIK

    esikler = pd.DataFrame([kural(d, f"Haber_Skoru >= {e:g}" + {25: " (Stage 2)", 65: " (Stage 3)"}.get(e, ""), d["haber_skoru"] >= e)
                            for e in ESIKLER])
    kurallar = pd.DataFrame([
        kural(d, f"Finansal (bugünkü) >= {FINANSAL_ESIK}", fb),
        kural(d, f"Finansal (önerilen) >= {ONERILEN_ESIK}", fo),
        kural(d, "Haber alarmı (Stage 2+)", d["alarm"]),
        kural(d, "Haber Stage 3", d["stage3"]),
        kural(d, f"Finansal (bugünkü) >= {FINANSAL_ESIK} VEYA haber Stage 2+ (bugünkü birleşik)", fb | d["alarm"]),
        kural(d, f"Finansal (önerilen) >= {ONERILEN_ESIK} VEYA haber Stage 2+", fo | d["alarm"]),
        kural(d, f"Finansal (önerilen) >= {ONERILEN_ESIK} VEYA haber Stage 3", fo | d["stage3"]),
    ])
    capraz = pd.DataFrame([{"finansal_alarm (önerilen)": "var" if fa else "yok", "haber_alarmi": "var" if ha else "yok",
                            "sirket": int(m.sum()), "wl": int(d.loc[m, "y"].sum()), "wl_orani": d.loc[m, "y"].mean() if m.any() else np.nan}
                           for fa in (True, False) for ha in (True, False) for m in [(fo == fa) & (d["alarm"] == ha)]])
    ek = pd.DataFrame([ek_bilgi(d, "Finansal_Skor"), ek_bilgi(d, "Onerilen_Skor")])
    bayes = bayes_tablosu(d)

    alternatif = []
    for ad, ayar in ALTERNATIFLER.items():
        da = birlestir(s, skorla(df, ledgers, ayar), df)
        r2, r3 = kural(da, "", da["alarm"]), kural(da, "", da["stage3"])
        alternatif.append({"secenek": ad, "gini_haber_skoru": bt.gini(da["y"], da["haber_skoru"]),
                           "stage2+_alarm": r2["alarm"], "stage2+_TP": r2["wl_TP"], "stage2+_recall": r2["recall"],
                           "stage2+_precision": r2["precision"], "stage3_alarm": r3["alarm"], "stage3_TP": r3["wl_TP"],
                           "stage3_precision": r3["precision"], "npl_TP_stage2+": r2["npl_TP"]})
    alternatif = pd.DataFrame(alternatif)
    tipler = olay_tipleri(d, df, ledgers)

    kayit = ews_tablolar.build_record_table(df).merge(d[["Şirket", "y", "npl", "buyukluk", "haber_stage"]], on="Şirket", how="left")
    goster = ["Şirket", "Finansal_Unvan", "buyukluk", "y", "npl", "Finansal_Skor", "Onerilen_Skor", "haber_skoru", "Skor_Hesabi",
              "Risk_Olaylari", "En_Agir_Olay", "En_Agir_Haber", "En_Agir_Tarih", "En_Agir_URL", "En_Agir_Alinti"]
    e_on = ek.iloc[1]

    def pay(g, m):
        return f"%{100 * m[g.index].mean():.1f}" if len(g) else "-"

    ozet = [
        ("Sistem tarihi (bugün)", SISTEM_TARIHI), ("Haber penceresi", f"son {ayarlar.AGGREGATION_WINDOW_DAYS} gün"),
        ("WL penceresi", "202601-202610 (WL_FLAG)"), ("Şirket: WL / WL olmayan", f"{len(wl)} / {len(ktr)}"),
        ("Eşleşme (haber, şirket)", f"{len(df)} ({df['Şirket'].nunique()} şirket)"), ("Cevapsız LLM sorusu", cevapsiz),
        ("Portföy WL oranı (önsel P(WL))", f"%{100 * d['y'].mean():.1f}"), ("", ""),
        ("Eşleşen haberi olan payı: WL / WL olmayan", f"{pay(wl, d['eslesme'] > 0)} / {pay(ktr, d['eslesme'] > 0)}"),
        ("LLM'in odak dediği haberi olan payı: WL / WL olmayan", f"{pay(wl, d['odak_haber'] > 0)} / {pay(ktr, d['odak_haber'] > 0)}"),
        ("Haber alarmı (Stage 2+) olan payı: WL / WL olmayan", f"{pay(wl, d['alarm'])} / {pay(ktr, d['alarm'])}"),
        ("Haber Stage 3 olan payı: WL / WL olmayan", f"{pay(wl, d['stage3'])} / {pay(ktr, d['stage3'])}"),
        ("Eşleşmesi olup alarm almayan WL (Kacan_WL sayfası)", int(((d["y"] == 1) & (d["eslesme"] > 0) & ~d["alarm"]).sum())), ("", ""),
    ]
    for _, b in bayes[bayes["sinyal"] == "haber alarmı (Stage 2+)"].iterrows():
        ozet.append((f"{b['grup']}: önsel P(WL) -> P(WL | haber alarmı) [%90 aralık], LR+",
                     f"%{100 * b['onsel_P(WL)']:.1f} -> %{100 * np.nan_to_num(b['sonsal_P(WL|sinyal)']):.1f} "
                     f"[%{100 * np.nan_to_num(b['aralik90_alt']):.0f}-%{100 * np.nan_to_num(b['aralik90_ust']):.0f}], "
                     f"LR+ {b['LR+']:.2f} ({b['sinyalli_wl']} WL / {b['sinyalli_sirket']} şirket)"))
    ozet += [
        ("", ""),
        ("Gini: haber skoru / önerilen finansal skor", f"{bt.gini(d['y'], d['haber_skoru']):.3f} / {bt.gini(d['y'], d['Onerilen_Skor']):.3f}"),
        ("Gini: önerilen finansal / önerilen finansal + haber", f"{e_on['gini_yalniz_finansal']:.3f} / {e_on['gini_finansal_haber']:.3f}"),
        ("Haberin ek bilgisi: LR testi p değeri (< 0,05 ise anlamlı)", f"{e_on['p_degeri']:.3g}"),
        ("Odds oranı: haber alarmı (finansal skor sabitken)", f"{e_on['odds_orani_haber_alarmi']:.2f}"),
        (f"Önerilen finansal < {ONERILEN_ESIK} olup haber alarmı alan WL (haberin ek TP'si)", int(((d["y"] == 1) & ~fo & d["alarm"]).sum())),
    ]

    with pd.ExcelWriter(EXCEL_PATH) as w:
        pd.DataFrame(ozet, columns=["Ölçü", "Değer"]).to_excel(w, sheet_name="Ozet", index=False)
        bayes.to_excel(w, sheet_name="Bayes", index=False)
        esikler.to_excel(w, sheet_name="Esikler", index=False)
        kurallar.to_excel(w, sheet_name="Birlikte", index=False)
        capraz.to_excel(w, sheet_name="Birlikte", index=False, startrow=len(kurallar) + 3)
        ek.to_excel(w, sheet_name="Birlikte", index=False, startrow=len(kurallar) + len(capraz) + 6)
        alternatif.to_excel(w, sheet_name="Alternatifler", index=False)
        tipler.to_excel(w, sheet_name="Olay_Tipleri", index=False)
        d[(d["y"] == 1) & d["alarm"]][goster].sort_values("haber_skoru", ascending=False).to_excel(w, sheet_name="WL_Alarmli", index=False)
        kayit[(kayit["y"] == 1) & (kayit["haber_stage"] == 1)].to_excel(w, sheet_name="Kacan_WL", index=False)
        d[(d["y"] == 0) & d["alarm"]][goster].sort_values("haber_skoru", ascending=False).to_excel(w, sheet_name="Yanlis_Alarm", index=False)
        d.drop(columns=["alarm", "stage3"]).sort_values(["y", "haber_skoru"], ascending=False).to_excel(w, sheet_name="Sirketler", index=False)
        kayit.to_excel(w, sheet_name="Kayitlar", index=False)
    for ad, deger in ozet:
        if ad:
            print(f"  {ad}: {deger}")
    print("\n" + kurallar.to_string(index=False, float_format=lambda v: f"{v:.3f}"))
    print("\n" + alternatif.to_string(index=False, float_format=lambda v: f"{v:.3f}"))
    print(f"\nRapor: {EXCEL_PATH}")
    return EXCEL_PATH


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
    run()

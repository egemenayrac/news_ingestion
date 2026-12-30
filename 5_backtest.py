"""5_backtest.py - Finansal skorun backtest'i ve kalibrasyon önerisi (baslat.py -> 5).

Veri: SELECT * FROM <SEMA>.<BACKTEST_TABLOSU>: portfoy_tablosu'in 202512 görüntüsü + WL_FLAG ve
NPL_FLAG (202601-202610 arasında WL ya da daha kötüsü / NPL olanlar 1). Tablo yalnızca okunur. İlk okumada sektörlerle birlikte
data/backtest_veri.parquet'e yazılır; sonraki çalıştırmalar oradan okur (Oracle'dan yeniden okumak için dosyayı silin).

Ne yapar:
  1. Bugünkü ews/financial.py parametreleriyle her şirketin skorunu hesaplar: Gini, skor dilimleri, Stage 2/3 yakalama oranı.
  2. Her alt skorun her durumundaki WL oranı, WoE ve IV (bilgi değeri); hesaplanamayan ("veri yok") durum ayrıca.
  3. Sürekli göstergelerde (DSCR, likidite, ICR, ihracat payı) ince dilimlerde WL oranı: bant sınırlarını kontrol etmek için.
  4. Öneri: katsayılar (RISK_TABLES) durumların WL oranlarından, ağırlıklar (FINANCIAL_MAX_POINTS) WoE + lojistik regresyondan.
     Önerinin Gini'si 5 katlı çapraz doğrulamayla ölçülür (aşırı uyum kontrolü). Alt skorlar ve 0-100 ölçeği aynı kalır.
  5. Stage eşik tablosu ve bugünkü alarm hacmini koruyan önerilen eşikler.
  6. Sektöre göre gerçekleşen ve modelin beklediği WL oranı (sektör ayarı gerekiyor mu?).
  7. Davranışsal değişkenler (davranis_kaynak'ün 202512 kopyası, kendi şemanızda DAVRANIS_KAYNAK_202512): gecikme günü, 15+ gecikme sayısı,
     kart limit kullanımı, yapılandırma, karşılıksız çek, nakde tahvil. Her biri için WoE/IV, sinyal olarak recall /
     precision / LR+ ve finansal alarmın kaçırdığı WL'den kaçını yakaladığı; finansal / davranış / birlikte modelin
     5 katlı Gini'si ve aynı alarm sayısında TP karşılaştırması. Tablo okunamazsa bu bölüm atlanır, gerisi çalışır.
     İlk okumada data/backtest_davranis.parquet'e yazılır (yeniden okumak için dosyayı silin).
  8. Birleşik skor: önerilen finansal + kart limit kullanımı alt skoru + kırmızı bayrak (karşılıksız çek / nakde tahvil
     varsa skor 100). Dört seçenek aynı 5 katlı testle ve bugünkü Stage 2 / 3 alarm hacminde karşılaştırılır; kart
     puanı, katsayıları ve eşikler Oneri_Kod sayfasına eklenir.
  9. IFRS 9 (kendi şemanızda IFRS_202512; 2025 sonu en kötü stage, TDR / modifikasyon / yapılandırma): Birlesik_Model'de
     tek başına ve birleşik skorla birlikte (kıyas noktası).
 10. Eşleştirilmiş bootstrap (Birlesik_Bootstrap): birleşik seçeneklerin out-of-fold skorlarında şirketler yerine konarak
     yeniden örneklenir; Gini farkı ve aynı alarm hacmindeki TP farkı için %95 güven aralığı ve iki yönlü p değeri.
 11. Risk grubuna göre CV: kendi şemanızda RISKGRUP_202512 varsa aynı risk grubundaki şirketler aynı kata düşer (bir grup
     şirketi eğitimde, diğeri testte kalıp sonucu şişirmesin). Tablo yoksa katlar rastgele; hangisi kullanıldı Ozet'te yazar.
Sonuç: data/backtest_finansal.xlsx. ews/financial.py DEĞİŞTİRİLMEZ; öneri Oneri_Kod sayfasındadır, onaydan sonra elle girilir.

Not: Tabloda Aralık 2025'te henüz elde olmayan bilançolar (31/12/2025 gibi) varsa oranı Ozet sayfasına yazılır. Ağırlık ve
katsayı ayarı için kullanılabilirler; ama bu durumda isabet oranları sistemin gerçek erken uyarı performansından iyimserdir.
"""

from __future__ import annotations

import logging
import sys
import warnings
from pathlib import Path
from typing import Dict, List, Tuple

import numpy as np
import pandas as pd

ROOT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT_DIR))

import ayarlar  # noqa: E402
from ews import financial as fin  # noqa: E402

logger = logging.getLogger("ews_backtest")

TABLO = "<SEMA>.<BACKTEST_TABLOSU>"   # SELECT * FROM <SEMA>.<BACKTEST_TABLOSU>
HEDEF, IKINCIL = "wl_flag", "npl_flag"
VERI_PATH = ayarlar.DATA_DIR / "backtest_veri.parquet"
EXCEL_PATH = ayarlar.DATA_DIR / "backtest_finansal.xlsx"
VERI_YOK = "veri yok"
KAT = 5                  # çapraz doğrulama katı
ONSEL = 50               # küçük gruplarda WL oranı genel orana bu kadar şirketlik ağırlıkla çekilir (gürültü azaltma)
AZ_SIRKET = 30           # bundan az şirketli durumlar raporda "az veri" diye işaretlenir
MIN_IV = 0.02            # bilgi değeri (IV) bunun altındaki alt skorun katsayıları değiştirilmez, kapatılması önerilir (gürültü)
BILANCO_GECIKME_AY = 6   # bilanço tarihi bundan yakınsa o tarihte elde değildi sayılır (yalnızca not için)
_LIK = " / ".join(f"{b:g}".replace(".", ",") for b, _ in fin.LIQUIDITY_BANDS)
SUREKLI = {"DSCR_Degeri": "DSCR (1,0 / 1,2 / 1,5 / 2,0)", "Likidite_Degeri": f"Likidite ({_LIK})",
           "ICR_Degeri": "ICR (1,0 / 1,5 / 2,5 / 4,0)", "Ihracat_Payi": "İhracat payı (0,40 / 0,80)"}

DAVRANIS_TABLO = "DAVRANIS_KAYNAK_202512"   # kendi şemanızda: create table davranis_kaynak_202512 as select * from davranis_kaynak;
DAVRANIS_PATH = ayarlar.DATA_DIR / "backtest_davranis.parquet"
DAVRANIS_KOLONLAR = ["counterparty_id", "sector", "cc_flag", "cc_lim_usage", "restructure_count", "no_of_delinquency_15",
                     "max_dpd", "bounced_cek_flag", "bouncedcheque_to_total_risk", "nakdetahvil_flag", "nakdetahvil_to_total_risk"]
IFRS_TABLO = "IFRS_202512"       # kendi şemanızda; <SEMA>.<IFRS_TABLOSU> 2025 sonu, şirket başına (sorgusu sohbette)
IFRS_KOLONLAR = ["counterparty_id", "ifrs_stage", "tdr_flag", "modif_flag", "restr_cnt", "current_restr"]
EK_TABLOLAR = {IFRS_TABLO: IFRS_KOLONLAR}   # okunamazsa o kıyas atlanır
Z90 = 1.645
BOOTSTRAP_N = 1000   # eşleştirilmiş bootstrap tekrar sayısı (Birlesik_Bootstrap)
RISKGRUP_TABLO = "RISKGRUP_202512"   # kendi şemanızda: counterparty_id, cust_grp_code (sorgusu sohbette)
RISKGRUP_PATH = ayarlar.DATA_DIR / "backtest_riskgrup.parquet"
_GRUP: Dict[int, str] | None = None


# =============================================================================
# 1. Veri
# =============================================================================
def _baglan():
    import oracledb
    sifre = ayarlar.ORACLE_PASSWORD or ayarlar.get_oracle_password(interactive=True)
    dsn = oracledb.makedsn(ayarlar.ORACLE_HOST, ayarlar.ORACLE_PORT, service_name=ayarlar.ORACLE_SERVICE)
    return oracledb.connect(user=ayarlar.ORACLE_USER, password=sifre, dsn=dsn)


def veriyi_oku() -> pd.DataFrame:
    """Backtest tablosunu (sektörlerle) okur; ilk seferde Oracle'dan, sonra data/backtest_veri.parquet'ten."""
    if VERI_PATH.exists():
        logger.info("Backtest verisi önbellekten okundu: %s (Oracle'dan yeniden okumak için bu dosyayı silin).", VERI_PATH)
        return pd.read_parquet(VERI_PATH)
    from ews.sektor import ynt_ekle, ynt_oku, sektor_ekle

    with _baglan() as con:
        df = pd.read_sql(f"SELECT * FROM {TABLO}", con=con)
        logger.info("Oracle: %s okundu (%d satır).", TABLO, len(df))
        try:
            lookup = pd.read_sql(f"SELECT * FROM {getattr(ayarlar, 'SEKTOR_TABLOSU', '<SEMA>.<LU_SEKTOR>')}", con=con)
            df, mesaj = sektor_ekle(df, lookup, getattr(ayarlar, "SEKTOR_ESLEME", None))
            logger.info("Oracle: %s", mesaj)
        except Exception as exc:
            logger.warning("LU sektörü eklenemedi (%s); sektör analizi eksik kalır.", exc)
        try:
            ynt, tablo = ynt_oku(con, df["COUNTERPARTY_ID" if "COUNTERPARTY_ID" in df else "counterparty_id"])
            df, mesaj = ynt_ekle(df, ynt, tablo)
            logger.info("Oracle: %s", mesaj)
        except Exception as exc:
            logger.warning("YNT sektörü eklenemedi (%s); sektör analizi eksik kalır.", exc)
    df.to_parquet(VERI_PATH, index=False)
    return df


def davranis_oku() -> pd.DataFrame | None:
    """davranis_kaynak'ün 202512 kopyasından davranışsal kolonlar; ilk seferde Oracle'dan, sonra önbellekten. Okunamazsa None."""
    eski = None
    if DAVRANIS_PATH.exists():
        df = eski = pd.read_parquet(DAVRANIS_PATH)
        if "ifrs_stage" in df.columns:
            logger.info("Davranışsal veri önbellekten okundu: %s", DAVRANIS_PATH)
            return df
        logger.info("Önbellekte IFRS 9 yok; davranışsal veri ve IFRS 9 Oracle'dan yeniden okunuyor.")
    try:
        with _baglan() as con, warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)   # pandas'ın "SQLAlchemy kullanın" uyarısı; okuma etkilenmiyor
            df = pd.read_sql(f"SELECT {', '.join(DAVRANIS_KOLONLAR)} FROM {DAVRANIS_TABLO}", con=con)
            df.columns = [str(c).lower() for c in df.columns]
            logger.info("Oracle: %s okundu (%d satır).", DAVRANIS_TABLO, len(df))
            for tablo, kolonlar in EK_TABLOLAR.items():
                try:
                    r = pd.read_sql(f"SELECT {', '.join(kolonlar)} FROM {tablo}", con=con)
                    r.columns = [str(c).lower() for c in r.columns]
                    df = df.merge(r.drop_duplicates("counterparty_id"), on="counterparty_id", how="left")
                    logger.info("Oracle: %s okundu (%d satır).", tablo, len(r))
                except Exception as exc:
                    logger.warning("%s okunamadı: %s. Bu kıyas atlanıyor.", tablo, str(exc).splitlines()[0])
    except Exception as exc:
        if eski is not None:
            logger.warning("Oracle okunamadı (%s); önbellekteki davranışsal veri olduğu gibi kullanılıyor.", exc)
            return eski
        logger.warning("Davranışsal veri okunamadı (%s): %s. Davranış analizi atlanıyor.", DAVRANIS_TABLO, exc)
        return None
    df.to_parquet(DAVRANIS_PATH, index=False)
    return df


def _grup_haritasi() -> Dict[int, str]:
    """Şirket -> risk grubu kodu (RISKGRUP_202512; ilk seferde Oracle'dan, sonra önbellekten). Okunamazsa boş: katlar rastgele."""
    global _GRUP
    if _GRUP is not None:
        return _GRUP
    try:
        if RISKGRUP_PATH.exists():
            g = pd.read_parquet(RISKGRUP_PATH)
        else:
            with _baglan() as con, warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                g = pd.read_sql(f"SELECT counterparty_id, cust_grp_code FROM {RISKGRUP_TABLO}", con=con)
            g.columns = [str(c).lower() for c in g.columns]
            g.to_parquet(RISKGRUP_PATH, index=False)
            logger.info("Oracle: %s okundu (%d satır).", RISKGRUP_TABLO, len(g))
        g = g.assign(counterparty_id=pd.to_numeric(g["counterparty_id"], errors="coerce"),
                     cust_grp_code=g["cust_grp_code"].astype(str).str.strip())
        g = g[g["counterparty_id"].notna() & ~g["cust_grp_code"].isin(["", "nan", "None"])]
        _GRUP = dict(zip(g["counterparty_id"].astype("int64"), g["cust_grp_code"]))
    except Exception as exc:
        logger.warning("Risk grubu tablosu okunamadı (%s): %s. CV katları rastgele.", RISKGRUP_TABLO, str(exc).splitlines()[0])
        _GRUP = {}
    return _GRUP


def _katlar(sirket: pd.Series) -> np.ndarray:
    """CV katları: risk grubu varsa aynı gruptaki şirketler aynı kata (grubu olmayan şirket tek başına bir grup)."""
    g = _grup_haritasi()
    rng = np.random.default_rng(42)
    if not g:
        return rng.permutation(len(sirket)) % KAT
    anahtar = [g.get(int(x), f"tek_{int(x)}") for x in pd.to_numeric(sirket, errors="coerce").fillna(-1)]
    tekil = pd.unique(pd.Series(anahtar))
    kat_of = dict(zip(tekil, rng.permutation(len(tekil)) % KAT))
    return np.array([kat_of[a] for a in anahtar])


def skorla_bugunku() -> Tuple[pd.DataFrame, pd.DataFrame]:
    """(şirket başına bugünkü skor tablosu + hedefler, ham veri). Hedef kolonları yoksa anlaşılır hata verir."""
    ham = veriyi_oku()
    ham.columns = [str(c).lower() for c in ham.columns]
    eksik = [c for c in (HEDEF, IKINCIL) if c not in ham.columns]
    if eksik:
        raise KeyError(f"{TABLO} tablosunda {eksik} kolonu yok.")
    hazir = fin.load_financial_data(VERI_PATH)
    hazir.columns = [str(c).lower() for c in hazir.columns]
    t = fin.score_financial_table(hazir)
    bayrak = hazir.set_index(fin.KEY_COLUMN)
    t["y"] = t["Şirket"].map(pd.to_numeric(bayrak[HEDEF], errors="coerce")).fillna(0).astype(int)
    t["npl"] = t["Şirket"].map(pd.to_numeric(bayrak[IKINCIL], errors="coerce")).fillna(0).astype(int)
    for key, name in fin.COMPONENT_NAMES.items():
        t[f"{name}_Durumu"] = t[f"{name}_Durumu"].fillna(VERI_YOK)
    return t, hazir


# =============================================================================
# 2. Ölçüler
# =============================================================================
def gini(y: pd.Series, skor: pd.Series) -> float:
    """Gini = 2 x AUC - 1 (sıra tabanlı AUC; eşit skorlar yarım sayılır). Skoru olmayanlar dışarıda."""
    m = skor.notna()
    y, r = y[m].astype(int), skor[m].rank()
    n1, n0 = int(y.sum()), int((1 - y).sum())
    if not n1 or not n0:
        return float("nan")
    return 2 * (r[y == 1].sum() - n1 * (n1 + 1) / 2) / (n1 * n0) - 1


def dilim_tablosu(t: pd.DataFrame, skor_kol: str, dilim: int = 10) -> pd.DataFrame:
    """Skoru eşit sayıda şirkete bölen dilimler (10 = en riskli): WL oranı ve yukarıdan kümülatif yakalama."""
    s = t[t[skor_kol].notna()]
    d = pd.qcut(s[skor_kol].rank(method="first"), dilim, labels=range(1, dilim + 1))
    g = s.groupby(d, observed=True).agg(sirket=("y", "size"), skor_min=(skor_kol, "min"), skor_max=(skor_kol, "max"),
                                        wl=("y", "sum"), npl=("npl", "sum"))
    g["wl_orani"] = g["wl"] / g["sirket"]
    g = g.sort_index(ascending=False)
    g["kumulatif_recall"] = g["wl"].cumsum() / max(int(s["y"].sum()), 1)
    return g.reset_index().rename(columns={g.index.name or "index": "dilim"})


def esik_tablosu(t: pd.DataFrame, skor_kol: str, esikler) -> pd.DataFrame:
    s = t[t[skor_kol].notna()]
    satirlar = []
    for e in esikler:
        a = s[skor_kol] >= e
        satirlar.append({"esik": e, "alarm_sirket": int(a.sum()), "alarm_payi": a.mean(),
                         "recall": s.loc[a, "y"].sum() / max(int(s["y"].sum()), 1),
                         "precision": s.loc[a, "y"].mean() if a.any() else np.nan,
                         "npl_recall": s.loc[a, "npl"].sum() / max(int(s["npl"].sum()), 1)})
    return pd.DataFrame(satirlar)


# =============================================================================
# 3. Öneri: katsayılar (durumların WL oranı) ve ağırlıklar (WoE + lojistik regresyon)
# =============================================================================
def _woe(t: pd.DataFrame, kol: str) -> pd.DataFrame:
    """Durum başına şirket, WL, WL oranı, WoE (kötü yönlü: yüksek = riskli) ve IV katkısı.

    woe_model, küçük grupları genel orana çeken (ONSEL) WoE'dur: modelde ve ağırlıkta kullanılır, böylece birkaç şirketlik
    bir durum ağırlığı şişirmez. woe ve iv ham sayılardandır (raporda gösterilir).
    """
    B, G = int(t["y"].sum()), int((1 - t["y"]).sum())
    g = t.groupby(kol)["y"].agg(sirket="size", wl="sum")
    g["wl_orani"] = g["wl"] / g["sirket"]
    kotu, iyi = (g["wl"] + 0.5) / (B + 0.5), (g["sirket"] - g["wl"] + 0.5) / (G + 0.5)
    g["woe"] = np.log(kotu / iyi)
    g["iv"] = (kotu - iyi) * g["woe"]
    p = B / max(B + G, 1)
    kotu_s = g["wl"] + ONSEL * p
    g["woe_model"] = np.log((kotu_s / max(B, 1)) / ((g["sirket"] + ONSEL - kotu_s) / max(G, 1)))
    return g


def _lojistik(X: np.ndarray, y: np.ndarray, l2: float = 1.0, tur: int = 50) -> np.ndarray:
    """L2 cezalı lojistik regresyon (Newton); [sabit, katsayılar]. sklearn gerekmez."""
    X1 = np.column_stack([np.ones(len(X)), X])
    w = np.zeros(X1.shape[1])
    ceza = np.eye(X1.shape[1]) * l2
    ceza[0, 0] = 0
    with np.errstate(all="ignore"):   # bazı BLAS kütüphaneleri matmul'da yersiz uyarı basıyor; sonuç aşağıda kontrol edilir
        for _ in range(tur):
            p = 1 / (1 + np.exp(-np.clip(X1 @ w, -30, 30)))
            H = X1.T @ (X1 * (p * (1 - p))[:, None]) + ceza
            adim = np.linalg.solve(H, X1.T @ (p - y) + ceza @ w)
            w -= adim
            if np.abs(adim).max() < 1e-8:
                break
    if not np.all(np.isfinite(w)):
        eksik = int((~np.isfinite(X1)).any(axis=1).sum())
        raise FloatingPointError(f"Lojistik regresyon yakınsamadı ({eksik} satırda eksik/sonsuz değer var)." if eksik
                                 else "Lojistik regresyon yakınsamadı.")
    return w


# Sıralı (bantlı) alt skorlarda durumlar riskliden sağlama; önerilen katsayılar bu sırada artmaz (tek yönlü) tutulur.
# Komşu bantlar arasındaki küçük farklar gürültüdür (ör. 400 şirketlik iki bantta 23 ve 30 WL); sırayı bozan öneri
# hem savunulamaz hem de sonraki dönemde tutmaz. ICR'daki "operasyonel zarar" bu sıranın parçası değildir (ayrı durum).
SIRALI = {
    "dscr": ["negatif nakit akışı", "başabaş", "düşük güvenlik rezervi", "standart (sağlıklı)", "standart üstü", "çok güçlü"],
    "liquidity": ["kritik", "zayıf", "marjinal", "yeterli", "güçlü"],
    "icr": ["faiz ödenemiyor", "çok düşük", "düşük", "yeterli", "güçlü"],
}


def _tek_yonlu(oran: pd.Series, agirlik: pd.Series, sira: list) -> pd.Series:
    """Sıradaki durumların oranını artmayan hale getirir (komşu ihlalleri şirket sayısıyla ağırlıklı ortalamada birleştirir)."""
    sira = [d for d in sira if d in oran.index]
    bloklar = []   # [oran, ağırlık, durumlar]
    for d in sira:
        bloklar.append([float(oran[d]), float(agirlik[d]), [d]])
        while len(bloklar) > 1 and bloklar[-2][0] < bloklar[-1][0]:
            o2, a2, d2 = bloklar.pop()
            o1, a1, d1 = bloklar.pop()
            bloklar.append([(o1 * a1 + o2 * a2) / (a1 + a2), a1 + a2, d1 + d2])
    sonuc = oran.copy()
    for o, _, durumlar in bloklar:
        sonuc[durumlar] = o
    return sonuc


def oner(t: pd.DataFrame) -> dict:
    """Eğitim verisinden öneri: risk tabloları, puan tavanları ve WoE tabloları (+ lojistik katsayıları)."""
    p = t["y"].mean()
    risk, woe, aralik, katsayi = {}, {}, {}, {}
    for key, name in fin.COMPONENT_NAMES.items():
        kol = f"{name}_Durumu"
        g = _woe(t, kol)
        woe[key] = g
        bilinen = g.drop(index=VERI_YOK, errors="ignore")
        oran = (bilinen["wl"] + ONSEL * p) / (bilinen["sirket"] + ONSEL)   # küçük gruplar genel orana çekilir
        if key in SIRALI:
            oran = _tek_yonlu(oran, bilinen["sirket"] + ONSEL, SIRALI[key])
        lo, hi = oran.min(), oran.max()
        mevcut = fin.RISK_TABLES[key]
        if len(oran) < 2 or hi - lo < 1e-9 or g["iv"].sum() < MIN_IV:
            risk[key] = dict(mevcut)          # ayırt edici değil: mevcut katsayılar korunur, ağırlık 0 (aşağıda)
            aralik[key] = 0.0
        else:
            risk[key] = {**mevcut, **{d: round(float((o - lo) / (hi - lo)) * 20) / 20 for d, o in oran.items()}}
            aralik[key] = float(bilinen["woe_model"].max() - bilinen["woe_model"].min()) if len(bilinen) else 0.0
    # Regresyona giren WoE çapraz hesaplanır (her şirketin WoE'si diğer katlardan): aynı veriden hesaplanan WoE gürültüyü de
    # "açıklar" ve etkisiz alt skorlara da ağırlık verdirir. Puanlama (X) ise tüm veriden hesaplanan WoE ile yapılır.
    kat = np.random.default_rng(7).permutation(len(t)) % KAT
    Xc = np.zeros((len(t), len(fin.COMPONENT_NAMES)))
    for j in range(KAT):
        for i, name in enumerate(fin.COMPONENT_NAMES.values()):
            g = _woe(t[kat != j], f"{name}_Durumu")["woe_model"]
            Xc[kat == j, i] = t.loc[kat == j, f"{name}_Durumu"].map(g).fillna(0).to_numpy()
    X = np.column_stack([t[f"{n}_Durumu"].map(woe[k]["woe_model"]).fillna(0).to_numpy() for k, n in fin.COMPONENT_NAMES.items()])
    w = _lojistik(Xc, t["y"].to_numpy(float))
    agirlik = {}
    for i, key in enumerate(fin.COMPONENT_NAMES):
        katsayi[key] = float(w[i + 1])
        agirlik[key] = max(katsayi[key], 0.0) * aralik[key]   # ters yönlü (negatif katsayı) alt skor 0 ağırlık alır
    toplam = sum(agirlik.values()) or 1.0
    puan = {k: round(100 * v / toplam) for k, v in agirlik.items()}
    fark = 100 - sum(puan.values())
    if fark:
        en_buyuk = max(puan, key=puan.get)
        puan[en_buyuk] += fark
    return {"risk": risk, "puan": {k: float(v) for k, v in puan.items()}, "woe": woe, "katsayi": katsayi,
            "lojistik": w, "X": X}


def puanla(t: pd.DataFrame, risk: Dict[str, Dict[str, float]], puan: Dict[str, float], kapali=frozenset()) -> pd.Series:
    """financial.py ile aynı kural: alt skor puanı = tavan x risk oranı; hesaplanamayan alt skor 0; hiçbiri yoksa skor yok.
    Kapalı (kapali içinde ya da tavanı 0) alt skor puan vermez ve paydaya girmez."""
    acik = [k for k in fin.COMPONENT_NAMES if puan[k] > 0 and k not in kapali]
    toplam = pd.Series(0.0, index=t.index)
    var = pd.Series(False, index=t.index)
    for key in acik:
        name = fin.COMPONENT_NAMES[key]
        p = t[f"{name}_Durumu"].map(lambda d, k=key: risk[k].get(d) if d != VERI_YOK else None).astype(float) * puan[key]
        toplam += p.fillna(0)
        var |= p.notna()
    return (100 * toplam / sum(puan[k] for k in acik)).where(var)


def capraz_dogrulama(t: pd.DataFrame) -> Tuple[float, float]:
    """5 kat: öneri eğitim katlarında kurulur, test katında puanlanır. (bugünkü Gini ort., önerilen Gini ort.)"""
    kat = _katlar(t["Şirket"])
    bugun, oneri = [], []
    for i in range(KAT):
        egitim, test = t[kat != i], t[kat == i]
        o = oner(egitim)
        bugun.append(gini(test["y"], test["Finansal_Skor"]))
        oneri.append(gini(test["y"], puanla(test, o["risk"], o["puan"])))
    return float(np.nanmean(bugun)), float(np.nanmean(oneri))


# =============================================================================
# 4. Rapor tabloları
# =============================================================================
def alt_skor_tablosu(t: pd.DataFrame, o: dict) -> pd.DataFrame:
    satirlar = []
    for key, name in fin.COMPONENT_NAMES.items():
        g = o["woe"][key]
        for durum, r in g.sort_values("wl_orani", ascending=False).iterrows():
            satirlar.append({"alt_skor": name, "durum": durum, "sirket": int(r["sirket"]), "wl": int(r["wl"]),
                             "wl_orani": r["wl_orani"], "woe": r["woe"],
                             "bugunku_katsayi": fin.RISK_TABLES[key].get(durum), "onerilen_katsayi": o["risk"][key].get(durum),
                             "not": "az veri" if r["sirket"] < AZ_SIRKET else ""})
        satirlar.append({"alt_skor": name, "durum": "TOPLAM IV", "woe": None, "sirket": int(g["sirket"].sum()),
                         "wl": int(g["wl"].sum()), "wl_orani": g["wl"].sum() / g["sirket"].sum(),
                         "not": f"IV {g['iv'].sum():.3f} ({_iv_yorum(g['iv'].sum())})"})
    return pd.DataFrame(satirlar)


def _iv_yorum(iv: float) -> str:
    return "zayıf" if iv < 0.02 else "düşük" if iv < 0.1 else "orta" if iv < 0.3 else "güçlü"


def bant_tablosu(t: pd.DataFrame) -> pd.DataFrame:
    """Sürekli göstergeler 10 dilimde: WL oranının nerede sıçradığı, bugünkü bant sınırlarıyla yan yana."""
    satirlar = []
    for kol, ad in SUREKLI.items():
        s = t[[kol, "y"]].copy()
        s[kol] = pd.to_numeric(s[kol], errors="coerce")
        bilinen = s[s[kol].notna()]
        if len(bilinen) >= 20:
            d = pd.qcut(bilinen[kol], 10, duplicates="drop")
            for aralik, g in bilinen.groupby(d, observed=True):
                satirlar.append({"gosterge": ad, "en_dusuk": g[kol].min(), "en_yuksek": g[kol].max(), "sirket": len(g),
                                 "wl_orani": g["y"].mean()})
        yok = s[s[kol].isna()]
        satirlar.append({"gosterge": ad, "en_dusuk": None, "en_yuksek": None, "sirket": len(yok),
                         "wl_orani": yok["y"].mean() if len(yok) else None, "not": VERI_YOK})
    return pd.DataFrame(satirlar)


def sektor_tablosu(t: pd.DataFrame, beklenen: pd.Series) -> pd.DataFrame:
    """Sektör başına gerçekleşen / beklenen WL oranı (beklenen: önerilen modelin olasılığı). 1'den çok sapan sektör
    modelde sektör ayarı gerektiğine işaret eder."""
    parcalar = []
    for kol, tanim in (("Sektor_YNT", "YNT"), ("Sektor", "LU_SEKTOR")):
        if kol not in t or t[kol].isna().all():
            continue
        g = t.assign(_b=beklenen, _s=t[kol].fillna("Sektör bilgisi yok")).groupby("_s").agg(
            sirket=("y", "size"), wl=("y", "sum"), wl_orani=("y", "mean"), beklenen_oran=("_b", "mean"),
            ort_skor=("Finansal_Skor", "mean"))
        g["gerceklesen_beklenen"] = g["wl_orani"] / g["beklenen_oran"]
        g["not"] = np.where(g["sirket"] < AZ_SIRKET, "az veri", "")
        parcalar.append(g.sort_values("sirket", ascending=False).reset_index().rename(columns={"_s": "sektor"}).assign(tanim=tanim))
    return pd.concat(parcalar, ignore_index=True) if parcalar else pd.DataFrame()


def oneri_kodu(o: dict, esik2: float, esik3: float) -> List[str]:
    kapat = [k for k, v in o["puan"].items() if v <= 0]   # ağırlık almayanlar kapatılır; tavanları yerinde kalır (açmak kolay)
    satirlar = ["# ews/financial.py için ÖNERİ (backtest: " + TABLO + "). Onaydan sonra elle girilir.",
                "FINANCIAL_MAX_POINTS: Dict[str, float] = {"]
    satirlar += [f'    "{k}": {(fin.FINANCIAL_MAX_POINTS[k] if k in kapat else v):g},' + ("   # kapalı; tavan bugünkü" if k in kapat else "")
                 for k, v in o["puan"].items()] + ["}", ""]
    satirlar += ["KAPALI_ALT_SKORLAR: set = {" + ", ".join(f'"{k}"' for k in kapat) + "}" if kapat else "KAPALI_ALT_SKORLAR: set = set()", ""]
    satirlar += [f"FIN_STAGE2_ESIK = {esik2:g}", f"FIN_STAGE3_ESIK = {esik3:g}", "", "RISK_TABLES: Dict[str, Dict[str, float]] = {"]
    for key, tablo in o["risk"].items():
        satirlar.append(f'    "{key}": {{' + ", ".join(f'"{d}": {v:g}' for d, v in tablo.items()) + "},")
    satirlar += ["}", "# Not: financial.py'de iki trend tek TREND_RISK tablosunu paylaşır; öneri ikisi için ayrı çıktı."]
    return satirlar


# =============================================================================
# 5. Davranışsal değişkenler (davranis_kaynak)
# =============================================================================
def _sayi(s: pd.Series) -> pd.Series:
    return pd.to_numeric(s, errors="coerce").fillna(0)


def _kart(d: pd.DataFrame) -> pd.Series:
    u = pd.to_numeric(d["cc_lim_usage"], errors="coerce")
    durum = np.select([_sayi(d["cc_flag"]) == 0, u.isna(), u < 0.5, u < 0.9],
                      ["kart yok", "kullanım bilinmiyor", "<%50", "%50-90"], "%90+")
    return pd.Series(durum, index=d.index)


# Değişken -> durum (WoE/IV için). max_dpd sorguda 60'ta kesilmiş; gecikme sayısı 10'da.
DAVRANIS = {
    "Max_DPD": lambda d: pd.cut(_sayi(d["max_dpd"]).clip(upper=60), [-1, 0, 15, 30, 60],
                                labels=["0", "1-15", "16-30", "31-60"]).astype(str),
    "Gecikme15_Sayisi": lambda d: _sayi(d["no_of_delinquency_15"]).clip(upper=2).astype(int).map({0: "0", 1: "1", 2: "2+"}),
    "Kart_Limit_Kullanimi": _kart,
    "Yapilandirma": lambda d: pd.Series(np.where(_sayi(d["restructure_count"]) > 0, "var", "yok"), index=d.index),
    "Karsiliksiz_Cek": lambda d: pd.Series(np.where(_sayi(d["bounced_cek_flag"]) > 0, "var", "yok"), index=d.index),
    "Nakde_Tahvil": lambda d: pd.Series(np.where(_sayi(d["nakdetahvil_flag"]) > 0, "var", "yok"), index=d.index),
}
# İkili sinyaller (alarm kuralı olarak): recall / precision / LR+.
SINYALLER = {
    "Max DPD > 0": lambda d: _sayi(d["max_dpd"]) > 0,
    "Max DPD > 15": lambda d: _sayi(d["max_dpd"]) > 15,
    "Max DPD > 30": lambda d: _sayi(d["max_dpd"]) > 30,
    "15+ gecikme en az 1 kez": lambda d: _sayi(d["no_of_delinquency_15"]) >= 1,
    "15+ gecikme en az 2 kez": lambda d: _sayi(d["no_of_delinquency_15"]) >= 2,
    "Kart limit kullanımı >= %90": lambda d: _kart(d) == "%90+",
    "Yapılandırma var": lambda d: _sayi(d["restructure_count"]) > 0,
    "Karşılıksız çek": lambda d: _sayi(d["bounced_cek_flag"]) > 0,
    "Nakde tahvil": lambda d: _sayi(d["nakdetahvil_flag"]) > 0,
    "Herhangi biri (DPD > 15, çek, nakde tahvil, yapılandırma)": lambda d: (
        (_sayi(d["max_dpd"]) > 15) | (_sayi(d["bounced_cek_flag"]) > 0) | (_sayi(d["nakdetahvil_flag"]) > 0)
        | (_sayi(d["restructure_count"]) > 0)),
}


def _ifrs_stage(d: pd.DataFrame) -> pd.Series:
    st = pd.to_numeric(d["ifrs_stage"], errors="coerce")
    return pd.Series(np.where(st.isin([1, 2, 3]), "Stage " + st.fillna(0).astype(int).astype(str), "yok"), index=d.index)


def _ifrs_yapilandirma(d: pd.DataFrame) -> pd.Series:
    tdr = _sayi(d["tdr_flag"]) > 0
    diger = (_sayi(d["modif_flag"]) > 0) | (_sayi(d["restr_cnt"]) > 0) | (_sayi(d["current_restr"]) > 0)
    return pd.Series(np.select([tdr, diger], ["TDR", "modifikasyon / yapılandırma"], "yok"), index=d.index)


# IFRS 9 (2025 sonu): en kötü stage ve sorunlu yapılandırma (TDR) / modifikasyon.
IFRS = {"IFRS_Stage": _ifrs_stage, "IFRS_Yapilandirma": _ifrs_yapilandirma}


def _ifrs_kolonlari(d: pd.DataFrame) -> List[str]:
    """IFRS 9 kolonlarından veride olanlar."""
    return [k for k in IFRS if k in d.columns]


def davranis_ekle(t: pd.DataFrame, dav: pd.DataFrame) -> Tuple[pd.DataFrame, str]:
    """Backtest şirketlerine davranis_kaynak kolonlarını ve durum kolonlarını ekler; davranis_kaynak'te olmayan şirketler çıkarılır."""
    dav = dav.assign(counterparty_id=pd.to_numeric(dav["counterparty_id"], errors="coerce")).dropna(subset=["counterparty_id"])
    dav = dav.drop_duplicates("counterparty_id").set_index(dav["counterparty_id"].astype("int64").rename("Şirket"))
    dav = dav.drop(columns="counterparty_id")
    d = t.join(dav, on="Şirket", how="left")
    yok = d["max_dpd"].isna() & d["cc_flag"].isna()
    mesaj = (f"davranis_kaynak'te bulunan: {int((~yok).sum())} / {len(d)} şirket; bulunmayan {int(yok.sum())} "
             f"(bunların {int(d.loc[yok, 'y'].sum())} tanesi WL) analiz dışında.")
    d = d[~yok].copy()
    for kol, f in DAVRANIS.items():
        d[kol] = f(d)
    if "ifrs_stage" in d.columns:
        for kol, f in IFRS.items():
            d[kol] = f(d)
    return d, mesaj


def _wilson(k: float, n: float, z: float = Z90) -> Tuple[float, float]:
    if not n:
        return float("nan"), float("nan")
    p = k / n
    m = z * np.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    o = (p + z * z / (2 * n)) / (1 + z * z / n)
    return o - m, o + m


def davranis_degisken_tablosu(d: pd.DataFrame) -> pd.DataFrame:
    satirlar = []
    for kol in list(DAVRANIS) + _ifrs_kolonlari(d):
        g = _woe(d, kol)
        for durum, r in g.sort_values("wl_orani", ascending=False).iterrows():
            satirlar.append({"degisken": kol, "durum": durum, "sirket": int(r["sirket"]), "wl": int(r["wl"]),
                             "wl_orani": r["wl_orani"], "woe": r["woe"], "not": "az veri" if r["sirket"] < AZ_SIRKET else ""})
        iv = float(g["iv"].sum())
        satirlar.append({"degisken": kol, "durum": "TOPLAM IV", "sirket": int(g["sirket"].sum()), "wl": int(g["wl"].sum()),
                         "wl_orani": g["wl"].sum() / g["sirket"].sum(), "not": f"IV {iv:.3f} ({_iv_yorum(iv)})"})
    return pd.DataFrame(satirlar)


def davranis_sinyal_tablosu(d: pd.DataFrame) -> pd.DataFrame:
    """Her sinyal: alarm, TP, FP, recall, precision (90% Wilson), LR+; finansal Stage 2 alarmı olmayan WL'lerden kaçını yakalar."""
    y = d["y"].astype(bool)
    B, G = int(y.sum()), int((~y).sum())
    fin_alarm = pd.to_numeric(d["Finansal_Skor"], errors="coerce").fillna(-1) >= fin.FIN_STAGE2_ESIK
    satirlar = []
    for ad, f in SINYALLER.items():
        a = f(d).astype(bool)
        tp, fp = int((a & y).sum()), int((a & ~y).sum())
        alt, ust = _wilson(tp, tp + fp)
        recall, fpr = tp / max(B, 1), fp / max(G, 1)
        satirlar.append({"sinyal": ad, "alarm": tp + fp, "TP": tp, "FP": fp, "recall": recall,
                         "precision": tp / (tp + fp) if tp + fp else np.nan, "precision_alt_90": alt, "precision_ust_90": ust,
                         "LR+": recall / fpr if fpr else np.nan, "npl_TP": int((a & (d["npl"] == 1)).sum()),
                         "finansal_alarmsiz_WL_yakalanan": int((a & y & ~fin_alarm).sum()),
                         "not": "az veri" if tp + fp < AZ_SIRKET else ""})
    satirlar.append({"sinyal": f"(referans) Finansal Stage 2 (skor >= {fin.FIN_STAGE2_ESIK:g})", "alarm": int(fin_alarm.sum()),
                     "TP": int((fin_alarm & y).sum()), "FP": int((fin_alarm & ~y).sum()),
                     "recall": (fin_alarm & y).sum() / max(B, 1),
                     "precision": (fin_alarm & y).sum() / fin_alarm.sum() if fin_alarm.any() else np.nan})
    return pd.DataFrame(satirlar)


def davranis_modeli(d: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Finansal skoru olan şirketlerde 5 katlı test: yalnız finansal / yalnız davranış / birlikte. WoE ve katsayılar eğitim
    katında kurulur, test katında ölçülür. Ayrıca aynı alarm sayısında (finansal Stage 2 kadar) TP karşılaştırması."""
    d = d[d["Finansal_Skor"].notna()].reset_index(drop=True)
    y = d["y"].to_numpy(float)
    kat = _katlar(d["Şirket"])
    p_dav, p_bir = np.zeros(len(d)), np.zeros(len(d))
    gini_kat = {"finansal": [], "davranis": [], "birlikte": []}

    def _x(egitim, hedef):
        return np.column_stack([hedef[k].map(_woe(egitim, k)["woe_model"]).fillna(0).to_numpy() for k in DAVRANIS])

    def _p(w, X):
        return 1 / (1 + np.exp(-np.clip(np.column_stack([np.ones(len(X)), X]) @ w, -30, 30)))

    for i in range(KAT):
        eg, te = d[kat != i], d[kat == i]
        Xe, Xt = _x(eg, eg), _x(eg, te)
        fe, ft = eg[["Finansal_Skor"]].to_numpy() / 100, te[["Finansal_Skor"]].to_numpy() / 100
        p_dav[kat == i] = _p(_lojistik(Xe, y[kat != i]), Xt)
        p_bir[kat == i] = _p(_lojistik(np.column_stack([fe, Xe]), y[kat != i]), np.column_stack([ft, Xt]))
        gini_kat["finansal"].append(gini(te["y"], te["Finansal_Skor"]))
        gini_kat["davranis"].append(gini(te["y"], pd.Series(p_dav[kat == i], index=te.index)))
        gini_kat["birlikte"].append(gini(te["y"], pd.Series(p_bir[kat == i], index=te.index)))

    # Tüm veriyle birlikte modelin katsayıları (yorum için; ölçüm yukarıdaki test katlarından)
    w = _lojistik(np.column_stack([d[["Finansal_Skor"]].to_numpy() / 100, _x(d, d)]), y)
    katsayi = pd.DataFrame({"degisken": ["sabit", "Finansal_Skor (/100)"] + list(DAVRANIS), "katsayi": np.round(w, 3)})

    k = int((d["Finansal_Skor"] >= fin.FIN_STAGE2_ESIK).sum()) or max(len(d) // 10, 1)   # Stage 2 alarmı yoksa en riskli %10
    satirlar = []
    for ad, skor in (("Yalnız finansal skor", d["Finansal_Skor"].to_numpy(float)), ("Yalnız davranış", p_dav),
                     ("Finansal + davranış", p_bir)):
        anahtar = {"Yalnız finansal skor": "finansal", "Yalnız davranış": "davranis", "Finansal + davranış": "birlikte"}[ad]
        ust = np.argsort(-skor, kind="stable")[:k]
        tp = int(y[ust].sum())
        satirlar.append({"model": ad, "gini_5kat_test": round(float(np.nanmean(gini_kat[anahtar])), 3),
                         "alarm (finansal Stage 2 kadar)": k, "TP": tp, "FP": k - tp,
                         "recall": tp / max(int(y.sum()), 1), "precision": tp / k if k else np.nan})
    return pd.DataFrame(satirlar), katsayi


# Birleşik skor: önerilen finansal skor + kart limit kullanımı alt skoru (+ kırmızı bayrak). Toplam yine 0-100:
# finansal (100 - T) puan, kart T puan. T eğitim verisinde Gini'yi en yükselten değer; kırmızı bayraklı şirket 100 alır.
KART_SIRA = ["%90+", "%50-90", "<%50"]        # kart kullananlarda katsayı bu sırada artmaz (tek yönlü)
KART_TAVANLAR = range(0, 55, 5)
KIRMIZI_BAYRAKLAR = {"Karşılıksız çek": "bounced_cek_flag", "Nakde tahvil": "nakdetahvil_flag"}


def _kart_risk(t: pd.DataFrame) -> Dict[str, float]:
    """Kart durumlarının 0-1 katsayısı: WL oranından (küçük gruplar genel orana çekilir), 0,05 adımlı."""
    p = t["y"].mean()
    g = t.groupby("Kart_Limit_Kullanimi")["y"].agg(sirket="size", wl="sum")
    oran = _tek_yonlu((g["wl"] + ONSEL * p) / (g["sirket"] + ONSEL), g["sirket"] + ONSEL, KART_SIRA)
    lo, hi = oran.min(), oran.max()
    return {d: round(float((o - lo) / (hi - lo)) * 20) / 20 if hi - lo > 1e-9 else 0.0 for d, o in oran.items()}


def _birlesik(fin_skor: pd.Series, kart: pd.Series, kart_risk: Dict[str, float], tavan: float) -> pd.Series:
    """Önerilen finansal skoru olmayan şirket (açık alt skorların hiçbirinde verisi yok) finansaldan 0 alır: eksik veri
    0 puan, skor alt sınır (finansal skorla aynı kural). NaN bırakılırsa lojistik regresyon çöker."""
    return fin_skor.fillna(0) * (100 - tavan) / 100 + tavan * kart.map(kart_risk).fillna(0)


def _bayrak(d: pd.DataFrame) -> pd.Series:
    b = pd.Series(False, index=d.index)
    for kol in KIRMIZI_BAYRAKLAR.values():
        b |= _sayi(d[kol]) > 0
    return b


def birlesik_bootstrap(y: np.ndarray, skor: Dict[str, pd.Series], k2: int, k3: int,
                       karsilastirmalar: List[Tuple[str, str]], n: int = BOOTSTRAP_N) -> pd.DataFrame:
    """Eşleştirilmiş bootstrap: şirketler yerine konarak n kez yeniden örneklenir, her örneklemde bütün seçenekler aynı
    şirketlerle ölçülür. Gini havuzlanmış out-of-fold skordan (5 katın ortalamasından biraz farklı olabilir). Alarm kümeleri
    tüm veride sabittir (her seçeneğin en riskli k2 / k3 şirketi); TP o kümede örneklenen WL sayısıdır. Modeller her
    örneklemde yeniden kurulmaz: aralıklar model kurma belirsizliğini içermez, bu yüzden bir miktar dardır."""
    y = np.asarray(y).astype(int)
    adlar = list(dict.fromkeys(a for c in karsilastirmalar for a in c))
    s = {a: skor[a].to_numpy(float) for a in adlar}
    alarm = {}
    for a in adlar:
        sira = np.argsort(-np.nan_to_num(s[a], nan=-1.0), kind="stable")
        alarm[a] = {k: np.isin(np.arange(len(y)), sira[:k]) for k in (k2, k3)}

    def olc(idx):
        yb = y[idx]
        return {a: (gini(pd.Series(yb), pd.Series(s[a][idx])), int((yb & alarm[a][k2][idx]).sum()),
                    int((yb & alarm[a][k3][idx]).sum())) for a in adlar}

    tam = olc(np.arange(len(y)))
    rng = np.random.default_rng(7)
    orn = [olc(rng.integers(0, len(y), len(y))) for _ in range(n)]
    satirlar = []
    for a in adlar:
        g = np.array([o[a][0] for o in orn])
        satirlar.append({"tur": "seçenek", "karsilastirma": a, "metrik": "Gini (havuzlanmış OOF)", "deger": round(tam[a][0], 3),
                         "ci_alt_95": round(float(np.nanpercentile(g, 2.5)), 3), "ci_ust_95": round(float(np.nanpercentile(g, 97.5)), 3)})
    for a, b in karsilastirmalar:
        for j, metrik in ((0, "Gini farkı"), (1, f"Stage 2 TP farkı ({k2} alarm)"), (2, f"Stage 3 TP farkı ({k3} alarm)")):
            f = np.array([o[a][j] - o[b][j] for o in orn], dtype=float)
            p = min(1.0, 2 * min(np.mean(f <= 0), np.mean(f >= 0)))
            satirlar.append({"tur": "fark", "karsilastirma": f"{a}  -  {b}", "metrik": metrik,
                             "deger": round(tam[a][j] - tam[b][j], 3), "ci_alt_95": round(float(np.nanpercentile(f, 2.5)), 3),
                             "ci_ust_95": round(float(np.nanpercentile(f, 97.5)), 3), "p_iki_yonlu": round(p, 4)})
    return pd.DataFrame(satirlar)


def birlesik_model(d: pd.DataFrame, pay2: float, pay3: float) -> Tuple[pd.DataFrame, pd.DataFrame, List[str], pd.DataFrame]:
    """Dört seçenek aynı 5 katlı testle: bugünkü finansal / önerilen finansal / + kart / + kart + kırmızı bayrak.
    Her katta finansal öneri, kart katsayıları ve kart tavanı yalnız eğitim katından kurulur, test katında ölçülür.
    Sonra tüm veriyle nihai öneri: kart tavanı ve katsayıları, bugünkü alarm hacmini koruyan Stage 2 / 3 eşikleri."""
    d = d[d["Finansal_Skor"].notna()].reset_index(drop=True)
    bayrak = _bayrak(d)
    secenekler = ["Bugünkü finansal", "Önerilen finansal", "Önerilen finansal + kart", "Önerilen finansal + kart + kırmızı bayrak"]
    # Kıyas: IFRS 9 tek başına ve birleşik skorla birlikte
    banka = {}
    if all(k in d.columns for k in IFRS):
        banka["IFRS 9 (stage + TDR / modifikasyon)"] = list(IFRS)
    if banka:
        son_grup = list(banka)[-1]
        secenekler += list(banka) + [f"{son_grup.split(' (')[0]} + önerilen finansal + kart + kırmızı bayrak"]
    skor = {s: pd.Series(np.nan, index=d.index) for s in secenekler}
    gini_kat = {s: [] for s in secenekler}
    tavanlar = []
    kat = _katlar(d["Şirket"])
    for i in range(KAT):
        eg, te = d[kat != i], d[kat == i]
        o = oner(eg)
        on_eg, on_te = puanla(eg, o["risk"], o["puan"]), puanla(te, o["risk"], o["puan"])
        kr = _kart_risk(eg)
        tavan = max(KART_TAVANLAR, key=lambda T: gini(eg["y"], _birlesik(on_eg, eg["Kart_Limit_Kullanimi"], kr, T)))
        tavanlar.append(tavan)
        b = _birlesik(on_te, te["Kart_Limit_Kullanimi"], kr, tavan)
        degerler = [te["Finansal_Skor"], on_te, b, b.where(~bayrak[te.index], 100.0)]
        if banka:   # WoE'lar ve lojistik katsayılar yalnız eğitim katından
            woe = {k: _woe(eg, k)["woe_model"] for k in banka[son_grup]}
            X = {g: (np.column_stack([eg[k].map(woe[k]).fillna(0) for k in kol]),
                     np.column_stack([te[k].map(woe[k]).fillna(0) for k in kol])) for g, kol in banka.items()}
            b_eg = _birlesik(on_eg, eg["Kart_Limit_Kullanimi"], kr, tavan).where(~bayrak[eg.index], 100.0).to_numpy()[:, None] / 100
            b_te = degerler[3].to_numpy()[:, None] / 100
            ye = eg["y"].to_numpy(float)
            Xe, Xt = X[son_grup]
            for X1, X2 in [X[g] for g in banka] + [(np.column_stack([b_eg, Xe]), np.column_stack([b_te, Xt]))]:
                w = _lojistik(X1, ye)
                degerler.append(pd.Series(1 / (1 + np.exp(-np.clip(np.column_stack([np.ones(len(X2)), X2]) @ w, -30, 30))),
                                          index=te.index))
        for s, v in zip(secenekler, degerler):
            skor[s][te.index] = v
            gini_kat[s].append(gini(te["y"], v))

    y = d["y"].to_numpy()
    k2, k3 = max(int(round(pay2 * len(d))), 1), max(int(round(pay3 * len(d))), 1)
    satirlar = []
    for s in secenekler:
        sira = np.argsort(-skor[s].fillna(-1).to_numpy(), kind="stable")
        r = {"secenek": s, "gini_5kat_test": round(float(np.nanmean(gini_kat[s])), 3)}
        for ad, k in (("Stage2", k2), ("Stage3", k3)):
            tp = int(y[sira[:k]].sum())
            r.update({f"{ad}_alarm": k, f"{ad}_TP": tp, f"{ad}_FP": k - tp,
                      f"{ad}_recall": tp / max(int(y.sum()), 1), f"{ad}_precision": tp / k})
        satirlar.append(r)
    tablo = pd.DataFrame(satirlar)

    bizim = "Önerilen finansal + kart + kırmızı bayrak"
    kars = [(bizim, "Bugünkü finansal"), (bizim, "Önerilen finansal")]
    if banka:
        kars += [(secenekler[-1], son_grup), (secenekler[-1], bizim), (bizim, son_grup)]
    boot = birlesik_bootstrap(y, skor, k2, k3, kars)

    # Nihai öneri: tüm veriyle
    o = oner(d)
    on = puanla(d, o["risk"], o["puan"])
    kr = _kart_risk(d)
    tavan = max(KART_TAVANLAR, key=lambda T: gini(d["y"], _birlesik(on, d["Kart_Limit_Kullanimi"], kr, T)))
    son = _birlesik(on, d["Kart_Limit_Kullanimi"], kr, tavan).where(~bayrak, 100.0)
    e2, e3 = round(float(son.quantile(1 - pay2)), 1), round(float(son.quantile(1 - pay3)), 1)
    g = d.assign(_k=d["Kart_Limit_Kullanimi"]).groupby("_k")["y"].agg(sirket="size", wl="sum")
    kart_tablo = pd.DataFrame({"kart_durumu": g.index, "sirket": g["sirket"].to_numpy(), "wl": g["wl"].to_numpy(),
                               "wl_orani": (g["wl"] / g["sirket"]).to_numpy(),
                               "onerilen_katsayi": [kr.get(s) for s in g.index],
                               "onerilen_puan": [round(tavan * kr.get(s, 0), 1) for s in g.index]})
    kart_tablo.loc[len(kart_tablo)] = {"kart_durumu": f"Kart tavanı (tüm veri): {tavan}; katlarda seçilen: {tavanlar}"
                                   + (" (denenen en yüksek değer: kart, finansal skordan daha ayırt edici)" if tavan == max(KART_TAVANLAR) else "")}
    kod = ["", "# --- Birleşik skor önerisi (finansal + kart limit kullanımı + kırmızı bayrak) ---",
           f"# Finansal alt skorlar (yukarıdaki tavanlar) toplam {100 - tavan} puana, kart {tavan} puana ölçeklenir.",
           f"KART_MAX_PUAN = {tavan}",
           "KART_RISK: Dict[str, float] = {" + ", ".join(f'"{s}": {v:g}' for s, v in kr.items()) + "}",
           "KIRMIZI_BAYRAKLAR = {" + ", ".join(f'"{k}"' for k in KIRMIZI_BAYRAKLAR.values()) + "}   # biri varsa skor 100",
           f"BIRLESIK_STAGE2_ESIK = {e2:g}   # bugünkü finansal Stage 2 alarm hacmi",
           f"BIRLESIK_STAGE3_ESIK = {e3:g}   # bugünkü finansal Stage 3 alarm hacmi",
           "# Canlıda kullanmak için davranış kolonlarının (davranis_kaynak) 2_sql_to_parquet ile okunması gerekir."]
    return tablo, kart_tablo, kod, boot


# =============================================================================
# 6. Çalıştırma
# =============================================================================
def run_backtest() -> Path:
    t, ham = skorla_bugunku()
    skorlu = t[t["Finansal_Skor"].notna()].copy()
    n, wl, npl = len(skorlu), int(skorlu["y"].sum()), int(skorlu["npl"].sum())
    logger.info("Backtest: %d şirket (%d'inin finansal skoru var), WL %d (%%%.1f), NPL %d.", len(t), n, wl, 100 * wl / max(n, 1), npl)

    o = oner(skorlu)
    skorlu["Onerilen_Skor"] = puanla(skorlu, o["risk"], o["puan"])
    X1 = np.column_stack([np.ones(len(o["X"])), o["X"]])
    with np.errstate(all="ignore"):
        skorlu["Model_Olasiligi"] = 1 / (1 + np.exp(-np.clip(X1 @ o["lojistik"], -30, 30)))
    g_bugun, g_oneri = gini(skorlu["y"], skorlu["Finansal_Skor"]), gini(skorlu["y"], skorlu["Onerilen_Skor"])
    cv_bugun, cv_oneri = capraz_dogrulama(skorlu)

    # Önerilen eşikler: bugünkü Stage 2 / Stage 3 alarm hacmi korunur (karşılaştırma aynı sayıda alarmla yapılır)
    pay2 = (skorlu["Finansal_Skor"] >= fin.FIN_STAGE2_ESIK).mean()
    pay3 = (skorlu["Finansal_Skor"] >= fin.FIN_STAGE3_ESIK).mean()
    esik2 = round(float(skorlu["Onerilen_Skor"].quantile(1 - pay2)), 1) if pay2 else fin.FIN_STAGE2_ESIK
    esik3 = round(float(skorlu["Onerilen_Skor"].quantile(1 - pay3)), 1) if pay3 else fin.FIN_STAGE3_ESIK
    bugun_esik = esik_tablosu(skorlu, "Finansal_Skor", [fin.FIN_STAGE2_ESIK, fin.FIN_STAGE3_ESIK])
    oneri_esik = esik_tablosu(skorlu, "Onerilen_Skor", [esik2, esik3])

    tarih = pd.to_datetime(skorlu["Finansal_Tarih"], errors="coerce")
    donem = int(pd.to_numeric(ham.get("part_id"), errors="coerce").max()) if "part_id" in ham else None
    gec = None
    if donem:
        sinir = (pd.Timestamp(year=donem // 100, month=donem % 100, day=1) + pd.offsets.MonthEnd(0)
                 - pd.DateOffset(months=BILANCO_GECIKME_AY))
        gec = float((tarih > sinir).mean())
    # Bilanço yılına göre WL oranı: eski bilanço risk işareti mi? (Not: tablo Kasım 2026'da kurulduğu için 2026'da WL'ye
    # düşüp bilanço göndermeyi bırakan şirket burada "eski bilançolu" görünür; işaret bu yüzden biraz şişkin olabilir.)
    yas = (skorlu.assign(bilanco_yili=tarih.dt.year.astype("Int64").astype(str).replace("<NA>", VERI_YOK))
           .groupby("bilanco_yili").agg(sirket=("y", "size"), wl=("y", "sum"), wl_orani=("y", "mean"),
                                        npl=("npl", "sum"), ort_skor=("Finansal_Skor", "mean"))
           .sort_index(ascending=False).reset_index())
    # Veri kapsamına göre WL oranı (tasarım §5.2 / §6-5): skor kapsam < %100'de alt sınırdır; düşük kapsamlı şirketler
    # gerçekten daha riskliyse "temkinli varyant / önce veri tamamla" kararı için kanıt budur.
    kapsam = pd.to_numeric(t["Finansal_Veri_Kapsami"], errors="coerce").fillna(0)
    kap_bant = pd.cut(kapsam, [-0.01, 0.0, 0.4999, 0.7999, 0.9999, 1.0],
                      labels=["0 (skorsuz)", "%1-49", "%50-79", "%80-99", "%100"])
    kap = (t.assign(kapsam_bandi=kap_bant).groupby("kapsam_bandi", observed=True)
           .agg(sirket=("y", "size"), wl=("y", "sum"), wl_orani=("y", "mean"), npl=("npl", "sum"),
                ort_skor=("Finansal_Skor", "mean"))
           .sort_index(ascending=False).reset_index())

    ozet = [
        ("Tablo", TABLO), ("Dönem (part_id)", donem), ("Şirket", len(t)), ("Finansal skoru olan", n),
        ("CV katları", (f"risk grubuna göre ({RISKGRUP_TABLO}: {len(set(_grup_haritasi().values()))} grup, "
                        f"{sum(int(x) in _grup_haritasi() for x in t['Şirket'])} şirket gruplu)") if _grup_haritasi()
         else "rastgele (risk grubu tablosu yok)"),
        ("WL ya da daha kötüsü (WL_FLAG)", f"{wl} (%{100 * wl / max(n, 1):.1f})"), ("NPL", npl),
        ("Skorsuz şirket (hiçbir alt skor hesaplanamadı)", len(t) - n),
        (f"Bilançosu dönem sonuna {BILANCO_GECIKME_AY} aydan yakın olan şirket payı (o tarihte büyük ihtimalle elde değildi)",
         f"%{100 * gec:.0f}" if gec is not None else "-"),
        ("", ""), ("Gini - bugünkü parametreler (tüm veri)", round(g_bugun, 3)),
        ("Gini - önerilen parametreler (tüm veri, iyimser)", round(g_oneri, 3)),
        ("Gini - bugünkü (5 kat test ortalaması)", round(cv_bugun, 3)),
        ("Gini - önerilen (5 kat test ortalaması; asıl karşılaştırma bu)", round(cv_oneri, 3)),
        ("", ""),
    ]
    def _satir(r):
        return f"{int(r['alarm_sirket'])} / %{100 * r['recall']:.0f} / %{100 * np.nan_to_num(r['precision']):.1f}"
    for ad, b, on in (("Stage 2", bugun_esik.iloc[0], oneri_esik.iloc[0]), ("Stage 3", bugun_esik.iloc[1], oneri_esik.iloc[1])):
        ozet += [(f"{ad} bugünkü eşik {b['esik']:g}: alarm / recall / precision", _satir(b)),
                 (f"{ad} önerilen eşik {on['esik']:g} (bugünkü hacme en yakın eşik; eşit skorlar yüzünden alarm sayısı farklı olabilir; "
                  f"tüm veri, iyimser): alarm / recall / precision", _satir(on))]

    acik = fin.acik_alt_skorlar()
    agirlik = pd.DataFrame([{"alt_skor": name, "bugun": "açık" if key in acik else "kapalı",
                             "bugunku_tavan": fin.FINANCIAL_MAX_POINTS[key],
                             "oneri": "kapat" if o["puan"][key] <= 0 else "açık", "onerilen_tavan": o["puan"][key],
                             "lojistik_katsayi": round(o["katsayi"][key], 3), "IV": round(float(o["woe"][key]["iv"].sum()), 3),
                             "IV_yorum": _iv_yorum(float(o["woe"][key]["iv"].sum())),
                             "not": ("katsayı ters yönlü: alt skor WL'yi açıklamıyor" if o["katsayi"][key] <= 0 else
                                     f"bilgi değeri zayıf (IV < {MIN_IV}): kapatılması önerilir, katsayılar değiştirilmedi"
                                     if o["woe"][key]["iv"].sum() < MIN_IV else "")}
                            for key, name in fin.COMPONENT_NAMES.items()])
    kacan = skorlu[skorlu["y"] == 1].nsmallest(50, "Finansal_Skor")
    kacan = kacan.assign(Puan_Dokumu=kacan.apply(fin.describe_points, axis=1))[
        ["Şirket", "Finansal_Unvan", "Finansal_Skor", "Onerilen_Skor", "npl", "Finansal_Tarih", "Puan_Dokumu"]]

    dav_sayfalar = {}
    dav = davranis_oku()
    if dav is not None:
        d, mesaj = davranis_ekle(t, dav)
        logger.info("Davranış: %s", mesaj)
        sinyal = davranis_sinyal_tablosu(d)
        model, katsayi = davranis_modeli(d)
        birlesik, kart_tablo, birlesik_kod, boot = birlesik_model(d, pay2, pay3)
        dav_sayfalar = {"Birlesik_Model": birlesik, "Birlesik_Bootstrap": boot, "Birlesik_Kart": kart_tablo,
                        "Davranis_Degiskenler": davranis_degisken_tablosu(d), "Davranis_Sinyaller": sinyal,
                        "Davranis_Model": model, "Davranis_Katsayilar": katsayi}
        kacan = kacan.merge(d.set_index("Şirket")[list(DAVRANIS) + _ifrs_kolonlari(d)],
                            left_on="Şirket", right_index=True, how="left")
        ozet += [("", ""), ("Davranış verisi", f"{DAVRANIS_TABLO}: {mesaj}")]
        ozet += [(f"Gini 5 kat test - {r['model']} / aynı alarm sayısında ({r['alarm (finansal Stage 2 kadar)']}) TP / recall / precision",
                  f"{r['gini_5kat_test']} / {r['TP']} / %{100 * r['recall']:.0f} / %{100 * np.nan_to_num(r['precision']):.1f}")
                 for _, r in model.iterrows()]
        ozet += [("", "")] + [(f"BİRLEŞİK - {r['secenek']}: Gini 5 kat test / Stage 2 hacminde ({r['Stage2_alarm']}) TP, recall, "
                               f"precision / Stage 3 hacminde ({r['Stage3_alarm']}) TP, recall, precision",
                               f"{r['gini_5kat_test']} / {r['Stage2_TP']}, %{100 * r['Stage2_recall']:.0f}, "
                               f"%{100 * r['Stage2_precision']:.1f} / {r['Stage3_TP']}, %{100 * r['Stage3_recall']:.0f}, "
                               f"%{100 * r['Stage3_precision']:.1f}") for _, r in birlesik.iterrows()]

    with pd.ExcelWriter(EXCEL_PATH) as w:
        pd.DataFrame(ozet, columns=["Ölçü", "Değer"]).to_excel(w, sheet_name="Ozet", index=False)
        agirlik.to_excel(w, sheet_name="Agirlik_Onerisi", index=False)
        alt_skor_tablosu(skorlu, o).to_excel(w, sheet_name="Alt_Skorlar", index=False)
        bant_tablosu(skorlu).to_excel(w, sheet_name="Bantlar", index=False)
        yas.to_excel(w, sheet_name="Bilanco_Yasi", index=False)
        kap.to_excel(w, sheet_name="Veri_Kapsami", index=False)
        dilim_tablosu(skorlu, "Finansal_Skor").to_excel(w, sheet_name="Dilimler_Bugun", index=False)
        dilim_tablosu(skorlu, "Onerilen_Skor").to_excel(w, sheet_name="Dilimler_Oneri", index=False)
        esikler = list(range(20, 95, 5))
        pd.concat([esik_tablosu(skorlu, "Finansal_Skor", esikler).assign(skor="bugünkü"),
                   esik_tablosu(skorlu, "Onerilen_Skor", esikler).assign(skor="önerilen")]).to_excel(
            w, sheet_name="Esik_Tablosu", index=False)
        sektor_tablosu(skorlu, skorlu["Model_Olasiligi"]).to_excel(w, sheet_name="Sektor", index=False)
        kacan.to_excel(w, sheet_name="Kacirilan_WL", index=False)
        pd.DataFrame({"kod": oneri_kodu(o, esik2, esik3) + (birlesik_kod if dav_sayfalar else [])}).to_excel(
            w, sheet_name="Oneri_Kod", index=False)
        for ad, tablo in dav_sayfalar.items():
            tablo.to_excel(w, sheet_name=ad, index=False)

    for ad, deger in ozet:
        if ad:
            print(f"  {ad}: {deger}")
    if dav_sayfalar:
        print("\nBirleşik skor seçenekleri (5 kat test; aynı alarm hacmi):\n" + dav_sayfalar["Birlesik_Model"].round(3).to_string(index=False))
        print(f"\nEşleştirilmiş bootstrap ({BOOTSTRAP_N} tekrar; %95 güven aralığı):\n"
              + dav_sayfalar["Birlesik_Bootstrap"].to_string(index=False))
        print("\nDavranış sinyalleri:\n" + dav_sayfalar["Davranis_Sinyaller"][
            ["sinyal", "alarm", "TP", "FP", "recall", "precision", "LR+", "finansal_alarmsiz_WL_yakalanan"]].round(3).to_string(index=False))
    print("\nBilanço yılına göre WL oranı:\n" + yas.round(3).to_string(index=False))
    print("\nVeri kapsamına göre WL oranı (skor kapsam < %100'de alt sınır):\n" + kap.round(3).to_string(index=False))
    print(f"\nRapor: {EXCEL_PATH}")
    return EXCEL_PATH


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
    run_backtest()

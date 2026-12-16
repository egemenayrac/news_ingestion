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
Sonuç: data/backtest_finansal.xlsx. ews/financial.py DEĞİŞTİRİLMEZ; öneri Oneri_Kod sayfasındadır, onaydan sonra elle girilir.

Not: Tabloda Aralık 2025'te henüz elde olmayan bilançolar (31/12/2025 gibi) varsa oranı Ozet sayfasına yazılır. Ağırlık ve
katsayı ayarı için kullanılabilirler; ama bu durumda isabet oranları sistemin gerçek erken uyarı performansından iyimserdir.
"""

from __future__ import annotations

import logging
import sys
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


# =============================================================================
# 1. Veri
# =============================================================================
def veriyi_oku() -> pd.DataFrame:
    """Backtest tablosunu (sektörlerle) okur; ilk seferde Oracle'dan, sonra data/backtest_veri.parquet'ten."""
    if VERI_PATH.exists():
        logger.info("Backtest verisi önbellekten okundu: %s (Oracle'dan yeniden okumak için bu dosyayı silin).", VERI_PATH)
        return pd.read_parquet(VERI_PATH)
    import oracledb
    from ews.sektor import ynt_ekle, ynt_oku, sektor_ekle

    sifre = ayarlar.ORACLE_PASSWORD or ayarlar.get_oracle_password(interactive=True)
    dsn = oracledb.makedsn(ayarlar.ORACLE_HOST, ayarlar.ORACLE_PORT, service_name=ayarlar.ORACLE_SERVICE)
    with oracledb.connect(user=ayarlar.ORACLE_USER, password=sifre, dsn=dsn) as con:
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
        raise FloatingPointError("Lojistik regresyon yakınsamadı.")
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
    kat = np.random.default_rng(42).permutation(len(t)) % KAT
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
# 5. Çalıştırma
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
                 (f"{ad} önerilen eşik {on['esik']:g} (aynı alarm hacmi): alarm / recall / precision", _satir(on))]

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
        pd.DataFrame({"kod": oneri_kodu(o, esik2, esik3)}).to_excel(w, sheet_name="Oneri_Kod", index=False)

    for ad, deger in ozet:
        if ad:
            print(f"  {ad}: {deger}")
    print("\nBilanço yılına göre WL oranı:\n" + yas.round(3).to_string(index=False))
    print("\nVeri kapsamına göre WL oranı (skor kapsam < %100'de alt sınır):\n" + kap.round(3).to_string(index=False))
    print(f"\nRapor: {EXCEL_PATH}")
    return EXCEL_PATH


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
    run_backtest()

# -*- coding: utf-8 -*-
"""Portföy şirketlerine iki tanımla sektör ekler (2_sql_to_parquet.py aylık; YNT ayrıca her gün ynt_gunluk ile).

1) SEKTOR_YNT (yönetimin tanımı): <SEMA>.<SEKTOR_TABLOSU> tablosu (SELECT * FROM <SEMA>.<SEKTOR_TABLOSU>);
   cust_no = cust_id (counterparty_id). Okunamazsa grant uyarısı verilir, portföy yalnızca LU sektörüyle devam eder.
   Bir müşteri için birden çok satır varsa en güncel satır (PART_ID ya da tarih kolonu), o da yoksa en sık değer alınır.

2) SEKTOR (faaliyet alanı): portfoy_tablosu'de iki sektör kodu var: sektor_kodu (edw.bus) ve sektor_kodu_2 (edw.dim_customer). Sektör adı
<SEMA>.<LU_SEKTOR> tablosunun SEKTOR_ADI kolonunda (38 değer). Lookup'ın anahtar kolonunun adı burada sabit
yazılmadı: lookup tablosunun her kolonu iki kodla karşılaştırılır, portföy kodlarının en çoğunu tutan eşleşme seçilir
ve konsola yazılır. Yanlış eşleşme seçilirse ayarlar.SEKTOR_ESLEME = ("sektor_kodu", "<LOOKUP_KOLONU>") ile sabitlenir.
Lookup tablosu müşteri verisi içermez (kod -> sektör adı listesi).
"""
from __future__ import annotations

from collections import Counter
from typing import Iterable, List, Optional, Sequence, Tuple

import pandas as pd

SEKTOR_KOLONU = "SEKTOR"
KOD_KOLONLARI = ("sektor_kodu", "sektor_kodu_2")
AD_KOLONU = "SEKTOR_ADI"
MIN_ORAN = 0.5               # portföy kodlarının en az yarısı lookup'ta bulunmalı; yoksa sektör eklenmez


def _kod(x) -> Optional[str]:
    """Kodları karşılaştırılabilir yapar: '012' / 12 / 12.0 / ' 12 ' -> '12'; boş -> None."""
    if x is None or (isinstance(x, float) and pd.isna(x)):
        return None
    s = str(x).strip()
    if not s or s.lower() in ("nan", "none"):
        return None
    try:
        f = float(s)
        if f.is_integer():
            return str(int(f))
    except ValueError:
        pass
    return s.upper()


def _kolon(df: pd.DataFrame, ad: str) -> Optional[str]:
    return next((c for c in df.columns if str(c).lower() == ad.lower()), None)


def sektor_ekle(df: pd.DataFrame, lookup: pd.DataFrame,
                esleme: Optional[Sequence[str]] = None) -> Tuple[pd.DataFrame, str]:
    """df'ye SEKTOR kolonunu ekler; (df, konsola yazılacak açıklama) döndürür. Eşleşme bulunamazsa df değişmez."""
    if lookup is None or lookup.empty:
        return df, "sektör tablosu boş; sektör eklenmedi"
    ad_kol = _kolon(lookup, AD_KOLONU)
    if ad_kol is None:
        return df, f"sektör tablosunda {AD_KOLONU} kolonu yok; sektör eklenmedi"
    if esleme:
        adaylar = [(_kolon(df, esleme[0]), _kolon(lookup, esleme[1]))]
        if None in adaylar[0]:
            return df, f"ayarlar.SEKTOR_ESLEME {tuple(esleme)} kolonları bulunamadı; sektör eklenmedi"
    else:
        df_kods = [c for c in (_kolon(df, k) for k in KOD_KOLONLARI) if c]
        adaylar = [(d, l) for d in df_kods for l in lookup.columns if l != ad_kol]
    en_iyi = None
    for d, l in adaylar:
        kodlar = df[d].map(_kod).dropna()
        if kodlar.empty:
            continue
        sozluk = {}
        for k, ad in zip(lookup[l].map(_kod), lookup[ad_kol]):
            if k is not None and pd.notna(ad) and k not in sozluk:
                sozluk[k] = str(ad).strip()
        tutan = int(kodlar.isin(sozluk.keys()).sum())
        # Eşitlikte adında SEKTOR / KOD geçen lookup kolonu yeğlenir (rastgele bir sıra-no kolonu seçilmesin)
        ipucu = int(any(x in str(l).upper() for x in ("SEKTOR", "CODE", "_CD", "KOD")))
        aday = (tutan / len(kodlar), ipucu, tutan, d, l, sozluk)
        if en_iyi is None or aday[:3] > en_iyi[:3]:
            en_iyi = aday
    if en_iyi is None or (not esleme and en_iyi[0] < MIN_ORAN):
        oran = f"en iyi %{100 * en_iyi[0]:.0f}" if en_iyi else "kod yok"
        return df, f"sektör kodları LU tablosuyla eşleşmedi ({oran}); sektör eklenmedi"
    oran, _, tutan, d, l, sozluk = en_iyi
    df = df.copy()
    df[SEKTOR_KOLONU] = df[d].map(_kod).map(sozluk)
    return df, (f"sektör: portfoy_tablosu.{d} = {l} ({tutan}/{int(df[d].map(_kod).notna().sum())} şirket eşleşti, "
                f"{df[SEKTOR_KOLONU].nunique()} farklı sektör)")


# =============================================================================
# YNT sektörü (<SEMA>.<SEKTOR_TABLOSU>, cust_no = cust_id)
# =============================================================================
YNT_KOLONU = "SEKTOR_YNT"
YNT_TABLOSU = "<SEMA>.<SEKTOR_TABLOSU>"
YNT_MUSTERI, YNT_SEKTOR = "CUST_NO", "SECTOR"
MUSTERI_KOLONU = "counterparty_id"


def ynt_oku(connection, cust_ids: Iterable, tablo: Optional[str] = None, sema: Optional[str] = None) -> Tuple[pd.DataFrame, str]:
    """Portföy müşterilerinin YNT satırlarını okur: (satırlar, okunan tablo adı).

    Yalnızca portföydeki cust_id'ler sorulur (1000'erli parçalar; Oracle IN sınırı). sema parametresi kullanılmaz,
    eski çağrılar bozulmasın diye duruyor.
    """
    ad = tablo or YNT_TABLOSU
    ids = sorted({k for k in (_kod(i) for i in cust_ids) if k})
    try:
        parcalar = [pd.read_sql(f"SELECT * FROM {ad} WHERE {YNT_MUSTERI} IN ("
                                + ", ".join("'" + k + "'" for k in ids[i:i + 1000]) + ")", con=connection)
                    for i in range(0, len(ids), 1000)]
    except Exception as exc:
        raise RuntimeError(f"{ad} okunamadı, grant yok olabilir ({str(exc).splitlines()[0]})") from exc
    return (pd.concat(parcalar, ignore_index=True) if parcalar else pd.DataFrame()), ad


def ynt_ekle(df: pd.DataFrame, ynt: pd.DataFrame, tablo: str = YNT_TABLOSU) -> Tuple[pd.DataFrame, str]:
    """df'ye SEKTOR_YNT kolonunu ekler; (df, konsola yazılacak açıklama). Eşleşme yoksa df değişmez."""
    ynt = pd.DataFrame() if ynt is None else ynt
    mus_kol, ynt_mus, ynt_sek = _kolon(df, MUSTERI_KOLONU), _kolon(ynt, YNT_MUSTERI), _kolon(ynt, YNT_SEKTOR)
    if mus_kol is None:
        return df, f"portföyde {MUSTERI_KOLONU} kolonu yok; YNT sektörü eklenmedi"
    if ynt.empty or ynt_mus is None or ynt_sek is None:
        eksik = ("portföy müşterilerinden hiçbiri tabloda yok" if ynt.empty
                 else f"{YNT_MUSTERI}/{YNT_SEKTOR} kolonu yok (kolonlar: {list(ynt.columns)})")
        return df, f"{tablo}: {eksik}; YNT sektörü eklenmedi"
    k = ynt.assign(_m=ynt[ynt_mus].map(_kod),
                    _s=ynt[ynt_sek].map(lambda x: str(x).strip() if pd.notna(x) and str(x).strip() else None))
    k = k[k["_m"].notna() & k["_s"].notna()]
    # Dönemli tablo (PART_ID) ya da tarih kolonu varsa her müşterinin en güncel satırı alınır
    tarih = _kolon(k, "PART_ID") or next((c for c in k.columns if pd.api.types.is_datetime64_any_dtype(k[c])), None)
    coklu = int((k.groupby("_m")["_s"].nunique() > 1).sum())
    if tarih is not None:
        sozluk = k.sort_values(tarih).groupby("_m")["_s"].last().to_dict()
        secim = f"en güncel {tarih}"
    else:
        sozluk = {m: Counter(g).most_common(1)[0][0] for m, g in k.groupby("_m")["_s"]}
        secim = "en sık değer"
    df = df.copy()
    df[YNT_KOLONU] = df[mus_kol].map(_kod).map(sozluk)
    n_kod = int(df[mus_kol].map(_kod).notna().sum())
    mesaj = (f"YNT sektörü: {tablo} kolon {ynt_sek} ({int(df[YNT_KOLONU].notna().sum())}/{n_kod} şirket eşleşti, "
             f"{df[YNT_KOLONU].nunique()} farklı sektör)")
    if coklu:
        mesaj += f"; {coklu} müşteride farklı sektörlü birden çok satır var ({secim} alındı)"
    return df, mesaj


def karsilastir(df: pd.DataFrame, en_cok: int = 8) -> List[str]:
    """İki sektör tanımını karşılaştıran konsol satırları (ikisi de varsa)."""
    a, b = _kolon(df, YNT_KOLONU), _kolon(df, SEKTOR_KOLONU)
    if a is None or b is None:
        return []
    ikisi = df[df[a].notna() & df[b].notna()]
    if ikisi.empty:
        return ["sektör karşılaştırması: iki tanımın ortak şirketi yok"]
    # YNT sektörü başına baskın LU sektörünün payı: tanımlar ne kadar örtüşüyor
    baskin = ikisi.groupby(a)[b].agg(lambda s: s.value_counts().iloc[0]).sum()
    satirlar = [f"sektör karşılaştırması: {len(ikisi)} şirkette iki tanım da var; YNT {df[a].nunique()} sektör, "
                f"LU_SEKTOR {df[b].nunique()} sektör; YNT sektörlerinin şirketlerinin %{100 * baskin / len(ikisi):.0f}'i "
                f"tek bir LU sektöründe toplanıyor"]
    for sek, g in sorted(ikisi.groupby(a), key=lambda x: -len(x[1]))[:en_cok]:
        dag = ", ".join(f"{ad} ({n})" for ad, n in g[b].value_counts().head(3).items())
        satirlar.append(f"  YNT {sek} ({len(g)} şirket) -> LU: {dag}")
    return satirlar


# =============================================================================
# Günlük akış: YNT sektörü her gün Oracle'dan (structured_data.parquet aylık güncelleniyor)
# =============================================================================
def ynt_gunluk(tablo: pd.DataFrame, kol: str = "Şirket", hedef: str = "Sektor_YNT") -> pd.DataFrame:
    """tablo[hedef] kolonunu <SEMA>.<SEKTOR_TABLOSU>'dan günceller (3_llm_dogrulama -> portfoy.load_financials).

    Oracle günde bir kez okunur; satırlar data/sektor_ynt.parquet'e yazılır, aynı gün tekrar çalıştırınca oradan alınır
    (şifre tekrar sorulmaz). Oracle'a bağlanılamazsa (şifre girilmedi, grant yok, ağ) önceki günün dosyası, o da yoksa
    structured_data.parquet'teki (aylık) sektör kullanılır ve uyarı yazılır.
    """
    import logging
    from datetime import date, datetime

    import ayarlar

    log = logging.getLogger("ews_llm")
    if tablo is None or tablo.empty or kol not in tablo:
        return tablo
    on_bellek = ayarlar.DATA_DIR / "sektor_ynt.parquet"
    ad = getattr(ayarlar, "SEKTOR_YNT_TABLOSU", None) or YNT_TABLOSU
    eski_tarih = date.fromtimestamp(on_bellek.stat().st_mtime) if on_bellek.exists() else None
    ynt, kaynak = None, ""
    if eski_tarih == date.today():
        ynt, kaynak = pd.read_parquet(on_bellek), f"{ad} (bugün okunmuş, {on_bellek.name})"
    else:
        sifre = ayarlar.get_oracle_password(interactive=True)
        if sifre:
            try:
                import oracledb
                dsn = oracledb.makedsn(ayarlar.ORACLE_HOST, ayarlar.ORACLE_PORT, service_name=ayarlar.ORACLE_SERVICE)
                with oracledb.connect(user=ayarlar.ORACLE_USER, password=sifre, dsn=dsn) as con:
                    ynt, _ = ynt_oku(con, tablo[kol], ad)
                kaynak = f"{ad} (Oracle, {datetime.now():%d.%m.%Y %H:%M})"
            except Exception as exc:
                log.warning("YNT sektörü Oracle'dan okunamadı (%s).", str(exc).splitlines()[0])
            if ynt is not None:
                try:
                    ynt.to_parquet(on_bellek, index=False)
                except Exception as exc:
                    log.warning("%s yazılamadı (%s); bugün tekrar çalıştırınca Oracle yeniden okunur.", on_bellek.name, exc)
        else:
            log.warning("Oracle şifresi girilmedi; YNT sektörü Oracle'dan okunmadı.")
        if ynt is None and eski_tarih:
            ynt, kaynak = pd.read_parquet(on_bellek), f"{ad} ({eski_tarih:%d.%m.%Y} tarihli {on_bellek.name})"
    if ynt is None:
        log.warning("YNT sektörü: structured_data.parquet'teki (aylık) değer kullanılıyor.")
        return tablo
    gecici, mesaj = ynt_ekle(pd.DataFrame({MUSTERI_KOLONU: tablo[kol].to_numpy()}), ynt, kaynak)
    if YNT_KOLONU not in gecici:
        log.warning("%s; structured_data.parquet'teki değer kullanılıyor.", mesaj)
        return tablo
    tablo = tablo.copy()
    yeni = pd.Series(gecici[YNT_KOLONU].to_numpy(), index=tablo.index)
    if hedef in tablo:
        degisen = int((yeni.notna() & (yeni != tablo[hedef])).sum())
        yeni = yeni.fillna(tablo[hedef])            # tabloda bulunmayan müşteride aylık değer kalır
        mesaj += f"; aylık veriye göre {degisen} şirketin sektörü farklı"
    tablo[hedef] = yeni
    log.info("%s", mesaj)
    return tablo

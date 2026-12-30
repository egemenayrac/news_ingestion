# Kurumsal Kredi Riski Erken Uyarı Sistemi (EWS) — v3

Kurumsal kredi portföyü için erken uyarı sistemi. Ekonomi basınındaki haberleri portföy şirketleriyle (ve hakim
ortaklarıyla) eşleştirir, her eşleşmeyi kurum içi bir LLM'e okutup kanıtlı olaylar (konkordato, haciz, soruşturma,
zarar…) çıkarır, olayları şirket başına bir defterde açık/kapanmış olarak izler ve bunu DWH'tan hesaplanan kural
bazlı bir finansal skorla birleştirir. Çıktı bir Excel dosyası ve tek dosyalık bir HTML paneldir.

## Başlatma
`python baslat.py` (ya da Spyder'da F5) menüyü açar:

| Seçenek | Dosya | İş |
|---|---|---|
| 1 | 1_scraper → 4_resmi_ilanlar → 3_llm_dogrulama | günlük tam akış |
| 2 | 3_llm_dogrulama.py | mevcut haber havuzuyla eşleştirme → LLM → olay defteri → finansal skor → Excel + dashboard |
| 3 | 1_scraper.py | haber havuzunu güncelle (geriye dönük doldurmada bitiş tarihi sorulur) |
| 4 | 2_sql_to_parquet.py | DWH'tan portföy, finansallar, hakim ortaklar, sektör |
| 5 | 5_backtest.py | finansal skorun geriye dönük testi ve ağırlık önerisi (WoE/IV, lojistik regresyon, çapraz doğrulama) |
| 6 | 6_sirket_inceleme.py | tek şirket detaylı analiz (EWS + ilan.gov.tr + KAP + Google News; kaynaklı not) |
| 7 | 7_panel.py | dashboard'u yerel sunucudan açar |
| 8 | 8_haber_backtest.py | haber sinyalinin geriye dönük testi: canlı zincir sabit bir tarihte, bütün backtest şirketleri için |

`llm_hiz_testi.py` menüde yoktur; kurum içi LLM modellerinin hızını ve isabetini karşılaştırmak için ayrıca çalıştırılır.

Modüller `ews/` altında: `eslestirme` (alias ile haber–şirket eşleştirme), `llm` (istemci + önbellek), `olay`
(olay sözlüğü, LLM soruları, alıntı kontrolü), `defter` (olay defteri ve haber skoru), `financial` (finansal skor),
`portfoy` (birleşik görünüm), `sektor`, `tablolar`, `dashboard`, `inceleme`, `kap_kaynak`, `text`.

## Bu depo hakkında
Paylaşılabilir kopyadır. Kurum altyapısına ait adlar yer tutucudur (`<ORACLE_HOST>`, `<KULLANICI>`, `<SEMA>`,
`<PROXY_HOST>`, `<BACKTEST_TABLOSU>`, `<SEKTOR_TABLOSU>` …); iç tablo ve kolon adları genelleştirilmiştir; müşteri
listesi, veri, önbellek ve çıktı dosyaları yoktur; `ALIAS_RULES` örnek satırlardır. Şifre ve API anahtarı kodda
tutulmaz: çalışırken sorulur ya da `EWS_ORACLE_PASS`, `EWS_LLM_KEY`, `EWS_PROXY_USER`, `EWS_PROXY_PASS` ortam
değişkenlerinden okunur.

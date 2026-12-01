import copy
from datetime import datetime


def otomatik_cins_guncelle(mevcut_cins, yas_gun):
    if mevcut_cins == "Dişi Buzağı" and yas_gun >= 180:
        return "Düve"
    if mevcut_cins == "Erkek Buzağı" and yas_gun >= 180:
        return "Dana"
    return mevcut_cins


def durum_hesapla(cins, yas_gun):
    if "Buzağı" in (cins or ""):
        return "Buzağı"
    if cins == "Dana":
        return "Dana"
    if cins == "Düve":
        return "Düve"
    if cins == "Sağmal İnek":
        return "Sağmal İnek"
    if cins == "Kuru İnek":
        return "Kuru İnek"
    return "Bilinmiyor"


def uyari_esigi(kalan_gun):
    if kalan_gun <= 0:
        return "gecikti"
    if kalan_gun <= 7:
        return "7gun"
    if kalan_gun <= 30:
        return "30gun"
    if kalan_gun <= 60:
        return "60gun"
    return None


def tarih_oku(deger):
    try:
        return datetime.strptime(str(deger or ""), "%d/%m/%Y").date()
    except (ValueError, TypeError):
        return None


def son_dogum_kaydi(veri, sadece_acik=False):
    kayitlar = [(tarih_oku(d.get("tarih")), index, d)
                for index, d in enumerate(veri.get("dogumlar") or [])
                if isinstance(d, dict) and tarih_oku(d.get("tarih"))
                and (not sadece_acik or not str(d.get("laktasyon_bitis_tarihi") or "").strip())]
    return max(kayitlar, key=lambda item: item[:2])[2] if kayitlar else None


def normalize_yasam_dongusu(veri, bugun=None):
    bugun = bugun or datetime.now().date()
    sonuc = dict(veri)
    aktif = not any(sonuc.get(k) for k in ("satildi", "olu", "kesildi", "arsivli"))
    if not aktif:
        sonuc.update(gebe_mi=False, gebelik_tarihi=None, aktif_tohumlama_id=None)
    dogum = tarih_oku(sonuc.get("dogum_tarihi"))
    if dogum:
        yas = max((bugun - dogum).days, 0)
        sonuc.update(yas_gun=yas, yas_yil=yas // 365, yas_ay=(yas % 365) // 30)
        if aktif and not sonuc.get("gebe_mi"):
            eski = sonuc.get("cins")
            yeni = otomatik_cins_guncelle(eski, yas)
            sonuc["cins"] = yeni
            if yeni != eski and sonuc.get("durum") in (None, "", "Buzağı", eski):
                sonuc["durum"] = yeni
                sonuc["durum_notu"] = yeni
    cikislar = [tarih_oku(sonuc.get(k)) for k in
                ("satis_tarihi", "olum_tarihi", "kesim_tarihi", "arsiv_tarihi")]
    for k in ("satis_bilgisi", "kesim_bilgisi"):
        cikislar.append(tarih_oku((sonuc.get(k) or {}).get("tarih")))
    cikislar = [t for t in cikislar if t and t <= bugun]
    if not aktif and cikislar:
        bitis = min(cikislar)
        dogumlar = []
        for dogum in sonuc.get("dogumlar") or []:
            kayit = dict(dogum)
            baslangic = tarih_oku(kayit.get("tarih"))
            if baslangic and baslangic <= bitis and not str(kayit.get("laktasyon_bitis_tarihi") or "").strip():
                kayit["laktasyon_bitis_tarihi"] = bitis.strftime("%d/%m/%Y")
            dogumlar.append(kayit)
        sonuc["dogumlar"] = dogumlar
    return sonuc


def laktasyon_ozeti(veri, bugun=None):
    bugun = bugun or datetime.now().date()
    veri = normalize_yasam_dongusu(veri, bugun)
    son = son_dogum_kaydi(veri)
    aktif = not any(veri.get(k) for k in ("satildi", "olu", "kesildi", "arsivli"))
    sagmal = veri.get("cins") == "Sağmal İnek" or veri.get("durum") == "Sağmal İnek"
    toplam, aktif_sagim, son_sagim = 0, "-", "-"
    for kayit in veri.get("dogumlar") or []:
        baslangic = tarih_oku(kayit.get("tarih"))
        if not baslangic:
            continue
        bitis_metni = str(kayit.get("laktasyon_bitis_tarihi") or "").strip()
        bitis = tarih_oku(bitis_metni)
        if not bitis_metni and kayit is son and aktif and sagmal:
            bitis = bugun
            aktif_sagim = f"{max((bitis - baslangic).days, 0)} gün"
        if bitis:
            gun = max((min(bitis, bugun) - baslangic).days, 0)
            toplam += gun
            if kayit is son:
                son_sagim = f"{gun} gün"
    return {"laktasyon_sayisi": len(veri.get("dogumlar") or []),
            "toplam_sagim": toplam, "aktif_sagim": aktif_sagim,
            "aktif_sagim_gun": int(aktif_sagim.split()[0]) if aktif_sagim != "-" else None,
            "son_dogum": son.get("tarih") if son else "-", "son_sagim": son_sagim}


def laktasyon_kayitlarini_birlestir(mevcut, istenen):
    if not mevcut:
        return copy.deepcopy(istenen)
    if len(istenen) < len(mevcut):
        raise ValueError("Laktasyon sayisi mevcut dogum kayitlarindan az olamaz. Gecmisi ilgili kayittan duzenleyin.")
    kayitlar = copy.deepcopy(mevcut)
    son = son_dogum_kaydi({"dogumlar": kayitlar}) or kayitlar[-1]
    son["tarih"] = istenen[-1]["tarih"]
    for _ in range(len(istenen) - len(mevcut)):
        kayitlar.insert(0, {"tarih": "Bilinmiyor", "yavrular": [],
                           "laktasyon_bitis_tarihi": "Bilinmiyor",
                           "not": "Gecmis kayit, sure bilinmiyor"})
    return kayitlar


def sut_isletmesi_ozeti(hayvanlar, ilk, sonraki, bugun):
    satirlar = []
    toplam = {"tohumlama": 0, "pozitif": 0, "negatif": 0, "bekleyen": 0}
    sureler = {"sgs": [], "bos_gun": [], "servis_gunu": []}
    for h in hayvanlar:
        if h.get("cinsiyet") == "Erkek" or h.get("cins") in {"Dana", "Erkek Buzağı"}:
            continue
        aylik = []
        for kayit in h.get("tohumlamalar") or []:
            gun = tarih_oku(kayit.get("tarih"))
            if gun is not None and ilk <= gun < sonraki and gun <= bugun:
                aylik.append(kayit.get("gebe_mi"))
        aktif = not any(h.get(k) for k in ("arsivli", "satildi", "olu", "kesildi"))
        dogum = son_dogum_kaydi(h)
        son_dogum = tarih_oku((dogum or {}).get("tarih"))
        if son_dogum and son_dogum > bugun:
            son_dogum = None
        yetiskin = h.get("cins") in {"Düve", "Kuru İnek", "Sağmal İnek"} or son_dogum is not None
        if not aylik and not (aktif and yetiskin):
            continue
        pozitif = sum(k is True for k in aylik)
        negatif = sum(k is False for k in aylik)
        adetler = {"tohumlama": len(aylik), "pozitif": pozitif, "negatif": negatif,
                   "bekleyen": len(aylik) - pozitif - negatif}
        for alan, sayi in adetler.items():
            toplam[alan] += sayi
        sgs = laktasyon_ozeti(h, bugun)["aktif_sagim_gun"] if aktif and son_dogum else None
        bos_gun, servis = None, None
        if aktif and son_dogum:
            if not h.get("gebe_mi"):
                bos_gun = (bugun - son_dogum).days
            else:
                gebelik = tarih_oku(h.get("gebelik_tarihi"))
                if gebelik is not None and son_dogum <= gebelik <= bugun:
                    servis = (gebelik - son_dogum).days
        for alan, deger in (("sgs", sgs), ("bos_gun", bos_gun), ("servis_gunu", servis)):
            if deger is not None:
                sureler[alan].append(deger)
        satirlar.append({
            "id": h.get("id"),
            "kupe": h.get("ciftlik_kupe_no") or h.get("resmi_kupe_no") or h.get("kupe_no") or h.get("id"),
            "durum": "Pasif" if not aktif else ("Gebe" if h.get("gebe_mi") else h.get("cins") or "-"),
            "son_dogum": son_dogum.isoformat() if son_dogum is not None else None,
            "sgs": sgs, "bos_gun": bos_gun, "servis_gunu": servis, **adetler,
        })
    sonuclanan = toplam["pozitif"] + toplam["negatif"]
    return {
        **toplam,
        "basari_yuzde": toplam["pozitif"] * 100 / sonuclanan if sonuclanan else None,
        "sureler": {
            alan: {"ortalama": sum(degerler) / len(degerler) if degerler else None, "hayvan_sayisi": len(degerler)}
            for alan, degerler in sureler.items()
        },
        "hayvanlar": sorted(satirlar, key=lambda kayit: (str(kayit["kupe"]), str(kayit["id"]))),
    }

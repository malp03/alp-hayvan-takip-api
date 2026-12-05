import copy
import os
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
TEMP = tempfile.TemporaryDirectory(prefix="alp_workflow_regressions_")
for key in list(os.environ):
    if key.startswith("SUPABASE_") or key in {"DATABASE_URL", "ALP_API_URL", "ALP_PHOTO_BUCKET"}:
        os.environ.pop(key, None)
os.environ.update({
    "APPDATA": TEMP.name,
    "DATABASE_URL": "sqlite:///" + str(Path(TEMP.name) / "regression.db").replace("\\", "/"),
    "ALP_AUTH_SECRET": "regression-only-secret-more-than-32-characters",
    "ALP_BOOTSTRAP_ADMIN_USERNAME": "regression-admin",
    "ALP_BOOTSTRAP_ADMIN_PASSWORD": "RegressionOnly1234",
    "ALP_SMOKE_TEST": "1",
})
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]

import api
import models
import schemas
from database import SessionLocal, engine
from fastapi import HTTPException
from alp_ziraat_hayvan_takip import ApiHatasi
from alp_ziraat_is_kurallari import laktasyon_ozeti, normalize_yasam_dongusu, laktasyon_kayitlarini_birlestir
from smoke_sync_integrity import app_fixture


def check_api_and_desktop():
    with SessionLocal() as db:
        user = db.query(models.Kullanici).filter_by(kullanici_adi="regression-admin").one()
        farm = models.Ciftlik(id="regression-farm", ad="ISOLATED TEST FARM", aktif=True)
        db.add(farm)
        db.commit()

        def create(ref, tag, **data):
            return api.create_hayvan(schemas.HayvanCreate(
                id=ref, ciftlik_id=farm.id, ciftlik_kupe_no=tag, **data), db=db, kullanici=user)

        mother = create("mother", "MOTHER", cins="Düve", dogum_tarihi="01/01/2023")
        create("duplicate", "DUP", cins="Dana")
        app = app_fixture()
        app.root = None
        app.api_kullanici = {"id": user.id, "rol": "admin"}
        app._api_son_idler = {"mother", "duplicate"}
        app._api_base_versions = {"mother": mother["son_guncelleme"]}
        app.hayvanlar = {"mother": copy.deepcopy(mother)}
        app.geri_al_yigini = []
        app.mesaj_kutusu_goster = lambda *args, **kwargs: None
        calls = []
        lost_response = False

        def request(method, path, payload=None, **kwargs):
            nonlocal lost_response
            calls.append((method, path))
            parts = urlsplit(path)
            expected = parse_qs(parts.query).get("beklenen_son_guncelleme", [None])[0]
            try:
                if method == "POST" and parts.path.endswith("/dogum-senkron"):
                    ref = unquote(parts.path.split("/")[-2])
                    result = api.dogum_senkron(ref, schemas.DogumSenkronRequest(**payload),
                        expected, db=db, kullanici=user)
                    if lost_response:
                        lost_response = False
                        raise ApiHatasi("response lost after server commit")
                    return result
                if method == "PATCH":
                    return api.update_hayvan(unquote(parts.path.rsplit("/", 1)[1]),
                        schemas.HayvanUpdate(**payload), expected, db=db, kullanici=user)
                raise AssertionError((method, path))
            except HTTPException as error:
                db.rollback()
                raise ApiHatasi(str(error.detail), status=error.status_code) from error

        app.api_istek = request
        # A bad second calf must not persist the mother or even the valid first calf.
        result = app.dogum_islemi_kaydet("mother", "01/06/2026", [
            {"cins": "Dişi Buzağı", "ciftlik_kupe_no": "VALID"},
            {"cins": "Erkek Buzağı", "ciftlik_kupe_no": "DUP"},
        ])
        assert result is None
        assert api.get_hayvan("mother", db=db, kullanici=user)["dogumlar"] == []
        assert db.query(models.Hayvan).count() == 2
        assert set(app.hayvanlar) == {"mother"}
        assert not app.bekleyen_senkron_var()
        assert len(calls) == 1 and calls[0][1].split("?")[0].endswith("/dogum-senkron")

        app.api_cevrimdisi = True
        app.bekleyen_senkron_kaydet = lambda: False
        assert app.dogum_islemi_kaydet("mother", "01/06/2026", [
            {"cins": "Dişi Buzağı", "ciftlik_kupe_no": "NOT-SAVED"}]) is None
        assert set(app.hayvanlar) == {"mother"} and not app.bekleyen_senkron_var()
        assert not app.hayvanlar["mother"]["dogumlar"]
        app.bekleyen_senkron_kaydet = lambda: True

        # Offline birth and a later edit must survive a rejected atomic group intact.
        app.api_cevrimdisi = True
        calves = app.dogum_islemi_kaydet("mother", "01/06/2026", [
            {"cins": "Dişi Buzağı", "ciftlik_kupe_no": "CALF1"},
            {"cins": "Erkek Buzağı", "ciftlik_kupe_no": "CALF2"},
        ])
        calf_ids = {c["id"] for c in calves}
        assert all(app.bekleyen_atomik_dogumda_mi(i) for i in {"mother", *calf_ids})
        app.hayvanlar["mother"]["ad"] = "later offline edit"
        app.bekleyen_senkron_upsert("mother", app.hayvanlar["mother"])
        assert "_sync_births" in app.bekleyen_senkron["upserts"]["mother"]
        snapshot = copy.deepcopy(app.bekleyen_senkron)
        # Simulate restart by recreating the in-memory queue and animals.
        app.bekleyen_senkron = copy.deepcopy(snapshot)
        app.hayvanlar = app.bekleyen_senkronu_hayvanlara_yansit({})
        assert "_sync_births" not in app.hayvanlar["mother"]
        app.api_cevrimdisi = False
        real_send = app.api_istek

        def conflict(*args, **kwargs):
            raise ApiHatasi("API 409: stale_update", status=409)

        app.api_istek = conflict
        assert app.bekleyen_senkron_gonder(sessiz=True)
        assert not app.bekleyen_senkron_var()
        review = next(iter(app.bekleyen_senkron["inceleme"].values()))
        assert review["tur"] == "dogum" and review["kayitlar"] == snapshot["upserts"]
        assert not ({"mother", *calf_ids} & app.hayvanlar.keys())
        assert db.query(models.Hayvan).count() == 2
        # Restore the test fixture to exercise a separate lost-response scenario.
        app.bekleyen_senkron = copy.deepcopy(snapshot)
        app.hayvanlar = app.bekleyen_senkronu_hayvanlara_yansit({})
        app._api_son_idler = {"mother", "duplicate"}
        app._api_base_versions = {"mother": mother["son_guncelleme"]}
        app.api_istek = real_send
        # A response lost after commit must retry safely without duplicate births/calves.
        lost_response = True
        assert not app.bekleyen_senkron_gonder(sessiz=True)
        assert db.query(models.Hayvan).count() == 4
        assert app.bekleyen_senkron_var()
        app.api_cevrimdisi = False
        assert app.bekleyen_senkron_gonder(sessiz=True)
        assert not app.bekleyen_senkron_var()
        persisted = api.get_hayvan("mother", db=db, kullanici=user)
        assert persisted["ad"] == "later offline edit"
        assert len(persisted["dogumlar"]) == 1
        assert {c["id"] for c in persisted["dogumlar"][0]["yavrular"]} == calf_ids
        assert db.query(models.Hayvan).count() == 4
        for ref in calf_ids:
            assert api.get_hayvan(ref, db=db, kullanici=user)["dogum_tarihi"] == "01/06/2026"

        # Stale undo is atomic: neither the restore nor a child deletion may commit.
        current = api.get_hayvan("mother", db=db, kullanici=user)
        updated = api.update_hayvan("mother", schemas.HayvanUpdate(ek_notlar="peer new data"),
            current["son_guncelleme"], db=db, kullanici=user)
        child = api.get_hayvan(next(iter(calf_ids)), db=db, kullanici=user)
        undo = schemas.GeriAlRequest(
            guncellemeler=[{"id": "mother", "beklenen_son_guncelleme": current["son_guncelleme"],
                             "veri": {"ad": "old name"}}],
            silmeler=[{"id": child["id"], "beklenen_son_guncelleme": child["son_guncelleme"]}])
        try:
            api.geri_al(undo, db=db, kullanici=user)
        except HTTPException as error:
            assert error.status_code == 409
            db.rollback()
        else:
            raise AssertionError("A stale undo was accepted")
        assert api.get_hayvan("mother", db=db, kullanici=user)["ek_notlar"] == updated["ek_notlar"]
        assert db.query(models.Hayvan).count() == 4

        # The API and desktop derive the same age transition without waiting for a desktop save.
        mature = create("mature", "MATURE", cins="Dişi Buzağı", dogum_tarihi="01/01/2023")
        assert mature["cins"] == "Düve"
        app.hayvanlar = {"mature": copy.deepcopy(mature)}
        app.tum_hayvanlari_guncelle()
        assert app.hayvanlar["mature"]["cins"] == api.get_hayvan("mature", db=db, kullanici=user)["cins"]

        # A linked birth date cannot be undone while leaving child dates inconsistent.
        current = api.get_hayvan("mother", db=db, kullanici=user)
        changed = copy.deepcopy(current["dogumlar"])
        changed[0]["tarih"] = "02/06/2026"
        try:
            api.geri_al(schemas.GeriAlRequest(guncellemeler=[{
                "id": "mother", "beklenen_son_guncelleme": current["son_guncelleme"],
                "veri": {"dogumlar": changed}}]), db=db, kullanici=user)
        except HTTPException as error:
            assert error.status_code == 409
            db.rollback()
        else:
            raise AssertionError("Undo changed a birth date without child versions")

        # Keep the next atomic group if another birth is entered during upload.
        app.hayvanlar = {"mother": copy.deepcopy(current)}
        app._api_son_idler = {"mother", *calf_ids}
        app._api_base_versions["mother"] = current["son_guncelleme"]
        app.api_cevrimdisi = True
        app.dogum_islemi_kaydet("mother", "01/07/2026", [
            {"cins": "Dişi Buzağı", "ciftlik_kupe_no": "CALF3"}])
        add_during_send = True

        def concurrent_request(*args, **kwargs):
            nonlocal add_during_send
            response = request(*args, **kwargs)
            if add_during_send:
                add_during_send = False
                app.api_cevrimdisi = True
                app.dogum_islemi_kaydet("mother", "01/08/2026", [
                    {"cins": "Erkek Buzağı", "ciftlik_kupe_no": "CALF4"}])
                app.api_cevrimdisi = False
            return response

        app.api_istek = concurrent_request
        app.api_cevrimdisi = False
        assert app.bekleyen_senkron_gonder(sessiz=True)
        assert app.bekleyen_senkron_var()
        meta = app.bekleyen_senkron["upserts"]["mother"]["_sync_births"]
        assert len(meta["dogum_idler"]) == 1 and len(meta["yavru_idler"]) == 1
        assert len(app.hayvanlar["mother"]["dogumlar"]) == 3
        app.api_istek = request
        assert app.bekleyen_senkron_gonder(sessiz=True)
        assert not app.bekleyen_senkron_var()
        assert len(api.get_hayvan("mother", db=db, kullanici=user)["dogumlar"]) == 3


def check_lifecycle():
    today = date(2026, 10, 19)
    for sex, mature in (("Dişi", "Düve"), ("Erkek", "Dana")):
        for days in (179, 180, 365):
            data = normalize_yasam_dongusu({"cins": f"{sex} Buzağı", "durum": "Buzağı",
                "dogum_tarihi": (today - timedelta(days=days)).strftime("%d/%m/%Y")}, today)
            assert data["cins"] == (f"{sex} Buzağı" if days < 180 else mature)
    births = [
        {"tarih": "01/06/2026", "laktasyon_bitis_tarihi": None},
        {"tarih": "01/06/2025", "laktasyon_bitis_tarihi": "01/08/2025"},
        {"tarih": "Bilinmiyor", "laktasyon_bitis_tarihi": "Bilinmiyor"}]
    sold = {"cins": "Sağmal İnek", "satildi": True, "gebe_mi": True,
            "satis_tarihi": "01/08/2026", "dogumlar": births}
    summary = laktasyon_ozeti(sold, today)
    assert summary["son_dogum"] == "01/06/2026"
    assert summary["toplam_sagim"] == 122 and summary["son_sagim"] == "61 gün"
    assert summary["aktif_sagim"] == "-"
    assert not normalize_yasam_dongusu(sold, today)["gebe_mi"]
    active = laktasyon_ozeti({"cins": "Sağmal İnek", "dogumlar": births}, today)
    assert active["aktif_sagim_gun"] == 140 and active["toplam_sagim"] == 201
    assert laktasyon_ozeti({"cins": "Sağmal İnek", "satildi": True, "dogumlar": births}, today)["toplam_sagim"] == 61
    history = [{"id": "real-birth", "tarih": "01/06/2026", "not": "retain me",
                "yavrular": [{"hayvan_id": "calf"}], "laktasyon_bitis_tarihi": "01/08/2026"}]
    merged = laktasyon_kayitlarini_birlestir(history, [{"tarih": "02/06/2026"}])
    assert merged[0]["id"] == "real-birth" and merged[0]["yavrular"] == history[0]["yavrular"]
    assert merged[0]["not"] == "retain me" and merged[0]["laktasyon_bitis_tarihi"] == "01/08/2026"
    assert history[0]["tarih"] == "01/06/2026"
    try:
        laktasyon_kayitlarini_birlestir(history, [])
    except ValueError:
        pass
    else:
        raise AssertionError("Lactation summary editing removed birth history")


def check_desktop_birth_delete():
    with SessionLocal() as db:
        user = db.query(models.Kullanici).filter_by(kullanici_adi="regression-admin").one()
        farm = models.Ciftlik(id="birth-delete-farm", ad="Birth Delete Test", aktif=True)
        db.add(farm)
        db.commit()
        mother = api.create_hayvan(schemas.HayvanCreate(
            id="birth-delete-mother", ciftlik_id=farm.id, ciftlik_kupe_no="MOTHER",
            cins="D\u00fcve", dogum_tarihi="01/01/2023",
        ), db=db, kullanici=user)
        birth = api.create_dogum(mother["id"], schemas.DogumCreate(
            id="birth-to-delete", tarih="01/06/2026",
            yavrular=[schemas.YavruBilgi(ciftlik_kupe_no="CALF", cins="Erkek Buza\u011f\u0131")],
        ), mother["son_guncelleme"], db=db, kullanici=user)
        calf_id = birth["yavrular"][0]["hayvan_id"]
        h_id = mother["id"]
        original = api.get_hayvan(h_id, db=db, kullanici=user)
        app = app_fixture()
        app.hayvanlar = {h_id: copy.deepcopy(original)}
        app._api_son_idler = {h_id}
        app._api_base_versions = {h_id: mother["son_guncelleme"]}
        app.geri_al_yigini = []
        app.islem_kaydi_baslat = lambda *args, **kwargs: app.geri_al_yigini.append({"etkilenen_idler": []})
        app.ekranlari_guncelle = lambda: None

        def request(method, path, **kwargs):
            parts = urlsplit(path)
            assert method == "DELETE"
            assert parts.path == f"/api/hayvanlar/{h_id}/dogumlar/{birth['id']}"
            base = parse_qs(parts.query)["beklenen_son_guncelleme"][0]
            try:
                return api.delete_dogum(h_id, birth["id"], base, db=db, kullanici=user)
            except HTTPException as error:
                db.rollback()
                raise ApiHatasi(str(error.detail), status=error.status_code) from error

        app.api_istek = request
        selected = app.hayvanlar[h_id]["dogumlar"][0]
        with patch("alp_ziraat_hayvan_takip.messagebox.askyesno", return_value=True), \
             patch("alp_ziraat_hayvan_takip.messagebox.showwarning"):
            assert not app.dogum_kaydi_sil_ve_kaydet(h_id, selected, None)
            assert app.hayvanlar[h_id] == original and not app.geri_al_yigini
            assert not app.bekleyen_senkron_var()
            app._api_base_versions[h_id] = original["son_guncelleme"]

            app.api_cevrimdisi = True
            app.bekleyen_senkron_kaydet = lambda: False
            assert not app.dogum_kaydi_sil_ve_kaydet(h_id, selected, None)
            assert app.hayvanlar[h_id] == original and not app.geri_al_yigini
            assert not app.bekleyen_senkron_var()
            app.api_cevrimdisi = False

            assert app.dogum_kaydi_sil_ve_kaydet(h_id, selected, None)
        saved = api.get_hayvan(h_id, db=db, kullanici=user)
        assert saved["dogumlar"] == app.hayvanlar[h_id]["dogumlar"] == []
        assert api.get_hayvan(calf_id, db=db, kullanici=user)["id"] == calf_id
        assert app.geri_al_yigini[-1]["sonraki_surumler"][h_id] == saved["son_guncelleme"]


def check_periodic_pull():
    from smoke_render_resilience import app_hazirla, tamamlanana_kadar
    for modal in (False, True):
        app, root = app_hazirla()
        root.grab_current = lambda: object() if modal else None
        app.bekleyen_senkron_sayisi = lambda: 0
        app.bekleyen_senkron_var = lambda: False
        app.offline_modda_mi = lambda: False
        calls = []
        app.api_uyandir = lambda **kw: __import__("time").sleep(0.15) or True
        app.api_hayvanlari_yukle = lambda **kw: calls.append("pull") or {"A": {"id": "A", "son_guncelleme": "v2"}}
        app.api_son_islemleri_yenile = lambda **kw: None
        app.json_dosyasi_kaydet = lambda *args: True
        app.otomatik_baglanti_kontrol()
        tamamlanana_kadar(root, lambda: not app._otomatik_baglanti_kontrol_ediliyor)
        assert calls == ([] if modal else ["pull"])
        if not modal:
            assert app.hayvanlar["A"]["son_guncelleme"] == "v2"
    # A form opened during the request must also defer publication and versions.
    app, root = app_hazirla()
    popup = {"open": False}
    root.grab_current = lambda: object() if popup["open"] else None
    app.hayvanlar = {"A": {"id": "A", "son_guncelleme": "v1"}}
    app._api_base_versions = {"A": "v1"}
    app.bekleyen_senkron_sayisi = lambda: 0
    app.bekleyen_senkron_var = lambda: False
    app.offline_modda_mi = lambda: False
    app.api_uyandir = lambda **kw: __import__("time").sleep(0.15) or True
    def read_only(**kwargs):
        assert kwargs == {"durum_guncelle": False}
        popup["open"] = True
        return {"A": {"id": "A", "son_guncelleme": "v2"}}
    app.api_hayvanlari_yukle = read_only
    app.api_son_islemleri_yenile = lambda **kw: None
    app.otomatik_baglanti_kontrol()
    tamamlanana_kadar(root, lambda: not app._otomatik_baglanti_kontrol_ediliyor)
    assert app.hayvanlar["A"]["son_guncelleme"] == "v1" and app._api_base_versions["A"] == "v1"
    app.api_baglanti_durumu_ata("sync_error", ApiHatasi("stale_update", status=409))
    assert not app.api_cevrimdisi and app._api_son_hata == "stale_update"


def check_cached_writes_and_permanent_delete():
    with SessionLocal() as db:
        user = db.query(models.Kullanici).filter_by(kullanici_adi="regression-admin").one()
        create = lambda **data: api.create_hayvan(schemas.HayvanCreate(
            ciftlik_id="regression-farm", **data), db=db, kullanici=user)
        original = create(id="cache-mother", ciftlik_kupe_no="CACHE-A",
                          cins="Düve", dogum_tarihi="01/01/2023")
        h_id = original["id"]
        app = app_fixture()
        app.api_kullanici = {"id": user.id, "rol": "admin"}
        app.json_dosyasi_yukle = lambda *args: {h_id: copy.deepcopy(original)}
        app.api_hayvanlari_yukle = lambda: (_ for _ in ()).throw(ApiHatasi("cold start", status=503))
        app.hayvanlar = app.veri_yukle(hata_mesaji_goster=False)
        assert not app.bekleyen_senkron_var(), "Failed read must not manufacture writes."
        assert app._api_base_versions[h_id] == original["son_guncelleme"]
        app.hayvanlar[h_id].update(irk="Simental", son_guncelleme="01/12/2026 22:00:00")
        app.bekleyen_senkron_upsert(h_id, app.hayvanlar[h_id])
        queued = app.bekleyen_senkron["upserts"][h_id]
        assert queued["base_son_guncelleme"] == original["son_guncelleme"]

        birth = api.create_dogum(h_id, schemas.DogumCreate(tarih="01/06/2026"),
                                 original["son_guncelleme"], db=db, kullanici=user)
        # A legacy Windows full snapshot must not overwrite the later mobile birth.
        for expected in (None, original["son_guncelleme"], "invalid"):
            try:
                api.update_hayvan(h_id, schemas.HayvanUpdate(**queued), expected,
                                  db=db, kullanici=user)
            except HTTPException as error:
                assert error.status_code == 409, error.detail
                db.rollback()
            else:
                raise AssertionError("Stale full snapshot was accepted.")
        latest = api.get_hayvan(h_id, db=db, kullanici=user)
        assert [k["id"] for k in latest["dogumlar"]] == [birth["id"]]

        partial = api.update_hayvan(h_id, schemas.HayvanUpdate(irk="Jersey"),
                                    None, db=db, kullanici=user)
        assert partial["irk"] == "Jersey" and len(partial["dogumlar"]) == 1
        api.delete_hayvan(h_id, kalici=True, beklenen_son_guncelleme=partial["son_guncelleme"],
                          db=db, kullanici=user)
        assert db.get(models.HayvanSilmeKaydi, h_id) is not None
        api.audit_kaydi(db, user, "hayvan_sil", "Legacy deletion",
                        ciftlik_id="regression-farm", hedef_tipi="hayvan",
                        hedef_id="legacy-deleted")
        db.commit()
        api.clear_islem_gecmisi(ciftlik_id="regression-farm", db=db, _=user)
        for deleted_id in (h_id, "legacy-deleted"):
            assert db.get(models.HayvanSilmeKaydi, deleted_id) is not None
            try:
                create(id=deleted_id, ciftlik_kupe_no="CACHE-A", son_guncelleme="01/12/2029 00:00:00")
            except HTTPException as error:
                assert error.status_code == 409 and error.detail["code"] == "animal_deleted"
                db.rollback()
            else:
                raise AssertionError("A deleted ID was resurrected after clearing history.")
        assert create(id="cache-replacement", ciftlik_kupe_no="CACHE-A")["id"] == "cache-replacement"


def check_cached_farm_isolation():
    app = app_fixture()
    app.api_kullanici = {"rol": "admin"}
    cached = {
        "a-calf": {"id": "a-calf", "ciftlik_id": "farm-a", "ciftlik_kupe_no": "7"},
        "b-calf": {"id": "b-calf", "ciftlik_id": "farm-b", "ciftlik_kupe_no": "7"},
        "a-mother": {"id": "a-mother", "ciftlik_id": "farm-a", "dogumlar": [
            {"id": "birth-a", "yavrular": [{"hayvan_id": "a-calf", "kupe": "7"},
                                           {"hayvan_id": "other-calf", "kupe": "7"}]}]},
        "b-mother": {"id": "b-mother", "ciftlik_id": "farm-b", "dogumlar": [
            {"id": "birth-b", "yavrular": [{"hayvan_id": "b-calf", "kupe": "7"}]}]},
    }
    app.json_dosyasi_yukle = lambda *args: copy.deepcopy(cached)
    app.hayvanlar = app.api_onbellek_hayvanlari_yukle()
    assert set(app.hayvanlar) == set(cached)
    assert app.silinen_hayvan_dogum_referanslarini_temizle("a-calf", app.hayvanlar["a-calf"]) == (
        ["a-mother"], 1)
    assert app.hayvanlar["b-mother"]["dogumlar"] == cached["b-mother"]["dogumlar"]
    assert app.hayvanlar["a-mother"]["dogumlar"][0]["yavrular"] == [
        {"hayvan_id": "other-calf", "kupe": "7"}]


def check_birth_queue_restarts():
    with SessionLocal() as db:
        user = db.query(models.Kullanici).filter_by(kullanici_adi="regression-admin").one()
        h_id = "offline-new-mother"
        app = app_fixture()
        app.api_kullanici = {"id": user.id, "rol": "admin"}
        app.api_cevrimdisi = True
        app._api_son_idler.clear()
        app._api_base_versions.clear()
        app.hayvanlar = {h_id: {"id": h_id, "ciftlik_id": "regression-farm",
                          "ciftlik_kupe_no": "OFF-MOTHER", "cins": "Düve",
                          "dogum_tarihi": "01/01/2023", "_sync_is_create": True}}
        app.bekleyen_senkron_upsert(h_id, app.hayvanlar[h_id])
        assert app.dogum_islemi_kaydet(h_id, "01/07/2026", [
            {"cins": "Dişi Buzağı", "ciftlik_kupe_no": "OFF-CALF"}])
        apps = [app]
        calls = []

        def request(method, path, payload=None, **kwargs):
            calls.append((method, urlsplit(path).path))
            if path == "/api/hayvanlar":
                return api.create_hayvan(schemas.HayvanCreate(**payload), db=db, kullanici=user)
            if len(calls) == 2:
                raise ApiHatasi("connection reset", status=503)
            expected = parse_qs(urlsplit(path).query)["beklenen_son_guncelleme"][0]
            return api.dogum_senkron(h_id, schemas.DogumSenkronRequest(**payload),
                                    expected, db=db, kullanici=user)

        def restart():
            previous = apps[-1]
            restarted = app_fixture()
            restarted.api_kullanici = {"id": user.id, "rol": "admin"}
            restarted.bekleyen_senkron = copy.deepcopy(previous.bekleyen_senkron)
            restarted.json_dosyasi_yukle = lambda *args: copy.deepcopy(previous.hayvanlar)
            restarted.hayvanlar = restarted.api_onbellek_hayvanlari_yukle()
            restarted.api_istek = request
            apps.append(restarted)
            return restarted

        app = restart()
        assert h_id not in app._api_son_idler
        assert not app.bekleyen_senkron_gonder(sessiz=True)
        assert app.bekleyen_senkron["upserts"][h_id]["base_son_guncelleme"]
        assert not app.bekleyen_senkron["upserts"][h_id].get("_sync_is_create")
        app = restart()
        assert app.bekleyen_senkron_gonder(sessiz=True)
        assert not app.bekleyen_senkron_var()
        assert [p for _, p in calls] == [
            "/api/hayvanlar", f"/api/hayvanlar/{h_id}/dogum-senkron",
            f"/api/hayvanlar/{h_id}/dogum-senkron"]
        assert len(api.get_hayvan(h_id, db=db, kullanici=user)["dogumlar"]) == 1


def main():
    try:
        with patch("alp_ziraat_hayvan_takip.messagebox.showwarning"):
            check_api_and_desktop()
            check_cached_writes_and_permanent_delete()
            check_cached_farm_isolation()
            check_birth_queue_restarts()
        check_lifecycle()
        check_desktop_birth_delete()
        check_periodic_pull()
        print("Workflow regressions passed: atomic birth, undo, lifecycle, cache versions, farm isolation, deletion markers and reconnect.")
    finally:
        engine.dispose()
        TEMP.cleanup()


if __name__ == "__main__":
    main()

import copy
import sys
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import alp_ziraat_hayvan_takip as desktop
from smoke_api import expect_http_error


def app_fixture():
    app = object.__new__(desktop.HayvanTakipSistemi)
    app.api_modu = True
    app.api_token = "test"
    app.api_kullanici = {"id": "user"}
    app.api_cevrimdisi = False
    app.api_offline_oturum = False
    app._api_base_versions = {"A": "01/06/2026 10:00:00"}
    app._api_son_idler = {"A"}
    app.hayvanlar = {"A": {"id": "A", "resmi_kupe_no": "A", "ad": "before"}}
    app.bekleyen_senkron = {"upserts": {}, "deletes": {}}
    app.data_file = "unused-test-cache"
    app.admin_mi = lambda: False
    app.api_durum_guncelle = lambda: None
    app.bekleyen_senkron_kaydet = lambda: True
    app.json_dosyasi_kaydet = lambda *a: True
    app.api_online_oturum_ac = lambda: True
    return app


def rejected_write_is_not_offline_success():
    for status in (400, 401, 403, 409, 422):
        app = app_fixture()
        original = copy.deepcopy(app.hayvanlar)
        app.hayvanlar["A"]["ad"] = "rejected"
        app.json_dosyasi_yukle = lambda *a: copy.deepcopy(original)

        def reject(*a, **kw):
            raise desktop.ApiHatasi("invalid record", status=status)

        app.api_hayvan_kaydet_tekil = reject
        assert not app.veri_kaydet("A", hata_mesaji_goster=False)
        assert app.hayvanlar == original
        assert not app.bekleyen_senkron_var()
        assert not app.api_cevrimdisi

    app = app_fixture()

    def offline(*a, **kw):
        raise desktop.ApiHatasi("connection refused")

    app.api_hayvan_kaydet_tekil = offline
    assert app.veri_kaydet("A", hata_mesaji_goster=False)
    assert app.bekleyen_senkron_var()


def edits_during_sync_survive():
    app = app_fixture()
    app.bekleyen_senkron_upsert("A", app.hayvanlar["A"])
    app.api_bekleyen_tohumlama_silmesini_uygula = lambda *a: None

    def send(h_id, payload, previous_ids):
        app.hayvanlar["A"]["ad"] = "edited while sending"
        app.bekleyen_senkron_upsert("A", app.hayvanlar["A"])
        app.bekleyen_senkron_upsert("B", {"id": "B", "ad": "new animal"})
        app._api_base_versions["A"] = "01/06/2026 10:00:01"
        return "A", {**payload, "ad": "server acknowledged old snapshot"}

    app.api_hayvan_kayit_gonder = send
    assert app.bekleyen_senkron_gonder(sessiz=True)
    assert app.hayvanlar["A"]["ad"] == "edited while sending"
    assert "B" in app.hayvanlar
    assert set(app.bekleyen_senkron["upserts"]) == {"A", "B"}
    assert app.bekleyen_senkron["upserts"]["A"]["base_son_guncelleme"] == "01/06/2026 10:00:01"


def pending_queue_cannot_change_owner():
    app = app_fixture()
    app.api_kullanici = {"id": "user-a", "kullanici_adi": "alpha", "ciftlik_id": "farm"}
    app.bekleyen_senkron_upsert("A", app.hayvanlar["A"])
    pending = copy.deepcopy(app.bekleyen_senkron)
    assert pending["sahip"]["id"] == "user-a"
    app.api_kullanici = {"id": "user-b", "kullanici_adi": "beta", "rol": "admin", "ciftlik_id": "farm"}
    app.api_hayvan_kayit_gonder = lambda *a: (_ for _ in ()).throw(AssertionError("wrong account sent data"))
    assert not app.bekleyen_senkron_gonder(sessiz=True)
    assert app.bekleyen_senkron == pending
    assert app.bekleyen_senkronu_hayvanlara_yansit({}) == {}


def dashboard_counts_due_insemination_without_manual_date():
    app = app_fixture()
    app.hayvanlar["A"]["tohumlamalar"] = [{
        "id": "pending", "gebe_mi": None, "kontrol_tarihi": None,
        "tarih": (date.today() - timedelta(days=25)).strftime("%d/%m/%Y"),
    }]
    overview = app.dashboard_ozeti_hesapla()
    assert overview["bekleyen_kontrol"] == 1
    assert overview["kritik"] == 1


def stale_snapshot_cannot_delete_new_insemination():
    app = app_fixture()
    calls = []
    server = {
        "id": "A", "resmi_kupe_no": "A",
        "son_guncelleme": "01/06/2026 11:00:00",
        "tohumlamalar": [{"id": "new-on-mobile", "tarih": "01/06/2026", "gebe_mi": None}],
    }

    def request(method, path, **kw):
        calls.append(method)
        return server

    app.api_istek = request
    local = {**server, "tohumlamalar": [], "base_son_guncelleme": "01/06/2026 10:00:00"}
    assert app.api_bekleyen_tohumlama_silmesini_uygula("A", local, {"A"}) is None
    assert calls == ["GET"]


def history_is_scoped_to_current_farm():
    app = app_fixture()
    app.admin_aktif_ciftlik_id = "farm-B"
    queries = []

    def history(limit, **filters):
        queries.append(filters)
        return [{"zaman": "01/06/2026 11:00:00", "detay": "B activity"}]

    app.api_islem_gecmisi_yukle = history
    assert app.api_son_islemleri_yenile()[0]["aciklama"] == "B activity"
    assert queries == [{"ciftlik_id": "farm-B"}]
    app.admin_aktif_ciftlik_id = "farm-C"
    assert app.dashboard_son_islem_kayitlari()[0] == []


def review_does_not_block_other_changes():
    app = app_fixture()
    app.api_kullanici = {"id": "user", "ciftlik_id": "farm-a"}
    app.hayvanlar["A"]["ciftlik_id"] = "farm-a"
    app.bekleyen_senkron_upsert("A", app.hayvanlar["A"])
    app.bekleyen_senkron_upsert("new", {
        "id": "new", "ciftlik_id": "farm-a", "_sync_is_create": True,
    })
    app.bekleyen_senkron["deletes"]["legacy"] = {
        "id": "legacy", "ciftlik_id": "farm-a",
    }
    saved = []
    app.bekleyen_senkron_kaydet = lambda: saved.append(copy.deepcopy(app.bekleyen_senkron)) or True
    app.api_son_islemleri_yenile = lambda **kwargs: None
    app.api_bekleyen_tohumlama_silmesini_uygula = lambda *args: None
    calls = []

    def request(method, path, payload=None, **kwargs):
        calls.append((method, path))
        if method == "PATCH":
            raise desktop.ApiHatasi("API 404: Hayvan bulunamadi", status=404)
        if method == "POST":
            return {**payload, "son_guncelleme": "01/06/2026 11:00:00"}
        assert method == "GET" and path.startswith("/api/hayvanlar?")
        return [
            {"id": "new", "ciftlik_id": "farm-a"},
            {"id": "legacy", "ciftlik_id": "farm-a"},
        ]

    app.api_istek = request
    assert app.api_baglantiyi_yenile_sessiz()
    assert [method for method, _ in calls] == ["PATCH", "POST", "GET"]
    assert not app.bekleyen_senkron_var()
    assert set(app.hayvanlar) == {"legacy", "new"}
    parked = {k["hayvan_id"]: k for k in saved[-1]["inceleme"].values()}
    assert parked["A"]["kayitlar"]["A"]["ad"] == "before"
    assert parked["legacy"]["tur"] == "silme"
    assert len(app.senkron_inceleme_kayitlari()) == 2
    app.api_kullanici = {"id": "other", "ciftlik_id": "farm-b"}
    assert app.senkron_inceleme_kayitlari() == {}
    app.api_kullanici = {"rol": "admin"}
    assert len(app.senkron_inceleme_kayitlari()) == 2
    calls.clear()
    assert app.api_baglantiyi_yenile_sessiz()
    assert [method for method, _ in calls] == ["GET"]


def review_write_failure_keeps_original_queue():
    app = app_fixture()
    app.api_bekleyen_tohumlama_silmesini_uygula = lambda *args: None
    app.bekleyen_senkron_upsert("A", app.hayvanlar["A"])
    before = copy.deepcopy(app.bekleyen_senkron)

    def reject(*args, **kwargs):
        raise desktop.ApiHatasi("API 409: stale_update", status=409)

    app.api_istek = reject
    app.bekleyen_senkron_kaydet = lambda: False
    assert not app.bekleyen_senkron_gonder(sessiz=True)
    assert app.bekleyen_senkron == before
    assert "A" in app.hayvanlar


def expected_error_helper_rejects_unexpected_success():
    with patch("smoke_api.request", return_value=(200, {})):
        try:
            expect_http_error("unused", "PATCH", "/test", 409)
        except AssertionError:
            pass
        else:
            raise AssertionError("HTTP test helper silently accepted a successful response")


def main():
    rejected_write_is_not_offline_success()
    edits_during_sync_survive()
    pending_queue_cannot_change_owner()
    dashboard_counts_due_insemination_without_manual_date()
    stale_snapshot_cannot_delete_new_insemination()
    history_is_scoped_to_current_farm()
    review_does_not_block_other_changes()
    review_write_failure_keeps_original_queue()
    expected_error_helper_rejects_unexpected_success()
    app = app_fixture()
    def reject_old_delete(method, path, **kwargs):
        if method == "DELETE":
            assert "beklenen_son_guncelleme=" in path
            raise desktop.ApiHatasi("API 409: stale_update", status=409)
        return {"id": "A", "resmi_kupe_no": "A", "ad": "remote change", "son_guncelleme": "01/06/2026 11:00:00"}
    app.api_istek = reject_old_delete
    assert not app.geri_al_api_sil("A")
    assert not app.bekleyen_senkron_var()
    assert app.hayvanlar["A"]["ad"] == "remote change"
    app.hayvanlar["B"] = {"id": "B", "ad": "local edit"}
    app.geri_al_yigini = [{"hayvanlar": {
        "A": {"id": "A", "ad": "old remote"}, "B": {"id": "B", "ad": "before"},
    }, "etkilenen_idler": ["B"]}]
    assert set(app.geri_al_kayit_farki(0)["geri_yuklenecek"]) == {"B"}
    for path in ("api.py", "database.py", "schemas.py", "alp_ziraat_is_kurallari.py"):
        assert (ROOT / path).read_bytes() == (ROOT / "api_deploy" / path).read_bytes(), path
    print("Sync integrity smoke passed (9 behavioral checks + deploy parity).")


if __name__ == "__main__":
    main()

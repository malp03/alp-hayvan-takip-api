import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from unittest.mock import Mock, patch
from types import SimpleNamespace

from smoke_api import expect_http_error, request
from smoke_client_policy import start_api


def check_guarded_routes_and_limits():
    with start_api({}) as url:
        _, login = request(url, "POST", "/api/auth/login", {
            "kullanici_adi": "policy-admin", "sifre": "PolicySmokeOnly1234",
        }, expected=200)
        token = login["access_token"]
        for path in ("/api/admin/test-verilerini-sifirla", "/api/admin/canli-temizlik"):
            expect_http_error(url, "POST", path, 404, token=token)
        expect_http_error(url, "GET", "/docs", 404)
        expect_http_error(url, "GET", "/openapi.json", 404)
        expect_http_error(url, "POST", "/api/auth/login", 413, {
            "kullanici_adi": "qa", "sifre": "x" * (17 * 1024),
        })


def check_genuine_login_with_exhausted_account_counter():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    import api

    engine = create_engine("sqlite://")
    try:
        api.models.Base.metadata.create_all(engine)
        with Session(engine) as db:
            name = "isolated-login-fixture"
            secret = "OnlyForLocalSmokePass1234"
            db.add(api.models.Kullanici(kullanici_adi=name, sifre_hash=api.sifre_hashle(secret)))
            key = api.hashlib.sha256(f"account:{name}".encode()).hexdigest()
            counter = api.models.GirisDenemePenceresi(anahtar=key, pencere=int(time.time()) // 300, adet=10)
            db.add(counter)
            db.commit()
            request_stub = SimpleNamespace(client=SimpleNamespace(host="login-fixture"))
            with patch.object(api.time, "time", return_value=counter.pencere * 300 + 1):
                try:
                    api.login(api.schemas.LoginRequest(kullanici_adi=name, sifre="bad"), request_stub, db)
                except api.HTTPException as error:
                    assert error.status_code == 429
                else:
                    raise AssertionError("Account failure limit was not enforced")
                login = api.login(api.schemas.LoginRequest(kullanici_adi=name, sifre=secret), request_stub, db)
                assert login["access_token"]
                assert counter.adet == 11
    finally:
        engine.dispose()


def check_animal_validation():
    with start_api({}) as url:
        _, login = request(url, "POST", "/api/auth/login", {
            "kullanici_adi": "policy-admin", "sifre": "PolicySmokeOnly1234",
        }, expected=200)
        token = login["access_token"]

        def call(method, path, body=None, expected=200):
            return request(url, method, path, body, token=token, expected=expected)[1]

        farms = [call("POST", "/api/ciftlikler", {"ad": name}, 201)["id"] for name in ("Farm A", "Farm B")]
        first = call("POST", "/api/hayvanlar", {"id": "qa-a", "ciftlik_id": farms[0],
                     "resmi_kupe_no": "TR 555", "future_field": "ignored",
                     "son_guncelleme": "2031-01-01T08:00:00"}, 201)
        assert "future_field" not in first and "2031" not in first["son_guncelleme"]
        expect_http_error(url, "POST", "/api/hayvanlar", 400, {
            "ciftlik_id": farms[0], "ciftlik_kupe_no": "TR555",
        }, token=token)
        call("POST", "/api/hayvanlar", {"id": "qa-b", "ciftlik_id": farms[1], "resmi_kupe_no": "TR555"}, 201)
        expect_http_error(url, "GET", "/api/hayvanlar/TR555", 409, token=token)
        newer = call("PATCH", "/api/hayvanlar/qa-a", {"son_guncelleme": "2032-01-01T08:00:00", "ad": "qa"})
        assert newer["ad"] == "qa" and "2032" not in newer["son_guncelleme"]
        now = datetime.now(ZoneInfo("Europe/Istanbul"))
        today = now.strftime("%d/%m/%Y")
        call("POST", "/api/hayvanlar", {"id": "young", "ciftlik_id": farms[0], "ciftlik_kupe_no": "YOUNG",
             "dogum_tarihi": (now - timedelta(days=120)).strftime("%d/%m/%Y"), "cins": "Dişi Buzağı"}, 201)
        expect_http_error(url, "POST", "/api/hayvanlar/young/dogumlar", 400,
                          {"tarih": today}, token=token)
        expect_http_error(url, "POST", "/api/hayvanlar", 400, {
            "ciftlik_id": farms[0], "ciftlik_kupe_no": "QA-CALF", "anne_kupe": "YOUNG", "dogum_tarihi": today,
        }, token=token)


def check_backup_protocol_and_abi_selection():
    secret = "LocalSmokeBackupTokenOnly" * 2
    prefix = "https://github.com/malp03/alp-hayvan-takip-api/releases/download/v2.6/ALP_Ziraat_Suru_Takip_Mobil"
    with start_api({
        "ALP_MIN_WINDOWS_VERSION": "99",
        "ALP_BLOCK_LEGACY_CLIENTS": "1",
        "ALP_BACKUP_SERVICE_TOKEN": secret,
        "ALP_ANDROID_UPDATE": json.dumps({
            "version": "1.0.12", "build": 13, "size": 800, "sha256": "a" * 64,
            "url": prefix + "_v1.0.12_13.apk",
            "variants": {"arm64-v8a": {
                "size": 300, "sha256": "b" * 64, "url": prefix + "_v1.0.12_13_arm64-v8a.apk",
            }},
        }),
    }) as url:
        expect_http_error(url, "POST", "/api/yedek/zamanlanmis", 401)
        req = urllib.request.Request(url + "/api/yedek/zamanlanmis", method="POST",
                                     headers={"Authorization": f"Bearer {secret}"})
        try:
            urllib.request.urlopen(req, timeout=10).close()
        except urllib.error.HTTPError as error:
            assert error.code == 503, error.code  # Valid auth; no storage in local tests.
        else:
            raise AssertionError("Backup without a configured storage destination succeeded.")
        _, split = request(url, "GET", "/api/android-update?abi=arm64-v8a", expected=200)
        _, universal = request(url, "GET", "/api/android-update?abi=x86_64", expected=200)
        assert split["update"]["size"] == 300 and universal["update"]["size"] == 800


def check_optional_manifest_legacy_clients():
    package = "ALP_Ziraat_Suru_Takip_Mobil_v1.0.14_15"
    url = f"https://github.com/malp03/alp-hayvan-takip-api/releases/download/v2.6.1/{package}"
    manifest = {
        "version": "1.0.14", "build": 15, "size": 900, "sha256": "a" * 64,
        "url": url + ".apk", "mandatory": False, "min_optional_client_build": 13,
        "variants": {"arm64-v8a": {"size": 300, "sha256": "b" * 64, "url": url + "_arm64-v8a.apk"}},
    }
    with start_api({"ALP_ANDROID_UPDATE": json.dumps(manifest)}) as base:
        for platform, build, visible in (("", "", False), ("android", "12", False),
                                         ("android", "13", True), ("android", "14", True),
                                         ("windows", "15", False)):
            headers = {"X-ALP-Platform": platform, "X-ALP-Version": build}
            req = urllib.request.Request(base + "/api/android-update?abi=arm64-v8a", headers=headers)
            with urllib.request.urlopen(req, timeout=10) as response:
                update = json.load(response)["update"]
            if visible:
                assert update["build"] == 15 and update["mandatory"] is False and update["size"] == 300
            else:
                assert update is None


def check_desktop_undo_scope():
    from database import engine
    from smoke_sync_integrity import app_fixture

    app = app_fixture()
    app.geri_al_yigini = []
    app.hayvanlar = {"A": {"ad": "old"}, "B": {"ad": "unchanged"}}
    app.islem_kaydi_baslat("A changed", hayvan_id="A")
    app.hayvanlar["A"]["ad"] = "new"
    app.geri_al_etkilenenleri_isaretle("A")
    app.islem_kaydi_baslat("B changed", hayvan_id="B")
    app.hayvanlar["B"]["ad"] = "newer"
    app.geri_al_etkilenenleri_isaretle("B")
    assert list(app.geri_al_yigini[0]["hayvanlar"]) == ["A"]
    assert app.geri_al_kayit_farki(0)["geri_yuklenecek"] == {"A": {"ad": "old"}}
    with app.veritabani_hazirla()() as db:
        bind = db.get_bind()
        assert bind is not engine and bind.dialect.name == "sqlite"
    bind.dispose()


def check_photo_limit_before_decode():
    import api

    photo = Mock(width=6000, height=6000, size=(6000, 6000))
    manager = Mock()
    manager.__enter__ = Mock(return_value=photo)
    manager.__exit__ = Mock(return_value=False)
    with patch.object(api.Image, "open", return_value=manager), patch.object(api.ImageOps, "exif_transpose") as decode:
        try:
            api.fotograf_sikistir("image/jpeg", b"synthetic test stub")
        except api.HTTPException as error:
            assert error.status_code == 413
        else:
            raise AssertionError("No pixel guard applied.")
        decode.assert_not_called()


if __name__ == "__main__":
    check_guarded_routes_and_limits()
    check_genuine_login_with_exhausted_account_counter()
    check_animal_validation()
    check_backup_protocol_and_abi_selection()
    check_optional_manifest_legacy_clients()
    check_desktop_undo_scope()
    check_photo_limit_before_decode()
    print("Safety control regressions passed.")

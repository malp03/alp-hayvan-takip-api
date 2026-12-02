import concurrent.futures
import hashlib
import io
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from smoke_api import expect_http_error, request
from smoke_client_policy import start_api


def check_api():
    with start_api({}) as url:
        def login(name, password):
            return request(url, "POST", "/api/auth/login", {
                "kullanici_adi": name, "sifre": password,
            }, expected=200)[1]["access_token"]

        admin = login("policy-admin", "PolicySmokeOnly1234")
        farm = request(url, "POST", "/api/ciftlikler", {"ad": "Release QA"}, token=admin, expected=201)[1]["id"]
        account = request(url, "POST", "/api/kullanicilar", {
            "kullanici_adi": "qa-user", "sifre": "TestOldPassword123",
            "ciftlik_id": farm, "rol": "ciftlik",
        }, token=admin, expected=201)[1]["id"]
        token = login("qa-user", "TestOldPassword123")
        device = request(url, "POST", "/api/auth/device-token", {}, token=token, expected=200)[1]["device_token"]
        request(url, "POST", f"/api/kullanicilar/{account}/sifre-sifirla", {"yeni_sifre": "TestNewPassword321"},
                token=admin, expected=200)
        expect_http_error(url, "GET", "/api/auth/me", 401, token=token)
        expect_http_error(url, "POST", "/api/auth/device-login", 401, {"device_token": device})
        token = login("qa-user", "TestNewPassword321")
        request(url, "GET", "/api/auth/me", token=token, expected=200)
        expect_http_error(url, "POST", "/api/yedek/ozel", 403, token=token)

        def add(data):
            return request(url, "POST", "/api/hayvanlar", data, token=token, expected=201)[1]

        mother = add({"id": "mother", "ciftlik_kupe_no": "MOTHER", "cins": "Sa\u011fmal \u0130nek",
                      "dogum_tarihi": "01/02/2020", "dogumlar": [{"tarih": "02/03/2025"}]})
        for tag in ("CALF-1", "CALF-2"):
            add({"id": tag, "ciftlik_kupe_no": tag, "anne_kupe": "MOTHER", "cins": "Dana",
                 "cinsiyet": "Erkek", "dogum_tarihi": "02/03/2025"})
        row = request(url, "GET", f"/api/hayvanlar/{mother['id']}", token=token, expected=200)[1]
        assert len(row["dogumlar"]) == 1 and len(row["dogumlar"][0]["yavrular"]) == 2
        for data in (
            {"ciftlik_kupe_no": "IMPOSSIBLE", "anne_kupe": "MOTHER", "dogum_tarihi": "01/02/2019"},
            {"ciftlik_kupe_no": "MALE-PARENT", "anne_kupe": "CALF-1", "dogum_tarihi": "02/03/2026"},
        ):
            expect_http_error(url, "POST", "/api/hayvanlar", 400, data, token=token)

        payload = {"id": "draft_qa_uuid", "ciftlik_kupe_no": "REPLAY", "cins": "D\u00fcve"}
        first = add(payload)
        second = add({**payload, "son_guncelleme": "02/03/2025 00:00:00"})
        assert first["id"] == second["id"] and first["son_guncelleme"] == second["son_guncelleme"]
        expect_http_error(url, "POST", "/api/hayvanlar", 400, {**payload, "irk": "different"}, token=token)

        def race(field):
            try:
                add({field: "RACE"})
                return 201
            except AssertionError as error:
                assert "returned 400" in str(error), error
                return 400

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(race, ["ciftlik_kupe_no", "resmi_kupe_no"])) == [201, 400]


def check_installer():
    import alp_ziraat_hayvan_takip as desktop

    class Response(io.BytesIO):
        def geturl(self):
            return "https://release-assets.githubusercontent.com/qa"

    app = object.__new__(desktop.HayvanTakipSistemi)
    name = desktop.UPDATE_SETUP_ASSET
    data = b"only test bytes, not executable"
    asset = {"name": name, "size": len(data), "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
             "browser_download_url": f"https://github.com/{desktop.GITHUB_REPO}/releases/download/v9.0/{name}"}
    release = {"tag_name": "v9.0", "assets": [asset]}
    with patch.object(desktop.urllib.request, "urlopen", return_value=Response(data)):
        path = Path(app.guncelleme_setup_indir(release))
        assert path.read_bytes() == data
        path.unlink()
        path.parent.rmdir()
    with patch.object(desktop.urllib.request, "urlopen", return_value=Response(b"X" * len(data))):
        try:
            app.guncelleme_setup_indir(release)
        except RuntimeError as exc:
            assert "doğrulanamadı" in str(exc)
        else:
            raise AssertionError("Unverified package was accepted")


def check_private_backup():
    import api
    from fastapi import HTTPException

    calls = []

    def upload(req, **_):
        calls.append((req.method, req.full_url))
        return io.BytesIO(b'{"public":false}' if req.method == "GET" else b'{}')

    with patch.object(api, "SUPABASE_URL", "https://storage.example.test"), patch.object(api, "SUPABASE_SERVICE_ROLE_KEY", "test-only"):
        with patch.object(api.urllib.request, "urlopen", side_effect=upload):
            api.ozel_yedek_yukle("qa-private", "daily/review.json.gz", b"test only")
        assert [method for method, _ in calls] == ["GET", "POST"]
        with patch.object(api.urllib.request, "urlopen", return_value=io.BytesIO(b'{"public":true}')) as client:
            try:
                api.ozel_yedek_yukle("qa-public", "daily/review.json.gz", b"test only")
            except HTTPException as exc:
                assert exc.status_code == 503 and client.call_count == 1
            else:
                raise AssertionError("Public backup destination was accepted")


def check_review_regressions():
    import alp_ziraat_hayvan_takip as desktop

    today = datetime.now(ZoneInfo("Europe/Istanbul")).date()
    now = today.strftime("%d/%m/%Y")
    pregnant_since = (today - timedelta(days=285)).strftime("%d/%m/%Y")
    with start_api({}) as url, tempfile.TemporaryDirectory(prefix="alp_desktop_password_") as tmp:
        app = object.__new__(desktop.HayvanTakipSistemi)
        app.api_modu, app.api_url = True, url
        app.api_token, app.api_kullanici = None, None
        app.offline_auth_file = str(Path(tmp) / "offline.json")
        app.remembered_session_file = str(Path(tmp) / "remember.json")
        app.backup_dir = str(Path(tmp) / "backups")
        Path(app.backup_dir).mkdir()
        first_password, second_password = "PolicySmokeOnly1234", "ChangedOnlyForSmoke1234"
        username = "policy-admin"
        app.api_giris_yap(username, first_password, bu_bilgisayari_tani=True)
        revoked_token = app.api_token
        revoked_device = app.taninan_bilgisayar_yukle()["device_token"]
        assert app.sifre_degistir_ve_oturumu_yenile(first_password, second_password) is None
        assert app.api_istek("GET", "/api/auth/me")["kullanici_adi"] == username
        assert app.yerel_sifre_dogrula(second_password, app.offline_auth_yukle()["sifre_hash"])
        assert not app.yerel_sifre_dogrula(first_password, app.offline_auth_yukle()["sifre_hash"])
        assert app.taninan_bilgisayar_yukle()["device_token"] != revoked_device
        expect_http_error(url, "GET", "/api/auth/me", 401, token=revoked_token)
        expect_http_error(url, "POST", "/api/auth/device-login", 401, {"device_token": revoked_device})
        assert app.taninan_bilgisayar_giris_dene()

        def call(method, path, body=None):
            return app.api_istek(method, path, payload=body)

        farm = call("POST", "/api/ciftlikler", {"ad": "Review regression"})["id"]

        def animal(ref, **fields):
            return call("POST", "/api/hayvanlar", dict(
                id=ref, ciftlik_id=farm, ciftlik_kupe_no=ref,
                **fields,
            ))

        def read(ref):
            return call("GET", f"/api/hayvanlar/{ref}")

        for mother in ("M1", "M2"):
            animal(mother, cins="Kuru İnek", dogum_tarihi="01/01/2020",
                   gebe_mi=True, gebelik_tarihi=pregnant_since)
        animal("CALF", anne_kupe="M1", cins="Dana", dogum_tarihi=now)
        first = read("M1")
        assert not first["gebe_mi"] and first["cins"] == "Sağmal İnek"
        birth_id = first["dogumlar"][0]["id"]
        yesterday = (today - timedelta(days=1)).strftime("%d/%m/%Y")
        call("PATCH", "/api/hayvanlar/CALF", {"dogum_tarihi": yesterday, "ciftlik_kupe_no": "TAG-NEW"})
        history = read("M1")["dogumlar"]
        assert len(history) == 1
        assert history[0]["id"] == birth_id and history[0]["tarih"] == yesterday
        assert history[0]["yavrular"][0]["kupe"] == "TAG-NEW"
        assert read("M1")["gebe_mi"] and read("M1")["cins"] == "Kuru İnek"

        animal("CALF2", anne_kupe="M2", cins="Dana", dogum_tarihi=yesterday)
        assert read("M2")["gebe_mi"] and read("M2")["cins"] == "Kuru İnek"
        call("PATCH", "/api/hayvanlar/CALF", {"anne_kupe": "M2"})
        assert not read("M1")["dogumlar"]
        mother = read("M2")
        assert len(mother["dogumlar"]) == 1
        assert {y["hayvan_id"] for y in mother["dogumlar"][0]["yavrular"]} == {"CALF", "CALF2"}
        record = mother["dogumlar"][0]
        edited = call("PATCH", f"/api/hayvanlar/M2/dogumlar/{record['id']}", {"not": "Note", "yavrular": []})
        assert len(edited["yavrular"]) == 2

        app.hayvanlar = {"M2": mother}
        try:
            app.dogum_islemi_kaydet("M2", "01/01/2020", [])
        except ValueError:
            pass
        else:
            raise AssertionError("Desktop accepted birth on the mother's own birth date")
        expect_http_error(url, "POST", "/api/hayvanlar/M2/dogumlar", 400,
                          {"tarih": "01/01/2020"}, token=app.api_token)
        expect_http_error(url, "PATCH", f"/api/hayvanlar/M2/dogumlar/{record['id']}", 400,
                          {"tarih": "01/01/2020"}, token=app.api_token)

    import api
    from database import SessionLocal
    with SessionLocal() as db:
        assert db.get_bind().dialect.name == "sqlite"
        db.add_all([api.models.IslemGecmisi(zaman="30/11/2025 12:00:00", detay="older") for _ in range(500)])
        db.add(api.models.IslemGecmisi(zaman="01/12/2025 12:00:00", detay="newest"))
        db.flush()
        rows = api.yedek_verisi(db)["islem_gecmisi"]
        assert len(rows) == 500 and any(row["detay"] == "newest" for row in rows)


if __name__ == "__main__":
    check_api()
    check_installer()
    check_private_backup()
    check_review_regressions()
    print("v2.4 regressions passed: session revocation, birth linking, retry, tag concurrency, Setup verification, private backup.")

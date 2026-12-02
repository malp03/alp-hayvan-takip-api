import concurrent.futures
import hashlib
import io
from pathlib import Path
from unittest.mock import patch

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


if __name__ == "__main__":
    check_api()
    check_installer()
    check_private_backup()
    print("v2.4 regressions passed: session revocation, birth linking, retry, tag concurrency, Setup verification, private backup.")

from datetime import date, datetime, timedelta
from decimal import Decimal
import base64
import copy
import gzip
import hashlib
import hmac
import io
import json
import logging
import os
import re
import secrets
import time
from typing import Any, Dict, Iterable, List, Literal, Optional
import urllib.error
import urllib.parse
import urllib.request
import uuid
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from PIL import Image, ImageOps
from sqlalchemy import case, extract, func, or_, text as sql_text
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
import uvicorn

from database import (
    Base,
    engine,
    ensure_postgres_schema_updates,
    ensure_postgres_security,
    ensure_sqlite_schema,
    get_db,
)
import models
import schemas
from alp_ziraat_is_kurallari import normalize_yasam_dongusu, son_dogum_kaydi, sut_isletmesi_ozeti


api_docs = os.getenv("ALP_ENABLE_API_DOCS") == "1"
app = FastAPI(title="ALP Ziraat Sürü Takip API", version="1.0.0",
              docs_url="/docs" if api_docs else None,
              redoc_url="/redoc" if api_docs else None,
              openapi_url="/openapi.json" if api_docs else None)
logger = logging.getLogger(__name__)


class IstekBoyutuSiniri:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in {"POST", "PUT", "PATCH"}:
            return await self.app(scope, receive, send)
        yol = scope["path"].rstrip("/")
        limit = (40 if yol.endswith("/fotograflar") else 12) * 1024 * 1024
        if yol.startswith("/api/auth/"):
            limit = 16 * 1024
        boyut = 0
        mesaj = "İstek boyutu izin verilen sınırı aşıyor."
        uzunluk = dict(scope["headers"]).get(b"content-length", b"0")
        if uzunluk.isdigit() and int(uzunluk) > limit:
            return await JSONResponse({"detail": mesaj}, status_code=413)(scope, receive, send)

        async def sinirli_receive():
            nonlocal boyut
            parca = await receive()
            boyut += len(parca.get("body", b""))
            if boyut > limit:
                raise HTTPException(413, mesaj)
            return parca

        await self.app(scope, sinirli_receive, send)


app.add_middleware(IstekBoyutuSiniri)

ANDROID_APK_PATH = r"/malp03/alp-hayvan-takip-api/releases/download/[A-Za-z0-9._-]+/ALP_Ziraat_Suru_Takip_Mobil[A-Za-z0-9._-]*\.apk"
ANDROID_APK_MAX_BYTES = 256 * 1024 * 1024

def istemci_surum_degeri(deger):
    # A Windows version has up to four numeric parts; Android uses versionCode.
    if not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,9}){0,3}", deger or ""):
        return None
    parcalar = tuple(int(k) for k in deger.split("."))
    return parcalar + (0,) * (4 - len(parcalar))


def istemci_build_degeri(deger):
    return int(deger) if re.fullmatch(r"[1-9][0-9]{0,9}", deger or "") else None


def istemci_politikasi(istek: Request) -> Dict[str, Any]:
    if os.getenv("ALP_MAINTENANCE_MODE", "").strip().lower() in {"1", "true", "yes", "on"}:
        return {
            "code": "maintenance",
            "message": os.getenv("ALP_MAINTENANCE_MESSAGE", "").strip()[:500]
                       or "Sistem bakımda. Bekleyen kayıtlarınız korunur; lütfen daha sonra tekrar deneyin.",
        }

    windows_min = os.getenv("ALP_MIN_WINDOWS_VERSION", "").strip()
    android_min = os.getenv("ALP_MIN_ANDROID_BUILD", "").strip()
    windows_esik = istemci_surum_degeri(windows_min)
    android_esik = istemci_build_degeri(android_min)
    platform = istek.headers.get("x-alp-platform", "")
    surum = istek.headers.get("x-alp-version", "")
    if platform == "windows" and windows_esik is not None:
        guncel = istemci_surum_degeri(surum)
        if guncel is None or guncel < windows_esik:
            return {"code": "update_required", "message": "Devam etmek için Windows uygulamasını güncelleyin.",
                    "minimum_version": windows_min}
    if platform == "android" and android_esik is not None:
        guncel = istemci_build_degeri(surum)
        if guncel is None or guncel < android_esik:
            return {"code": "update_required", "message": "Devam etmek için Android uygulamasını güncelleyin.",
                    "minimum_build": android_esik}
    if ((windows_esik is not None or android_esik is not None)
            and os.getenv("ALP_BLOCK_LEGACY_CLIENTS", "").strip().lower() in {"1", "true", "yes", "on"}
            and not ((platform == "windows" and istemci_surum_degeri(surum) is not None)
                     or (platform == "android" and istemci_build_degeri(surum) is not None))):
        return {"code": "update_required", "message": "Bu istemci artık desteklenmiyor. Uygulamayı güncelleyin."}
    return {"code": "ok"}


@app.middleware("http")
async def istemci_politikasini_uygula(istek: Request, call_next):
    yol = istek.url.path.rstrip("/")
    if (istek.method != "OPTIONS" and yol.startswith("/api/")
            and yol not in {"/api/health", "/api/client-policy", "/api/android-update", "/api/yedek/zamanlanmis"}):
        politika = istemci_politikasi(istek)
        if politika["code"] != "ok":
            kod = 423 if politika["code"] == "maintenance" else 426
            return JSONResponse(status_code=kod, content={"detail": politika}, headers={"Cache-Control": "no-store"})
    return await call_next(istek)


@app.get("/api/client-policy")
def istemci_politikasi_goster(istek: Request):
    return JSONResponse(istemci_politikasi(istek), headers={"Cache-Control": "no-store"})


ANDROID_ABIS = {"arm64-v8a", "armeabi-v7a", "x86_64"}


def android_guncelleme_bilgisi(abi_sirasi="", istemci_platform="", istemci_build=""):
    try:
        veri = json.loads(os.getenv("ALP_ANDROID_UPDATE", "") or "{}")
        if not isinstance(veri, dict):
            return None
        min_istege_bagli_build = veri.get("min_optional_client_build")
        if min_istege_bagli_build is not None:
            # Older Android builds treated any available manifest as mandatory.
            if (type(min_istege_bagli_build) is not int or not 1 <= min_istege_bagli_build <= 2_100_000_000
                    or veri.get("mandatory") is not False or istemci_platform != "android"
                    or not re.fullmatch(r"[0-9]{1,10}", istemci_build)
                    or int(istemci_build) < min_istege_bagli_build):
                return None
        genel = android_paketini_dogrula(veri)
        if genel is None:
            return None
        varyantlar = veri.get("variants")
        if isinstance(varyantlar, dict):
            for abi in abi_sirasi.split(","):
                if abi not in ANDROID_ABIS or not isinstance(varyantlar.get(abi), dict):
                    continue
                paket = android_paketini_dogrula({**genel, **varyantlar[abi]})
                if (paket and paket["version"] == genel["version"] and paket["build"] == genel["build"]
                        and paket["url"].endswith(f"_{abi}.apk")):
                    return {**paket, **({"mandatory": genel["mandatory"]} if "mandatory" in genel else {})}
        return genel
    except (ValueError, TypeError):
        return None


def android_paketini_dogrula(veri):
    try:
        surum = veri.get("version")
        build = veri.get("build")
        boyut = veri.get("size")
        hash_degeri = veri.get("sha256")
        adres = veri.get("url")
        if (not isinstance(surum, str) or istemci_surum_degeri(surum) is None
                or type(build) is not int or not 1 <= build <= 2_100_000_000
                or type(boyut) is not int or not 0 < boyut <= ANDROID_APK_MAX_BYTES
                or not isinstance(hash_degeri, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", hash_degeri)
                or not isinstance(adres, str)):
            return None
        url = urllib.parse.urlsplit(adres)
        if (url.scheme != "https" or url.netloc != "github.com" or url.query or url.fragment
                or not re.fullmatch(ANDROID_APK_PATH, url.path)):
            return None
        return {"version": surum, "build": build, "size": boyut, "sha256": hash_degeri.lower(), "url": adres,
                **({"mandatory": veri["mandatory"]} if type(veri.get("mandatory")) is bool else {})}
    except (ValueError, TypeError):
        return None


@app.get("/api/android-update")
def android_guncellemesini_goster(istek: Request, abi: str = Query(default="", max_length=100)):
    guncelleme = android_guncelleme_bilgisi(abi, istek.headers.get("X-ALP-Platform", ""),
                                          istek.headers.get("X-ALP-Version", ""))
    return JSONResponse({"update": guncelleme}, headers={"Cache-Control": "no-store"})

cors_origins = [
    origin.strip()
    for origin in os.getenv("ALP_API_CORS_ORIGINS", "*").split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

Base.metadata.create_all(bind=engine)
ensure_sqlite_schema()
ensure_postgres_schema_updates()
ensure_postgres_security()

TARIH_FORMATI = "%d/%m/%Y"
ZAMAN_FORMATI = "%d/%m/%Y %H:%M:%S"
ERKEK_CINSLER = {"Erkek Buzağı", "Dana"}
DISI_CINSLER = {"Dişi Buzağı", "Düve", "Sağmal İnek", "Kuru İnek"}
LEGACY_DEFAULT_CIFTLIK_ID = "varsayilan-ciftlik"
LEGACY_DEFAULT_CIFTLIK_ADI = "Varsayılan Çiftlik"
DEFAULT_AUTH_SECRET = "alp-ziraat-dev-secret-change-me"
AUTH_SECRET = os.getenv("ALP_AUTH_SECRET", DEFAULT_AUTH_SECRET)
TOKEN_TTL_SECONDS = int(os.getenv("ALP_TOKEN_TTL_SECONDS", str(12 * 60 * 60)))
DEVICE_TOKEN_TTL_SECONDS = int(os.getenv("ALP_DEVICE_TOKEN_TTL_SECONDS", str(90 * 24 * 60 * 60)))
APP_TIMEZONE_NAME = os.getenv("ALP_TIMEZONE", "Europe/Istanbul")
try:
    APP_TIMEZONE = ZoneInfo(APP_TIMEZONE_NAME)
except Exception:
    APP_TIMEZONE = None


def simdi_dt() -> datetime:
    if APP_TIMEZONE is None:
        return datetime.now()
    return datetime.now(APP_TIMEZONE).replace(tzinfo=None)


def bugun_tarih():
    return simdi_dt().date()


def supabase_base_url(url: str) -> str:
    url = str(url or "").strip().rstrip("/")
    if not url:
        return ""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme and parsed.netloc:
        path = parsed.path.rstrip("/")
        if "supabase.co" in parsed.netloc or path in {"/rest/v1", "/storage/v1", "/auth/v1", "/functions/v1"}:
            return f"{parsed.scheme}://{parsed.netloc}".rstrip("/")
    for suffix in ("/rest/v1", "/storage/v1", "/auth/v1", "/functions/v1"):
        if url.endswith(suffix):
            return url[: -len(suffix)].rstrip("/")
    return url


SUPABASE_URL = supabase_base_url(os.getenv("SUPABASE_URL", ""))
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY") or os.getenv("SUPABASE_SERVICE_KEY") or ""
ALP_PHOTO_BUCKET = os.getenv("ALP_PHOTO_BUCKET", "animal-photos").strip() or "animal-photos"
ALP_DB_QUOTA_MB = float(os.getenv("ALP_DB_QUOTA_MB", "500"))
ALP_STORAGE_QUOTA_MB = float(os.getenv("ALP_STORAGE_QUOTA_MB", "1024"))
ALP_MAX_PHOTOS_PER_ANIMAL = 3
ALP_PHOTO_MAX_SOURCE_MB = float(os.getenv("ALP_PHOTO_MAX_SOURCE_MB", "12"))
ALP_PHOTO_MAX_SOURCE_BYTES = int(ALP_PHOTO_MAX_SOURCE_MB * 1024 * 1024)
ALP_PHOTO_MAX_OUTPUT_BYTES = int(float(os.getenv("ALP_PHOTO_MAX_OUTPUT_MB", "3")) * 1024 * 1024)
ALP_PHOTO_COMPRESS_MAX_EDGE = int(os.getenv("ALP_PHOTO_COMPRESS_MAX_EDGE", "900"))
ALP_PHOTO_COMPRESS_QUALITY = int(os.getenv("ALP_PHOTO_COMPRESS_QUALITY", "82"))
ALP_PHOTO_BUCKET_PUBLIC = os.getenv("ALP_PHOTO_BUCKET_PUBLIC", "false").strip().lower() in {
    "1",
    "true",
    "evet",
    "public",
    "on",
}
ALP_PHOTO_SIGNED_URL_TTL_SECONDS = int(os.getenv("ALP_PHOTO_SIGNED_URL_TTL_SECONDS", str(7 * 24 * 60 * 60)))
ALP_PHOTO_SIGNED_URL_TIMEOUT_SECONDS = float(os.getenv("ALP_PHOTO_SIGNED_URL_TIMEOUT_SECONDS", "5"))
STORAGE_SIGNED_URL_CACHE: Dict[str, tuple[str, float]] = {}


def simdi() -> str:
    return simdi_dt().strftime(ZAMAN_FORMATI)


def bugun() -> str:
    return simdi_dt().strftime(TARIH_FORMATI)


def yeni_id(uzunluk: Optional[int] = None) -> str:
    deger = uuid.uuid4().hex
    return deger[:uzunluk] if uzunluk else deger


def stabil_alt_kayit_id(hayvan_id: str, tip: str, index: int, veri: Dict[str, Any]) -> str:
    parca = "|".join(
        [
            hayvan_id,
            tip,
            str(index),
            metin(veri.get("tarih")),
            metin(veri.get("ad")),
            metin(veri.get("sekil")),
        ]
    )
    return uuid.uuid5(uuid.NAMESPACE_URL, parca).hex[:12]


def model_verisi(model: Any, *, exclude_unset: bool = False) -> Dict[str, Any]:
    def alanlari_sec(deger, alan=""):
        if hasattr(deger, "model_fields_set"):
            return {
                (ozellik.serialization_alias or ozellik.alias or ad): alanlari_sec(getattr(deger, ad), ad)
                for ad, ozellik in type(deger).model_fields.items()
                if not exclude_unset or ad in deger.model_fields_set
            }
        if isinstance(deger, list):
            if len(deger) > 5000:
                raise HTTPException(422, "Liste boyutu izin verilen sınırı aşıyor.")
            return [alanlari_sec(item, alan) for item in deger]
        if isinstance(deger, str) and alan not in {"foto_data", "foto_datas"} and len(deger) > 16000:
            raise HTTPException(422, "Alan uzunluğu izin verilen sınırı aşıyor.")
        return deger

    return alanlari_sec(model)


def b64_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def b64_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def sifre_hashle(sifre: str) -> str:
    salt = secrets.token_bytes(16)
    iterations = 210_000
    digest = hashlib.pbkdf2_hmac("sha256", sifre.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}"


def sifre_dogrula(sifre: str, sifre_hash: str) -> bool:
    try:
        algoritma, iterations, salt_hex, digest_hex = sifre_hash.split("$", 3)
        if algoritma != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256",
            sifre.encode("utf-8"),
            bytes.fromhex(salt_hex),
            int(iterations),
        )
        return hmac.compare_digest(digest.hex(), digest_hex)
    except Exception:
        return False


def auth_anahtari_kontrol() -> None:
    if engine.url.get_backend_name() != "sqlite" and (
        not AUTH_SECRET or AUTH_SECRET == DEFAULT_AUTH_SECRET or len(AUTH_SECRET) < 32
    ):
        raise HTTPException(status_code=503, detail="Uretim icin guclu ALP_AUTH_SECRET tanimlanmalidir.")


def token_uret(kullanici: models.Kullanici) -> str:
    auth_anahtari_kontrol()
    payload = {
        "sub": kullanici.id,
        "rol": kullanici.rol,
        "ciftlik_id": kullanici.ciftlik_id,
        "typ": "access",
        "sv": int(kullanici.oturum_surumu or 0),
        "exp": int(time.time()) + TOKEN_TTL_SECONDS,
    }
    payload_b64 = b64_encode(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    imza = hmac.new(AUTH_SECRET.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{b64_encode(imza)}"


def device_token_uret(kullanici: models.Kullanici) -> str:
    auth_anahtari_kontrol()
    payload = {
        "sub": kullanici.id,
        "rol": kullanici.rol,
        "ciftlik_id": kullanici.ciftlik_id,
        "typ": "device",
        "sv": int(kullanici.oturum_surumu or 0),
        "exp": int(time.time()) + DEVICE_TOKEN_TTL_SECONDS,
    }
    payload_b64 = b64_encode(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    imza = hmac.new(AUTH_SECRET.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{b64_encode(imza)}"


def token_coz(token: str) -> Dict[str, Any]:
    auth_anahtari_kontrol()
    try:
        payload_b64, imza_b64 = token.split(".", 1)
        beklenen = hmac.new(AUTH_SECRET.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
        if not hmac.compare_digest(b64_decode(imza_b64), beklenen):
            raise ValueError("geçersiz imza")
        payload = json.loads(b64_decode(payload_b64).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            raise ValueError("token süresi doldu")
        return payload
    except Exception as hata:
        raise HTTPException(status_code=401, detail="Oturum geçersiz veya süresi dolmuş.") from hata


def kullanici_payload(kullanici: models.Kullanici) -> Dict[str, Any]:
    ciftlik = None
    if kullanici.ciftlik:
        ciftlik = {
            "id": kullanici.ciftlik.id,
            "ad": kullanici.ciftlik.ad,
            "aciklama": kullanici.ciftlik.aciklama,
            "aktif": bool(kullanici.ciftlik.aktif),
            "olusturma_tarihi": kullanici.ciftlik.olusturma_tarihi,
        }
    return {
        "id": kullanici.id,
        "kullanici_adi": kullanici.kullanici_adi,
        "rol": kullanici.rol,
        "ciftlik_id": kullanici.ciftlik_id,
        "aktif": bool(kullanici.aktif),
        "olusturma_tarihi": kullanici.olusturma_tarihi,
        "son_giris": kullanici.son_giris,
        "ciftlik": ciftlik,
    }


def oturum_surumu_kontrol(payload: Dict[str, Any], kullanici: models.Kullanici) -> None:
    if payload.get("sv", 0) != int(kullanici.oturum_surumu or 0):
        raise HTTPException(status_code=401, detail="Oturum iptal edildi. Tekrar giriş yapın.")


def kullanici_sifresini_degistir(kullanici: models.Kullanici, sifre: str) -> None:
    sifre_gucu_kontrol(sifre)
    kullanici.sifre_hash = sifre_hashle(sifre)
    kullanici.oturum_surumu = int(kullanici.oturum_surumu or 0) + 1


def get_current_user(
    authorization: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
) -> models.Kullanici:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Giriş yapılmalıdır.")
    payload = token_coz(authorization.split(" ", 1)[1].strip())
    if payload.get("typ") == "device":
        raise HTTPException(status_code=401, detail="Cihaz tokeniyle işlem yapılamaz; önce oturum yenileyin.")
    kullanici = db.query(models.Kullanici).filter(models.Kullanici.id == payload.get("sub")).first()
    if not kullanici or not kullanici.aktif:
        raise HTTPException(status_code=401, detail="Kullanıcı aktif değil veya bulunamadı.")
    oturum_surumu_kontrol(payload, kullanici)
    return kullanici


def require_admin(kullanici: models.Kullanici = Depends(get_current_user)) -> models.Kullanici:
    if kullanici.rol != "admin":
        raise HTTPException(status_code=403, detail="Bu işlem için admin yetkisi gerekir.")
    return kullanici


def test_temizligi_izinli():
    if (engine.dialect.name != "sqlite" or os.getenv("ALP_SMOKE_TEST") != "1"
            or os.getenv("ALP_ALLOW_TEST_RESET") != "1" or storage_aktif_mi()):
        raise HTTPException(404, "Bu işlem yalnızca açıkça etkinleştirilmiş yerel test ortamında kullanılabilir.")


def giris_denemesini_sinirla(db, kapsam, sinir, *, temizle=False):
    pencere_suresi = 300
    simdi_saniye = int(time.time())
    pencere = simdi_saniye // pencere_suresi
    model = models.GirisDenemePenceresi
    insert = postgres_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    anahtar = hashlib.sha256(kapsam.encode()).hexdigest()
    ekle = insert(model).values(anahtar=anahtar, pencere=pencere, adet=1)
    adet = db.execute(ekle.on_conflict_do_update(
        index_elements=[model.anahtar, model.pencere], set_={"adet": model.adet + 1}
    ).returning(model.adet)).scalar_one()
    if temizle:
        db.query(model).filter(model.pencere < pencere - 1).delete(synchronize_session=False)
    db.commit()
    if adet > sinir:
        logger.warning("Login limit reached.")
        raise HTTPException(429, "Çok fazla giriş denemesi. Biraz bekleyin.",
                            headers={"Retry-After": str(pencere_suresi - simdi_saniye % pencere_suresi)})


def sifre_gucu_kontrol(sifre: str) -> None:
    if not sifre or len(sifre) < 8:
        raise HTTPException(status_code=400, detail="Sifre en az 8 karakter olmalidir.")


def islem_payload(kayit: models.IslemGecmisi) -> Dict[str, Any]:
    return {
        "id": kayit.id,
        "zaman": kayit.zaman,
        "detay": kayit.detay,
        "islem_tipi": kayit.islem_tipi,
        "kullanici_id": kayit.kullanici_id,
        "kullanici_adi": kayit.kullanici_adi,
        "rol": kayit.rol,
        "ciftlik_id": kayit.ciftlik_id,
        "hedef_tipi": kayit.hedef_tipi,
        "hedef_id": kayit.hedef_id,
    }


def audit_kaydi(
    db: Session,
    kullanici: Optional[models.Kullanici],
    islem_tipi: str,
    detay: str,
    *,
    ciftlik_id: Optional[str] = None,
    hedef_tipi: Optional[str] = None,
    hedef_id: Optional[str] = None,
) -> None:
    if kullanici and kullanici.rol != "admin" and not ciftlik_id:
        ciftlik_id = kullanici.ciftlik_id
    db.add(
        models.IslemGecmisi(
            id=yeni_id(),
            zaman=simdi(),
            detay=detay,
            islem_tipi=islem_tipi,
            kullanici_id=kullanici.id if kullanici else None,
            kullanici_adi=kullanici.kullanici_adi if kullanici else None,
            rol=kullanici.rol if kullanici else None,
            ciftlik_id=ciftlik_id,
            hedef_tipi=hedef_tipi,
            hedef_id=hedef_id,
        )
    )


def kullanici_ciftlik_id(kullanici: models.Kullanici, requested_ciftlik_id: Optional[str] = None) -> Optional[str]:
    if kullanici.rol == "admin":
        return requested_ciftlik_id
    if not kullanici.ciftlik_id:
        raise HTTPException(status_code=403, detail="Kullanıcı bir çiftliğe bağlı değil.")
    return kullanici.ciftlik_id


def ciftlik_erisim_kontrol(kullanici: models.Kullanici, ciftlik_id: Optional[str]) -> None:
    if kullanici.rol == "admin":
        return
    if not ciftlik_id or ciftlik_id != kullanici.ciftlik_id:
        raise HTTPException(status_code=403, detail="Bu çiftlik verisine erişim yok.")


def bos_yoksa_none(deger: Any) -> Optional[str]:
    if deger is None:
        return None
    deger = str(deger).strip()
    return deger or None


def metin(deger: Any, *, upper: bool = False) -> str:
    if deger is None:
        return ""
    sonuc = str(deger).strip()
    return sonuc.upper() if upper else sonuc


TURKCE_METIN_ONARIMLARI = {
    "Sa?mal ?nek": "Sa\u011fmal \u0130nek",
    "Sagmal Inek": "Sa\u011fmal \u0130nek",
    "sagmal": "Sa\u011fmal \u0130nek",
    "D?ve": "D\u00fcve",
    "Duve": "D\u00fcve",
    "duve": "D\u00fcve",
    "Kuru ?nek": "Kuru \u0130nek",
    "Kuru Inek": "Kuru \u0130nek",
    "Di?i Buza??": "Di\u015fi Buza\u011f\u0131",
    "Disi Buzagi": "Di\u015fi Buza\u011f\u0131",
    "Erkek Buza??": "Erkek Buza\u011f\u0131",
    "Erkek Buzagi": "Erkek Buza\u011f\u0131",
    "Sat?ld?": "Sat\u0131ld\u0131",
    "Ar?ivli": "Ar\u015fivli",
}


def turkce_metin_onar(deger: Any) -> str:
    sonuc = metin(deger)
    return TURKCE_METIN_ONARIMLARI.get(sonuc, sonuc)


def kupe_arama_temizle(deger: Any) -> str:
    return re.sub(r"[^A-Z0-9]", "", metin(deger, upper=True))


def kupe_arama_rakamlar(deger: Any) -> str:
    return re.sub(r"\D", "", metin(deger))


def resmi_kupe_kisaltma_eslesir(arama: Any, resmi_kupe: Any) -> bool:
    eslesme = re.fullmatch(r"\s*([A-Z]{2})\s+(\d{4,5})\s*", metin(arama, upper=True))
    if not eslesme:
        return False
    resmi_temiz = kupe_arama_temizle(resmi_kupe)
    if not resmi_temiz.startswith(eslesme.group(1)):
        return False
    return eslesme.group(2) in kupe_arama_rakamlar(resmi_temiz)


def hayvan_arama_eslesir(hayvan: models.Hayvan, arama: Any, *, kaynak: str = "normal") -> bool:
    arama_metin = metin(arama, upper=True)
    arama_temiz = kupe_arama_temizle(arama_metin)
    arama_rakam = kupe_arama_rakamlar(arama_metin)
    if not arama_metin:
        return True

    resmi = metin(hayvan.resmi_kupe_no, upper=True)
    ciftlik = metin(hayvan.ciftlik_kupe_no, upper=True)
    ad = metin(hayvan.ad, upper=True)
    kimlikler = [metin(hayvan.id, upper=True), resmi, ciftlik, ad]
    kimlikler = [k for k in kimlikler if k]
    temiz_kimlikler = [kupe_arama_temizle(k) for k in kimlikler]
    ciftlik_rakam = kupe_arama_rakamlar(ciftlik)

    if metin(kaynak, upper=True) == "KAMERA":
        if ciftlik and kupe_eslesme_anahtari(arama_metin) == kupe_eslesme_anahtari(ciftlik):
            return True
        if arama_temiz and kupe_arama_temizle(resmi) and arama_temiz == kupe_arama_temizle(resmi):
            return True
        if len(arama_rakam) >= 6 and ciftlik_rakam and ciftlik_rakam.endswith(arama_rakam[-6:]):
            return True
        return False

    if arama_metin in " ".join(kimlikler):
        return True
    if arama_temiz and any(arama_temiz in temiz for temiz in temiz_kimlikler):
        return True
    if len(arama_rakam) == 6 and ciftlik_rakam.endswith(arama_rakam):
        return True
    if resmi_kupe_kisaltma_eslesir(arama_metin, resmi):
        return True
    return False


def foto_url_mu(deger: Any) -> bool:
    metin_deger = metin(deger)
    return metin_deger.startswith("http://") or metin_deger.startswith("https://")


def storage_aktif_mi() -> bool:
    ayar = os.getenv("ALP_PHOTO_STORAGE_ENABLED", "auto").strip().lower()
    if ayar in {"0", "false", "hayir", "hayır", "kapali", "kapalı", "off"}:
        return False
    aktif = bool(SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY and ALP_PHOTO_BUCKET)
    if ayar in {"1", "true", "evet", "aktif", "on"} and not aktif:
        raise HTTPException(
            status_code=500,
            detail="Foto storage aktif istendi ama SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY veya ALP_PHOTO_BUCKET eksik.",
        )
    return aktif


def foto_data_ayristir(foto: str) -> tuple[str, bytes]:
    raw = metin(foto)
    mime = "image/jpeg"
    if raw.startswith("data:") and "," in raw:
        header, raw = raw.split(",", 1)
        if ";" in header:
            mime = header[5:].split(";", 1)[0] or mime
    try:
        return mime, base64.b64decode(raw, validate=False)
    except Exception as hata:
        raise HTTPException(status_code=400, detail="Fotoğraf verisi okunamadı.") from hata


def fotograf_sikistir(mime: str, data: bytes) -> tuple[str, bytes]:
    if not data:
        raise HTTPException(status_code=400, detail="Boş fotoğraf yüklenemez.")
    if len(data) > ALP_PHOTO_MAX_SOURCE_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Fotoğraf çok büyük. Lütfen {ALP_PHOTO_MAX_SOURCE_MB:g} MB altında fotoğraf seçin.",
        )
    try:
        with Image.open(io.BytesIO(data)) as img:
            if img.width * img.height > 16_000_000 or max(img.size) > 8000:
                raise HTTPException(413, "Fotoğrafın piksel boyutu çok büyük.")
            img = ImageOps.exif_transpose(img)
            if img.mode in {"RGBA", "LA"} or (img.mode == "P" and "transparency" in img.info):
                rgba = img.convert("RGBA")
                arka_plan = Image.new("RGB", rgba.size, (255, 255, 255))
                arka_plan.paste(rgba, mask=rgba.split()[-1])
                img = arka_plan
            else:
                img = img.convert("RGB")
            max_edge = max(320, ALP_PHOTO_COMPRESS_MAX_EDGE)
            img.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
            kalite = max(45, min(95, ALP_PHOTO_COMPRESS_QUALITY))
            son_data = b""
            for deneme_kalite in (kalite, 76, 68, 60):
                buffer = io.BytesIO()
                img.save(buffer, format="JPEG", quality=deneme_kalite, optimize=True, progressive=True)
                son_data = buffer.getvalue()
                if len(son_data) <= ALP_PHOTO_MAX_OUTPUT_BYTES:
                    break
            if len(son_data) > ALP_PHOTO_MAX_OUTPUT_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail="Fotoğraf sıkıştırıldıktan sonra da çok büyük kaldı.",
                )
            return "image/jpeg", son_data
    except HTTPException:
        raise
    except Exception as hata:
        raise HTTPException(status_code=400, detail="Fotoğraf işlenemedi. Lütfen JPEG/PNG/WebP bir görsel seçin.") from hata


def storage_public_url(path: str, version_hash: str = "") -> str:
    bucket = urllib.parse.quote(ALP_PHOTO_BUCKET, safe="")
    quoted_path = urllib.parse.quote(path, safe="/")
    version = f"?v={version_hash[:12]}" if version_hash else ""
    return f"{SUPABASE_URL}/storage/v1/object/public/{bucket}/{quoted_path}{version}"


def storage_signed_url(path: str) -> Optional[str]:
    if not storage_aktif_mi():
        return None
    simdi_ts = time.time()
    cached = STORAGE_SIGNED_URL_CACHE.get(path)
    if cached and cached[1] > simdi_ts + 30:
        return cached[0]
    bucket = urllib.parse.quote(ALP_PHOTO_BUCKET, safe="")
    quoted_path = urllib.parse.quote(path, safe="/")
    sign_url = f"{SUPABASE_URL}/storage/v1/object/sign/{bucket}/{quoted_path}"
    request = urllib.request.Request(
        sign_url,
        data=json.dumps({"expiresIn": ALP_PHOTO_SIGNED_URL_TTL_SECONDS}).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
            "apikey": SUPABASE_SERVICE_ROLE_KEY,
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=ALP_PHOTO_SIGNED_URL_TIMEOUT_SECONDS) as response:
        payload = json.loads(response.read().decode("utf-8") or "{}")
    signed = payload.get("signedURL") or payload.get("signedUrl") or payload.get("signed_url")
    if not signed:
        return None
    signed = str(signed)
    if signed.startswith("http://") or signed.startswith("https://"):
        return signed
    if signed.startswith("/storage/v1"):
        signed = f"{SUPABASE_URL}{signed}"
    elif not (signed.startswith("http://") or signed.startswith("https://")):
        signed = f"{SUPABASE_URL}/storage/v1/{signed.lstrip('/')}"
    STORAGE_SIGNED_URL_CACHE[path] = (
        signed,
        simdi_ts + max(60, ALP_PHOTO_SIGNED_URL_TTL_SECONDS - 60),
    )
    return signed


def storage_goruntuleme_url(path: str) -> Optional[str]:
    if not path:
        return None
    if ALP_PHOTO_BUCKET_PUBLIC:
        return storage_public_url(path)
    try:
        return storage_signed_url(path)
    except Exception as hata:
        print(f"Storage signed URL olusturma hatasi: {hata}")
        return None


def storage_path_from_url(url: str) -> Optional[str]:
    if not foto_url_mu(url):
        return None
    parsed = urllib.parse.urlparse(str(url))
    path = parsed.path or ""
    markers = (
        f"/storage/v1/object/public/{ALP_PHOTO_BUCKET}/",
        f"/storage/v1/object/sign/{ALP_PHOTO_BUCKET}/",
        f"/storage/v1/object/authenticated/{ALP_PHOTO_BUCKET}/",
        f"/storage/v1/object/{ALP_PHOTO_BUCKET}/",
    )
    for marker in markers:
        if marker in path:
            return urllib.parse.unquote(path.split(marker, 1)[1]).strip("/")
    return None


def storage_path_from_ref(ref: Any) -> Optional[str]:
    raw = metin(ref)
    if not raw:
        return None
    if foto_url_mu(raw):
        return storage_path_from_url(raw)
    if raw.startswith("storage://"):
        parca = raw[len("storage://") :]
        if "/" in parca:
            bucket, path = parca.split("/", 1)
            if bucket == ALP_PHOTO_BUCKET:
                return path.strip("/")
        return parca.strip("/")
    if raw.startswith("data:"):
        return None
    if "/" in raw and len(raw) < 260:
        return raw.strip("/")
    return None


def foto_base64_boyutu(foto: Any) -> int:
    if not foto or foto_url_mu(foto) or storage_path_from_ref(foto):
        return 0
    try:
        _, data = foto_data_ayristir(str(foto))
        return len(data)
    except HTTPException:
        return 0


def foto_referanslarini_topla(veri: Dict[str, Any]) -> tuple[List[str], List[str], List[str]]:
    paths: List[str] = []
    urls: List[str] = []
    datas: List[str] = []

    def ekle(foto: Any) -> None:
        deger = metin(foto)
        if not deger:
            return
        path = storage_path_from_ref(deger)
        if path:
            if path not in paths:
                paths.append(path)
            return
        if foto_url_mu(deger):
            if deger not in urls:
                urls.append(deger)
            return
        if deger not in datas:
            datas.append(deger)

    for alan in ("foto_paths", "foto_path", "foto_urls", "foto_url", "foto_datas", "foto_data"):
        deger = veri.get(alan)
        if isinstance(deger, list):
            for foto in deger:
                ekle(foto)
        else:
            ekle(deger)

    kalan = ALP_MAX_PHOTOS_PER_ANIMAL
    paths = paths[:kalan]
    kalan -= len(paths)
    urls = urls[:kalan]
    kalan -= len(urls)
    datas = datas[:kalan]
    return paths, urls, datas


def foto_erisim_kontrol(
    veri: Dict[str, Any],
    kullanici: models.Kullanici,
    *,
    mevcut: Optional[Dict[str, Any]] = None,
) -> None:
    if kullanici.rol == "admin":
        return
    onceki_paths = set(foto_referanslarini_topla(mevcut or {})[0])
    prefix = f"{kupe_arama_temizle(veri.get('ciftlik_id'))}/{kupe_arama_temizle(veri.get('id'))}/"
    for path in foto_referanslarini_topla(veri)[0]:
        if path in onceki_paths:
            continue
        parcalar = urllib.parse.unquote(path).replace("\\\\", "/").split("/")
        if not path.startswith(prefix) or chr(92) in path or any(p in {".", ".."} for p in parcalar):
            raise HTTPException(status_code=403, detail="Bu fotograf yolu bu hayvana ait degil.")


def foto_alanlarini_normalize_et(veri: Dict[str, Any]) -> Dict[str, Any]:
    paths, urls, datas = foto_referanslarini_topla(veri)
    veri["foto_paths"] = paths
    veri["foto_path"] = paths[0] if paths else None
    veri["foto_urls"] = urls
    veri["foto_url"] = veri["foto_urls"][0] if veri["foto_urls"] else None
    veri["foto_datas"] = datas
    veri["foto_data"] = veri["foto_datas"][0] if veri["foto_datas"] else None
    return veri


def foto_goruntuleme_url_ekle(veri: Dict[str, Any], *, include_photo_urls: bool = True) -> Dict[str, Any]:
    sonuc = dict(veri or {})
    paths, urls, datas = foto_referanslarini_topla(sonuc)
    goruntuleme_urls: List[str] = []
    if include_photo_urls:
        for path in paths:
            url = storage_goruntuleme_url(path)
            if url and url not in goruntuleme_urls:
                goruntuleme_urls.append(url)
    sonuc["foto_paths"] = paths
    sonuc["foto_path"] = paths[0] if paths else None
    sonuc["foto_urls"] = (goruntuleme_urls + urls)[:ALP_MAX_PHOTOS_PER_ANIMAL]
    sonuc["foto_url"] = sonuc["foto_urls"][0] if sonuc["foto_urls"] else None
    sonuc["foto_datas"] = datas
    sonuc["foto_data"] = datas[0] if datas else None
    return sonuc


def storage_pathlari(refs: Iterable[str]) -> List[str]:
    paths: List[str] = []
    for ref in refs or []:
        path = storage_path_from_ref(ref)
        if path and path not in paths:
            paths.append(path)
    return paths


def storage_fotograflari_sil(refs: Iterable[str]) -> int:
    if not storage_aktif_mi():
        return 0
    paths = storage_pathlari(refs)
    if not paths:
        return 0
    bucket = urllib.parse.quote(ALP_PHOTO_BUCKET, safe="")
    delete_url = f"{SUPABASE_URL}/storage/v1/object/{bucket}"
    silinen = 0
    for start in range(0, len(paths), 1000):
        grup = paths[start:start + 1000]
        request = urllib.request.Request(
            delete_url,
            data=json.dumps({"prefixes": grup}, ensure_ascii=False).encode("utf-8"),
            method="DELETE",
            headers={
                "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
                "apikey": SUPABASE_SERVICE_ROLE_KEY,
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30):
                silinen += len(grup)
        except Exception as hata:
            print(f"Storage fotograf temizleme hatasi: {hata}")
    return silinen


def storage_dosyalari_listele(prefix: str = "", max_derinlik: int = 8) -> List[str]:
    if not storage_aktif_mi():
        return []
    bucket = urllib.parse.quote(ALP_PHOTO_BUCKET, safe="")
    list_url = f"{SUPABASE_URL}/storage/v1/object/list/{bucket}"
    bulunan: List[str] = []
    gorulen_prefixler: set[str] = set()

    def gez(aktif_prefix: str, derinlik: int) -> None:
        if derinlik > max_derinlik or aktif_prefix in gorulen_prefixler:
            return
        gorulen_prefixler.add(aktif_prefix)
        limit = 1000
        offset = 0
        while True:
            body = {
                "prefix": aktif_prefix,
                "limit": limit,
                "offset": offset,
                "sortBy": {"column": "name", "order": "asc"},
            }
            request = urllib.request.Request(
                list_url,
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                method="POST",
                headers={
                    "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
                    "apikey": SUPABASE_SERVICE_ROLE_KEY,
                    "Content-Type": "application/json",
                },
            )
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    kayitlar = json.loads(response.read().decode("utf-8") or "[]")
            except Exception as hata:
                print(f"Storage listeleme hatasi: {hata}")
                return
            if not isinstance(kayitlar, list) or not kayitlar:
                return
            for kayit in kayitlar:
                if not isinstance(kayit, dict):
                    continue
                ad = metin(kayit.get("name"))
                if not ad:
                    continue
                yol = f"{aktif_prefix.rstrip('/')}/{ad}" if aktif_prefix else ad
                if kayit.get("id") or kayit.get("metadata") or kayit.get("updated_at"):
                    if yol not in bulunan:
                        bulunan.append(yol)
                else:
                    gez(yol, derinlik + 1)
            if len(kayitlar) < limit:
                return
            offset += limit

    gez(prefix.strip("/"), 0)
    return bulunan


def storage_foto_yukle(veri: Dict[str, Any], foto: str, index: int) -> str:
    mime, data = foto_data_ayristir(foto)
    if not data:
        raise HTTPException(status_code=400, detail="Boş fotoğraf yüklenemez.")
    if len(data) > 3 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Fotoğraf çok büyük. Lütfen daha küçük bir fotoğraf seçin.")

    mime, data = fotograf_sikistir(mime, data)

    uzanti = "jpg"
    if "png" in mime:
        uzanti = "png"
    elif "webp" in mime:
        uzanti = "webp"
    version_hash = hashlib.sha256(data).hexdigest()
    ciftlik_id = kupe_arama_temizle(veri.get("ciftlik_id")) or "genel"
    hayvan_id = kupe_arama_temizle(veri.get("id")) or yeni_id(12)
    path = f"{ciftlik_id}/{hayvan_id}/foto-{index}-{version_hash[:12]}.{uzanti}"
    bucket = urllib.parse.quote(ALP_PHOTO_BUCKET, safe="")
    quoted_path = urllib.parse.quote(path, safe="/")
    upload_url = f"{SUPABASE_URL}/storage/v1/object/{bucket}/{quoted_path}"
    request = urllib.request.Request(
        upload_url,
        data=data,
        method="POST",
        headers={
            "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
            "apikey": SUPABASE_SERVICE_ROLE_KEY,
            "Content-Type": mime,
            "Cache-Control": "3600",
            "x-upsert": "true",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            if response.status >= 400:
                raise HTTPException(status_code=502, detail="Fotoğraf storage yüklemesi başarısız oldu.")
    except urllib.error.HTTPError as hata:
        detay = hata.read().decode("utf-8", errors="ignore")[:300]
        raise HTTPException(status_code=502, detail=f"Fotoğraf storage yüklemesi başarısız oldu: {detay}") from hata
    except urllib.error.URLError as hata:
        raise HTTPException(status_code=502, detail=f"Storage bağlantısı kurulamadı: {hata.reason}") from hata
    return path


def fotograflari_storagea_tasi(veri: Dict[str, Any]) -> Dict[str, Any]:
    veri = dict(veri)
    paths, urls, datas = foto_referanslarini_topla(veri)
    if storage_aktif_mi() and datas:
        kalan_slot = ALP_MAX_PHOTOS_PER_ANIMAL - len(paths) - len(urls)
        for index, foto in enumerate(datas[:kalan_slot], start=len(paths) + len(urls) + 1):
            yuklenen_path = storage_foto_yukle(veri, foto, index)
            if yuklenen_path not in paths:
                paths.append(yuklenen_path)
        datas = []
    veri["foto_paths"] = paths[:ALP_MAX_PHOTOS_PER_ANIMAL]
    veri["foto_path"] = veri["foto_paths"][0] if veri["foto_paths"] else None
    veri["foto_urls"] = urls[: max(0, ALP_MAX_PHOTOS_PER_ANIMAL - len(veri["foto_paths"]))]
    veri["foto_url"] = veri["foto_urls"][0] if veri["foto_urls"] else None
    veri["foto_datas"] = datas[: max(0, ALP_MAX_PHOTOS_PER_ANIMAL - len(veri["foto_paths"]) - len(veri["foto_urls"]))]
    veri["foto_data"] = veri["foto_datas"][0] if veri["foto_datas"] else None
    return veri


def veri_json_fotograf_istatistikleri(db: Session) -> Dict[str, Any]:
    database_base64_adet = 0
    storage_url_adet = 0
    tahmini_base64_bytes = 0
    foto_hayvan_adet = 0
    for satir in db.query(models.Hayvan.veri_json).all():
        try:
            veri = json.loads(satir[0] or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        paths, urls, datas = foto_referanslarini_topla(veri if isinstance(veri, dict) else {})
        if paths or urls or datas:
            foto_hayvan_adet += 1
        storage_url_adet += len(paths)
        database_base64_adet += len(datas)
        tahmini_base64_bytes += sum(foto_base64_boyutu(foto) for foto in datas)
    return {
        "fotografli_hayvan": foto_hayvan_adet,
        "storage_url_adet": storage_url_adet,
        "storage_path_adet": storage_url_adet,
        "database_base64_adet": database_base64_adet,
        "database_base64_mb": round(tahmini_base64_bytes / (1024 * 1024), 2),
    }


def database_boyutu_bytes(db: Session) -> Optional[int]:
    try:
        backend = engine.url.get_backend_name()
        if backend.startswith("sqlite"):
            path = engine.url.database
            if path and os.path.exists(path):
                return os.path.getsize(path)
            return None
        return int(db.execute(sql_text("select pg_database_size(current_database())")).scalar() or 0)
    except Exception:
        return None


def parse_tarih(deger: Optional[str], alan: str, *, zorunlu: bool = False) -> Optional[datetime]:
    deger = metin(deger)
    if not deger:
        if zorunlu:
            raise HTTPException(status_code=400, detail=f"{alan} zorunludur.")
        return None
    if deger == "Bilinmiyor":
        return None
    try:
        return datetime.strptime(deger, TARIH_FORMATI)
    except ValueError as hata:
        raise HTTPException(
            status_code=400,
            detail=f"{alan} GG/AA/YYYY formatında olmalıdır.",
        ) from hata


def parse_tarih_sessiz(deger: Optional[str]) -> Optional[datetime]:
    try:
        return parse_tarih(deger, "Tarih")
    except HTTPException:
        return None


def tarih_gelecekte_olamaz(deger: Optional[str], alan: str) -> Optional[datetime]:
    tarih = parse_tarih(deger, alan)
    if tarih and tarih.date() > bugun_tarih():
        raise HTTPException(status_code=400, detail=f"{alan} gelecekte olamaz.")
    return tarih


def parse_zaman_sessiz(deger: Optional[str]) -> Optional[datetime]:
    deger = metin(deger)
    if not deger:
        return None
    for fmt in (ZAMAN_FORMATI, TARIH_FORMATI):
        try:
            return datetime.strptime(deger, fmt)
        except ValueError:
            pass
    try:
        zaman = datetime.fromisoformat(deger.replace("Z", "+00:00"))
        if zaman.tzinfo is not None:
            zaman = zaman.astimezone(APP_TIMEZONE)
        return zaman.replace(tzinfo=None)
    except ValueError:
        return None


def gelen_zaman_daha_eski_mi(gelen_zaman: Optional[str], mevcut_zaman: Optional[str]) -> bool:
    gelen = parse_zaman_sessiz(gelen_zaman)
    mevcut = parse_zaman_sessiz(mevcut_zaman)
    return bool(gelen and mevcut and gelen < mevcut)


def sonraki_surum_zamani(
    mevcut_zaman: Optional[str],
    onerilen_zaman: Optional[str] = None,
) -> str:
    """Kayit surumunu, ayni saniyedeki islemlerde bile monoton ilerletir."""
    mevcut = parse_zaman_sessiz(mevcut_zaman)
    if mevcut and mevcut > simdi_dt() + timedelta(minutes=5):
        mevcut = None
    onerilen = parse_zaman_sessiz(onerilen_zaman)
    aday = (onerilen or simdi_dt()).replace(microsecond=0)
    if mevcut and aday <= mevcut:
        aday = max(simdi_dt(), mevcut + timedelta(seconds=1))
    return aday.strftime(ZAMAN_FORMATI)


def eski_degisim_cakismasi(mevcut_zaman: Optional[str]) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "code": "stale_update",
            "message": "Merkezdeki kayit daha yeni. Cevrimdisi degisiklik otomatik uygulanmadi.",
            "server_updated_at": mevcut_zaman,
        },
    )


def alt_kayit_cakisma_kontrol(
    db_hayvan: models.Hayvan,
    beklenen_son_guncelleme: Optional[str],
) -> None:
    if not beklenen_son_guncelleme:
        return
    beklenen = parse_zaman_sessiz(beklenen_son_guncelleme)
    if not beklenen:
        raise eski_degisim_cakismasi(db_hayvan.son_guncelleme)
    mevcut = parse_zaman_sessiz(db_hayvan.son_guncelleme)
    if beklenen and mevcut and beklenen != mevcut:
        raise eski_degisim_cakismasi(db_hayvan.son_guncelleme)


def hayvan_silme_gecmisi(db: Session):
    return db.query(models.IslemGecmisi).filter(
        models.IslemGecmisi.islem_tipi == "hayvan_sil",
        models.IslemGecmisi.hedef_tipi == "hayvan",
        models.IslemGecmisi.hedef_id.isnot(None),
    )


def silinmis_hayvan_kimligini_kontrol_et(db: Session, hayvan_id: str) -> None:
    if db.get(models.HayvanSilmeKaydi, hayvan_id) or hayvan_silme_gecmisi(db).filter(
        models.IslemGecmisi.hedef_id == hayvan_id
    ).first():
        raise HTTPException(
            status_code=409,
            detail={"code": "animal_deleted",
                    "message": "Bu hayvan merkezde kalici silinmis; eski offline kayit geri yuklenmedi."},
        )


def hayvan_silme_kayitlarini_koru(db: Session, id_sorgusu) -> None:
    # Keep deletion markers independently of the clearable activity feed.
    tablo = models.HayvanSilmeKaydi.__table__
    insert = postgres_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    kaynak = id_sorgusu.distinct().subquery()
    kaynak_id = next(iter(kaynak.c))
    kaynak_sorgu = db.query(kaynak_id).filter(kaynak_id.isnot(None))
    db.execute(insert(tablo).from_select(
        ["hayvan_id"], kaynak_sorgu.statement,
    ).on_conflict_do_nothing(index_elements=[tablo.c.hayvan_id]))


def eski_hayvan_silmelerini_koru(db: Session, ciftlik_id: Optional[str] = None) -> None:
    sorgu = hayvan_silme_gecmisi(db)
    if ciftlik_id:
        sorgu = sorgu.filter(models.IslemGecmisi.ciftlik_id == ciftlik_id)
    hayvan_silme_kayitlarini_koru(db, sorgu.with_entities(models.IslemGecmisi.hedef_id))


def yas_gun_hesapla(veri: Dict[str, Any]) -> int:
    dogum_tarihi = parse_tarih(veri.get("dogum_tarihi"), "Doğum tarihi")
    if dogum_tarihi:
        return max((simdi_dt() - dogum_tarihi).days, 0)
    if veri.get("yas_gun") is not None:
        try:
            return max(int(veri.get("yas_gun") or 0), 0)
        except (TypeError, ValueError):
            return 0
    yil = int(veri.get("yas_yil") or 0)
    ay = int(veri.get("yas_ay") or 0)
    return max((yil * 365) + (ay * 30), 0)


def normalize_tohumlama(veri: Dict[str, Any], *, yeni: bool = False) -> Dict[str, Any]:
    sonuc = dict(veri or {})
    if yeni:
        sonuc["id"] = sonuc.get("id") or yeni_id(12)
    sonuc["tarih"] = metin(sonuc.get("tarih"))
    tohumlama_tarihi = parse_tarih(sonuc.get("tarih"), "Tohumlama tarihi", zorunlu=True)
    if tohumlama_tarihi and tohumlama_tarihi.date() > bugun_tarih():
        raise HTTPException(status_code=400, detail="Tohumlama tarihi gelecekte olamaz.")
    sonuc["sekil"] = metin(sonuc.get("sekil")) or None
    sonuc["suni_isim"] = metin(sonuc.get("suni_isim")) or ""
    sonuc["veteriner"] = bos_yoksa_none(sonuc.get("veteriner"))
    if sonuc.get("kontrol_tarihi"):
        parse_tarih(sonuc.get("kontrol_tarihi"), "Kontrol tarihi")
    sonuc["kontrol_tarihi"] = bos_yoksa_none(sonuc.get("kontrol_tarihi"))
    sonuc["gebelik_suresi"] = int(sonuc.get("gebelik_suresi") or 283)
    return sonuc


def normalize_asi(veri: Dict[str, Any], *, yeni: bool = False) -> Dict[str, Any]:
    sonuc = dict(veri or {})
    if yeni:
        sonuc["id"] = sonuc.get("id") or yeni_id(12)
    sonuc["ad"] = metin(sonuc.get("ad"))
    if not sonuc["ad"]:
        raise HTTPException(status_code=400, detail="Aşı/prosedür adı zorunludur.")
    sonuc["tarih"] = metin(sonuc.get("tarih"))
    parse_tarih(sonuc.get("tarih"), "Aşı/prosedür tarihi", zorunlu=True)
    asi_tarihi = parse_tarih_sessiz(sonuc.get("tarih"))
    if asi_tarihi and asi_tarihi.date() > bugun_tarih():
        raise HTTPException(status_code=400, detail="Aşı/prosedür uygulama tarihi gelecekte olamaz.")
    if sonuc.get("sonraki_tarih"):
        sonraki_tarih = parse_tarih(sonuc.get("sonraki_tarih"), "Sonraki tarih")
        if asi_tarihi and sonraki_tarih and sonraki_tarih < asi_tarihi:
            raise HTTPException(
                status_code=400,
                detail="Sonraki tarih uygulama tarihinden önce olamaz.",
            )
    sonuc["sonraki_tarih"] = bos_yoksa_none(sonuc.get("sonraki_tarih"))
    sonuc["not"] = sonuc.pop("not_", sonuc.get("not", "")) or ""
    return sonuc


def alt_kayit_olusturma_izi(kayitlar, yeni, kullanici):
    iz = hashlib.sha256(json.dumps([kullanici.id, yeni], sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    for mevcut in kayitlar or []:
        if mevcut.get("id") != yeni["id"]:
            continue
        if mevcut.get("_olusturma_izi") == iz and mevcut.get("_olusturma_surumu"):
            return iz, mevcut
        raise HTTPException(409, "Bu kayıt kimliği zaten kullanılıyor.")
    return iz, None


def normalize_dogum(veri: Dict[str, Any], *, yeni: bool = False) -> Dict[str, Any]:
    sonuc = dict(veri or {})
    if yeni:
        sonuc["id"] = sonuc.get("id") or yeni_id(12)
    sonuc["tarih"] = metin(sonuc.get("tarih"))
    parse_tarih(sonuc.get("tarih"), "Doğum tarihi", zorunlu=True)
    dogum_tarihi = parse_tarih_sessiz(sonuc.get("tarih"))
    if dogum_tarihi and dogum_tarihi.date() > bugun_tarih():
        raise HTTPException(status_code=400, detail="Doğum tarihi gelecekte olamaz.")
    if sonuc.get("laktasyon_bitis_tarihi"):
        parse_tarih(sonuc.get("laktasyon_bitis_tarihi"), "Laktasyon bitiş tarihi")
        if dogum_tarihi:
            bitis_tarihi = parse_tarih_sessiz(sonuc.get("laktasyon_bitis_tarihi"))
            if bitis_tarihi and bitis_tarihi < dogum_tarihi:
                raise HTTPException(
                    status_code=400,
                    detail="Laktasyon bitiş tarihi doğum tarihinden önce olamaz.",
                )
    yavrular = []
    for yavru in sonuc.get("yavrular") or []:
        resmi = metin(yavru.get("resmi_kupe_no"), upper=True)
        ciftlik = metin(yavru.get("ciftlik_kupe_no"), upper=True)
        eski_kupe = metin(yavru.get("kupe"), upper=True)
        if not resmi and not ciftlik and eski_kupe:
            resmi = eski_kupe
        yavrular.append(
            {
                **dict(yavru),
                "kupe": ciftlik or resmi or eski_kupe,
                "resmi_kupe_no": resmi,
                "ciftlik_kupe_no": ciftlik,
                "cins": metin(yavru.get("cins")) or "Bilinmiyor",
            }
        )
    sonuc["yavrular"] = yavrular
    sonuc["laktasyon_bitis_tarihi"] = bos_yoksa_none(sonuc.get("laktasyon_bitis_tarihi"))
    sonuc["not"] = sonuc.pop("not_", sonuc.get("not", "")) or ""
    return sonuc


def normalize_hayvan(veri: Dict[str, Any], *, hayvan_id: Optional[str] = None) -> Dict[str, Any]:
    sonuc = dict(veri or {})
    sonuc["id"] = metin(sonuc.get("id") or hayvan_id) or yeni_id()
    sonuc["ciftlik_id"] = bos_yoksa_none(sonuc.get("ciftlik_id"))
    sonuc["ciftlik_ad"] = bos_yoksa_none(sonuc.get("ciftlik_ad"))

    eski_kupe = metin(sonuc.get("kupe_no"), upper=True)
    resmi = metin(sonuc.get("resmi_kupe_no"), upper=True)
    ciftlik = metin(sonuc.get("ciftlik_kupe_no"), upper=True)
    if not resmi and not ciftlik and eski_kupe and eski_kupe not in {"BILINMIYOR", "BİLİNMİYOR"}:
        ciftlik = eski_kupe

    sonuc["resmi_kupe_no"] = resmi
    sonuc["ciftlik_kupe_no"] = ciftlik
    sonuc["kupe_no"] = ciftlik or resmi or eski_kupe or sonuc["id"]
    sonuc["dogum_tarihi"] = metin(sonuc.get("dogum_tarihi"))
    if sonuc["dogum_tarihi"]:
        parse_tarih(sonuc["dogum_tarihi"], "Doğum tarihi")

    sonuc["cins"] = turkce_metin_onar(sonuc.get("cins")) or "Bilinmiyor"
    sonuc["irk"] = turkce_metin_onar(sonuc.get("irk"))
    sonuc["ad"] = bos_yoksa_none(sonuc.get("ad"))
    sonuc["anne_kupe"] = metin(sonuc.get("anne_kupe"), upper=True)
    sonuc["kayit_tarihi"] = metin(sonuc.get("kayit_tarihi")) or simdi()
    sonuc["yas_gun"] = yas_gun_hesapla(sonuc)
    sonuc["yas_yil"] = sonuc["yas_gun"] // 365
    sonuc["yas_ay"] = (sonuc["yas_gun"] % 365) // 30
    sonuc["durum"] = turkce_metin_onar(sonuc.get("durum") or sonuc.get("durum_notu")) or "Bilinmiyor"
    sonuc["durum_notu"] = sonuc["durum"]
    sonuc["ek_notlar"] = bos_yoksa_none(sonuc.get("ek_notlar"))
    sonuc["gebe_mi"] = bool(sonuc.get("gebe_mi", False))
    sonuc["gebelik_tarihi"] = bos_yoksa_none(sonuc.get("gebelik_tarihi"))
    if sonuc["gebelik_tarihi"]:
        parse_tarih(sonuc["gebelik_tarihi"], "Gebelik tarihi")
    sonuc["aktif_tohumlama_id"] = bos_yoksa_none(sonuc.get("aktif_tohumlama_id"))
    sonuc["olu"] = bool(sonuc.get("olu", False))
    sonuc["olum_tarihi"] = bos_yoksa_none(sonuc.get("olum_tarihi"))
    if sonuc["olum_tarihi"]:
        parse_tarih(sonuc["olum_tarihi"], "Ölüm tarihi")
    sonuc["kesildi"] = bool(sonuc.get("kesildi", False))
    sonuc["kesim_tarihi"] = bos_yoksa_none(sonuc.get("kesim_tarihi"))
    kesim_bilgisi = sonuc.get("kesim_bilgisi") or {}
    if not kesim_bilgisi and sonuc["kesim_tarihi"]:
        kesim_bilgisi = {"tarih": sonuc["kesim_tarihi"]}
    if kesim_bilgisi.get("tarih"):
        parse_tarih(kesim_bilgisi.get("tarih"), "Kesim tarihi")
    sonuc["kesim_bilgisi"] = kesim_bilgisi or None
    sonuc["satildi"] = bool(sonuc.get("satildi", False))
    sonuc["satis_tarihi"] = bos_yoksa_none(sonuc.get("satis_tarihi"))
    satis_bilgisi = sonuc.get("satis_bilgisi") or {}
    if not satis_bilgisi and sonuc["satis_tarihi"]:
        satis_bilgisi = {"tarih": sonuc["satis_tarihi"]}
    if satis_bilgisi.get("tarih"):
        parse_tarih(satis_bilgisi.get("tarih"), "Satış tarihi")
    sonuc["satis_bilgisi"] = satis_bilgisi or None
    if sonuc["satildi"]:
        sonuc["durum"] = "Satıldı"
        sonuc["durum_notu"] = "Satıldı"
    sonuc["arsivli"] = bool(sonuc.get("arsivli", False))
    sonuc["arsiv_tarihi"] = bos_yoksa_none(sonuc.get("arsiv_tarihi"))
    if sonuc["arsiv_tarihi"]:
        parse_tarih(sonuc["arsiv_tarihi"], "Arşiv tarihi")
    if sonuc["satildi"] or sonuc["arsivli"] or sonuc["olu"] or sonuc["kesildi"]:
        sonuc["gebe_mi"] = False
        sonuc["gebelik_tarihi"] = None
        sonuc["aktif_tohumlama_id"] = None
    foto_alanlarini_normalize_et(sonuc)
    for alan, etiket in [
        ("dogum_tarihi", "Doğum tarihi"),
        ("gebelik_tarihi", "Gebelik tarihi"),
        ("olum_tarihi", "Ölüm tarihi"),
        ("satis_tarihi", "Satış tarihi"),
        ("arsiv_tarihi", "Arşiv tarihi"),
    ]:
        tarih = parse_tarih_sessiz(sonuc.get(alan))
        if tarih and tarih.date() > bugun_tarih():
            raise HTTPException(status_code=400, detail=f"{etiket} gelecekte olamaz.")
    kesim_tarihi = parse_tarih_sessiz((sonuc.get("kesim_bilgisi") or {}).get("tarih"))
    if kesim_tarihi and kesim_tarihi.date() > bugun_tarih():
        raise HTTPException(status_code=400, detail="Kesim tarihi gelecekte olamaz.")
    sonuc["son_guncelleme"] = metin(sonuc.get("son_guncelleme")) or simdi()
    tohumlamalar = []
    for index, tohumlama in enumerate(sonuc.get("tohumlamalar") or []):
        kayit = normalize_tohumlama(tohumlama)
        kayit["id"] = kayit.get("id") or stabil_alt_kayit_id(sonuc["id"], "tohumlama", index, kayit)
        tohumlamalar.append(kayit)
    sonuc["tohumlamalar"] = tohumlamalar

    dogumlar = []
    for index, dogum in enumerate(sonuc.get("dogumlar") or []):
        kayit = normalize_dogum(dogum)
        kayit["id"] = kayit.get("id") or stabil_alt_kayit_id(sonuc["id"], "dogum", index, kayit)
        dogumlar.append(kayit)
    sonuc["dogumlar"] = dogumlar

    asi_prosedurler = []
    for index, asi in enumerate(sonuc.get("asi_prosedurler") or []):
        kayit = normalize_asi(asi)
        kayit["id"] = kayit.get("id") or stabil_alt_kayit_id(sonuc["id"], "asi", index, kayit)
        asi_prosedurler.append(kayit)
    sonuc["asi_prosedurler"] = asi_prosedurler
    return normalize_yasam_dongusu(sonuc, bugun_tarih())


def db_hayvandan_payload(h: models.Hayvan, *, include_photo_urls: bool = True) -> Dict[str, Any]:
    if h.veri_json:
        try:
            veri = json.loads(h.veri_json)
            if isinstance(veri, dict):
                veri["ciftlik_id"] = h.ciftlik_id or veri.get("ciftlik_id")
                if h.ciftlik:
                    veri["ciftlik_ad"] = h.ciftlik.ad
                return foto_goruntuleme_url_ekle(
                    normalize_hayvan(veri, hayvan_id=h.id),
                    include_photo_urls=include_photo_urls,
                )
        except json.JSONDecodeError:
            pass

    tohumlamalar = [
        {
            "id": t.id,
            "hayvan_id": h.id,
            "tarih": t.tarih,
            "sekil": t.sekil,
            "suni_isim": t.suni_isim,
            "gebe_mi": t.gebe_mi,
            "kontrol_tarihi": t.kontrol_tarihi,
            "gebelik_suresi": 283,
        }
        for t in h.tohumlamalar
    ]
    asi_prosedurler = [
        {
            "id": a.id,
            "hayvan_id": h.id,
            "ad": a.ad,
            "tarih": a.tarih,
            "sonraki_tarih": a.sonraki_tarih,
            "not": a.not_,
        }
        for a in h.asi_prosedurler
    ]
    son_tohumlama = max(
        enumerate(tohumlamalar),
        key=lambda item: _tohumlama_sira_anahtari(item[1], item[0]),
    )[1] if tohumlamalar else None
    aktif_tohumlama = son_tohumlama if son_tohumlama and son_tohumlama.get("gebe_mi") is True else None
    yas_gun = (h.yas_yil or 0) * 365 + (h.yas_ay or 0) * 30
    return foto_goruntuleme_url_ekle(normalize_hayvan(
        {
            "id": h.id,
            "ciftlik_id": h.ciftlik_id,
            "ciftlik_ad": h.ciftlik.ad if h.ciftlik else None,
            "kupe_no": h.ciftlik_kupe_no or h.resmi_kupe_no or h.id,
            "resmi_kupe_no": h.resmi_kupe_no or "",
            "ciftlik_kupe_no": h.ciftlik_kupe_no or "",
            "ad": h.ad,
            "dogum_tarihi": h.dogum_tarihi or "",
            "cins": h.cins or "Bilinmiyor",
            "cinsiyet": h.cinsiyet,
            "yas_gun": yas_gun,
            "durum": h.durum_notu or "",
            "durum_notu": h.durum_notu or "",
            "ek_notlar": h.ek_notlar,
            "gebe_mi": aktif_tohumlama is not None,
            "gebelik_tarihi": aktif_tohumlama.get("tarih") if aktif_tohumlama else None,
            "aktif_tohumlama_id": aktif_tohumlama.get("id") if aktif_tohumlama else None,
            "olu": bool(h.olu),
            "olum_tarihi": h.olum_tarihi,
            "kesildi": bool(h.kesildi),
            "kesim_tarihi": h.kesim_tarihi,
            "kesim_bilgisi": {"tarih": h.kesim_tarihi} if h.kesim_tarihi else None,
            "satildi": h.durum_notu == "Satıldı",
            "satis_tarihi": None,
            "satis_bilgisi": None,
            "arsivli": bool(h.arsivli),
            "arsiv_tarihi": h.arsiv_tarihi,
            "son_guncelleme": h.son_guncelleme or "",
            "tohumlamalar": tohumlamalar,
            "dogumlar": [],
            "asi_prosedurler": asi_prosedurler,
        },
        hayvan_id=h.id,
    ), include_photo_urls=include_photo_urls)


def db_hayvana_yaz(db: Session, db_hayvan: models.Hayvan, veri: Dict[str, Any]) -> models.Hayvan:
    veri = normalize_hayvan(veri, hayvan_id=db_hayvan.id)
    veri = normalize_hayvan(fotograflari_storagea_tasi(veri), hayvan_id=db_hayvan.id)
    try:
        eski_veri = json.loads(db_hayvan.veri_json or "{}")
    except (TypeError, ValueError):
        eski_veri = {}
    if isinstance(eski_veri, dict):
        if eski_veri.get("_olusturma_surumu"):
            veri["_olusturma_surumu"] = eski_veri["_olusturma_surumu"]
        for liste in ("asi_prosedurler", "tohumlamalar", "dogumlar"):
            eskiler = {k.get("id"): k for k in eski_veri.get(liste) or [] if isinstance(k, dict)}
            for kayit in veri[liste]:
                onceki = eskiler.get(kayit.get("id"), {})
                for alan in ("_olusturma_izi", "_olusturma_surumu", "_olusturma_yavru_surumleri"):
                    if onceki.get(alan):
                        kayit[alan] = onceki[alan]
        eski_dogumlar = {d.get("id"): d for d in eski_veri.get("dogumlar") or [] if isinstance(d, dict)}
        for dogum in veri["dogumlar"]:
            onceki = eski_dogumlar.get(dogum.get("id"), {})
            if dogum.get("tarih") == onceki.get("tarih") and onceki.get("_otomatik_onceki_durum"):
                dogum.setdefault("_otomatik_onceki_durum", onceki["_otomatik_onceki_durum"])
    yas_gun = int(veri.get("yas_gun") or 0)
    kesim_bilgisi = veri.get("kesim_bilgisi") or {}

    db_hayvan.id = veri["id"]
    db_hayvan.ciftlik_id = veri.get("ciftlik_id")
    db_hayvan.resmi_kupe_no = bos_yoksa_none(veri.get("resmi_kupe_no"))
    db_hayvan.ciftlik_kupe_no = bos_yoksa_none(veri.get("ciftlik_kupe_no"))
    db_hayvan.ad = bos_yoksa_none(veri.get("ad"))
    db_hayvan.yas_yil = yas_gun // 365
    db_hayvan.yas_ay = (yas_gun % 365) // 30
    db_hayvan.cins = veri.get("cins") or "Bilinmiyor"
    db_hayvan.cinsiyet = veri.get("cinsiyet") or ("Erkek" if db_hayvan.cins in ERKEK_CINSLER else "Dişi")
    db_hayvan.durum_notu = veri.get("durum") or ""
    db_hayvan.dogum_tarihi = bos_yoksa_none(veri.get("dogum_tarihi"))
    db_hayvan.ek_notlar = bos_yoksa_none(veri.get("ek_notlar"))
    db_hayvan.olu = bool(veri.get("olu", False))
    db_hayvan.kesildi = bool(veri.get("kesildi", False))
    db_hayvan.arsivli = bool(veri.get("arsivli", False))
    db_hayvan.olum_tarihi = bos_yoksa_none(veri.get("olum_tarihi"))
    db_hayvan.kesim_tarihi = bos_yoksa_none(kesim_bilgisi.get("tarih") or veri.get("kesim_tarihi"))
    db_hayvan.arsiv_tarihi = bos_yoksa_none(veri.get("arsiv_tarihi"))
    db_hayvan.son_guncelleme = bos_yoksa_none(veri.get("son_guncelleme"))
    db_hayvan.veri_json = json.dumps(veri, ensure_ascii=False)

    db.query(models.Tohumlama).filter(models.Tohumlama.hayvan_id == db_hayvan.id).delete()
    for t in veri.get("tohumlamalar") or []:
        db.add(
            models.Tohumlama(
                id=t.get("id") or yeni_id(12),
                hayvan_id=db_hayvan.id,
                tarih=t.get("tarih") or "",
                sekil=t.get("sekil") or "",
                suni_isim=t.get("suni_isim") or "",
                gebe_mi=t.get("gebe_mi"),
                kontrol_tarihi=t.get("kontrol_tarihi"),
            )
        )

    db.query(models.AsiProsedur).filter(models.AsiProsedur.hayvan_id == db_hayvan.id).delete()
    for a in veri.get("asi_prosedurler") or []:
        db.add(
            models.AsiProsedur(
                id=a.get("id") or yeni_id(12),
                hayvan_id=db_hayvan.id,
                ad=a.get("ad") or "",
                tarih=a.get("tarih") or "",
                sonraki_tarih=a.get("sonraki_tarih"),
                not_=a.get("not") or "",
            )
        )
    return db_hayvan


def hayvan_bul(db: Session, ref: str, kullanici: Optional[models.Kullanici] = None, *, yazma: bool = False) -> models.Hayvan:
    ref_metin = metin(ref)
    sorgu = db.query(models.Hayvan)
    if kullanici and kullanici.rol != "admin":
        sorgu = sorgu.filter(models.Hayvan.ciftlik_id == kullanici.ciftlik_id)
    kesin = sorgu.with_for_update() if yazma else sorgu
    hayvan = kesin.filter(models.Hayvan.id == ref_metin).first()
    if hayvan:
        return hayvan
    ref_kupe = kupe_eslesme_anahtari(ref_metin)
    eslesenler = kupe_eslesen_idler(sorgu, {ref_kupe}, limit=2)
    if len(eslesenler) > 1:
        raise HTTPException(409, "Bu küpe birden fazla hayvana ait. Çiftlikten doğru hayvanı seçin.")
    hayvan = kesin.filter(models.Hayvan.id == eslesenler[0]).first() if eslesenler else None
    if hayvan and kullanici:
        ciftlik_erisim_kontrol(kullanici, hayvan.ciftlik_id)
    if not hayvan:
        raise HTTPException(status_code=404, detail="Hayvan bulunamadı.")
    return hayvan


def ciftlik_bul(db: Session, ciftlik_id: str) -> models.Ciftlik:
    ciftlik = db.query(models.Ciftlik).filter(models.Ciftlik.id == ciftlik_id).first()
    if not ciftlik:
        raise HTTPException(status_code=404, detail="Çiftlik bulunamadı.")
    return ciftlik


def hayvan_sorgusu_scope(db: Session, kullanici: models.Kullanici, ciftlik_id: Optional[str] = None):
    sorgu = db.query(models.Hayvan)
    hedef_ciftlik_id = kullanici_ciftlik_id(kullanici, ciftlik_id)
    if hedef_ciftlik_id:
        sorgu = sorgu.filter(models.Hayvan.ciftlik_id == hedef_ciftlik_id)
    return sorgu


def kupe_cakismasi_kontrol(
    db: Session,
    veri: Dict[str, Any],
    *,
    haric_id: Optional[str] = None,
    ciftlik_id: Optional[str] = None,
) -> None:
    kupeler = {kupe_eslesme_anahtari(veri.get(k)) for k in ("resmi_kupe_no", "ciftlik_kupe_no")} - {""}
    if not kupeler:
        raise HTTPException(status_code=400, detail="En az bir küpe numarası girilmelidir.")
    sorgu = db.query(models.Hayvan)
    if haric_id:
        sorgu = sorgu.filter(models.Hayvan.id != haric_id)
    if ciftlik_id:
        sorgu = sorgu.filter(models.Hayvan.ciftlik_id == ciftlik_id)
    if kupe_eslesen_idler(sorgu, kupeler, limit=1):
        raise HTTPException(status_code=400, detail="Bu küpe numarası çiftlikte zaten kayıtlı.")


def hayvan_kimlik_yazma_kilidi(db: Session) -> None:
    # Both tag columns share one namespace. Serialize checks and writes,
    # including multi-animal transactions, across API workers.
    connection = db.connection()
    if connection.dialect.name == "postgresql":
        connection.execute(sql_text("SELECT pg_advisory_xact_lock(414701, 1)"))
    elif connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def kupe_eslesme_anahtari(deger: Any) -> str:
    return re.sub(r"\s+", "", metin(deger, upper=True))


def kupe_eslesen_idler(sorgu, kupeler, *, limit):
    sonuc = []
    for kimlik, resmi, ciftlik in sorgu.with_entities(
        models.Hayvan.id, models.Hayvan.resmi_kupe_no, models.Hayvan.ciftlik_kupe_no,
    ).yield_per(250):
        if any(kupe_eslesme_anahtari(k) in kupeler for k in (resmi, ciftlik) if k):
            sonuc.append(kimlik)
            if len(sonuc) == limit:
                break
    return sonuc


def hayvan_kupe_anahtarlari(veri: Dict[str, Any]) -> set[str]:
    return {
        anahtar
        for anahtar in (
            kupe_eslesme_anahtari(veri.get("resmi_kupe_no")),
            kupe_eslesme_anahtari(veri.get("ciftlik_kupe_no")),
            kupe_eslesme_anahtari(veri.get("kupe_no")),
        )
        if anahtar
    }


def yavru_kupe_anahtarlari(yavru: Dict[str, Any]) -> set[str]:
    return {
        anahtar
        for anahtar in (
            kupe_eslesme_anahtari(yavru.get("hayvan_id")),
            kupe_eslesme_anahtari(yavru.get("id")),
            kupe_eslesme_anahtari(yavru.get("kupe")),
            kupe_eslesme_anahtari(yavru.get("resmi_kupe_no")),
            kupe_eslesme_anahtari(yavru.get("ciftlik_kupe_no")),
        )
        if anahtar
    }


def dogum_kaydi_otomatik_yavru_baglantisi_mi(dogum: Dict[str, Any]) -> bool:
    not_metni = metin(dogum.get("not")).lower()
    return "anne" in not_metni and "otomatik" in not_metni


def yavru_baglantisi_eslesir(yavru, cocuk_id, anahtarlar):
    referans = metin(yavru.get("hayvan_id"))
    return referans == cocuk_id if referans else bool(anahtarlar & yavru_kupe_anahtarlari(yavru))


def silinen_hayvan_dogum_referanslarini_temizle(
    db: Session,
    silinen_id: str,
    silinen_veri: Dict[str, Any],
    ciftlik_id: Optional[str],
) -> int:
    if not ciftlik_id:
        return 0
    silinen_anahtarlar = hayvan_kupe_anahtarlari(silinen_veri) | {kupe_eslesme_anahtari(silinen_id)}
    silinen_anahtarlar = {anahtar for anahtar in silinen_anahtarlar if anahtar}
    if not silinen_anahtarlar:
        return 0

    temizlenen_yavru = 0
    adaylar = db.query(models.Hayvan).filter(
        models.Hayvan.ciftlik_id == ciftlik_id,
        models.Hayvan.id != silinen_id,
    ).all()
    for anne_db in adaylar:
        anne_veri = db_hayvandan_payload(anne_db, include_photo_urls=False)
        dogumlar = anne_veri.get("dogumlar") or []
        if not dogumlar:
            continue

        degisti = False
        yeni_dogumlar = []
        for dogum in dogumlar:
            dogum_kopya = dict(dogum or {})
            yavrular = dogum_kopya.get("yavrular") or []
            if not yavrular:
                yeni_dogumlar.append(dogum_kopya)
                continue

            kalan_yavrular = []
            for yavru in yavrular:
                hayvan_id = metin((yavru or {}).get("hayvan_id"))
                eslesiyor = (hayvan_id == silinen_id if hayvan_id else
                             silinen_anahtarlar.intersection(yavru_kupe_anahtarlari(yavru)))
                if eslesiyor:
                    temizlenen_yavru += 1
                    degisti = True
                    continue
                kalan_yavrular.append(yavru)

            dogum_kopya["yavrular"] = kalan_yavrular
            if not kalan_yavrular and dogum_kaydi_otomatik_yavru_baglantisi_mi(dogum_kopya):
                continue
            yeni_dogumlar.append(dogum_kopya)

        if degisti:
            anne_veri["dogumlar"] = yeni_dogumlar
            anne_veri["son_guncelleme"] = sonraki_surum_zamani(anne_db.son_guncelleme)
            db_hayvana_yaz(db, anne_db, anne_veri)

    return temizlenen_yavru


def annenin_dogum_kaydina_yavru_ekle(
    db: Session,
    cocuk_db: models.Hayvan,
    cocuk_veri: Dict[str, Any],
    onceki: Optional[Dict[str, Any]] = None,
) -> bool:
    anne_kupe = kupe_eslesme_anahtari(cocuk_veri.get("anne_kupe"))
    ciftlik_id = cocuk_veri.get("ciftlik_id")
    if (not anne_kupe or not ciftlik_id) and not (onceki or {}).get("anne_kupe"):
        return False

    ciftlikler = {i for i in (ciftlik_id, (onceki or {}).get("ciftlik_id")) if i}
    olasi_anneler = db.query(models.Hayvan).filter(
        models.Hayvan.ciftlik_id.in_(ciftlikler), models.Hayvan.id != cocuk_db.id
    ).order_by(models.Hayvan.id).all()
    anahtarlar = hayvan_kupe_anahtarlari(onceki or cocuk_veri) | {kupe_eslesme_anahtari(cocuk_db.id)}
    anne_id, etkilenenler = None, []
    for aday in olasi_anneler:
        aday_veri = db_hayvandan_payload(aday, include_photo_urls=False)
        if aday.ciftlik_id == ciftlik_id and anne_kupe in hayvan_kupe_anahtarlari(aday_veri):
            if anne_id:
                raise HTTPException(409, "Anne küpesi birden fazla hayvana ait. Anne kaydını doğrulayın.")
            anne_id = aday.id
        if (aday.id == anne_id or (onceki and any(
            yavru_baglantisi_eslesir(y, cocuk_db.id, anahtarlar)
            for d in aday_veri.get("dogumlar") or [] for y in d.get("yavrular") or []
        ))):
            etkilenenler.append(aday.id)

    yavru = {
        "id": cocuk_db.id, "hayvan_id": cocuk_db.id,
        "kupe": cocuk_veri.get("kupe_no") or cocuk_db.id,
        "resmi_kupe_no": cocuk_veri.get("resmi_kupe_no") or "",
        "ciftlik_kupe_no": cocuk_veri.get("ciftlik_kupe_no") or "",
        "cins": cocuk_veri.get("cins") or "Bilinmiyor",
    }
    baglandi = False
    for kimlik in etkilenenler:
        anne_db = db.query(models.Hayvan).filter_by(id=kimlik).with_for_update().populate_existing().one()
        anne_veri = db_hayvandan_payload(anne_db, include_photo_urls=False)
        dogumlar = anne_veri.get("dogumlar") or []
        onceki_dogumlar = copy.deepcopy(dogumlar)
        hedef = None
        durum_geri_al = None
        dogum_durumu_degisti = False
        if kimlik == anne_id:
            if anne_veri.get("cinsiyet") == "Erkek" or anne_veri.get("cins") in ERKEK_CINSLER:
                raise HTTPException(400, "Anne küpesi dişi bir hayvana ait olmalıdır.")
            tarih = parse_tarih(cocuk_veri.get("dogum_tarihi"), "Yavru doğum tarihi", zorunlu=True)
            if tarih is None:
                raise HTTPException(400, "Anne bağlantısı için yavrunun doğum tarihi gereklidir.")
            anne_dogum_tarihini_kontrol(anne_veri, tarih)
            ayni_gun = [d for d in dogumlar if parse_tarih_sessiz(d.get("tarih")) == tarih]
            hedef = next((d for d in ayni_gun if not dogum_kaydi_otomatik_yavru_baglantisi_mi(d)),
                         ayni_gun[0] if ayni_gun else None)
            if hedef is None and onceki:
                hedef = next((d for d in dogumlar if len(d.get("yavrular") or []) == 1
                              and yavru_baglantisi_eslesir(d["yavrular"][0], cocuk_db.id, anahtarlar)), None)
                if hedef is not None:
                    durum_geri_al = hedef.pop("_otomatik_onceki_durum", None)
                    hedef["tarih"] = tarih.strftime(TARIH_FORMATI)
            yeni_dogum = hedef is None
            if yeni_dogum:
                hedef = normalize_dogum({
                    "tarih": tarih.strftime(TARIH_FORMATI),
                    "not": "Yeni hayvan kaydindaki anne kupesi eslesmesiyle otomatik olusturuldu.",
                }, yeni=True)
                dogumlar.append(hedef)
            gebelik = parse_tarih_sessiz(anne_veri.get("gebelik_tarihi"))
            if (yeni_dogum and hayvan_aktif_mi(anne_veri) and tarih.date() == bugun_tarih()
                    and (not gebelik or tarih >= gebelik)):
                hedef["_otomatik_onceki_durum"] = {
                    alan: anne_veri.get(alan) for alan in
                    ("gebe_mi", "gebelik_tarihi", "aktif_tohumlama_id", "cins", "durum", "durum_notu")
                }
                dogum_sonrasi_durum(anne_veri)
                dogum_durumu_degisti = True
            baglandi = True

        kalan = []
        for dogum in dogumlar:
            yavrular = dogum.get("yavrular") or []
            digerleri = [y for y in yavrular if not yavru_baglantisi_eslesir(y, cocuk_db.id, anahtarlar)]
            if dogum is hedef:
                dogum["yavrular"] = digerleri + [yavru]
            elif len(digerleri) != len(yavrular):
                if not digerleri and dogum_kaydi_otomatik_yavru_baglantisi_mi(dogum):
                    durum_geri_al = durum_geri_al or dogum.get("_otomatik_onceki_durum")
                    continue
                dogum["yavrular"] = digerleri
            kalan.append(dogum)
        if kalan != onceki_dogumlar:
            # Do not undo a later manual status change or another current birth.
            if (durum_geri_al and not dogum_durumu_degisti and hayvan_aktif_mi(anne_veri)
                    and not anne_veri.get("gebe_mi") and anne_veri.get("cins") == "Sağmal İnek"
                    and anne_veri.get("durum") == "Sağmal İnek"
                    and not any(parse_tarih_sessiz(d.get("tarih")) == datetime.combine(bugun_tarih(), datetime.min.time())
                                for d in kalan)):
                anne_veri.update(durum_geri_al)
            anne_veri["dogumlar"] = kalan
            anne_veri["son_guncelleme"] = sonraki_surum_zamani(anne_db.son_guncelleme)
            db_hayvana_yaz(db, anne_db, anne_veri)
    return baglandi


def auth_baslangic_verisini_hazirla():
    db = next(get_db())
    try:
        if db.query(models.Kullanici).count() == 0:
            admin_sifre = os.getenv("ALP_BOOTSTRAP_ADMIN_PASSWORD")
            if admin_sifre:
                db.add(
                    models.Kullanici(
                        id=yeni_id(),
                        kullanici_adi=os.getenv("ALP_BOOTSTRAP_ADMIN_USERNAME", "admin").strip().lower(),
                        sifre_hash=sifre_hashle(admin_sifre),
                        rol="admin",
                        ciftlik_id=None,
                        aktif=True,
                        olusturma_tarihi=simdi(),
                    )
                )
        db.commit()
    finally:
        db.close()


def hayvan_aktif_mi(veri: Dict[str, Any]) -> bool:
    return not (veri.get("arsivli") or veri.get("olu") or veri.get("kesildi") or veri.get("satildi"))


def tohumlama_tarih_kurallarini_kontrol(veri: Dict[str, Any], tohumlama: Dict[str, Any]) -> None:
    cins = veri.get("cins") or ""
    if cins in ERKEK_CINSLER or veri.get("cinsiyet") == "Erkek":
        raise HTTPException(status_code=400, detail="Erkek hayvana tohumlama eklenemez.")
    dogum_tarihi = parse_tarih(veri.get("dogum_tarihi"), "Hayvan doğum tarihi")
    tohumlama_tarihi = parse_tarih(tohumlama.get("tarih"), "Tohumlama tarihi", zorunlu=True)
    if dogum_tarihi and tohumlama_tarihi < dogum_tarihi:
        raise HTTPException(status_code=400, detail="Tohumlama tarihi doğum tarihinden önce olamaz.")
    if cins in DISI_CINSLER and dogum_tarihi and (tohumlama_tarihi - dogum_tarihi).days < 365:
        raise HTTPException(status_code=400, detail="12 aylıktan küçük dişi hayvana tohumlama eklenemez.")


def tohumlama_kurallarini_kontrol(veri: Dict[str, Any], tohumlama: Dict[str, Any]) -> None:
    if not hayvan_aktif_mi(veri):
        raise HTTPException(status_code=400, detail="Aktif olmayan hayvana tohumlama eklenemez.")
    tohumlama_tarih_kurallarini_kontrol(veri, tohumlama)
    if veri.get("gebe_mi"):
        raise HTTPException(status_code=400, detail="Gebe hayvana yeni tohumlama eklenemez.")
    son_tohumlama = en_son_tohumlama(veri)
    if son_tohumlama and son_tohumlama.get("gebe_mi") is None:
        raise HTTPException(status_code=400, detail="Önce bekleyen tohumlama sonucunu girin.")


def _tohumlama_sira_anahtari(tohumlama: Dict[str, Any], index: int) -> tuple:
    tarih = parse_tarih_sessiz(tohumlama.get("tarih")) or datetime.min
    return tarih, index


def en_son_tohumlama(veri: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    kayitlar = veri.get("tohumlamalar") or []
    if not kayitlar:
        return None
    return max(
        enumerate(kayitlar),
        key=lambda item: _tohumlama_sira_anahtari(item[1], item[0]),
    )[1]


def aktif_gebelik_tohumlamasi(veri: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    tohumlama = en_son_tohumlama(veri)
    if (
        tohumlama
        and tohumlama.get("gebe_mi") is True
        and not tohumlama_doguma_bagli_mi(veri, tohumlama)
    ):
        return tohumlama
    return None


def tohumlama_sonucunu_isle(veri: Dict[str, Any]) -> None:
    tohumlama = aktif_gebelik_tohumlamasi(veri)
    if tohumlama:
        veri["gebe_mi"] = True
        veri["gebelik_tarihi"] = tohumlama.get("tarih")
        veri["aktif_tohumlama_id"] = tohumlama.get("id")
        if veri.get("durum") not in {"Sağmal İnek", "Kuru İnek"}:
            veri["durum"] = "Gebe"
            veri["durum_notu"] = "Gebe"
    else:
        veri["gebe_mi"] = False
        veri["gebelik_tarihi"] = None
        veri["aktif_tohumlama_id"] = None
        if veri.get("durum") == "Gebe" or veri.get("durum_notu") == "Gebe":
            veri["durum"] = veri.get("cins") or "Hayatta"
            veri["durum_notu"] = veri["durum"]


def tohumlama_doguma_bagli_mi(veri: Dict[str, Any], kayit: Dict[str, Any]) -> bool:
    if kayit.get("gebe_mi") is not True:
        return False
    tohumlama_tarihi = parse_tarih_sessiz(kayit.get("tarih"))
    if not tohumlama_tarihi:
        return False
    for dogum in veri.get("dogumlar") or []:
        dogum_tarihi = parse_tarih_sessiz(dogum.get("tarih"))
        if dogum_tarihi and dogum_tarihi.date() >= tohumlama_tarihi.date():
            return True
    return False


def doguma_bagli_tohumlama_silme_hatasi() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Bu pozitif tohumlama doğum/laktasyon geçmişine bağlı olduğu için silinemez.",
    )


def doguma_bagli_tohumlama_duzenleme_kontrolu(
    veri: Dict[str, Any],
    eski_kayit: Dict[str, Any],
    yeni_kayit: Dict[str, Any],
) -> None:
    if not tohumlama_doguma_bagli_mi(veri, eski_kayit):
        return
    tarih_degisti = metin(eski_kayit.get("tarih")) != metin(yeni_kayit.get("tarih"))
    sonuc_degisti = yeni_kayit.get("gebe_mi") is not True
    if tarih_degisti or sonuc_degisti:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Bu pozitif tohumlama doğum/laktasyon geçmişine bağlı olduğu için sonucu veya tarihi değiştirilemez.",
        )


def eski_tohumlama_pozitif_olamaz(veri: Dict[str, Any], kayit: Dict[str, Any]) -> None:
    if kayit.get("gebe_mi") is not True:
        return
    son = en_son_tohumlama(veri)
    if son and metin(son.get("id")) != metin(kayit.get("id")):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Daha yeni bir tohumlama kaydı varken eski kayıt pozitif yapılamaz.",
        )


def anne_dogum_tarihini_kontrol(anne, tarih):
    anne_dogum = parse_tarih_sessiz(anne.get("dogum_tarihi"))
    if anne_dogum and tarih and tarih <= anne_dogum:
        raise HTTPException(400, "Doğum tarihi, annenin kendi doğum tarihinden sonra olmalıdır.")
    if anne_dogum and tarih and (tarih - anne_dogum).days < 365:
        raise HTTPException(400, "12 aylıktan küçük hayvana doğum kaydı eklenemez.")


def dogum_sonrasi_durum(anne):
    anne.update(gebe_mi=False, gebelik_tarihi=None, aktif_tohumlama_id=None,
                cins="Sağmal İnek", durum="Sağmal İnek", durum_notu="Sağmal İnek")


def alt_kayit_tarihlerini_kontrol(veri: Dict[str, Any], onceki=None) -> None:
    onceki_tarihler = {d.get("id"): d.get("tarih") for d in (onceki or {}).get("dogumlar") or []}
    for tohumlama in veri.get("tohumlamalar") or []:
        tohumlama_tarih_kurallarini_kontrol(veri, tohumlama)
    erkek_hayvan = veri.get("cins") in ERKEK_CINSLER or veri.get("cinsiyet") == "Erkek"
    if erkek_hayvan and (veri.get("dogumlar") or []):
        raise HTTPException(status_code=400, detail="Erkek hayvana doğum kaydı eklenemez.")
    for dogum in veri.get("dogumlar") or []:
        tarih = parse_tarih(dogum.get("tarih"), "Doğum tarihi", zorunlu=True)
        if (onceki_tarihler.get(dogum.get("id")) != dogum.get("tarih")
                or (onceki or {}).get("dogum_tarihi") != veri.get("dogum_tarihi")):
            anne_dogum_tarihini_kontrol(veri, tarih)
        bitis = parse_tarih(dogum.get("laktasyon_bitis_tarihi"), "Laktasyon bitiş tarihi")
        if tarih and bitis and bitis < tarih:
            raise HTTPException(status_code=400, detail="Laktasyon bitiş tarihi doğum tarihinden önce olamaz.")


def dogum_tarihi_degisimlerini_yavrulara_yansit(
    db: Session,
    db_hayvan: models.Hayvan,
    onceki_dogumlar: List[Dict[str, Any]],
    yeni_dogumlar: List[Dict[str, Any]],
) -> None:
    onceki_idler = {
        metin(kayit.get("id")): kayit
        for kayit in onceki_dogumlar
        if metin(kayit.get("id"))
    }
    for index, yeni_dogum in enumerate(yeni_dogumlar):
        onceki = onceki_idler.get(metin(yeni_dogum.get("id")))
        if onceki is None and index < len(onceki_dogumlar):
            onceki = onceki_dogumlar[index]
        if not onceki or onceki.get("tarih") == yeni_dogum.get("tarih"):
            continue

        yeni_tarih = metin(yeni_dogum.get("tarih"))
        if not yeni_tarih:
            continue
        for yavru in yeni_dogum.get("yavrular") or []:
            refs = {
                metin(yavru.get("id")),
                metin(yavru.get("hayvan_id")),
                metin(yavru.get("ciftlik_kupe_no")),
                metin(yavru.get("resmi_kupe_no")),
                metin(yavru.get("kupe")),
            }
            refs.discard("")
            if not refs:
                continue
            yavru_db = (
                db.query(models.Hayvan)
                .filter(
                    models.Hayvan.ciftlik_id == db_hayvan.ciftlik_id,
                    models.Hayvan.id != db_hayvan.id,
                    or_(
                        models.Hayvan.id.in_(refs),
                        models.Hayvan.ciftlik_kupe_no.in_(refs),
                        models.Hayvan.resmi_kupe_no.in_(refs),
                    ),
                )
                .first()
            )
            if not yavru_db:
                continue
            yavru_veri = db_hayvandan_payload(yavru_db, include_photo_urls=False)
            yavru_veri["dogum_tarihi"] = yeni_tarih
            yavru_veri["son_guncelleme"] = sonraki_surum_zamani(
                yavru_db.son_guncelleme,
            )
            db_hayvana_yaz(db, yavru_db, yavru_veri)


def nested_kayit_bul(liste: List[Dict[str, Any]], ref: str, etiket: str) -> Dict[str, Any]:
    ref_metin = metin(ref)
    for kayit in liste:
        if metin(kayit.get("id")) == ref_metin:
            return kayit
    if ref_metin.isdigit():
        index = int(ref_metin) - 1
        if 0 <= index < len(liste):
            return liste[index]
    raise HTTPException(status_code=404, detail=f"{etiket} kaydı bulunamadı.")


def nested_kayit_sil(liste: List[Dict[str, Any]], ref: str, etiket: str) -> Dict[str, Any]:
    kayit = nested_kayit_bul(liste, ref, etiket)
    liste.remove(kayit)
    return kayit


def response_kaydet(
    db: Session,
    db_hayvan: models.Hayvan,
    veri: Dict[str, Any],
    *,
    son_guncelleme: Optional[str] = None,
    include_photo_urls: bool = True,
) -> Dict[str, Any]:
    veri["son_guncelleme"] = sonraki_surum_zamani(
        db_hayvan.son_guncelleme,
        son_guncelleme,
    )
    db_hayvana_yaz(db, db_hayvan, veri)
    db.commit()
    db.refresh(db_hayvan)
    return db_hayvandan_payload(db_hayvan, include_photo_urls=include_photo_urls)


def dogum_uyarilari(veri: Dict[str, Any]) -> Iterable[Dict[str, Any]]:
    aktif_tohumlama_id = veri.get("aktif_tohumlama_id")
    if not aktif_tohumlama_id or not veri.get("gebe_mi"):
        return []
    gebelik_tarihi = parse_tarih_sessiz(veri.get("gebelik_tarihi"))
    if not gebelik_tarihi:
        return []
    kalan = ((gebelik_tarihi + timedelta(days=283)).date() - bugun_tarih()).days
    if kalan > 60:
        return []
    kupe = veri.get("ciftlik_kupe_no") or veri.get("resmi_kupe_no") or veri.get("id")
    durum = "kritik" if kalan <= 7 else "uyarı"
    tip = "Doğum vakti" if kalan <= 0 else "Doğum yaklaşıyor"
    if veri.get("durum") == "Sağmal İnek" and kalan <= 60:
        yield {
            "hayvan_id": veri["id"],
            "kupe_no": kupe,
            "tip": "Kuruya alınmalı",
            "mesaj": f"Doğuma {kalan} gün kaldı. Kuruya ayrılmalı.",
            "kalan_gun": kalan,
            "durum": "kritik",
        }
    yield {
        "hayvan_id": veri["id"],
        "kupe_no": kupe,
        "tip": tip,
        "mesaj": "Doğum vakti." if kalan <= 0 else f"Doğuma {kalan} gün kaldı.",
        "kalan_gun": kalan,
        "durum": durum,
    }


def uyarilari_hesapla(hayvanlar: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    uyarilar: List[Dict[str, Any]] = []
    for veri in hayvanlar:
        if not hayvan_aktif_mi(veri):
            continue
        kupe = veri.get("ciftlik_kupe_no") or veri.get("resmi_kupe_no") or veri.get("id")
        if "Sağmal İnek" in (veri.get("cins"), veri.get("durum")) and not son_dogum_kaydi(veri):
            uyarilar.append({
                "hayvan_id": veri["id"], "kupe_no": kupe, "tip": "Eksik veri",
                "mesaj": "Laktasyon numarası veya son doğum tarihi eksik.",
                "kalan_gun": 0, "durum": "uyarı",
            })
        son = en_son_tohumlama(veri)
        if son and son.get("gebe_mi") is None:
                t_tarihi = parse_tarih_sessiz(son.get("tarih"))
                if t_tarihi:
                    kontrol = t_tarihi + timedelta(days=21)
                    kalan = (kontrol.date() - bugun_tarih()).days
                    if kalan <= 7:
                        uyarilar.append(
                            {
                                "hayvan_id": veri["id"],
                                "kupe_no": kupe,
                                "tip": "Gebelik kontrolü",
                                "mesaj": f"Kontrol tarihi: {kontrol.strftime(TARIH_FORMATI)}",
                                "kalan_gun": kalan,
                                "durum": "kritik" if kalan <= 0 else "önemli",
                            }
                        )
        uyarilar.extend(dogum_uyarilari(veri))
        for prosedur in veri.get("asi_prosedurler") or []:
            sonraki = parse_tarih_sessiz(prosedur.get("sonraki_tarih"))
            if not sonraki:
                continue
            kalan = (sonraki.date() - bugun_tarih()).days
            if kalan <= 7:
                uyarilar.append(
                    {
                        "hayvan_id": veri["id"],
                        "kupe_no": kupe,
                        "tip": "Aşı/prosedür gecikti" if kalan <= 0 else "Aşı/prosedür yaklaşıyor",
                        "mesaj": f"{prosedur.get('ad', 'Prosedür')} - tarih: {sonraki.strftime(TARIH_FORMATI)}",
                        "kalan_gun": kalan,
                        "durum": "kritik" if kalan <= 0 else "uyarı",
                    }
                )
    return sorted(uyarilar, key=lambda u: u["kalan_gun"])


auth_baslangic_verisini_hazirla()


@app.get("/")
def read_root():
    return {"status": "ok", "message": "ALP Ziraat Sürü Takip API çalışıyor."}


@app.get("/api/health")
def health(istek: Request, response: Response, db: Session = Depends(get_db)):
    try:
        db.execute(sql_text("SELECT 1")).scalar_one()
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "status": "error",
                "database": "disconnected",
                "message": "Veritabanı bağlantısı doğrulanamadı.",
            },
        ) from exc

    auth_secret_configured = bool(
        AUTH_SECRET
        and AUTH_SECRET != DEFAULT_AUTH_SECRET
        and len(AUTH_SECRET) >= 32
    )
    backend = engine.url.get_backend_name()
    if backend != "sqlite" and not auth_secret_configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "status": "error",
                "database": "connected",
                "auth_secret_configured": False,
                "message": "ALP_AUTH_SECRET üretim ortamında tanımlı değil veya çok kısa.",
            },
        )
    response.headers["Cache-Control"] = "no-store"
    return {
        "status": "ok",
        "database": "connected",
        "database_backend": backend,
        "auth_secret_configured": auth_secret_configured,
        "client_policy": istemci_politikasi(istek),
    }


@app.post("/api/auth/login", response_model=schemas.LoginResponse)
def login(giris: schemas.LoginRequest, istek: Request, db: Session = Depends(get_db)):
    kullanici_adi = giris.kullanici_adi.strip().lower()
    adres = istek.client.host if istek.client else "unavailable"
    giris_denemesini_sinirla(db, f"address:{adres}", 120, temizle=True)
    kullanici = db.query(models.Kullanici).filter_by(kullanici_adi=kullanici_adi).with_for_update().first()
    if not kullanici or not kullanici.aktif or not sifre_dogrula(giris.sifre, kullanici.sifre_hash):
        giris_denemesini_sinirla(db, f"account:{kullanici_adi}", 10)
        logger.warning("Password login rejected.")
        raise HTTPException(status_code=401, detail="Kullanıcı adı veya şifre hatalı.")
    kullanici.son_giris = simdi()
    audit_kaydi(
        db,
        kullanici,
        "giris",
        f"Kullanici giris yapti: {kullanici.kullanici_adi}",
        ciftlik_id=kullanici.ciftlik_id,
        hedef_tipi="kullanici",
        hedef_id=kullanici.id,
    )
    token = token_uret(kullanici)
    db.commit()
    db.refresh(kullanici)
    return {"access_token": token, "kullanici": kullanici_payload(kullanici)}


@app.get("/api/auth/me", response_model=schemas.KullaniciResponse)
def me(kullanici: models.Kullanici = Depends(get_current_user)):
    return kullanici_payload(kullanici)


@app.post("/api/auth/device-token", response_model=schemas.DeviceTokenResponse)
def create_device_token(kullanici: models.Kullanici = Depends(get_current_user)):
    return {"device_token": device_token_uret(kullanici)}


@app.post("/api/auth/device-login", response_model=schemas.LoginResponse)
def device_login(istek: schemas.DeviceLoginRequest, db: Session = Depends(get_db)):
    payload = token_coz(istek.device_token)
    if payload.get("typ") != "device":
        raise HTTPException(status_code=401, detail="Cihaz oturumu geçersiz.")
    kullanici = db.query(models.Kullanici).filter_by(id=payload.get("sub")).with_for_update().first()
    if not kullanici or not kullanici.aktif:
        raise HTTPException(status_code=401, detail="Kullanıcı aktif değil veya bulunamadı.")
    oturum_surumu_kontrol(payload, kullanici)
    token = token_uret(kullanici)
    kullanici.son_giris = simdi()
    db.commit()
    db.refresh(kullanici)
    return {"access_token": token, "kullanici": kullanici_payload(kullanici)}


@app.post("/api/auth/change-password", response_model=schemas.IslemSonucResponse)
def change_password(
    istek: schemas.SifreDegistirRequest,
    db: Session = Depends(get_db),
    kullanici: models.Kullanici = Depends(get_current_user),
):
    kullanici = db.query(models.Kullanici).filter_by(id=kullanici.id).with_for_update().populate_existing().one()
    if not sifre_dogrula(istek.eski_sifre, kullanici.sifre_hash):
        raise HTTPException(status_code=400, detail="Eski sifre hatali.")
    kullanici_sifresini_degistir(kullanici, istek.yeni_sifre)
    audit_kaydi(
        db,
        kullanici,
        "sifre_degistir",
        f"Kullanici sifresini degistirdi: {kullanici.kullanici_adi}",
        ciftlik_id=kullanici.ciftlik_id,
        hedef_tipi="kullanici",
        hedef_id=kullanici.id,
    )
    db.commit()
    return {"status": "ok", "message": "Sifre degistirildi.", "id": kullanici.id}


@app.get("/api/ciftlikler", response_model=List[schemas.CiftlikResponse])
def get_ciftlikler(
    aktif_dahil: bool = True,
    db: Session = Depends(get_db),
    kullanici: models.Kullanici = Depends(get_current_user),
):
    if kullanici.rol != "admin":
        return [ciftlik_bul(db, kullanici.ciftlik_id)] if kullanici.ciftlik_id else []
    sorgu = db.query(models.Ciftlik)
    if not aktif_dahil:
        sorgu = sorgu.filter(models.Ciftlik.aktif.is_(True))
    return sorgu.order_by(models.Ciftlik.ad).all()


@app.post("/api/ciftlikler", response_model=schemas.CiftlikResponse, status_code=status.HTTP_201_CREATED)
def create_ciftlik(
    ciftlik: schemas.CiftlikCreate,
    db: Session = Depends(get_db),
    admin: models.Kullanici = Depends(require_admin),
):
    veri = model_verisi(ciftlik)
    ciftlik_id = metin(veri.get("id")) or yeni_id()
    if db.query(models.Ciftlik).filter(models.Ciftlik.id == ciftlik_id).first():
        raise HTTPException(status_code=400, detail="Bu çiftlik id zaten kullanılıyor.")
    db_ciftlik = models.Ciftlik(
        id=ciftlik_id,
        ad=veri.get("ad"),
        aciklama=veri.get("aciklama"),
        aktif=bool(veri.get("aktif", True)),
        olusturma_tarihi=simdi(),
    )
    db.add(db_ciftlik)
    audit_kaydi(
        db,
        admin,
        "ciftlik_olustur",
        f"Ciftlik olusturuldu: {db_ciftlik.ad}",
        ciftlik_id=db_ciftlik.id,
        hedef_tipi="ciftlik",
        hedef_id=db_ciftlik.id,
    )
    db.commit()
    db.refresh(db_ciftlik)
    return db_ciftlik


@app.patch("/api/ciftlikler/{ciftlik_id}", response_model=schemas.CiftlikResponse)
def update_ciftlik(
    ciftlik_id: str,
    ciftlik: schemas.CiftlikUpdate,
    db: Session = Depends(get_db),
    admin: models.Kullanici = Depends(require_admin),
):
    db_ciftlik = ciftlik_bul(db, ciftlik_id)
    veri = model_verisi(ciftlik, exclude_unset=True)
    for alan in ("ad", "aciklama", "aktif"):
        if alan in veri:
            setattr(db_ciftlik, alan, veri[alan])
    audit_kaydi(
        db,
        admin,
        "ciftlik_guncelle",
        f"Ciftlik guncellendi: {db_ciftlik.ad}",
        ciftlik_id=db_ciftlik.id,
        hedef_tipi="ciftlik",
        hedef_id=db_ciftlik.id,
    )
    db.commit()
    db.refresh(db_ciftlik)
    return db_ciftlik


@app.delete("/api/ciftlikler/{ciftlik_id}", response_model=schemas.IslemSonucResponse)
def delete_ciftlik(
    ciftlik_id: str,
    db: Session = Depends(get_db),
    admin: models.Kullanici = Depends(require_admin),
):
    hayvan_kimlik_yazma_kilidi(db)
    db_ciftlik = ciftlik_bul(db, ciftlik_id)
    silinen_ad = db_ciftlik.ad
    silinecek_fotograflar: List[str] = []
    for hayvan in db.query(models.Hayvan).filter(models.Hayvan.ciftlik_id == ciftlik_id).all():
        paths, _, _ = foto_referanslarini_topla(db_hayvandan_payload(hayvan, include_photo_urls=False))
        silinecek_fotograflar.extend(paths)
    hayvan_idleri = [
        satir[0]
        for satir in db.query(models.Hayvan.id).filter(models.Hayvan.ciftlik_id == ciftlik_id).all()
    ]
    hayvan_silme_kayitlarini_koru(db, db.query(models.Hayvan.id).filter_by(ciftlik_id=ciftlik_id))
    silinen_tohumlama = 0
    silinen_asi = 0
    silinen_uyari = 0
    ciftlik_ek_kayitlarini_sil(db, ciftlik_id)
    if hayvan_idleri:
        silinen_tohumlama = db.query(models.Tohumlama).filter(
            models.Tohumlama.hayvan_id.in_(hayvan_idleri)
        ).delete(synchronize_session=False)
        silinen_asi = db.query(models.AsiProsedur).filter(
            models.AsiProsedur.hayvan_id.in_(hayvan_idleri)
        ).delete(synchronize_session=False)
        silinen_uyari = db.query(models.Uyari).filter(
            models.Uyari.hayvan_id.in_(hayvan_idleri)
        ).delete(synchronize_session=False)
    silinen_hayvan = db.query(models.Hayvan).filter(
        models.Hayvan.ciftlik_id == ciftlik_id
    ).delete(synchronize_session=False)
    silinen_kullanici = db.query(models.Kullanici).filter(
        models.Kullanici.ciftlik_id == ciftlik_id
    ).delete(synchronize_session=False)
    db.delete(db_ciftlik)
    audit_kaydi(
        db,
        admin,
        "ciftlik_sil",
        (
            f"Ciftlik silindi: {silinen_ad}. {silinen_hayvan} hayvan, "
            f"{silinen_kullanici} kullanici kaldirildi."
        ),
        ciftlik_id=ciftlik_id,
        hedef_tipi="ciftlik",
        hedef_id=ciftlik_id,
    )
    db.commit()
    storage_fotograflari_sil(silinecek_fotograflar)
    return {
        "status": "ok",
        "message": (
            f"Ciftlik silindi. {silinen_hayvan} hayvan, {silinen_kullanici} kullanici, "
            f"{silinen_tohumlama} tohumlama, {silinen_asi} asi/prosedur ve "
            f"{silinen_uyari} uyari kaydi kaldirildi."
        ),
        "id": ciftlik_id,
    }


@app.get("/api/kullanicilar", response_model=List[schemas.KullaniciResponse])
def get_kullanicilar(
    db: Session = Depends(get_db),
    _: models.Kullanici = Depends(require_admin),
):
    return [kullanici_payload(k) for k in db.query(models.Kullanici).order_by(models.Kullanici.kullanici_adi).all()]


@app.post("/api/kullanicilar", response_model=schemas.KullaniciResponse, status_code=status.HTTP_201_CREATED)
def create_kullanici(
    kullanici: schemas.KullaniciCreate,
    db: Session = Depends(get_db),
    admin: models.Kullanici = Depends(require_admin),
):
    veri = model_verisi(kullanici)
    kullanici_adi = veri["kullanici_adi"].strip().lower()
    if not kullanici_adi:
        raise HTTPException(status_code=400, detail="Kullanici adi bos olamaz.")
    sifre_gucu_kontrol(veri["sifre"])
    if db.query(models.Kullanici).filter(models.Kullanici.kullanici_adi == kullanici_adi).first():
        raise HTTPException(status_code=400, detail="Bu kullanıcı adı zaten kayıtlı.")
    rol = metin(veri.get("rol") or "ciftlik").lower()
    if rol not in {"admin", "ciftlik"}:
        raise HTTPException(status_code=400, detail="Gecersiz kullanici rolu.")
    ciftlik_id = veri.get("ciftlik_id")
    if rol != "admin":
        if not ciftlik_id:
            raise HTTPException(status_code=400, detail="Çiftlik kullanıcısı için çiftlik seçilmelidir.")
        ciftlik_bul(db, ciftlik_id)
    db_kullanici = models.Kullanici(
        id=yeni_id(),
        kullanici_adi=kullanici_adi,
        sifre_hash=sifre_hashle(veri["sifre"]),
        rol=rol,
        ciftlik_id=ciftlik_id if rol != "admin" else None,
        aktif=bool(veri.get("aktif", True)),
        olusturma_tarihi=simdi(),
    )
    db.add(db_kullanici)
    audit_kaydi(
        db,
        admin,
        "kullanici_olustur",
        f"Kullanici olusturuldu: {db_kullanici.kullanici_adi}",
        ciftlik_id=db_kullanici.ciftlik_id,
        hedef_tipi="kullanici",
        hedef_id=db_kullanici.id,
    )
    db.commit()
    db.refresh(db_kullanici)
    return kullanici_payload(db_kullanici)


@app.patch("/api/kullanicilar/{kullanici_id}", response_model=schemas.KullaniciResponse)
def update_kullanici(
    kullanici_id: str,
    kullanici: schemas.KullaniciUpdate,
    db: Session = Depends(get_db),
    admin: models.Kullanici = Depends(require_admin),
):
    db_kullanici = db.query(models.Kullanici).filter_by(id=kullanici_id).with_for_update().populate_existing().first()
    if not db_kullanici:
        raise HTTPException(status_code=404, detail="Kullanıcı bulunamadı.")
    veri = model_verisi(kullanici, exclude_unset=True)
    yeni_kullanici_adi = str(
        veri.get("kullanici_adi", db_kullanici.kullanici_adi) or ""
    ).strip().lower()
    if not yeni_kullanici_adi:
        raise HTTPException(status_code=400, detail="Kullanici adi bos olamaz.")
    ayni_ad = (
        db.query(models.Kullanici)
        .filter(
            models.Kullanici.kullanici_adi == yeni_kullanici_adi,
            models.Kullanici.id != db_kullanici.id,
        )
        .first()
    )
    if ayni_ad:
        raise HTTPException(status_code=400, detail="Bu kullanici adi zaten kayitli.")

    yeni_rol = str(veri.get("rol", db_kullanici.rol) or "ciftlik").strip().lower()
    if yeni_rol not in {"admin", "ciftlik"}:
        raise HTTPException(status_code=400, detail="Gecersiz kullanici rolu.")
    yeni_aktif = bool(veri.get("aktif", db_kullanici.aktif))
    yeni_ciftlik_id = veri.get("ciftlik_id", db_kullanici.ciftlik_id)
    if yeni_rol == "admin":
        yeni_ciftlik_id = None
    else:
        if not yeni_ciftlik_id:
            raise HTTPException(status_code=400, detail="Ciftlik kullanicisi icin ciftlik secilmelidir.")
        ciftlik_bul(db, yeni_ciftlik_id)

    adminlik_sona_eriyor = (
        db_kullanici.rol == "admin"
        and db_kullanici.aktif
        and (yeni_rol != "admin" or not yeni_aktif)
    )
    if adminlik_sona_eriyor:
        kalan_admin = (
            db.query(models.Kullanici)
            .filter(
                models.Kullanici.rol == "admin",
                models.Kullanici.aktif.is_(True),
                models.Kullanici.id != db_kullanici.id,
            )
            .count()
        )
        if kalan_admin == 0:
            raise HTTPException(
                status_code=400,
                detail="Son aktif admin pasiflestirilemez veya ciftlik kullanicisina cevrilemez.",
            )

    db_kullanici.kullanici_adi = yeni_kullanici_adi
    if "sifre" in veri and veri["sifre"]:
        kullanici_sifresini_degistir(db_kullanici, veri["sifre"])
    elif db_kullanici.aktif and (not yeni_aktif or yeni_rol != db_kullanici.rol or yeni_ciftlik_id != db_kullanici.ciftlik_id):
        db_kullanici.oturum_surumu = int(db_kullanici.oturum_surumu or 0) + 1
    db_kullanici.rol = yeni_rol
    db_kullanici.ciftlik_id = yeni_ciftlik_id
    db_kullanici.aktif = yeni_aktif
    audit_kaydi(
        db,
        admin,
        "kullanici_guncelle",
        f"Kullanici guncellendi: {db_kullanici.kullanici_adi}",
        ciftlik_id=db_kullanici.ciftlik_id,
        hedef_tipi="kullanici",
        hedef_id=db_kullanici.id,
    )
    db.commit()
    db.refresh(db_kullanici)
    return kullanici_payload(db_kullanici)


@app.post("/api/kullanicilar/{kullanici_id}/sifre-sifirla", response_model=schemas.IslemSonucResponse)
def reset_kullanici_sifresi(
    kullanici_id: str,
    istek: schemas.SifreSifirlaRequest,
    db: Session = Depends(get_db),
    admin: models.Kullanici = Depends(require_admin),
):
    db_kullanici = db.query(models.Kullanici).filter_by(id=kullanici_id).with_for_update().populate_existing().first()
    if not db_kullanici:
        raise HTTPException(status_code=404, detail="Kullanici bulunamadi.")
    kullanici_sifresini_degistir(db_kullanici, istek.yeni_sifre)
    audit_kaydi(
        db,
        admin,
        "sifre_sifirla",
        f"Kullanici sifresi sifirlandi: {db_kullanici.kullanici_adi}",
        ciftlik_id=db_kullanici.ciftlik_id,
        hedef_tipi="kullanici",
        hedef_id=db_kullanici.id,
    )
    db.commit()
    return {"status": "ok", "message": "Kullanici sifresi sifirlandi.", "id": kullanici_id}


@app.delete("/api/kullanicilar/{kullanici_id}", response_model=schemas.IslemSonucResponse)
def delete_kullanici(
    kullanici_id: str,
    db: Session = Depends(get_db),
    admin: models.Kullanici = Depends(require_admin),
):
    db_kullanici = db.query(models.Kullanici).filter(models.Kullanici.id == kullanici_id).first()
    if not db_kullanici:
        raise HTTPException(status_code=404, detail="Kullanici bulunamadi.")
    if db_kullanici.id == admin.id:
        raise HTTPException(status_code=400, detail="Kendi admin kullanicinizi silemezsiniz.")
    if db_kullanici.rol == "admin":
        kalan_admin = db.query(models.Kullanici).filter(
            models.Kullanici.rol == "admin",
            models.Kullanici.aktif.is_(True),
            models.Kullanici.id != kullanici_id,
        ).count()
        if kalan_admin == 0:
            raise HTTPException(status_code=400, detail="Son aktif admin kullanicisi silinemez.")
    silinen_ad = db_kullanici.kullanici_adi
    silinen_ciftlik_id = db_kullanici.ciftlik_id
    db.delete(db_kullanici)
    audit_kaydi(
        db,
        admin,
        "kullanici_sil",
        f"Kullanici silindi: {silinen_ad}",
        ciftlik_id=silinen_ciftlik_id,
        hedef_tipi="kullanici",
        hedef_id=kullanici_id,
    )
    db.commit()
    return {"status": "ok", "message": f"Kullanici silindi: {silinen_ad}", "id": kullanici_id}


@app.get("/api/hayvanlar", response_model=List[schemas.HayvanResponse])
def get_hayvanlar(
    skip: int = 0,
    limit: int = Query(default=100, le=1000),
    q: Optional[str] = None,
    ciftlik_id: Optional[str] = None,
    arsiv_dahil: bool = True,
    db: Session = Depends(get_db),
    kullanici: models.Kullanici = Depends(get_current_user),
):
    sorgu = hayvan_sorgusu_scope(db, kullanici, ciftlik_id).order_by(models.Hayvan.id)
    if not arsiv_dahil:
        sorgu = sorgu.filter(
            models.Hayvan.arsivli.is_(False),
            models.Hayvan.olu.is_(False),
            models.Hayvan.kesildi.is_(False),
            or_(models.Hayvan.durum_notu.is_(None), models.Hayvan.durum_notu != "Satıldı"),
        )
    if q:
        eslesenler = [h for h in sorgu.all() if hayvan_arama_eslesir(h, q, kaynak="normal")]
        hayvanlar = eslesenler[skip: skip + limit]
    else:
        hayvanlar = sorgu.offset(skip).limit(limit).all()
    return [db_hayvandan_payload(h, include_photo_urls=False) for h in hayvanlar]


@app.get("/api/hayvanlar/bul", response_model=schemas.HayvanAramaResponse)
def hayvan_ref_ara(
    ref: str = Query(..., min_length=1),
    kaynak: str = Query(default="normal", pattern="^(normal|kamera)$"),
    ciftlik_id: Optional[str] = None,
    arsiv_dahil: bool = True,
    limit: int = Query(default=20, le=100),
    db: Session = Depends(get_db),
    kullanici: models.Kullanici = Depends(get_current_user),
):
    sorgu = hayvan_sorgusu_scope(db, kullanici, ciftlik_id)
    if not arsiv_dahil:
        sorgu = sorgu.filter(
            models.Hayvan.arsivli.is_(False),
            models.Hayvan.olu.is_(False),
            models.Hayvan.kesildi.is_(False),
            or_(models.Hayvan.durum_notu.is_(None), models.Hayvan.durum_notu != "Satıldı"),
        )
    eslesenler = [h for h in sorgu.all() if hayvan_arama_eslesir(h, ref, kaynak=kaynak)]
    return {
        "ref": ref,
        "kaynak": kaynak,
        "eslesme_sayisi": len(eslesenler),
        "tekil": len(eslesenler) == 1,
        "hayvanlar": [db_hayvandan_payload(h, include_photo_urls=False) for h in eslesenler[:limit]],
    }


@app.get("/api/hayvanlar/{hayvan_ref}", response_model=schemas.HayvanResponse)
def get_hayvan(
    hayvan_ref: str,
    db: Session = Depends(get_db),
    kullanici: models.Kullanici = Depends(get_current_user),
):
    return db_hayvandan_payload(hayvan_bul(db, hayvan_ref, kullanici))


@app.post("/api/hayvanlar", response_model=schemas.HayvanResponse, status_code=status.HTTP_201_CREATED)
def create_hayvan(
    hayvan: schemas.HayvanCreate,
    db: Session = Depends(get_db),
    kullanici: models.Kullanici = Depends(get_current_user),
):
    hayvan_kimlik_yazma_kilidi(db)
    veri = normalize_hayvan(model_verisi(hayvan))
    veri["son_guncelleme"] = simdi()
    hedef_ciftlik_id = kullanici_ciftlik_id(kullanici, veri.get("ciftlik_id"))
    if not hedef_ciftlik_id:
        raise HTTPException(status_code=400, detail="Hayvan kaydı için çiftlik seçilmelidir.")
    veri["ciftlik_id"] = hedef_ciftlik_id
    ciftlik_bul(db, veri["ciftlik_id"])
    foto_erisim_kontrol(veri, kullanici)
    silinmis_hayvan_kimligini_kontrol_et(db, veri["id"])
    ham = hayvan.model_dump(exclude_unset=True, by_alias=True)
    ham.pop("son_guncelleme", None)
    olusturma_izi = hashlib.sha256(json.dumps(
        [kullanici.id, hedef_ciftlik_id, ham], sort_keys=True, ensure_ascii=False,
    ).encode("utf-8")).hexdigest()
    mevcut = db.get(models.Hayvan, veri["id"])
    if mevcut:
        if mevcut.ciftlik_id == hedef_ciftlik_id and mevcut.olusturma_izi == olusturma_izi:
            sonuc = db_hayvandan_payload(mevcut, include_photo_urls=False)
            return {**sonuc, "olusturma_son_guncelleme": sonuc.get("_olusturma_surumu")}
        raise HTTPException(status_code=400, detail="Bu id ile kayıt zaten var.")
    alt_kayit_tarihlerini_kontrol(veri)
    kupe_cakismasi_kontrol(db, veri, ciftlik_id=veri["ciftlik_id"])
    db_hayvan = models.Hayvan(id=veri["id"], olusturma_izi=olusturma_izi)
    veri["_olusturma_surumu"] = veri["son_guncelleme"]
    db.add(db_hayvan)
    db_hayvana_yaz(db, db_hayvan, veri)
    anne_baglanti_eklendi = annenin_dogum_kaydina_yavru_ekle(db, db_hayvan, veri)
    audit_kaydi(
        db,
        kullanici,
        "hayvan_olustur",
        f"Hayvan olusturuldu: {veri.get('kupe_no') or db_hayvan.id}",
        ciftlik_id=db_hayvan.ciftlik_id,
        hedef_tipi="hayvan",
        hedef_id=db_hayvan.id,
    )
    if anne_baglanti_eklendi:
        audit_kaydi(
            db,
            kullanici,
            "dogum_otomatik_yavru",
            f"Anne kupesi eslesmesiyle yavru dogum gecmisine baglandi: {veri.get('kupe_no') or db_hayvan.id}",
            ciftlik_id=db_hayvan.ciftlik_id,
            hedef_tipi="hayvan",
            hedef_id=db_hayvan.id,
        )
    db.commit()
    db.refresh(db_hayvan)
    return {**db_hayvandan_payload(db_hayvan, include_photo_urls=False),
            "olusturma_son_guncelleme": veri["_olusturma_surumu"]}


@app.put("/api/hayvanlar/{hayvan_ref}", response_model=schemas.HayvanResponse)
@app.patch("/api/hayvanlar/{hayvan_ref}", response_model=schemas.HayvanResponse)
def update_hayvan(
    hayvan_ref: str,
    hayvan: schemas.HayvanUpdate,
    beklenen_son_guncelleme: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    kullanici: models.Kullanici = Depends(get_current_user),
):
    hayvan_kimlik_yazma_kilidi(db)
    db_hayvan = hayvan_bul(db, hayvan_ref, kullanici, yazma=True)
    alt_kayit_cakisma_kontrol(db_hayvan, beklenen_son_guncelleme)
    mevcut = db_hayvandan_payload(db_hayvan, include_photo_urls=False)
    onceki_dogumlar = json.loads(
        json.dumps(mevcut.get("dogumlar") or [], ensure_ascii=False)
    )
    onceki_foto_paths, _, _ = foto_referanslarini_topla(mevcut)
    guncelleme = model_verisi(hayvan, exclude_unset=True)
    guncelleme.pop("id", None)
    gelen_son_guncelleme = guncelleme.get("son_guncelleme")
    if not parse_zaman_sessiz(beklenen_son_guncelleme) and (
        {"tohumlamalar", "dogumlar", "asi_prosedurler"} <= guncelleme.keys()
    ):
        raise HTTPException(
            status_code=409,
            detail={"code": "missing_base_version",
                    "message": "Tam hayvan guncellemesi icin kaydin kaynak surumu gereklidir."},
        )
    if not beklenen_son_guncelleme and gelen_zaman_daha_eski_mi(gelen_son_guncelleme, db_hayvan.son_guncelleme):
        raise eski_degisim_cakismasi(db_hayvan.son_guncelleme)
    if "ciftlik_id" in guncelleme and kullanici.rol != "admin":
        guncelleme.pop("ciftlik_id", None)
    if "tohumlamalar" in guncelleme:
        yeni_tohumlamalar = {
            metin(k.get("id")): k for k in (guncelleme["tohumlamalar"] or [])
        }
        for eski in mevcut.get("tohumlamalar") or []:
            if not tohumlama_doguma_bagli_mi(mevcut, eski):
                continue
            yeni = yeni_tohumlamalar.get(metin(eski.get("id")))
            if yeni is None:
                raise doguma_bagli_tohumlama_silme_hatasi()
            doguma_bagli_tohumlama_duzenleme_kontrolu(mevcut, eski, yeni)
    onceki_fotograflar = dict(mevcut)
    mevcut.update(guncelleme)
    mevcut["id"] = db_hayvan.id
    if kullanici.rol != "admin":
        mevcut["ciftlik_id"] = kullanici.ciftlik_id
    if mevcut.get("ciftlik_id"):
        ciftlik_bul(db, mevcut["ciftlik_id"])
    veri = normalize_hayvan(mevcut, hayvan_id=db_hayvan.id)
    foto_erisim_kontrol(veri, kullanici, mevcut=onceki_fotograflar)
    alt_kayit_tarihlerini_kontrol(veri, onceki_fotograflar)
    dogum_tarihi_degisimlerini_yavrulara_yansit(
        db,
        db_hayvan,
        onceki_dogumlar,
        veri.get("dogumlar") or [],
    )
    if any(veri.get(k) != onceki_fotograflar.get(k) for k in ("resmi_kupe_no", "ciftlik_kupe_no", "ciftlik_id")):
        kupe_cakismasi_kontrol(db, veri, haric_id=db_hayvan.id, ciftlik_id=veri.get("ciftlik_id"))
    if any(veri.get(k) != onceki_fotograflar.get(k) for k in (
        "anne_kupe", "dogum_tarihi", "ciftlik_id", "resmi_kupe_no", "ciftlik_kupe_no", "kupe_no",
    )):
        annenin_dogum_kaydina_yavru_ekle(db, db_hayvan, veri, onceki_fotograflar)
    audit_kaydi(
        db,
        kullanici,
        "hayvan_guncelle",
        f"Hayvan guncellendi: {veri.get('kupe_no') or db_hayvan.id}",
        ciftlik_id=veri.get("ciftlik_id"),
        hedef_tipi="hayvan",
        hedef_id=db_hayvan.id,
    )
    sonuc = response_kaydet(db, db_hayvan, veri, include_photo_urls=False)
    yeni_foto_paths, _, _ = foto_referanslarini_topla(sonuc)
    yeni_paths = set(yeni_foto_paths)
    silinecek_paths = [path for path in onceki_foto_paths if path not in yeni_paths]
    storage_fotograflari_sil(silinecek_paths)
    return sonuc


@app.delete("/api/hayvanlar/{hayvan_ref}", response_model=schemas.IslemSonucResponse)
def delete_hayvan(
    hayvan_ref: str,
    kalici: bool = False,
    degisiklik_zamani: Optional[str] = None,
    beklenen_son_guncelleme: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    kullanici: models.Kullanici = Depends(get_current_user),
):
    hayvan_kimlik_yazma_kilidi(db)
    db_hayvan = hayvan_bul(db, hayvan_ref, kullanici, yazma=True)
    alt_kayit_cakisma_kontrol(db_hayvan, beklenen_son_guncelleme)
    if kalici:
        if degisiklik_zamani and not parse_zaman_sessiz(beklenen_son_guncelleme):
            raise HTTPException(
                status_code=409,
                detail={"code": "missing_base_version",
                        "message": "Cevrimdisi kalici silme icin kaydin kaynak surumu gereklidir."},
            )
        if not beklenen_son_guncelleme and gelen_zaman_daha_eski_mi(degisiklik_zamani, db_hayvan.son_guncelleme):
            raise eski_degisim_cakismasi(db_hayvan.son_guncelleme)
        silinen_id = db_hayvan.id
        silinen_kupe = db_hayvan.ciftlik_kupe_no or db_hayvan.resmi_kupe_no or db_hayvan.id
        silinen_ciftlik_id = db_hayvan.ciftlik_id
        silinecek_refs: List[str] = []
        silinen_payload = db_hayvandan_payload(db_hayvan, include_photo_urls=False)
        for kaynak in (silinen_payload,):
            paths, urls, _ = foto_referanslarini_topla(kaynak)
            silinecek_refs.extend(paths)
            silinecek_refs.extend(urls)
        try:
            ham_veri = json.loads(db_hayvan.veri_json or "{}")
            if isinstance(ham_veri, dict):
                paths, urls, _ = foto_referanslarini_topla(ham_veri)
                silinecek_refs.extend(paths)
                silinecek_refs.extend(urls)
        except (TypeError, json.JSONDecodeError):
            pass
        silinecek_foto_paths = storage_pathlari(silinecek_refs)
        temizlenen_yavru_sayisi = silinen_hayvan_dogum_referanslarini_temizle(
            db,
            silinen_id,
            silinen_payload,
            silinen_ciftlik_id,
        )
        hayvan_silme_kayitlarini_koru(db, db.query(models.Hayvan.id).filter_by(id=silinen_id))
        db.delete(db_hayvan)
        audit_kaydi(
            db,
            kullanici,
            "hayvan_sil",
            f"Hayvan kalici silindi: {silinen_kupe}",
            ciftlik_id=silinen_ciftlik_id,
            hedef_tipi="hayvan",
            hedef_id=silinen_id,
        )
        db.commit()
        storage_fotograflari_sil(silinecek_foto_paths)
        mesaj = "Hayvan kalıcı olarak silindi."
        if temizlenen_yavru_sayisi:
            mesaj += f" Anne doğum geçmişinden {temizlenen_yavru_sayisi} yavru bağlantısı temizlendi."
        return {
            "status": "ok",
            "message": mesaj,
            "id": silinen_id,
            "detay": {"temizlenen_yavru_baglantisi": temizlenen_yavru_sayisi},
        }

    veri = db_hayvandan_payload(db_hayvan, include_photo_urls=False)
    veri["arsivli"] = True
    veri["arsiv_tarihi"] = bugun()
    veri["gebe_mi"] = False
    veri["gebelik_tarihi"] = None
    veri["aktif_tohumlama_id"] = None
    audit_kaydi(
        db,
        kullanici,
        "hayvan_arsivle",
        f"Hayvan arsive alindi: {veri.get('kupe_no') or db_hayvan.id}",
        ciftlik_id=veri.get("ciftlik_id"),
        hedef_tipi="hayvan",
        hedef_id=db_hayvan.id,
    )
    sonuc = response_kaydet(db, db_hayvan, veri, include_photo_urls=False)
    return {"status": "ok", "message": "Hayvan arşive alındı.", "id": db_hayvan.id, "son_guncelleme": sonuc.get("son_guncelleme")}


@app.post("/api/hayvanlar/{hayvan_ref}/fotograflar", response_model=schemas.HayvanResponse)
async def upload_hayvan_fotograflari(
    hayvan_ref: str,
    fotograflar: List[UploadFile] = File(...),
    replace: bool = Form(False),
    beklenen_son_guncelleme: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    kullanici: models.Kullanici = Depends(get_current_user),
):
    db_hayvan = hayvan_bul(db, hayvan_ref, kullanici, yazma=True)
    alt_kayit_cakisma_kontrol(db_hayvan, beklenen_son_guncelleme)
    veri = db_hayvandan_payload(db_hayvan, include_photo_urls=False)
    onceki_paths, _, _ = foto_referanslarini_topla(veri)
    mevcut_paths, mevcut_urls, mevcut_datas = foto_referanslarini_topla(veri)
    mevcut_fotograflar = [] if replace else mevcut_paths + mevcut_urls + mevcut_datas
    kalan_slot = ALP_MAX_PHOTOS_PER_ANIMAL - len(mevcut_fotograflar)
    if kalan_slot <= 0:
        raise HTTPException(status_code=400, detail="Bu hayvan için en fazla 3 fotoğraf eklenebilir.")
    if not fotograflar:
        raise HTTPException(status_code=400, detail="Yüklenecek fotoğraf seçilmedi.")
    yeni_fotograflar: List[str] = []
    for dosya in fotograflar[:kalan_slot]:
        mime = dosya.content_type or "image/jpeg"
        if not mime.startswith("image/"):
            raise HTTPException(status_code=400, detail="Sadece görsel dosyası yüklenebilir.")
        data = await dosya.read()
        if not data:
            continue
        if len(data) > ALP_PHOTO_MAX_SOURCE_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"Fotoğraf çok büyük. Lütfen {ALP_PHOTO_MAX_SOURCE_MB:g} MB altında fotoğraf seçin.",
            )
        mime, data = fotograf_sikistir(mime, data)
        encoded = base64.b64encode(data).decode("ascii")
        yeni_fotograflar.append(f"data:{mime};base64,{encoded}")
    if not yeni_fotograflar:
        raise HTTPException(status_code=400, detail="Yüklenecek geçerli fotoğraf bulunamadı.")
    tum_fotograflar = (mevcut_fotograflar + yeni_fotograflar)[:ALP_MAX_PHOTOS_PER_ANIMAL]
    paths = [foto for foto in tum_fotograflar if storage_path_from_ref(foto)]
    urls = [foto for foto in tum_fotograflar if foto_url_mu(foto) and not storage_path_from_ref(foto)]
    datas = [foto for foto in tum_fotograflar if not foto_url_mu(foto) and not storage_path_from_ref(foto)]
    veri["foto_paths"] = paths
    veri["foto_path"] = paths[0] if paths else None
    veri["foto_urls"] = urls
    veri["foto_url"] = urls[0] if urls else None
    veri["foto_datas"] = datas
    veri["foto_data"] = datas[0] if datas else None
    audit_kaydi(
        db,
        kullanici,
        "hayvan_fotograf_yukle",
        f"Hayvan fotoğrafı yüklendi: {veri.get('kupe_no') or db_hayvan.id} ({len(yeni_fotograflar)} adet)",
        ciftlik_id=veri.get("ciftlik_id"),
        hedef_tipi="hayvan",
        hedef_id=db_hayvan.id,
    )
    sonuc = response_kaydet(db, db_hayvan, veri, include_photo_urls=False)
    if replace:
        yeni_paths, _, _ = foto_referanslarini_topla(sonuc)
        yeni_path_set = set(yeni_paths)
        silinecek_paths = [path for path in onceki_paths if path not in yeni_path_set]
        storage_fotograflari_sil(silinecek_paths)
    return sonuc


def hayvan_fotografi_sil_ve_kaydet(
    db: Session,
    kullanici: models.Kullanici,
    db_hayvan: models.Hayvan,
    veri: Dict[str, Any],
    silinecek_index: int,
):
    paths, urls, datas = foto_referanslarini_topla(veri)
    fotograflar = paths + urls + datas
    if silinecek_index < 0 or silinecek_index >= len(fotograflar):
        raise HTTPException(status_code=404, detail="Fotoğraf bulunamadı.")
    silinen = fotograflar.pop(silinecek_index)
    paths = [foto for foto in fotograflar if storage_path_from_ref(foto)]
    urls = [foto for foto in fotograflar if foto_url_mu(foto) and not storage_path_from_ref(foto)]
    datas = [foto for foto in fotograflar if not foto_url_mu(foto) and not storage_path_from_ref(foto)]
    veri["foto_paths"] = paths
    veri["foto_path"] = paths[0] if paths else None
    veri["foto_urls"] = urls
    veri["foto_url"] = urls[0] if urls else None
    veri["foto_datas"] = datas
    veri["foto_data"] = datas[0] if datas else None
    audit_kaydi(
        db,
        kullanici,
        "hayvan_fotograf_sil",
        f"Hayvan fotoğrafı silindi: {veri.get('kupe_no') or db_hayvan.id}",
        ciftlik_id=veri.get("ciftlik_id"),
        hedef_tipi="hayvan",
        hedef_id=db_hayvan.id,
    )
    sonuc = response_kaydet(db, db_hayvan, veri, include_photo_urls=False)
    storage_fotograflari_sil([silinen])
    return sonuc


@app.delete("/api/hayvanlar/{hayvan_ref}/fotograflar", response_model=schemas.HayvanResponse)
def delete_hayvan_fotografi_by_path(
    hayvan_ref: str,
    foto_path: str = Query(..., min_length=1),
    beklenen_son_guncelleme: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    kullanici: models.Kullanici = Depends(get_current_user),
):
    db_hayvan = hayvan_bul(db, hayvan_ref, kullanici, yazma=True)
    alt_kayit_cakisma_kontrol(db_hayvan, beklenen_son_guncelleme)
    veri = db_hayvandan_payload(db_hayvan, include_photo_urls=False)
    paths, urls, datas = foto_referanslarini_topla(veri)
    fotograflar = paths + urls + datas
    try:
        silinecek_index = fotograflar.index(foto_path)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Fotoğraf bulunamadı.") from exc
    return hayvan_fotografi_sil_ve_kaydet(
        db,
        kullanici,
        db_hayvan,
        veri,
        silinecek_index,
    )


@app.delete("/api/hayvanlar/{hayvan_ref}/fotograflar/{foto_index}", response_model=schemas.HayvanResponse)
def delete_hayvan_fotografi(
    hayvan_ref: str,
    foto_index: int,
    beklenen_son_guncelleme: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    kullanici: models.Kullanici = Depends(get_current_user),
):
    db_hayvan = hayvan_bul(db, hayvan_ref, kullanici, yazma=True)
    alt_kayit_cakisma_kontrol(db_hayvan, beklenen_son_guncelleme)
    veri = db_hayvandan_payload(db_hayvan, include_photo_urls=False)
    return hayvan_fotografi_sil_ve_kaydet(
        db,
        kullanici,
        db_hayvan,
        veri,
        foto_index - 1,
    )


@app.post(
    "/api/hayvanlar/{hayvan_ref}/tohumlamalar",
    response_model=schemas.TohumlamaResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_tohumlama(
    hayvan_ref: str,
    tohumlama: schemas.TohumlamaCreate,
    beklenen_son_guncelleme: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    kullanici: models.Kullanici = Depends(get_current_user),
):
    db_hayvan = hayvan_bul(db, hayvan_ref, kullanici, yazma=True)
    veri = db_hayvandan_payload(db_hayvan, include_photo_urls=False)
    yeni = normalize_tohumlama(model_verisi(tohumlama), yeni=True)
    iz, mevcut = alt_kayit_olusturma_izi(veri.get("tohumlamalar"), yeni, kullanici)
    if mevcut is not None:
        return {**mevcut, "hayvan_id": db_hayvan.id, "hayvan_son_guncelleme": mevcut["_olusturma_surumu"]}
    alt_kayit_cakisma_kontrol(db_hayvan, beklenen_son_guncelleme)
    tohumlama_kurallarini_kontrol(veri, yeni)
    surum = sonraki_surum_zamani(db_hayvan.son_guncelleme)
    yeni.update(_olusturma_izi=iz, _olusturma_surumu=surum)
    veri.setdefault("tohumlamalar", []).append(yeni)
    eski_tohumlama_pozitif_olamaz(veri, yeni)
    tohumlama_sonucunu_isle(veri)
    audit_kaydi(
        db, kullanici, "tohumlama_olustur", "Tohumlama kaydı oluşturuldu.",
        ciftlik_id=veri.get("ciftlik_id"), hedef_tipi="hayvan", hedef_id=db_hayvan.id,
    )
    hayvan_sonuc = response_kaydet(db, db_hayvan, veri, son_guncelleme=surum, include_photo_urls=False)
    return {**yeni, "hayvan_id": db_hayvan.id, "hayvan_son_guncelleme": hayvan_sonuc.get("son_guncelleme")}


@app.put(
    "/api/hayvanlar/{hayvan_ref}/tohumlamalar/{tohumlama_ref}",
    response_model=schemas.TohumlamaResponse,
)
@app.patch(
    "/api/hayvanlar/{hayvan_ref}/tohumlamalar/{tohumlama_ref}",
    response_model=schemas.TohumlamaResponse,
)
def update_tohumlama(
    hayvan_ref: str,
    tohumlama_ref: str,
    tohumlama: schemas.TohumlamaUpdate,
    beklenen_son_guncelleme: Optional[str] = Query(default=None),
    kayitli_secenekler: bool = Query(default=False),
    db: Session = Depends(get_db),
    kullanici: models.Kullanici = Depends(get_current_user),
):
    db_hayvan = hayvan_bul(db, hayvan_ref, kullanici, yazma=True)
    alt_kayit_cakisma_kontrol(db_hayvan, beklenen_son_guncelleme)
    veri = db_hayvandan_payload(db_hayvan, include_photo_urls=False)
    mevcut_kayit = nested_kayit_bul(veri.setdefault("tohumlamalar", []), tohumlama_ref, "Tohumlama")
    kayit = dict(mevcut_kayit)
    degisiklik = model_verisi(tohumlama, exclude_unset=True)
    kayit.update(degisiklik)
    kayit = normalize_tohumlama(kayit)
    alanlar = {alan for alan in degisiklik if kayit.get(alan) != mevcut_kayit.get(alan)}
    if kayitli_secenekler is True:
        for alan, tur in (("suni_isim", "suni"), ("veteriner", "veteriner")):
            kontrol = alan in alanlar or (tur == "suni" and "sekil" in alanlar)
            if not kontrol or (tur == "suni" and kayit.get("sekil") == "Boğa"):
                continue
            deger = metin(kayit.get(alan))
            if not deger and tur == "veteriner":
                continue
            secenek = tohumlama_secenegi_sorgusu(db, db_hayvan.ciftlik_id, tur, deger).first()
            if not secenek:
                raise HTTPException(409, "Seçenek çiftlik listesinde yok. Listeyi yenileyip yeniden seçin.")
            kayit[alan] = secenek.ad
    ureme_degisti = bool(alanlar - {"suni_isim", "veteriner"})
    if ureme_degisti:
        doguma_bagli_tohumlama_duzenleme_kontrolu(veri, mevcut_kayit, kayit)
        tohumlama_tarih_kurallarini_kontrol(veri, kayit)
    for index, mevcut in enumerate(veri["tohumlamalar"]):
        if mevcut.get("id") == kayit.get("id"):
            veri["tohumlamalar"][index] = kayit
            break
    if ureme_degisti:
        if alanlar & {"gebe_mi", "tarih"}:
            eski_tohumlama_pozitif_olamaz(veri, kayit)
        tohumlama_sonucunu_isle(veri)
    audit_kaydi(
        db, kullanici, "tohumlama_guncelle", "Tohumlama kaydı güncellendi.",
        ciftlik_id=veri.get("ciftlik_id"), hedef_tipi="hayvan", hedef_id=db_hayvan.id,
    )
    hayvan_sonuc = response_kaydet(db, db_hayvan, veri, include_photo_urls=False)
    return {**kayit, "hayvan_id": db_hayvan.id, "hayvan_son_guncelleme": hayvan_sonuc.get("son_guncelleme")}


@app.delete("/api/hayvanlar/{hayvan_ref}/tohumlamalar/{tohumlama_ref}", response_model=schemas.IslemSonucResponse)
def delete_tohumlama(
    hayvan_ref: str,
    tohumlama_ref: str,
    beklenen_son_guncelleme: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    kullanici: models.Kullanici = Depends(get_current_user),
):
    db_hayvan = hayvan_bul(db, hayvan_ref, kullanici, yazma=True)
    alt_kayit_cakisma_kontrol(db_hayvan, beklenen_son_guncelleme)
    veri = db_hayvandan_payload(db_hayvan, include_photo_urls=False)
    kayit = nested_kayit_bul(veri.setdefault("tohumlamalar", []), tohumlama_ref, "Tohumlama")
    if tohumlama_doguma_bagli_mi(veri, kayit):
        raise doguma_bagli_tohumlama_silme_hatasi()
    silinen = nested_kayit_sil(veri.setdefault("tohumlamalar", []), tohumlama_ref, "Tohumlama")
    tohumlama_sonucunu_isle(veri)
    audit_kaydi(
        db, kullanici, "tohumlama_sil", "Tohumlama kaydı silindi.",
        ciftlik_id=veri.get("ciftlik_id"), hedef_tipi="hayvan", hedef_id=db_hayvan.id,
    )
    hayvan_sonuc = response_kaydet(db, db_hayvan, veri, include_photo_urls=False)
    return {"status": "ok", "message": "Tohumlama kaydı silindi.", "id": silinen.get("id"), "son_guncelleme": hayvan_sonuc.get("son_guncelleme")}


@app.post(
    "/api/hayvanlar/{hayvan_ref}/asi-prosedurler",
    response_model=schemas.AsiProsedurResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_asi(
    hayvan_ref: str,
    asi: schemas.AsiProsedurCreate,
    beklenen_son_guncelleme: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    kullanici: models.Kullanici = Depends(get_current_user),
):
    db_hayvan = hayvan_bul(db, hayvan_ref, kullanici, yazma=True)
    veri = db_hayvandan_payload(db_hayvan, include_photo_urls=False)
    yeni = normalize_asi(model_verisi(asi), yeni=True)
    iz = hashlib.sha256(json.dumps([kullanici.id, yeni], sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    for mevcut in veri.get("asi_prosedurler") or []:
        if mevcut.get("id") != yeni["id"]:
            continue
        if mevcut.get("_olusturma_izi") == iz and mevcut.get("_olusturma_surumu"):
            return {**mevcut, "hayvan_id": db_hayvan.id, "hayvan_son_guncelleme": mevcut["_olusturma_surumu"]}
        raise HTTPException(409, "Bu aşı/prosedür kimliği zaten kullanılıyor.")
    alt_kayit_cakisma_kontrol(db_hayvan, beklenen_son_guncelleme)
    surum = sonraki_surum_zamani(db_hayvan.son_guncelleme)
    yeni.update(_olusturma_izi=iz, _olusturma_surumu=surum)
    veri.setdefault("asi_prosedurler", []).append(yeni)
    audit_kaydi(
        db, kullanici, "asi_prosedur_olustur", "Aşı/prosedür kaydı oluşturuldu.",
        ciftlik_id=veri.get("ciftlik_id"), hedef_tipi="hayvan", hedef_id=db_hayvan.id,
    )
    hayvan_sonuc = response_kaydet(db, db_hayvan, veri, son_guncelleme=surum, include_photo_urls=False)
    return {**yeni, "hayvan_id": db_hayvan.id, "hayvan_son_guncelleme": hayvan_sonuc.get("son_guncelleme")}


@app.put(
    "/api/hayvanlar/{hayvan_ref}/asi-prosedurler/{asi_ref}",
    response_model=schemas.AsiProsedurResponse,
)
@app.patch(
    "/api/hayvanlar/{hayvan_ref}/asi-prosedurler/{asi_ref}",
    response_model=schemas.AsiProsedurResponse,
)
def update_asi(
    hayvan_ref: str,
    asi_ref: str,
    asi: schemas.AsiProsedurUpdate,
    beklenen_son_guncelleme: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    kullanici: models.Kullanici = Depends(get_current_user),
):
    db_hayvan = hayvan_bul(db, hayvan_ref, kullanici, yazma=True)
    alt_kayit_cakisma_kontrol(db_hayvan, beklenen_son_guncelleme)
    veri = db_hayvandan_payload(db_hayvan, include_photo_urls=False)
    kayit = nested_kayit_bul(veri.setdefault("asi_prosedurler", []), asi_ref, "Aşı/prosedür")
    kayit.update(model_verisi(asi, exclude_unset=True))
    kayit = normalize_asi(kayit)
    for index, mevcut in enumerate(veri["asi_prosedurler"]):
        if mevcut.get("id") == kayit.get("id"):
            veri["asi_prosedurler"][index] = kayit
            break
    audit_kaydi(
        db, kullanici, "asi_prosedur_guncelle", "Aşı/prosedür kaydı güncellendi.",
        ciftlik_id=veri.get("ciftlik_id"), hedef_tipi="hayvan", hedef_id=db_hayvan.id,
    )
    hayvan_sonuc = response_kaydet(db, db_hayvan, veri, include_photo_urls=False)
    return {**kayit, "hayvan_id": db_hayvan.id, "hayvan_son_guncelleme": hayvan_sonuc.get("son_guncelleme")}


@app.delete("/api/hayvanlar/{hayvan_ref}/asi-prosedurler/{asi_ref}", response_model=schemas.IslemSonucResponse)
def delete_asi(
    hayvan_ref: str,
    asi_ref: str,
    beklenen_son_guncelleme: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    kullanici: models.Kullanici = Depends(get_current_user),
):
    db_hayvan = hayvan_bul(db, hayvan_ref, kullanici, yazma=True)
    alt_kayit_cakisma_kontrol(db_hayvan, beklenen_son_guncelleme)
    veri = db_hayvandan_payload(db_hayvan, include_photo_urls=False)
    silinen = nested_kayit_sil(veri.setdefault("asi_prosedurler", []), asi_ref, "Aşı/prosedür")
    audit_kaydi(
        db, kullanici, "asi_prosedur_sil", "Aşı/prosedür kaydı silindi.",
        ciftlik_id=veri.get("ciftlik_id"), hedef_tipi="hayvan", hedef_id=db_hayvan.id,
    )
    hayvan_sonuc = response_kaydet(db, db_hayvan, veri, include_photo_urls=False)
    return {"status": "ok", "message": "Aşı/prosedür kaydı silindi.", "id": silinen.get("id"), "son_guncelleme": hayvan_sonuc.get("son_guncelleme")}


@app.post(
    "/api/hayvanlar/{hayvan_ref}/dogumlar",
    response_model=schemas.DogumResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_dogum(
    hayvan_ref: str,
    dogum: schemas.DogumCreate,
    beklenen_son_guncelleme: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    kullanici: models.Kullanici = Depends(get_current_user),
):
    hayvan_kimlik_yazma_kilidi(db)
    db_hayvan = hayvan_bul(db, hayvan_ref, kullanici, yazma=True)
    anne = db_hayvandan_payload(db_hayvan, include_photo_urls=False)
    yeni = normalize_dogum(model_verisi(dogum), yeni=True)
    iz, mevcut = alt_kayit_olusturma_izi(anne.get("dogumlar"), yeni, kullanici)
    if mevcut is not None:
        yavru_surumleri = mevcut.get("_olusturma_yavru_surumleri") or {}
        yavrular = [
            {**yavru, "son_guncelleme": yavru_surumleri.get(yavru.get("hayvan_id") or yavru.get("id"))}
            for yavru in mevcut.get("yavrular") or []
        ]
        return {**mevcut, "yavrular": yavrular, "hayvan_son_guncelleme": mevcut["_olusturma_surumu"]}
    alt_kayit_cakisma_kontrol(db_hayvan, beklenen_son_guncelleme)
    if not hayvan_aktif_mi(anne):
        raise HTTPException(status_code=400, detail="Pasif hayvana dogum kaydi eklenemez.")
    if anne.get("cins") in ERKEK_CINSLER or anne.get("cinsiyet") == "Erkek":
        raise HTTPException(status_code=400, detail="Erkek hayvana doğum kaydı eklenemez.")
    dogum_tarihi = parse_tarih(yeni.get("tarih"), "Doğum tarihi", zorunlu=True)
    if dogum_tarihi is None:
        raise HTTPException(400, "Yeni doğum kaydı için geçerli bir tarih gereklidir.")
    anne_dogum_tarihini_kontrol(anne, dogum_tarihi)
    gebelik_tarihi = parse_tarih(anne.get("gebelik_tarihi"), "Gebelik tarihi")
    if gebelik_tarihi and dogum_tarihi < gebelik_tarihi:
        raise HTTPException(status_code=400, detail="Doğum tarihi gebelik başlangıcından önce olamaz.")

    yavru_kupeleri = []
    yavru_idler = [metin(y.get("hayvan_id") or y.get("id")) for y in yeni.get("yavrular") or []]
    yavru_idler = [kimlik for kimlik in yavru_idler if kimlik]
    if len(yavru_idler) != len(set(yavru_idler)):
        raise HTTPException(status_code=400, detail="Yavru kimlikleri kendi icinde tekrar edemez.")
    for yavru in yeni.get("yavrular") or []:
        alanlar = ["resmi_kupe_no", "ciftlik_kupe_no"]
        if not any(yavru.get(alan) for alan in alanlar):
            alanlar = ["kupe"]
        for kupe in {kupe_eslesme_anahtari(yavru.get(alan)) for alan in alanlar}:
            if kupe:
                yavru_kupeleri.append(kupe)
    if len(yavru_kupeleri) != len(set(yavru_kupeleri)):
        raise HTTPException(status_code=400, detail="Yavru küpe numaraları kendi içinde tekrar edemez.")
    if yavru_kupeleri and kupe_eslesen_idler(
        db.query(models.Hayvan).filter_by(ciftlik_id=anne.get("ciftlik_id")), set(yavru_kupeleri), limit=1
    ):
        raise HTTPException(status_code=400, detail="Yavru küpe numarası bu çiftlikte zaten kayıtlı.")

    kaydedilen_yavrular = []
    for yavru in yeni.get("yavrular") or []:
        yavru_id = metin(yavru.get("hayvan_id") or yavru.get("id")) or yeni_id()
        if db.query(models.Hayvan).filter(models.Hayvan.id == yavru_id).first():
            raise HTTPException(status_code=400, detail="Yavru kimligi zaten kayitli.")
        silinmis_hayvan_kimligini_kontrol_et(db, yavru_id)
        yavru_resmi = yavru.get("resmi_kupe_no") or ""
        yavru_ciftlik = yavru.get("ciftlik_kupe_no") or ""
        yavru_kupe = yavru_ciftlik or yavru_resmi or yavru.get("kupe") or yavru_id
        yavru_veri = normalize_hayvan(
            {
                "id": yavru_id,
                "ciftlik_id": anne.get("ciftlik_id"),
                "kupe_no": yavru_kupe,
                "resmi_kupe_no": yavru_resmi,
                "ciftlik_kupe_no": yavru_ciftlik,
                "dogum_tarihi": yeni["tarih"],
                "cins": yavru.get("cins") or "Bilinmiyor",
                "anne_kupe": anne.get("kupe_no") or anne.get("id"),
                "kayit_tarihi": simdi(),
                "durum": "Buzağı",
                "gebe_mi": False,
                "olu": False,
                "kesildi": False,
                "arsivli": False,
                "tohumlamalar": [],
                "dogumlar": [],
                "asi_prosedurler": [],
            }
        )
        yavru_db = models.Hayvan(id=yavru_id)
        db.add(yavru_db)
        db_hayvana_yaz(db, yavru_db, yavru_veri)
        kaydedilen_yavrular.append({
            "id": yavru_id,
            "hayvan_id": yavru_id,
            "kupe": yavru_kupe,
            "son_guncelleme": yavru_veri["son_guncelleme"],
            "resmi_kupe_no": yavru_resmi,
            "ciftlik_kupe_no": yavru_ciftlik,
            "cins": yavru_veri["cins"],
        })

    yeni["yavrular"] = kaydedilen_yavrular
    surum = sonraki_surum_zamani(db_hayvan.son_guncelleme)
    yeni.update(
        _olusturma_izi=iz,
        _olusturma_surumu=surum,
        _olusturma_yavru_surumleri={y["hayvan_id"]: y["son_guncelleme"] for y in kaydedilen_yavrular},
    )
    anne.setdefault("dogumlar", []).append(yeni)
    dogum_sonrasi_durum(anne)
    audit_kaydi(
        db, kullanici, "dogum_olustur", "Doğum/laktasyon kaydı oluşturuldu.",
        ciftlik_id=anne.get("ciftlik_id"), hedef_tipi="hayvan", hedef_id=db_hayvan.id,
    )
    hayvan_sonuc = response_kaydet(db, db_hayvan, anne, son_guncelleme=surum, include_photo_urls=False)
    return {**yeni, "hayvan_son_guncelleme": hayvan_sonuc.get("son_guncelleme")}


@app.put("/api/hayvanlar/{hayvan_ref}/dogumlar/{dogum_ref}", response_model=schemas.DogumResponse)
@app.patch("/api/hayvanlar/{hayvan_ref}/dogumlar/{dogum_ref}", response_model=schemas.DogumResponse)
def update_dogum(
    hayvan_ref: str,
    dogum_ref: str,
    dogum: schemas.DogumUpdate,
    beklenen_son_guncelleme: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    kullanici: models.Kullanici = Depends(get_current_user),
):
    hayvan_kimlik_yazma_kilidi(db)
    db_hayvan = hayvan_bul(db, hayvan_ref, kullanici, yazma=True)
    alt_kayit_cakisma_kontrol(db_hayvan, beklenen_son_guncelleme)
    veri = db_hayvandan_payload(db_hayvan, include_photo_urls=False)
    if veri.get("cins") in ERKEK_CINSLER or veri.get("cinsiyet") == "Erkek":
        raise HTTPException(status_code=400, detail="Erkek hayvanın doğum kaydı düzenlenemez.")
    mevcut_kayit = nested_kayit_bul(veri.setdefault("dogumlar", []), dogum_ref, "Doğum")
    eski_tarih = mevcut_kayit.get("tarih")
    kayit = dict(mevcut_kayit)
    degisiklikler = model_verisi(dogum, exclude_unset=True)
    # The profile editor only changes birth details, not calf links.
    degisiklikler.pop("yavrular", None)
    kayit.update(degisiklikler)
    kayit = normalize_dogum(kayit)
    dogum_tarihi = parse_tarih(kayit.get("tarih"), "Doğum tarihi", zorunlu=True)
    if eski_tarih != kayit.get("tarih"):
        anne_dogum_tarihini_kontrol(veri, dogum_tarihi)
    for index, mevcut in enumerate(veri["dogumlar"]):
        if mevcut is kayit or mevcut.get("id") == kayit.get("id"):
            veri["dogumlar"][index] = kayit
            break
    dogum_tarihi_degisimlerini_yavrulara_yansit(
        db,
        db_hayvan,
        [{**mevcut_kayit, "tarih": eski_tarih}],
        [kayit],
    )
    audit_kaydi(
        db, kullanici, "dogum_guncelle", "Doğum/laktasyon kaydı güncellendi.",
        ciftlik_id=veri.get("ciftlik_id"), hedef_tipi="hayvan", hedef_id=db_hayvan.id,
    )
    hayvan_sonuc = response_kaydet(db, db_hayvan, veri, include_photo_urls=False)
    return {**kayit, "hayvan_son_guncelleme": hayvan_sonuc.get("son_guncelleme")}


@app.delete("/api/hayvanlar/{hayvan_ref}/dogumlar/{dogum_ref}", response_model=schemas.IslemSonucResponse)
def delete_dogum(
    hayvan_ref: str,
    dogum_ref: str,
    beklenen_son_guncelleme: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    kullanici: models.Kullanici = Depends(get_current_user),
):
    db_hayvan = hayvan_bul(db, hayvan_ref, kullanici, yazma=True)
    alt_kayit_cakisma_kontrol(db_hayvan, beklenen_son_guncelleme)
    veri = db_hayvandan_payload(db_hayvan, include_photo_urls=False)
    silinen = nested_kayit_sil(veri.setdefault("dogumlar", []), dogum_ref, "Doğum")
    audit_kaydi(
        db, kullanici, "dogum_sil", "Doğum/laktasyon kaydı silindi.",
        ciftlik_id=veri.get("ciftlik_id"), hedef_tipi="hayvan", hedef_id=db_hayvan.id,
    )
    hayvan_sonuc = response_kaydet(db, db_hayvan, veri, include_photo_urls=False)
    return {"status": "ok", "message": "Doğum/laktasyon kaydı silindi.", "id": silinen.get("id"), "son_guncelleme": hayvan_sonuc.get("son_guncelleme")}


@app.post("/api/geri-al", response_model=schemas.GeriAlResponse)
def geri_al(
    istek: schemas.GeriAlRequest,
    db: Session = Depends(get_db),
    kullanici: models.Kullanici = Depends(get_current_user),
):
    hayvan_kimlik_yazma_kilidi(db)
    islemler = istek.guncellemeler + istek.silmeler
    idler = [metin(k.id) for k in islemler]
    if not idler or any(not kimlik for kimlik in idler) or len(set(idler)) != len(idler):
        raise HTTPException(status_code=400, detail="Geri alma kayitlari bos veya tekrarli.")
    hayvanlar = {
        h.id: h for h in db.query(models.Hayvan)
        .filter(models.Hayvan.id.in_(idler)).order_by(models.Hayvan.id).with_for_update().all()
    }
    for kayit in islemler:
        hayvan = hayvanlar.get(kayit.id)
        if hayvan is None:
            raise HTTPException(status_code=409, detail="Geri alinacak hayvan artik bulunamiyor.")
        ciftlik_erisim_kontrol(kullanici, hayvan.ciftlik_id)
        if not parse_zaman_sessiz(kayit.beklenen_son_guncelleme):
            raise HTTPException(status_code=400, detail="Geri alma icin kayit surumu zorunludur.")
        alt_kayit_cakisma_kontrol(hayvan, kayit.beklenen_son_guncelleme)

    silme_idler = [kayit.id for kayit in istek.silmeler]
    if silme_idler and db.query(models.HayvanOlay.id).filter(models.HayvanOlay.hayvan_id.in_(silme_idler)).first():
        raise HTTPException(409, "Olay kaydı bulunan hayvan geri alma ile silinemez.")

    guncellenenler = []
    for kayit in istek.guncellemeler:
        if kayit.veri is None:
            raise HTTPException(status_code=400, detail="Geri yuklenecek hayvan verisi eksik.")
        hayvan = hayvanlar[kayit.id]
        onceki = db_hayvandan_payload(hayvan, include_photo_urls=False)
        veri = dict(onceki)
        guncelleme = model_verisi(kayit.veri, exclude_unset=True)
        guncelleme.pop("id", None)
        guncelleme.pop("ciftlik_id", None)
        veri.update(guncelleme)
        veri["id"] = hayvan.id
        veri["ciftlik_id"] = hayvan.ciftlik_id
        veri = normalize_hayvan(veri, hayvan_id=hayvan.id)
        eski_dogumlar = {d.get("id"): d for d in onceki.get("dogumlar") or []}
        geri_yuklenenler = {k.id: k for k in istek.guncellemeler}
        for dogum in veri.get("dogumlar") or []:
            eski = eski_dogumlar.get(dogum.get("id"))
            if not eski or eski.get("tarih") == dogum.get("tarih"):
                continue
            for yavru in eski.get("yavrular") or []:
                ref = metin(yavru.get("hayvan_id") or yavru.get("id"))
                kayit = geri_yuklenenler.get(ref)
                if not ref or not kayit or not kayit.veri or kayit.veri.dogum_tarihi != dogum.get("tarih"):
                    raise HTTPException(status_code=409, detail="Bagli yavrularin surumleri olmadan dogum tarihi geri alinamaz. Dogum tarihini duzenleyin.")
        onceki_tohumlamalar = {k["id"]: k for k in onceki.get("tohumlamalar") or []}
        yeni_tohumlamalar = {k["id"]: k for k in veri.get("tohumlamalar") or []}
        for kimlik, eski in onceki_tohumlamalar.items():
            if tohumlama_doguma_bagli_mi(onceki, eski):
                if kimlik not in yeni_tohumlamalar:
                    raise doguma_bagli_tohumlama_silme_hatasi()
                doguma_bagli_tohumlama_duzenleme_kontrolu(onceki, eski, yeni_tohumlamalar[kimlik])
        alt_kayit_tarihlerini_kontrol(veri)
        kupe_cakismasi_kontrol(db, veri, haric_id=hayvan.id, ciftlik_id=hayvan.ciftlik_id)
        foto_erisim_kontrol(veri, kullanici, mevcut=onceki)
        veri["son_guncelleme"] = sonraki_surum_zamani(hayvan.son_guncelleme)
        db_hayvana_yaz(db, hayvan, veri)
        guncellenenler.append(hayvan)
        audit_kaydi(db, kullanici, "geri_al", "Hayvan onceki haline donduruldu.",
                    ciftlik_id=hayvan.ciftlik_id, hedef_tipi="hayvan", hedef_id=hayvan.id)

    silinen_idler = []
    silinecek_fotograflar = []
    for kayit in istek.silmeler:
        hayvan = hayvanlar[kayit.id]
        veri = db_hayvandan_payload(hayvan, include_photo_urls=False)
        silinecek_fotograflar.extend(foto_referanslarini_topla(veri)[0])
        silinen_hayvan_dogum_referanslarini_temizle(db, hayvan.id, veri, hayvan.ciftlik_id)
        audit_kaydi(db, kullanici, "hayvan_sil", "Geri alma ile yeni hayvan kaldirildi.",
                    ciftlik_id=hayvan.ciftlik_id, hedef_tipi="hayvan", hedef_id=hayvan.id)
        silinen_idler.append(hayvan.id)
        hayvan_silme_kayitlarini_koru(db, db.query(models.Hayvan.id).filter_by(id=hayvan.id))
        db.delete(hayvan)
    # One commit: validation/conflict/DB errors roll back every affected animal.
    db.commit()
    sonuc = [db_hayvandan_payload(h, include_photo_urls=False) for h in guncellenenler]
    storage_fotograflari_sil(silinecek_fotograflar)
    return {"status": "ok", "hayvanlar": sonuc, "silinen_idler": silinen_idler}


@app.post("/api/hayvanlar/{hayvan_ref}/dogum-senkron", response_model=schemas.GeriAlResponse)
def dogum_senkron(
    hayvan_ref: str,
    istek: schemas.DogumSenkronRequest,
    beklenen_son_guncelleme: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    kullanici: models.Kullanici = Depends(get_current_user),
):
    hayvan_kimlik_yazma_kilidi(db)
    anne_db = hayvan_bul(db, hayvan_ref, kullanici, yazma=True)
    ham = istek.model_dump(exclude_unset=True, by_alias=True)
    islem_id = hashlib.sha256(json.dumps(
        [anne_db.id, ham], sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    yavru_idler = [metin(y.id) for y in istek.yavrular]
    if any(not i for i in yavru_idler) or len(set(yavru_idler)) != len(yavru_idler) or anne_db.id in yavru_idler:
        raise HTTPException(status_code=400, detail="Dogum yavru kimlikleri eksik veya tekrarli.")
    onceki_islem = db.query(models.IslemGecmisi).filter_by(
        islem_tipi="dogum_senkron", hedef_id=islem_id,
        ciftlik_id=anne_db.ciftlik_id).first()
    if onceki_islem:
        # The response may have been lost after commit. Do not create twice.
        kayitlar = [anne_db] + [hayvan_bul(db, i, kullanici) for i in yavru_idler]
        return {"hayvanlar": [db_hayvandan_payload(h, include_photo_urls=False) for h in kayitlar]}
    if not parse_zaman_sessiz(beklenen_son_guncelleme):
        raise HTTPException(status_code=400, detail="Dogum senkronu icin annenin kayit surumu zorunludur.")
    alt_kayit_cakisma_kontrol(anne_db, beklenen_son_guncelleme)
    onceki = db_hayvandan_payload(anne_db, include_photo_urls=False)
    if not hayvan_aktif_mi(onceki) or onceki.get("cinsiyet") == "Erkek" or onceki.get("cins") in ERKEK_CINSLER:
        raise HTTPException(status_code=400, detail="Dogum icin aktif disi hayvan gerekir.")
    veri = dict(onceki)
    guncelleme = model_verisi(istek.anne, exclude_unset=True)
    for key in ("id", "ciftlik_id", "son_guncelleme", "base_son_guncelleme"):
        guncelleme.pop(key, None)
    veri.update(guncelleme)
    veri = normalize_hayvan(veri, hayvan_id=anne_db.id)
    mevcut_dogum_idler = {d.get("id") for d in onceki.get("dogumlar") or []}
    dogumlar = {d["id"]: d for d in veri.get("dogumlar") or []}
    if (len(set(istek.dogum_idler)) != len(istek.dogum_idler)
            or any(i in mevcut_dogum_idler or i not in dogumlar for i in istek.dogum_idler)):
        raise HTTPException(status_code=409, detail="Dogum islemi zaten uygulanmis veya kaydi eksik.")
    gebelik = parse_tarih(onceki.get("gebelik_tarihi"), "Gebelik tarihi")
    if gebelik and any(parse_tarih(dogumlar[i].get("tarih"), "Dogum tarihi", zorunlu=True) < gebelik for i in istek.dogum_idler):
        raise HTTPException(status_code=400, detail="Dogum tarihi gebelik baslangicindan once olamaz.")
    yeni_tohumlamalar = {t["id"]: t for t in veri.get("tohumlamalar") or []}
    for eski in onceki.get("tohumlamalar") or []:
        if tohumlama_doguma_bagli_mi(onceki, eski):
            if eski["id"] not in yeni_tohumlamalar:
                raise doguma_bagli_tohumlama_silme_hatasi()
            doguma_bagli_tohumlama_duzenleme_kontrolu(onceki, eski, yeni_tohumlamalar[eski["id"]])
    alt_kayit_tarihlerini_kontrol(veri, onceki)
    foto_erisim_kontrol(veri, kullanici, mevcut=onceki)
    kupe_cakismasi_kontrol(db, veri, haric_id=anne_db.id, ciftlik_id=anne_db.ciftlik_id)
    baglantilar = {}
    for kimlik in istek.dogum_idler:
        for yavru in dogumlar[kimlik].get("yavrular") or []:
            yavru_id = metin(yavru.get("hayvan_id") or yavru.get("id"))
            if not yavru_id or yavru_id in baglantilar:
                raise HTTPException(status_code=400, detail="Yavru dogum baglantisi eksik veya tekrarli.")
            baglantilar[yavru_id] = dogumlar[kimlik]["tarih"]
    if set(baglantilar) != set(yavru_idler):
        raise HTTPException(status_code=400, detail="Yavru kayitlari dogumla eslesmiyor.")
    yeni_kayitlar = []
    kupeler = hayvan_kupe_anahtarlari(veri)
    for yavru in istek.yavrular:
        cocuk = normalize_hayvan(model_verisi(yavru))
        if db.query(models.Hayvan).filter_by(id=cocuk["id"]).first():
            raise HTTPException(status_code=409, detail="Yavru kimligi zaten kayitli.")
        silinmis_hayvan_kimligini_kontrol_et(db, cocuk["id"])
        if cocuk.get("ciftlik_id") not in (None, anne_db.ciftlik_id):
            raise HTTPException(status_code=403, detail="Yavru baska ciftlige kaydedilemez.")
        cocuk["ciftlik_id"] = anne_db.ciftlik_id
        cocuk["anne_kupe"] = anne_db.id
        if cocuk["dogum_tarihi"] != baglantilar[cocuk["id"]]:
            raise HTTPException(status_code=400, detail="Yavru dogum tarihi anne kaydiyla eslesmiyor.")
        anahtarlar = hayvan_kupe_anahtarlari(cocuk)
        if kupeler.intersection(anahtarlar):
            raise HTTPException(status_code=400, detail="Dogum kupeleri tekrar edemez.")
        kupeler.update(anahtarlar)
        kupe_cakismasi_kontrol(db, cocuk, ciftlik_id=anne_db.ciftlik_id)
        alt_kayit_tarihlerini_kontrol(cocuk)
        foto_erisim_kontrol(cocuk, kullanici)
        yeni_kayitlar.append((models.Hayvan(id=cocuk["id"]), cocuk))
    dogum_tarihi_degisimlerini_yavrulara_yansit(db, anne_db,
        onceki.get("dogumlar") or [], veri.get("dogumlar") or [])
    veri["son_guncelleme"] = sonraki_surum_zamani(anne_db.son_guncelleme)
    db_hayvana_yaz(db, anne_db, veri)
    for kayit, cocuk in yeni_kayitlar:
        db.add(kayit)
        db_hayvana_yaz(db, kayit, cocuk)
    audit_kaydi(db, kullanici, "dogum_senkron", "Dogum ve yavrular birlikte kaydedildi.",
                ciftlik_id=anne_db.ciftlik_id, hedef_tipi="dogum_islemi", hedef_id=islem_id)
    db.commit()
    return {"hayvanlar": [db_hayvandan_payload(h, include_photo_urls=False)
                          for h in [anne_db] + [k for k, _ in yeni_kayitlar]]}


@app.get("/api/uyarilar", response_model=List[schemas.UyariResponse])
def get_uyarilar(
    ciftlik_id: Optional[str] = None,
    db: Session = Depends(get_db),
    kullanici: models.Kullanici = Depends(get_current_user),
):
    hayvanlar = [db_hayvandan_payload(h, include_photo_urls=False) for h in hayvan_sorgusu_scope(db, kullanici, ciftlik_id).all()]
    return uyarilari_hesapla(hayvanlar)


@app.get("/api/raporlar/ozet", response_model=schemas.RaporOzetResponse)
def get_rapor_ozet(
    ciftlik_id: Optional[str] = None,
    db: Session = Depends(get_db),
    kullanici: models.Kullanici = Depends(get_current_user),
):
    hayvanlar = [db_hayvandan_payload(h, include_photo_urls=False) for h in hayvan_sorgusu_scope(db, kullanici, ciftlik_id).all()]
    aktif_hayvanlar = [h for h in hayvanlar if hayvan_aktif_mi(h)]
    cinsiyet_dagilimi: Dict[str, int] = {}
    hayvan_tipi_dagilimi: Dict[str, int] = {}
    for h in aktif_hayvanlar:
        tip = h.get("cins") or "Bilinmiyor"
        cinsiyet = h.get("cinsiyet") or ("Erkek" if tip in ERKEK_CINSLER else "Dişi")
        cinsiyet_dagilimi[cinsiyet] = cinsiyet_dagilimi.get(cinsiyet, 0) + 1
        hayvan_tipi_dagilimi[tip] = hayvan_tipi_dagilimi.get(tip, 0) + 1
    uyarilar = uyarilari_hesapla(hayvanlar)
    return {
        "toplam": len(hayvanlar),
        "aktif": sum(1 for h in hayvanlar if hayvan_aktif_mi(h)),
        "gebe": sum(1 for h in hayvanlar if hayvan_aktif_mi(h) and h.get("gebe_mi")),
        "arsivli": sum(1 for h in hayvanlar if h.get("arsivli")),
        "olu": sum(1 for h in hayvanlar if h.get("olu")),
        "kesildi": sum(1 for h in hayvanlar if h.get("kesildi")),
        "cins_dagilimi": cinsiyet_dagilimi,
        "hayvan_tipi_dagilimi": hayvan_tipi_dagilimi,
        "acik_uyari": len(uyarilar),
    }


@app.get("/api/sistem-durumu", response_model=schemas.SistemDurumuResponse)
def get_sistem_durumu(
    db: Session = Depends(get_db),
    _: models.Kullanici = Depends(require_admin),
):
    db_bytes = database_boyutu_bytes(db)
    db_mb = round((db_bytes or 0) / (1024 * 1024), 2) if db_bytes is not None else None
    db_yuzde = round((db_mb / ALP_DB_QUOTA_MB) * 100, 1) if db_mb is not None and ALP_DB_QUOTA_MB else None
    toplam_hayvan = db.query(models.Hayvan).count()
    aktif_hayvan = (
        db.query(models.Hayvan)
        .filter(
            models.Hayvan.arsivli.is_(False),
            models.Hayvan.olu.is_(False),
            models.Hayvan.kesildi.is_(False),
            or_(models.Hayvan.durum_notu.is_(None), models.Hayvan.durum_notu != "Satıldı"),
        )
        .count()
    )
    foto_istatistik = veri_json_fotograf_istatistikleri(db)
    storage_aktif = bool(SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY and ALP_PHOTO_BUCKET)
    tahmini_foto_adet = 0
    ortalama_mb = 0.18
    if ALP_STORAGE_QUOTA_MB:
        tahmini_foto_adet = int(ALP_STORAGE_QUOTA_MB / ortalama_mb)
    return {
        "olusturma_zamani": simdi(),
        "database": {
            "backend": engine.url.get_backend_name(),
            "boyut_bytes": db_bytes,
            "boyut_mb": db_mb,
            "limit_mb": ALP_DB_QUOTA_MB,
            "kullanim_yuzde": db_yuzde,
        },
        "storage": {
            "aktif": storage_aktif,
            "bucket": ALP_PHOTO_BUCKET,
            "public_url": ALP_PHOTO_BUCKET_PUBLIC,
            "signed_url_ttl_seconds": ALP_PHOTO_SIGNED_URL_TTL_SECONDS,
            "limit_mb": ALP_STORAGE_QUOTA_MB,
            "tahmini_foto_kapasitesi": tahmini_foto_adet,
            "not": "Kapasite tahmini 180 KB ortalama sıkıştırılmış fotoğrafa göre hesaplanır.",
        },
        "kayit_sayilari": {
            "ciftlik": db.query(models.Ciftlik).count(),
            "kullanici": db.query(models.Kullanici).count(),
            "hayvan": toplam_hayvan,
            "aktif_hayvan": aktif_hayvan,
            "arsivli_hayvan": db.query(models.Hayvan).filter(models.Hayvan.arsivli.is_(True)).count(),
            "tohumlama": db.query(models.Tohumlama).count(),
            "asi_prosedur": db.query(models.AsiProsedur).count(),
            "islem_gecmisi": db.query(models.IslemGecmisi).count(),
        },
        "fotograflar": foto_istatistik,
        "limitler": {
            "hayvan_basi_maks_fotograf": ALP_MAX_PHOTOS_PER_ANIMAL,
            "storage_env": "SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY + ALP_PHOTO_BUCKET",
        },
    }


def veri_sagligi_raporu(db: Session) -> Dict[str, Any]:
    ciftlikler = db.query(models.Ciftlik).all()
    kullanicilar = db.query(models.Kullanici).all()
    hayvanlar = db.query(models.Hayvan).all()
    ciftlik_adlari = {c.id: c.ad for c in ciftlikler}
    hayvan_idleri = {h.id for h in hayvanlar}
    kontroller: List[Dict[str, Any]] = []

    def ekle(seviye: str, baslik: str, mesaj: str, adet: int, ornekler: Iterable[Any] = (), onerilen_islem: Optional[str] = None) -> None:
        if adet <= 0 and seviye != "bilgi":
            return
        kontroller.append(
            {
                "seviye": seviye,
                "baslik": baslik,
                "mesaj": mesaj,
                "adet": int(adet),
                "ornekler": [metin(ornek) for ornek in list(ornekler)[:12]],
                "onerilen_islem": onerilen_islem,
            }
        )

    def hayvan_etiketi(h: models.Hayvan) -> str:
        kupe = h.ciftlik_kupe_no or h.resmi_kupe_no or h.id
        ciftlik = ciftlik_adlari.get(h.ciftlik_id or "", h.ciftlik_id or "ciftlik yok")
        return f"{kupe} / {ciftlik}"

    def veri_json_oku(h: models.Hayvan) -> Dict[str, Any]:
        if not h.veri_json:
            return {}
        try:
            veri = json.loads(h.veri_json)
            return veri if isinstance(veri, dict) else {}
        except Exception:
            return {}

    legacy_ciftlikler = [
        c for c in ciftlikler if c.id == LEGACY_DEFAULT_CIFTLIK_ID or c.ad == LEGACY_DEFAULT_CIFTLIK_ADI
    ]
    ekle(
        "uyari",
        "Varsayilan ciftlik kalintisi",
        "Eski/test doneminden kalan Varsayilan Ciftlik kaydi bulundu.",
        len(legacy_ciftlikler),
        [f"{c.ad} ({c.id})" for c in legacy_ciftlikler],
        "Canli veri degilse admin temizlik islemiyle kaldirilabilir.",
    )

    sahipsiz_hayvanlar = [h for h in hayvanlar if not h.ciftlik_id or h.ciftlik_id not in ciftlik_adlari]
    ekle(
        "kritik",
        "Ciftliksiz hayvan",
        "Bir hayvan kaydinin hangi ciftlige ait oldugu net degil.",
        len(sahipsiz_hayvanlar),
        [hayvan_etiketi(h) for h in sahipsiz_hayvanlar],
        "Hayvan kaydina dogru ciftlik atanmalidir.",
    )

    sorunlu_kullanicilar = [
        k
        for k in kullanicilar
        if k.rol != "admin" and (not k.ciftlik_id or k.ciftlik_id not in ciftlik_adlari)
    ]
    ekle(
        "kritik",
        "Ciftliksiz kullanici",
        "Normal kullanici hesabi bir ciftlige bagli degil veya bagli oldugu ciftlik yok.",
        len(sorunlu_kullanicilar),
        [f"{k.kullanici_adi} ({k.ciftlik_id or 'ciftlik yok'})" for k in sorunlu_kullanicilar],
        "Kullanici yonetiminden dogru ciftlik atanmalidir.",
    )

    def tekrarli_kupe_kontrol(alan: str, baslik: str) -> None:
        gruplar: Dict[tuple, List[str]] = {}
        for h in hayvanlar:
            deger = metin(getattr(h, alan, None), upper=True)
            if not deger:
                continue
            key = (h.ciftlik_id or "-", deger)
            gruplar.setdefault(key, []).append(hayvan_etiketi(h))
        tekrarlar = [f"{deger}: {len(ornekler)} kayit" for (_, deger), ornekler in gruplar.items() if len(ornekler) > 1]
        ekle(
            "kritik",
            baslik,
            "Ayni ciftlikte ayni kupe numarasi birden fazla hayvanda gorunuyor.",
            len(tekrarlar),
            tekrarlar,
            "Cakisan kupe numaralari hayvan listesinden duzeltilmelidir.",
        )

    tekrarli_kupe_kontrol("resmi_kupe_no", "Tekrarli resmi kupe")
    tekrarli_kupe_kontrol("ciftlik_kupe_no", "Tekrarli ciftlik kupesi")

    bozuk_markerlar = tuple(TURKCE_METIN_ONARIMLARI.keys()) + ("Ä", "Å", "Ã")
    bozuk_turkce_ornekleri = []
    bozuk_turkce_adet = 0
    for h in hayvanlar:
        raw = " ".join(
            metin(parca)
            for parca in (h.cins, h.cinsiyet, h.durum_notu, h.dogum_tarihi, h.ek_notlar, h.veri_json)
            if parca is not None
        )
        if any(marker in raw for marker in bozuk_markerlar):
            bozuk_turkce_adet += 1
            bozuk_turkce_ornekleri.append(hayvan_etiketi(h))
    ekle(
        "uyari",
        "Bozuk Turkce metin",
        "Kayitlarda karakter bozulmasi olabilecek metinler bulundu.",
        bozuk_turkce_adet,
        bozuk_turkce_ornekleri,
        "Gerekirse bu kayitlar yeniden kaydedilerek normalize edilebilir.",
    )

    gecersiz_tarih_ornekleri = []
    gelecek_tarih_ornekleri = []
    tarih_alanlari = ("dogum_tarihi", "gebelik_tarihi", "olum_tarihi", "satis_tarihi", "arsiv_tarihi")
    for h in hayvanlar:
        veri = veri_json_oku(h)
        if h.dogum_tarihi and not veri.get("dogum_tarihi"):
            veri["dogum_tarihi"] = h.dogum_tarihi
        for alan in tarih_alanlari:
            deger = metin(veri.get(alan))
            if not deger or deger == "Bilinmiyor":
                continue
            tarih = parse_tarih_sessiz(deger)
            if not tarih:
                gecersiz_tarih_ornekleri.append(f"{hayvan_etiketi(h)} - {alan}: {deger}")
            elif tarih.date() > bugun_tarih():
                gelecek_tarih_ornekleri.append(f"{hayvan_etiketi(h)} - {alan}: {deger}")
        for liste_adi, tarih_anahtarlari in (
            ("tohumlamalar", ("tarih", "kontrol_tarihi")),
            ("dogumlar", ("tarih", "laktasyon_bitis_tarihi")),
            ("asi_prosedurler", ("tarih", "sonraki_tarih")),
        ):
            for kayit in veri.get(liste_adi) or []:
                if not isinstance(kayit, dict):
                    continue
                for alan in tarih_anahtarlari:
                    deger = metin(kayit.get(alan))
                    if deger and deger != "Bilinmiyor" and not parse_tarih_sessiz(deger):
                        gecersiz_tarih_ornekleri.append(f"{hayvan_etiketi(h)} - {liste_adi}.{alan}: {deger}")
    ekle(
        "uyari",
        "Gecersiz tarih",
        "GG/AA/YYYY formatina uymayan tarih degerleri bulundu.",
        len(gecersiz_tarih_ornekleri),
        gecersiz_tarih_ornekleri,
        "Ilgili hayvan profilinden tarih degerleri duzeltilmelidir.",
    )
    ekle(
        "uyari",
        "Gelecek tarih",
        "Gecmiste olmasi beklenen bazi tarih alanlari gelecekte gorunuyor.",
        len(gelecek_tarih_ornekleri),
        gelecek_tarih_ornekleri,
        "Tarihlerin bilerek girildigi kontrol edilmelidir.",
    )

    yetim_tohumlama = [t.hayvan_id for t in db.query(models.Tohumlama).all() if t.hayvan_id not in hayvan_idleri]
    yetim_asi = [a.hayvan_id for a in db.query(models.AsiProsedur).all() if a.hayvan_id not in hayvan_idleri]
    yetim_uyari = [u.hayvan_id for u in db.query(models.Uyari).all() if u.hayvan_id and u.hayvan_id not in hayvan_idleri]
    ekle(
        "uyari",
        "Sahipsiz alt kayit",
        "Hayvani bulunmayan tohumlama, asi/prosedur veya uyari kayitlari var.",
        len(yetim_tohumlama) + len(yetim_asi) + len(yetim_uyari),
        [f"tohumlama:{x}" for x in yetim_tohumlama] + [f"asi:{x}" for x in yetim_asi] + [f"uyari:{x}" for x in yetim_uyari],
        "Bu durum genellikle eski test silmelerinden kalir; temizlik araci ile kaldirilabilir.",
    )

    durum_celiski_ornekleri = []
    kullanilan_foto_pathleri: set[str] = set()
    for h in hayvanlar:
        veri = veri_json_oku(h)
        paths, _, _ = foto_referanslarini_topla(veri)
        kullanilan_foto_pathleri.update(paths)
        pasif = bool(veri.get("arsivli") or veri.get("olu") or veri.get("kesildi") or veri.get("satildi"))
        if pasif and bool(veri.get("gebe_mi")):
            durum_celiski_ornekleri.append(f"{hayvan_etiketi(h)} - pasif ama gebe isaretli")
        if veri.get("satildi") and metin(veri.get("durum")) != "Satıldı":
            durum_celiski_ornekleri.append(f"{hayvan_etiketi(h)} - satildi/durum uyumsuz")
    ekle(
        "uyari",
        "Durum celiskisi",
        "Hayvan durum bayraklari ile profil bilgileri uyusmuyor.",
        len(durum_celiski_ornekleri),
        durum_celiski_ornekleri,
        "Hayvan profilinde durum bilgisi yeniden kaydedilmelidir.",
    )

    foto_istatistik = veri_json_fotograf_istatistikleri(db)
    ekle(
        "uyari",
        "Veritabaninda gomulu fotograf",
        "Bazi fotograflar storage yerine veritabaninda base64 olarak duruyor.",
        int(foto_istatistik.get("database_base64_adet") or 0),
        [],
        "Fotograflar tekrar kaydedildikce storage'a tasinir; buyuk veriler icin temizlik planlanabilir.",
    )

    storage_durumu = "pasif"
    eksik_storage_ornekleri: List[str] = []
    sahipsiz_storage_ornekleri: List[str] = []
    if kullanilan_foto_pathleri and not storage_aktif_mi():
        ekle(
            "kritik",
            "Storage pasif",
            "Hayvan kayitlarinda storage referansi var ama storage ayarlari aktif degil.",
            len(kullanilan_foto_pathleri),
            list(kullanilan_foto_pathleri),
            "Render environment variables icindeki Supabase storage ayarlari kontrol edilmelidir.",
        )
    elif storage_aktif_mi():
        try:
            storage_dosyalari = set(storage_dosyalari_listele())
            storage_durumu = "aktif"
            eksik_storage_ornekleri = sorted(kullanilan_foto_pathleri - storage_dosyalari)[:12]
            sahipsiz_storage_ornekleri = sorted(storage_dosyalari - kullanilan_foto_pathleri)[:12]
        except Exception as hata:
            storage_durumu = "listeleme hatasi"
            ekle(
                "uyari",
                "Storage listelenemedi",
                f"Storage dosyalari kontrol edilirken hata alindi: {hata}",
                1,
                [],
                "Supabase service role key ve bucket yetkileri kontrol edilmeli.",
            )
    ekle(
        "kritik",
        "Eksik fotograf dosyasi",
        "Hayvan kaydinda fotograf yolu var ama storage dosyasi bulunamadi.",
        len(eksik_storage_ornekleri),
        eksik_storage_ornekleri,
        "Ilgili hayvana fotograf yeniden yuklenmelidir.",
    )
    ekle(
        "uyari",
        "Sahipsiz storage dosyasi",
        "Storage'da hicbir hayvan kaydinin kullanmadigi fotograf dosyalari var.",
        len(sahipsiz_storage_ornekleri),
        sahipsiz_storage_ornekleri,
        "Canli kayitla iliskisi yoksa storage temizligi yapilabilir.",
    )

    if not kontroller:
        ekle("bilgi", "Sorun bulunmadi", "Temel veri sagligi kontrollerinde sorun gorunmuyor.", 0)

    ozet = {
        "kritik": sum(1 for k in kontroller if k["seviye"] == "kritik"),
        "uyari": sum(1 for k in kontroller if k["seviye"] == "uyari"),
        "bilgi": sum(1 for k in kontroller if k["seviye"] == "bilgi"),
        "kontrol": len(kontroller),
    }
    genel_durum = "kritik" if ozet["kritik"] else ("uyari" if ozet["uyari"] else "saglikli")
    return {
        "olusturma_zamani": simdi(),
        "genel_durum": genel_durum,
        "ozet": ozet,
        "sayilar": {
            "ciftlik": len(ciftlikler),
            "kullanici": len(kullanicilar),
            "hayvan": len(hayvanlar),
            "storage_durumu": storage_durumu,
            "kullanilan_foto_path": len(kullanilan_foto_pathleri),
        },
        "kontroller": kontroller,
    }


@app.get("/api/admin/veri-sagligi", response_model=schemas.VeriSagligiResponse)
def get_veri_sagligi(
    db: Session = Depends(get_db),
    _: models.Kullanici = Depends(require_admin),
):
    return veri_sagligi_raporu(db)


@app.post("/api/admin/test-verilerini-sifirla", response_model=schemas.IslemSonucResponse,
          dependencies=[Depends(test_temizligi_izinli)], include_in_schema=False)
def test_verilerini_sifirla(
    db: Session = Depends(get_db),
    admin: models.Kullanici = Depends(require_admin),
):
    silinecek_fotograflar: List[str] = []
    for hayvan in db.query(models.Hayvan).all():
        paths, _, _ = foto_referanslarini_topla(db_hayvandan_payload(hayvan, include_photo_urls=False))
        silinecek_fotograflar.extend(paths)

    sayilar = {
        "hayvan": db.query(models.Hayvan).count(),
        "ciftlik": db.query(models.Ciftlik).count(),
        "kullanici": db.query(models.Kullanici).filter(models.Kullanici.rol != "admin").count(),
        "tohumlama": db.query(models.Tohumlama).count(),
        "asi_prosedur": db.query(models.AsiProsedur).count(),
        "uyari": db.query(models.Uyari).count(),
        "islem_gecmisi": db.query(models.IslemGecmisi).count(),
    }

    for model in (models.HayvanOlay, models.SutKaydi, models.TohumlamaSecenegi):
        db.query(model).delete(synchronize_session=False)
    hayvan_silme_kayitlarini_koru(db, db.query(models.Hayvan.id))
    eski_hayvan_silmelerini_koru(db)
    db.query(models.Tohumlama).delete(synchronize_session=False)
    db.query(models.AsiProsedur).delete(synchronize_session=False)
    db.query(models.Uyari).delete(synchronize_session=False)
    db.query(models.Hayvan).delete(synchronize_session=False)
    db.query(models.Kullanici).filter(models.Kullanici.rol != "admin").delete(synchronize_session=False)
    db.query(models.Ciftlik).delete(synchronize_session=False)
    db.query(models.IslemGecmisi).delete(synchronize_session=False)
    audit_kaydi(
        db,
        admin,
        "test_verilerini_sifirla",
        (
            "Test verileri sifirlandi. "
            f"{sayilar['hayvan']} hayvan, {sayilar['ciftlik']} ciftlik, "
            f"{sayilar['kullanici']} kullanici temizlendi."
        ),
        hedef_tipi="sistem",
        hedef_id="test-verileri",
    )
    db.commit()
    storage_fotograflari_sil(silinecek_fotograflar)
    return {
        "status": "ok",
        "message": (
            "Test verileri sifirlandi; admin hesaplari korundu. "
            f"Silinen: {sayilar}"
        ),
        "id": "test-verileri",
    }


@app.post("/api/admin/canli-temizlik", response_model=schemas.IslemSonucResponse,
          dependencies=[Depends(test_temizligi_izinli)], include_in_schema=False)
def canli_temizlik(
    varsayilan_ciftlik: bool = Query(default=True),
    islem_gecmisi: bool = Query(default=True),
    storage: bool = Query(default=False),
    db: Session = Depends(get_db),
    _: models.Kullanici = Depends(require_admin),
):
    silinecek_fotograflar: List[str] = []
    sonuc = {
        "varsayilan_ciftlik": 0,
        "varsayilan_hayvan": 0,
        "varsayilan_kullanici": 0,
        "islem_gecmisi": 0,
        "storage": 0,
    }

    if varsayilan_ciftlik:
        legacy_ciftlikler = db.query(models.Ciftlik).filter(
            or_(
                models.Ciftlik.id == LEGACY_DEFAULT_CIFTLIK_ID,
                models.Ciftlik.ad == LEGACY_DEFAULT_CIFTLIK_ADI,
            )
        ).all()
        for ciftlik in legacy_ciftlikler:
            ciftlik_id = ciftlik.id
            hayvan_silme_kayitlarini_koru(db, db.query(models.Hayvan.id).filter_by(ciftlik_id=ciftlik_id))
            eski_hayvan_silmelerini_koru(db, ciftlik_id)
            ciftlik_ek_kayitlarini_sil(db, ciftlik_id)
            for hayvan in db.query(models.Hayvan).filter(models.Hayvan.ciftlik_id == ciftlik_id).all():
                paths, _, _ = foto_referanslarini_topla(db_hayvandan_payload(hayvan, include_photo_urls=False))
                silinecek_fotograflar.extend(paths)
            hayvan_idleri = [
                satir[0]
                for satir in db.query(models.Hayvan.id).filter(models.Hayvan.ciftlik_id == ciftlik_id).all()
            ]
            if hayvan_idleri:
                db.query(models.Tohumlama).filter(models.Tohumlama.hayvan_id.in_(hayvan_idleri)).delete(synchronize_session=False)
                db.query(models.AsiProsedur).filter(models.AsiProsedur.hayvan_id.in_(hayvan_idleri)).delete(synchronize_session=False)
                db.query(models.Uyari).filter(models.Uyari.hayvan_id.in_(hayvan_idleri)).delete(synchronize_session=False)
            sonuc["varsayilan_hayvan"] += db.query(models.Hayvan).filter(
                models.Hayvan.ciftlik_id == ciftlik_id
            ).delete(synchronize_session=False)
            sonuc["varsayilan_kullanici"] += db.query(models.Kullanici).filter(
                models.Kullanici.ciftlik_id == ciftlik_id
            ).delete(synchronize_session=False)
            db.query(models.IslemGecmisi).filter(models.IslemGecmisi.ciftlik_id == ciftlik_id).delete(synchronize_session=False)
            db.delete(ciftlik)
            sonuc["varsayilan_ciftlik"] += 1

    if islem_gecmisi:
        eski_hayvan_silmelerini_koru(db)
        sonuc["islem_gecmisi"] = db.query(models.IslemGecmisi).delete(synchronize_session=False)

    db.commit()

    if storage:
        silinecek_fotograflar.extend(storage_dosyalari_listele())
    sonuc["storage"] = storage_fotograflari_sil(silinecek_fotograflar)

    return {
        "status": "ok",
        "message": f"Canli temizlik tamamlandi: {sonuc}",
        "id": "canli-temizlik",
        "detay": sonuc,
    }


@app.get("/api/islem-gecmisi", response_model=List[schemas.IslemGecmisiResponse])
def get_islem_gecmisi(
    limit: int = Query(default=100, ge=1, le=500),
    skip: int = Query(default=0, ge=0, le=20000),
    ciftlik_id: Optional[str] = None,
    kullanici_adi: Optional[str] = None,
    islem_tipi: Optional[str] = None,
    hedef_tipi: Optional[str] = None,
    hedef_id: Optional[str] = None,
    q: Optional[str] = None,
    tarih_baslangic: Optional[str] = None,
    tarih_bitis: Optional[str] = None,
    db: Session = Depends(get_db),
    kullanici: models.Kullanici = Depends(get_current_user),
):
    sorgu = db.query(models.IslemGecmisi)
    if kullanici.rol == "admin":
        if ciftlik_id:
            sorgu = sorgu.filter(models.IslemGecmisi.ciftlik_id == ciftlik_id)
    else:
        sorgu = sorgu.filter(models.IslemGecmisi.ciftlik_id == kullanici.ciftlik_id)
    if kullanici_adi:
        sorgu = sorgu.filter(models.IslemGecmisi.kullanici_adi.ilike(f"%{kullanici_adi.strip()}%"))
    if islem_tipi:
        sorgu = sorgu.filter(models.IslemGecmisi.islem_tipi == islem_tipi.strip())
    if hedef_tipi:
        sorgu = sorgu.filter(models.IslemGecmisi.hedef_tipi == hedef_tipi.strip())
    if hedef_id:
        sorgu = sorgu.filter(models.IslemGecmisi.hedef_id == hedef_id.strip())
    if q:
        arama = f"%{q.strip()}%"
        sorgu = sorgu.filter(
            or_(
                models.IslemGecmisi.detay.ilike(arama),
                models.IslemGecmisi.kullanici_adi.ilike(arama),
                models.IslemGecmisi.islem_tipi.ilike(arama),
                models.IslemGecmisi.hedef_id.ilike(arama),
            )
        )
    baslangic = parse_zaman_sessiz(tarih_baslangic)
    bitis = parse_zaman_sessiz(tarih_bitis)
    if bitis and tarih_bitis and len(tarih_bitis.strip()) <= 10:
        bitis = bitis.replace(hour=23, minute=59, second=59)
    zaman = islem_gecmisi_zaman_ifadesi()
    if baslangic:
        sorgu = sorgu.filter(zaman >= baslangic.strftime("%Y-%m-%d %H:%M:%S"))
    if bitis:
        sorgu = sorgu.filter(zaman <= bitis.strftime("%Y-%m-%d %H:%M:%S"))
    baslangic_satiri = skip if isinstance(skip, int) else 0
    kayitlar = sorgu.order_by(zaman.desc(), models.IslemGecmisi.id.desc()).offset(baslangic_satiri).limit(limit).all()
    return [islem_payload(kayit) for kayit in kayitlar]


def islem_gecmisi_zaman_ifadesi():
    zaman = models.IslemGecmisi.zaman
    parca = lambda bas, uzunluk: func.substr(zaman, bas, uzunluk)
    yerel = parca(7, 4).concat("-").concat(parca(4, 2)).concat("-").concat(parca(1, 2)).concat(parca(11, 9))
    iso = parca(1, 10).concat(" ").concat(parca(12, 8))
    return case((parca(3, 1) == "/", yerel), (parca(5, 1) == "-", iso), else_="")


@app.delete("/api/islem-gecmisi", response_model=schemas.IslemSonucResponse)
def clear_islem_gecmisi(
    ciftlik_id: Optional[str] = None,
    db: Session = Depends(get_db),
    _: models.Kullanici = Depends(require_admin),
):
    eski_hayvan_silmelerini_koru(db, ciftlik_id)
    sorgu = db.query(models.IslemGecmisi)
    if ciftlik_id:
        sorgu = sorgu.filter(models.IslemGecmisi.ciftlik_id == ciftlik_id)
    silinen = sorgu.delete(synchronize_session=False)
    db.commit()
    return {
        "status": "ok",
        "message": f"Islem gecmisi temizlendi. Silinen kayit: {silinen}",
        "id": "islem-gecmisi-temizle",
        "detay": {"silinen": silinen, "ciftlik_id": ciftlik_id},
    }


def ciftlik_ek_kayitlarini_sil(db: Session, ciftlik_id: str) -> None:
    hayvanlar = db.query(models.Hayvan.id).filter(models.Hayvan.ciftlik_id == ciftlik_id)
    db.query(models.HayvanOlay).filter(models.HayvanOlay.hayvan_id.in_(hayvanlar)).delete(synchronize_session=False)
    for model in (models.TohumlamaSecenegi, models.SutKaydi):
        db.query(model).filter(model.ciftlik_id == ciftlik_id).delete(synchronize_session=False)


def ek_kayit_ciftligi(db: Session, kullanici: models.Kullanici, ciftlik_id: str) -> None:
    ciftlik_erisim_kontrol(kullanici, ciftlik_id)
    ciftlik_bul(db, ciftlik_id)


def tohumlama_secenegi_sorgusu(db, ciftlik_id, tur, ad):
    return db.query(models.TohumlamaSecenegi).filter_by(
        ciftlik_id=ciftlik_id, tur=tur, ad_anahtari=" ".join(ad.split()).casefold(),
    )


@app.get("/api/ciftlikler/{ciftlik_id}/tohumlama-secenekleri")
def get_tohumlama_secenekleri(ciftlik_id: str, db: Session = Depends(get_db),
                               kullanici: models.Kullanici = Depends(get_current_user)):
    ek_kayit_ciftligi(db, kullanici, ciftlik_id)
    sonuc = {"suni": [], "veteriner": []}
    for kayit in db.query(models.TohumlamaSecenegi).filter_by(ciftlik_id=ciftlik_id).order_by(models.TohumlamaSecenegi.ad_anahtari):
        sonuc[kayit.tur].append(kayit.ad)
    return sonuc


@app.post("/api/ciftlikler/{ciftlik_id}/tohumlama-secenekleri", status_code=201)
def create_tohumlama_secenegi(ciftlik_id: str, istek: schemas.TohumlamaSecenekCreate,
                              db: Session = Depends(get_db), kullanici: models.Kullanici = Depends(get_current_user)):
    ek_kayit_ciftligi(db, kullanici, ciftlik_id)
    ad = " ".join(istek.ad.split())
    if not ad:
        raise HTTPException(400, "İsim boş olamaz.")
    sorgu = tohumlama_secenegi_sorgusu(db, ciftlik_id, istek.tur, ad)
    mevcut = sorgu.first()
    if mevcut:
        return {"ad": mevcut.ad, "tur": mevcut.tur}
    db.add(models.TohumlamaSecenegi(ciftlik_id=ciftlik_id, tur=istek.tur, ad=ad, ad_anahtari=ad.casefold()))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        mevcut = sorgu.first()
        if not mevcut:
            raise
        ad = mevcut.ad
    return {"ad": ad, "tur": istek.tur}


@app.patch("/api/ciftlikler/{ciftlik_id}/tohumlama-secenekleri")
def update_tohumlama_secenegi(ciftlik_id: str, istek: schemas.TohumlamaSecenekCreate,
                              eski_ad: str = Query(min_length=1, max_length=100),
                              db: Session = Depends(get_db), kullanici: models.Kullanici = Depends(get_current_user)):
    ek_kayit_ciftligi(db, kullanici, ciftlik_id)
    ad = " ".join(istek.ad.split())
    if not ad:
        raise HTTPException(400, "İsim boş olamaz.")
    kayit = tohumlama_secenegi_sorgusu(db, ciftlik_id, istek.tur, eski_ad).with_for_update().first()
    if not kayit:
        raise HTTPException(404, "Seçenek bulunamadı. Listeyi yenileyin.")
    kayit.ad, kayit.ad_anahtari = ad, ad.casefold()
    try:
        db.commit()
    except IntegrityError as hata:
        db.rollback()
        raise HTTPException(409, "Bu isim seçim listesinde zaten var.") from hata
    return {"ad": ad, "tur": istek.tur}


@app.delete("/api/ciftlikler/{ciftlik_id}/tohumlama-secenekleri")
def delete_tohumlama_secenegi(ciftlik_id: str, tur: Literal["suni", "veteriner"],
                              ad: str = Query(min_length=1, max_length=100),
                              db: Session = Depends(get_db), kullanici: models.Kullanici = Depends(get_current_user)):
    ek_kayit_ciftligi(db, kullanici, ciftlik_id)
    tohumlama_secenegi_sorgusu(db, ciftlik_id, tur, ad).delete(synchronize_session=False)
    db.commit()
    return {"status": "ok"}


def olay_payload(kayit: models.HayvanOlay) -> dict:
    return {k: getattr(kayit, k) for k in ("id", "hayvan_id", "tarih", "baslik", "aciklama", "surum")}


def ek_kayit_surum_kontrol(kayit, surum: str) -> None:
    if not kayit:
        raise HTTPException(404, "Kayıt bulunamadı.")
    if kayit.surum != surum:
        raise HTTPException(409, "Kayıt başka bir cihazda değişti. Listeyi yenileyin.")


def olay_alanlarini_yaz(kayit: models.HayvanOlay, istek: schemas.HayvanOlayYaz) -> None:
    baslik = istek.baslik.strip()
    if not baslik or istek.tarih > bugun_tarih():
        raise HTTPException(400, "Olay başlığı gerekli ve tarih gelecekte olamaz.")
    kayit.tarih, kayit.baslik, kayit.aciklama = istek.tarih, baslik, istek.aciklama.strip()


@app.get("/api/hayvanlar/{hayvan_ref}/olaylar")
def get_hayvan_olaylari(hayvan_ref: str, db: Session = Depends(get_db),
                       kullanici: models.Kullanici = Depends(get_current_user)):
    hayvan = hayvan_bul(db, hayvan_ref, kullanici)
    kayitlar = db.query(models.HayvanOlay).filter_by(hayvan_id=hayvan.id).order_by(
        models.HayvanOlay.tarih.desc(), models.HayvanOlay.id,
    )
    return [olay_payload(kayit) for kayit in kayitlar]


@app.post("/api/hayvanlar/{hayvan_ref}/olaylar", status_code=201)
def create_hayvan_olayi(hayvan_ref: str, istek: schemas.HayvanOlayYaz, db: Session = Depends(get_db),
                       kullanici: models.Kullanici = Depends(get_current_user)):
    hayvan = hayvan_bul(db, hayvan_ref, kullanici, yazma=True)
    kayit = models.HayvanOlay(hayvan_id=hayvan.id)
    olay_alanlarini_yaz(kayit, istek)
    db.add(kayit)
    audit_kaydi(db, kullanici, "hayvan_olay_ekle", "Hayvan olay kaydı eklendi.",
                ciftlik_id=hayvan.ciftlik_id, hedef_tipi="hayvan", hedef_id=hayvan.id)
    db.commit()
    return olay_payload(kayit)


@app.patch("/api/hayvanlar/{hayvan_ref}/olaylar/{olay_id}")
def update_hayvan_olayi(hayvan_ref: str, olay_id: str, istek: schemas.HayvanOlayYaz, surum: str,
                       db: Session = Depends(get_db), kullanici: models.Kullanici = Depends(get_current_user)):
    hayvan = hayvan_bul(db, hayvan_ref, kullanici, yazma=True)
    kayit = db.query(models.HayvanOlay).filter_by(id=olay_id, hayvan_id=hayvan.id).with_for_update().first()
    ek_kayit_surum_kontrol(kayit, surum)
    olay_alanlarini_yaz(kayit, istek)
    kayit.surum = yeni_id()
    audit_kaydi(db, kullanici, "hayvan_olay_duzenle", "Hayvan olay kaydı düzenlendi.",
                ciftlik_id=hayvan.ciftlik_id, hedef_tipi="hayvan", hedef_id=hayvan.id)
    db.commit()
    return olay_payload(kayit)


@app.delete("/api/hayvanlar/{hayvan_ref}/olaylar/{olay_id}")
def delete_hayvan_olayi(hayvan_ref: str, olay_id: str, surum: str, db: Session = Depends(get_db),
                       kullanici: models.Kullanici = Depends(get_current_user)):
    hayvan = hayvan_bul(db, hayvan_ref, kullanici, yazma=True)
    kayit = db.query(models.HayvanOlay).filter_by(id=olay_id, hayvan_id=hayvan.id).with_for_update().first()
    ek_kayit_surum_kontrol(kayit, surum)
    db.delete(kayit)
    audit_kaydi(db, kullanici, "hayvan_olay_sil", "Hayvan olay kaydı silindi.",
                ciftlik_id=hayvan.ciftlik_id, hedef_tipi="hayvan", hedef_id=hayvan.id)
    db.commit()
    return {"status": "ok"}


def sut_kaydi_payload(kayit: models.SutKaydi) -> dict:
    return {
        "id": kayit.id, "ciftlik_id": kayit.ciftlik_id, "tarih": kayit.tarih, "litre": float(kayit.litre),
        "sagmal_sayisi": kayit.sagmal_sayisi, "surum": kayit.surum,
        "verim": float(kayit.litre / kayit.sagmal_sayisi) if kayit.sagmal_sayisi else None,
    }


def aktif_sagmal_sayisi(db: Session, ciftlik_id: str) -> int:
    sayi = 0
    for kayit in db.query(models.Hayvan).filter_by(ciftlik_id=ciftlik_id):
        hayvan = db_hayvandan_payload(kayit, include_photo_urls=False)
        if hayvan_aktif_mi(hayvan) and hayvan.get("cins") == "Sağmal İnek":
            sayi += 1
    return sayi


@app.get("/api/ciftlikler/{ciftlik_id}/sut-kayitlari")
def get_sut_kayitlari(ciftlik_id: str, ay: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
                      son_kayit_ayina_gec: bool = False,
                      db: Session = Depends(get_db), kullanici: models.Kullanici = Depends(get_current_user)):
    ek_kayit_ciftligi(db, kullanici, ciftlik_id)
    bugun = bugun_tarih()
    ay = ay or bugun.strftime("%Y-%m")
    try:
        ilk = date.fromisoformat(ay + "-01")
    except ValueError as hata:
        raise HTTPException(400, "Geçerli bir ay seçin.") from hata
    model = models.SutKaydi
    yil_no = extract("year", model.tarih)
    ay_no = extract("month", model.tarih)
    kayitli_aylar = [
        f"{int(yil):04d}-{int(ay_sayisi):02d}"
        for yil, ay_sayisi in db.query(yil_no, ay_no).filter(model.ciftlik_id == ciftlik_id)
        .distinct().order_by(yil_no.desc(), ay_no.desc())
    ]
    if son_kayit_ayina_gec and ay not in kayitli_aylar and kayitli_aylar:
        ay = kayitli_aylar[0]
        ilk = date.fromisoformat(ay + "-01")
    try:
        sonraki = date(ilk.year + (ilk.month == 12), ilk.month % 12 + 1, 1)
    except ValueError as hata:
        raise HTTPException(400, "Geçerli bir ay seçin.") from hata
    kayitlar = db.query(model).filter(model.ciftlik_id == ciftlik_id, model.tarih >= ilk,
                                     model.tarih < sonraki).order_by(model.tarih).all()
    toplam, sagmal_gun = Decimal(0), 0
    sonuc = []
    for kayit in kayitlar:
        veri = sut_kaydi_payload(kayit)
        karsilastirma = toplam / sagmal_gun if sagmal_gun else None
        sapma = None
        if karsilastirma and kayit.sagmal_sayisi:
            sapma = (kayit.litre / kayit.sagmal_sayisi / karsilastirma - 1) * 100
        veri["sapma_yuzde"] = float(sapma) if sapma is not None else None
        veri["uyari"] = sapma is not None and (
            abs(kayit.litre * sagmal_gun - toplam * kayit.sagmal_sayisi) * 10
            >= toplam * kayit.sagmal_sayisi
        )
        sonuc.append(veri)
        toplam += kayit.litre
        sagmal_gun += kayit.sagmal_sayisi
    return {"ay": ay, "bugun": bugun, "kayitli_aylar": kayitli_aylar,
            "guncel_sagmal_sayisi": aktif_sagmal_sayisi(db, ciftlik_id),
            "toplam_litre": float(toplam), "ortalama_verim": float(toplam / sagmal_gun) if sagmal_gun else None,
            "kayitlar": list(reversed(sonuc))}


@app.get("/api/ciftlikler/{ciftlik_id}/sut-kayitlari/isletme-raporu")
def get_sut_isletmesi_raporu(ciftlik_id: str, ay: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
                            db: Session = Depends(get_db), kullanici: models.Kullanici = Depends(get_current_user)):
    ciftlik_erisim_kontrol(kullanici, ciftlik_id)
    ciftlik = ciftlik_bul(db, ciftlik_id)
    bugun = bugun_tarih()
    ay = ay or bugun.strftime("%Y-%m")
    try:
        ilk = date.fromisoformat(ay + "-01")
        sonraki = date(ilk.year + (ilk.month == 12), ilk.month % 12 + 1, 1)
    except ValueError as hata:
        raise HTTPException(400, "Geçerli bir ay seçin.") from hata
    hayvanlar = (
        db_hayvandan_payload(h, include_photo_urls=False)
        for h in db.query(models.Hayvan).filter_by(ciftlik_id=ciftlik_id)
    )
    return {"ay": ay, "bugun": bugun, "ciftlik_ad": ciftlik.ad,
            **sut_isletmesi_ozeti(hayvanlar, ilk, sonraki, bugun)}


def sut_alanlarini_yaz(kayit: models.SutKaydi, litre: Decimal, sagmal: int) -> None:
    if litre > 0 and sagmal == 0:
        raise HTTPException(400, "Pozitif süt kaydı için sağmal hayvan sayısı sıfır olamaz.")
    kayit.litre, kayit.sagmal_sayisi = litre, sagmal


@app.post("/api/ciftlikler/{ciftlik_id}/sut-kayitlari", status_code=201)
def create_sut_kaydi(ciftlik_id: str, istek: schemas.SutKaydiCreate, db: Session = Depends(get_db),
                    kullanici: models.Kullanici = Depends(get_current_user)):
    ek_kayit_ciftligi(db, kullanici, ciftlik_id)
    bugun = bugun_tarih()
    if istek.tarih > bugun or (istek.tarih < bugun and istek.sagmal_sayisi is None):
        raise HTTPException(400, "Tarih gelecekte olamaz. Geçmiş gün için sağmal sayısını girin.")
    sagmal = istek.sagmal_sayisi if istek.sagmal_sayisi is not None else aktif_sagmal_sayisi(db, ciftlik_id)
    kayit = models.SutKaydi(ciftlik_id=ciftlik_id, tarih=istek.tarih)
    sut_alanlarini_yaz(kayit, istek.litre, sagmal)
    db.add(kayit)
    try:
        db.flush()
    except IntegrityError as hata:
        db.rollback()
        if db.query(models.SutKaydi).filter_by(ciftlik_id=ciftlik_id, tarih=istek.tarih).first():
            raise HTTPException(409, "Bu gün için süt kaydı var. Mevcut kaydı düzenleyin.") from hata
        raise
    audit_kaydi(db, kullanici, "sut_kaydi_ekle", "Günlük süt kaydı eklendi.",
                ciftlik_id=ciftlik_id, hedef_tipi="sut_kaydi", hedef_id=kayit.id)
    db.commit()
    return sut_kaydi_payload(kayit)


@app.patch("/api/ciftlikler/{ciftlik_id}/sut-kayitlari/{kayit_id}")
def update_sut_kaydi(ciftlik_id: str, kayit_id: str, istek: schemas.SutKaydiUpdate, surum: str,
                    db: Session = Depends(get_db), kullanici: models.Kullanici = Depends(get_current_user)):
    ek_kayit_ciftligi(db, kullanici, ciftlik_id)
    kayit = db.query(models.SutKaydi).filter_by(ciftlik_id=ciftlik_id, id=kayit_id).with_for_update().first()
    ek_kayit_surum_kontrol(kayit, surum)
    sut_alanlarini_yaz(kayit, istek.litre, istek.sagmal_sayisi if istek.sagmal_sayisi is not None else kayit.sagmal_sayisi)
    kayit.surum = yeni_id()
    audit_kaydi(db, kullanici, "sut_kaydi_duzenle", "Günlük süt kaydı düzenlendi.",
                ciftlik_id=ciftlik_id, hedef_tipi="sut_kaydi", hedef_id=kayit.id)
    db.commit()
    return sut_kaydi_payload(kayit)


@app.delete("/api/ciftlikler/{ciftlik_id}/sut-kayitlari/{kayit_id}")
def delete_sut_kaydi(ciftlik_id: str, kayit_id: str, surum: str, db: Session = Depends(get_db),
                    kullanici: models.Kullanici = Depends(get_current_user)):
    ek_kayit_ciftligi(db, kullanici, ciftlik_id)
    kayit = db.query(models.SutKaydi).filter_by(ciftlik_id=ciftlik_id, id=kayit_id).with_for_update().first()
    ek_kayit_surum_kontrol(kayit, surum)
    db.delete(kayit)
    audit_kaydi(db, kullanici, "sut_kaydi_sil", "Günlük süt kaydı silindi.",
                ciftlik_id=ciftlik_id, hedef_tipi="sut_kaydi", hedef_id=kayit.id)
    db.commit()
    return {"status": "ok"}


def yedek_verisi(db: Session) -> dict:
    ciftlikler = [
        {
            "id": c.id,
            "ad": c.ad,
            "aciklama": c.aciklama,
            "aktif": bool(c.aktif),
            "olusturma_tarihi": c.olusturma_tarihi,
        }
        for c in db.query(models.Ciftlik).order_by(models.Ciftlik.ad).all()
    ]
    kullanicilar = [kullanici_payload(k) for k in db.query(models.Kullanici).order_by(models.Kullanici.kullanici_adi).all()]
    hayvanlar = [db_hayvandan_payload(h, include_photo_urls=False) for h in db.query(models.Hayvan).order_by(models.Hayvan.id).all()]
    gecmis = db.query(models.IslemGecmisi).order_by(
        islem_gecmisi_zaman_ifadesi().desc(), models.IslemGecmisi.id.desc()
    ).limit(500).all()
    secenekler = [{k: getattr(row, k) for k in ("id", "ciftlik_id", "tur", "ad")}
                  for row in db.query(models.TohumlamaSecenegi)]
    olaylar = [olay_payload(row) for row in db.query(models.HayvanOlay)]
    sut = [sut_kaydi_payload(row) for row in db.query(models.SutKaydi)]
    return {
        "olusturma_zamani": simdi(),
        "ciftlikler": ciftlikler,
        "kullanicilar": kullanicilar,
        "hayvanlar": hayvanlar,
        "islem_gecmisi": [islem_payload(kayit) for kayit in gecmis],
        "tohumlama_secenekleri": secenekler,
        "hayvan_olaylari": olaylar,
        "sut_kayitlari": sut,
    }


@app.get("/api/yedek", response_model=schemas.YedekResponse)
def get_yedek(db: Session = Depends(get_db), admin: models.Kullanici = Depends(require_admin)):
    veri = yedek_verisi(db)
    audit_kaydi(db, admin, "yedek_al", "Online yedek indirildi.", hedef_tipi="yedek")
    db.commit()
    return veri


def ozel_yedek_yukle(bucket, anahtar, icerik):
    bagimsiz_url = os.getenv("ALP_BACKUP_SUPABASE_URL", "").strip()
    bagimsiz_anahtar = os.getenv("ALP_BACKUP_SUPABASE_KEY", "").strip()
    if bool(bagimsiz_url) != bool(bagimsiz_anahtar):
        raise HTTPException(503, "Bağımsız yedek deposunun ayarları eksik.")
    url = supabase_base_url(bagimsiz_url) if bagimsiz_url else SUPABASE_URL
    anahtar_degeri = bagimsiz_anahtar or SUPABASE_SERVICE_ROLE_KEY
    if not url or not anahtar_degeri or urllib.parse.urlsplit(url).scheme != "https":
        raise HTTPException(503, "Özel yedek deposu yapılandırılmamış.")
    if not re.fullmatch(r"[a-z0-9-]{3,60}", bucket) or bucket == ALP_PHOTO_BUCKET:
        raise HTTPException(503, "Yedek için ayrı bir özel depo gereklidir.")
    base = f"{url}/storage/v1"
    headers = {"Authorization": f"Bearer {anahtar_degeri}", "apikey": anahtar_degeri}

    def depo_istegi(method, path, data=None, extra=None):
        req = urllib.request.Request(base + path, method=method, data=data, headers={**headers, **(extra or {})})
        with urllib.request.urlopen(req, timeout=30) as response:
            return response.read()

    try:
        try:
            metadata = depo_istegi("GET", f"/bucket/{bucket}")
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            payload = json.dumps({"id": bucket, "name": bucket, "public": False}).encode("utf-8")
            depo_istegi("POST", "/bucket", payload, {"Content-Type": "application/json"})
            metadata = depo_istegi("GET", f"/bucket/{bucket}")
        if json.loads(metadata).get("public") is not False:
            raise HTTPException(503, "Herkese açık depoya yedek yazılmaz.")
        depo_istegi("POST", f"/object/{bucket}/{anahtar}", icerik,
                    {"Content-Type": "application/gzip", "x-upsert": "true"})
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        raise HTTPException(502, "Özel yedek deposuna kayıt yapılamadı.") from exc


@app.post("/api/yedek/ozel")
def ozel_yedek_al(db: Session = Depends(get_db), admin: models.Kullanici = Depends(require_admin)):
    return ozel_yedek_kaydet(db, admin)


@app.post("/api/yedek/zamanlanmis", include_in_schema=False)
def zamanlanmis_yedek_al(
    db: Session = Depends(get_db),
    authorization: Optional[str] = Header(default=None),
):
    gizli = os.getenv("ALP_BACKUP_SERVICE_TOKEN", "").strip()
    if len(gizli) < 32:
        raise HTTPException(404, "Zamanlanmış yedekleme etkin değil.")
    if not hmac.compare_digest((authorization or "").encode(), f"Bearer {gizli}".encode()):
        raise HTTPException(401, "Yedekleme kimliği geçersiz.")
    return ozel_yedek_kaydet(db, None)


def ozel_yedek_kaydet(db, admin):
    bucket = os.getenv("ALP_BACKUP_BUCKET", "alp-private-backups").strip()
    anahtar = f"daily/{bugun_tarih():%Y-%m-%d}.json.gz"
    veri = yedek_verisi(db)
    veri["hayvan_silme_kayitlari"] = [r.hayvan_id for r in db.query(models.HayvanSilmeKaydi)]
    icerik = gzip.compress(json.dumps(veri, ensure_ascii=False, default=str).encode("utf-8"))
    ozel_yedek_yukle(bucket, anahtar, icerik)
    audit_kaydi(db, admin, "yedek_al", "Günlük yedek özel depoya yazıldı.", hedef_tipi="yedek")
    db.commit()
    return {"status": "ok", "bytes": len(icerik), "sha256": hashlib.sha256(icerik).hexdigest()}


if __name__ == "__main__":
    uvicorn.run("api:app", host="0.0.0.0", port=8000, reload=True)

# Sunucu Yedekleri

Bu proje icin online verinin ana kaynagi Render uzerindeki API ve PostgreSQL veritabanidir. Guvenli yedek stratejisi iki katmanli olmalidir:

1. PostgreSQL saglayicisinin otomatik yedegi
2. API yedek endpointinden gunluk JSON dis aktarim

## Render/Supabase tarafinda

- PostgreSQL/Supabase panelinde otomatik yedekleri etkin tut.
- En az 7 gunluk geri donus penceresi hedefle.
- `DATABASE_URL`, `ALP_AUTH_SECRET` ve admin sifresi GitHub'a yazilmaz.

## Gunluk JSON yedek

`tools/server_backup.py` scripti API'ye admin kullanici ile girer ve `/api/yedek` sonucunu JSON dosyasi olarak kaydeder.

Ornek:

```powershell
$env:ALP_API_URL="https://alp-hayvan-takip-api.onrender.com"
$env:ALP_BACKUP_USERNAME="admin"
$env:ALP_BACKUP_PASSWORD="admin1234"
python tools/server_backup.py
```

Varsayilan cikti klasoru:

`backups/server`

## GitHub Actions ile otomatik calistirma

`.github/workflows/daily-api-backup.yml` dosyasi gunluk yedek icin hazirlandi.

GitHub repo ayarlarinda su secrets degerlerini ekle:

- `ALP_API_URL`
- `ALP_BACKUP_USERNAME`
- `ALP_BACKUP_PASSWORD`

Workflow `POST /api/yedek/ozel` ile sikistirilmis JSON'u Supabase Storage'daki
ozel `alp-private-backups` deposuna yazar. Render'da `SUPABASE_URL` ve
`SUPABASE_SERVICE_ROLE_KEY` gerekir; ayri depo adi icin `ALP_BACKUP_BUCKET`
kullanilabilir. API hedefin ozel oldugunu dogrulamadan yedek yuklemez.
Herkese acik GitHub reposuna yedek dosyasi veya artifact yuklenmez.

Gunluk JSON bir dis aktarimdir; fotograf dosyalarini ve parola bilgilerini
icermez. Tam geri donus icin Postgres yedegi ve ayrica Storage dosya yedegi tut.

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
# Supply ALP_BACKUP_PASSWORD securely for this process. Do not store it in Git.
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

## Windows surumunden bagimsiz zamanlanmis yedek

1. Uzun rastgele bir tokeni hem Render'da hem GitHub Actions Secrets'ta
   `ALP_BACKUP_SERVICE_TOKEN` olarak ayarla. Bu token sadece zamanlanmis
   JSON yedegi yazabilir, veri okuyamaz ve kullanici oturumu acamaz.
2. Bir calisma basarili olana kadar mevcut ayarlari sakla. Sonra eski admin
   sifresini yedek is akisi icin kullanmayi birak.
3. JSON kopyasini ayni projeden ayirmak icin baska, ozel bir Supabase
   projesinde bucket olusturup Render'da `ALP_BACKUP_SUPABASE_URL`,
   `ALP_BACKUP_SUPABASE_KEY` ve `ALP_BACKUP_BUCKET` ayarla. Eksik veya
   herkese acik hedefte yukleme reddedilir.

## Tam felaket kurtarma

JSON dis aktarim tek basina Postgres ya da fotograf yedegi degildir.
Canlidan sadece okuma yetkisine sahip guvenli bir gorev calistiricisinda:

1. PostgreSQL baglantisini parola argumani kullanmadan PGSERVICE uzerinden
   yapilandir. `pg_dump -Fc --dbname=service=alp_backup -f alp.dump` ile
   yedek al; `pg_restore --list alp.dump` ile arsivi kontrol et.
2. Supabase Storage'daki fotograf dosyalarini ayri bir klasore indir.
   Baglanti ve yetki bilgilerini loglara ve GitHub'a yazma.
3. Dump ve fotograflari birlikte arşivle, `age` gibi bir aracla sifrele
   ve farkli hesap/proje saglayicisindaki ozel hedefe gonder. Sifre cozme
   anahtari ve saklama politikasini bu hedeften ayri tut.
4. Geri yuklemeyi yalnizca yeni, ayri bir deneme veritabaninda ve deneme
   bucket'inda prova et. Tablo, hayvan ve fotograf sayilarini dogrula;
   gerekirse kullanici erisimini ayrica kontrol et. Canliya geri yukleme
   otomatik olmamali.

Gunluk JSON bir dis aktarimdir; fotograf dosyalarini ve parola bilgilerini
icermez. Tam geri donus icin Postgres yedegi ve ayrica Storage dosya yedegi tut.

from sqlalchemy import Column, Integer, String, Boolean, ForeignKey, Text, Date, Numeric, UniqueConstraint, DDL, event
from sqlalchemy.orm import relationship
from database import Base
import uuid

def generate_uuid():
    return uuid.uuid4().hex

class Hayvan(Base):
    __tablename__ = "hayvanlar"

    id = Column(String, primary_key=True, default=generate_uuid, index=True)
    ciftlik_id = Column(String, ForeignKey("ciftlikler.id"), index=True, nullable=True)
    resmi_kupe_no = Column(String, index=True, nullable=True)
    ciftlik_kupe_no = Column(String, index=True, nullable=True)
    ad = Column(String, nullable=True)
    
    yas_yil = Column(Integer, default=0)
    yas_ay = Column(Integer, default=0)
    cins = Column(String, default="Bilinmiyor")
    cinsiyet = Column(String, default="Dişi")
    durum_notu = Column(String, nullable=True)
    dogum_tarihi = Column(String, nullable=True) 
    ek_notlar = Column(Text, nullable=True)
    veri_json = Column(Text, nullable=True)
    olusturma_izi = Column(String(64), nullable=True)
    
    # Durumlar
    olu = Column(Boolean, default=False)
    kesildi = Column(Boolean, default=False)
    arsivli = Column(Boolean, default=False)
    
    olum_tarihi = Column(String, nullable=True)
    kesim_tarihi = Column(String, nullable=True)
    arsiv_tarihi = Column(String, nullable=True)
    
    son_guncelleme = Column(String, nullable=True)

    # İlişkiler
    ciftlik = relationship("Ciftlik", back_populates="hayvanlar")
    tohumlamalar = relationship("Tohumlama", back_populates="hayvan", cascade="all, delete-orphan")
    asi_prosedurler = relationship("AsiProsedur", back_populates="hayvan", cascade="all, delete-orphan")
    uyarilar = relationship("Uyari", back_populates="hayvan", cascade="all, delete-orphan")
    olaylar = relationship("HayvanOlay", cascade="all, delete-orphan")


class Ciftlik(Base):
    __tablename__ = "ciftlikler"

    id = Column(String, primary_key=True, default=generate_uuid, index=True)
    ad = Column(String, nullable=False)
    aciklama = Column(Text, nullable=True)
    aktif = Column(Boolean, default=True)
    olusturma_tarihi = Column(String, nullable=True)

    hayvanlar = relationship("Hayvan", back_populates="ciftlik")
    kullanicilar = relationship("Kullanici", back_populates="ciftlik")


class Kullanici(Base):
    __tablename__ = "kullanicilar"

    id = Column(String, primary_key=True, default=generate_uuid, index=True)
    kullanici_adi = Column(String, unique=True, index=True, nullable=False)
    sifre_hash = Column(Text, nullable=False)
    oturum_surumu = Column(Integer, nullable=False, default=0, server_default="0")
    rol = Column(String, default="ciftlik", nullable=False)  # admin / ciftlik
    ciftlik_id = Column(String, ForeignKey("ciftlikler.id"), nullable=True)
    aktif = Column(Boolean, default=True)
    olusturma_tarihi = Column(String, nullable=True)
    son_giris = Column(String, nullable=True)

    ciftlik = relationship("Ciftlik", back_populates="kullanicilar")

class Tohumlama(Base):
    __tablename__ = "tohumlamalar"

    id = Column(String, primary_key=True, default=generate_uuid, index=True)
    hayvan_id = Column(String, ForeignKey("hayvanlar.id"))
    
    tarih = Column(String, nullable=False)
    sekil = Column(String, nullable=True) # Suni / Boğa
    suni_isim = Column(String, nullable=True)
    gebe_mi = Column(Boolean, nullable=True) # True: Pozitif, False: Negatif, None: Beklemede
    kontrol_tarihi = Column(String, nullable=True)
    
    hayvan = relationship("Hayvan", back_populates="tohumlamalar")

class AsiProsedur(Base):
    __tablename__ = "asi_prosedurler"

    id = Column(String, primary_key=True, default=generate_uuid, index=True)
    hayvan_id = Column(String, ForeignKey("hayvanlar.id"))
    
    ad = Column(String, nullable=False)
    tarih = Column(String, nullable=False)
    sonraki_tarih = Column(String, nullable=True)
    not_ = Column("not", Text, nullable=True) 
    
    hayvan = relationship("Hayvan", back_populates="asi_prosedurler")

class Uyari(Base):
    __tablename__ = "uyarilar"

    id = Column(String, primary_key=True, default=generate_uuid, index=True)
    hayvan_id = Column(String, ForeignKey("hayvanlar.id"), nullable=True) # None ise sistem uyarısı
    
    tip = Column(String, nullable=False)
    mesaj = Column(Text, nullable=False)
    tarih = Column(String, nullable=True)
    onem_derecesi = Column(Integer, default=1)
    okundu = Column(Boolean, default=False)
    
    hayvan = relationship("Hayvan", back_populates="uyarilar")

class IslemGecmisi(Base):
    __tablename__ = "islem_gecmisi"

    id = Column(String, primary_key=True, default=generate_uuid, index=True)
    zaman = Column(String, nullable=False)
    detay = Column(Text, nullable=False)
    islem_tipi = Column(String, index=True, nullable=True)
    kullanici_id = Column(String, nullable=True)
    kullanici_adi = Column(String, nullable=True)
    rol = Column(String, nullable=True)
    ciftlik_id = Column(String, index=True, nullable=True)
    hedef_tipi = Column(String, nullable=True)
    hedef_id = Column(String, nullable=True)


class HayvanSilmeKaydi(Base):
    __tablename__ = "hayvan_silme_kayitlari"

    hayvan_id = Column(String, primary_key=True)


class GirisDenemePenceresi(Base):
    __tablename__ = "giris_deneme_pencereleri"

    anahtar = Column(String(64), primary_key=True)
    pencere = Column(Integer, primary_key=True, index=True)
    adet = Column(Integer, nullable=False)


class TohumlamaSecenegi(Base):
    __tablename__ = "tohumlama_secenekleri"
    __table_args__ = (UniqueConstraint("ciftlik_id", "tur", "ad_anahtari"),)

    id = Column(String, primary_key=True, default=generate_uuid)
    ciftlik_id = Column(String, ForeignKey("ciftlikler.id", ondelete="CASCADE"), nullable=False)
    tur = Column(String(16), nullable=False)
    ad = Column(String(100), nullable=False)
    ad_anahtari = Column(String(200), nullable=False)


class HayvanOlay(Base):
    __tablename__ = "hayvan_olaylari"

    id = Column(String, primary_key=True, default=generate_uuid)
    hayvan_id = Column(String, ForeignKey("hayvanlar.id", ondelete="CASCADE"), nullable=False, index=True)
    tarih = Column(Date, nullable=False)
    baslik = Column(String(120), nullable=False)
    aciklama = Column(Text, nullable=False)
    surum = Column(String, nullable=False, default=generate_uuid)


class SutKaydi(Base):
    __tablename__ = "sut_kayitlari"
    __table_args__ = (UniqueConstraint("ciftlik_id", "tarih"),)

    id = Column(String, primary_key=True, default=generate_uuid)
    ciftlik_id = Column(String, ForeignKey("ciftlikler.id", ondelete="CASCADE"), nullable=False)
    tarih = Column(Date, nullable=False)
    litre = Column(Numeric(12, 3), nullable=False)
    sagmal_sayisi = Column(Integer, nullable=False)
    surum = Column(String, nullable=False, default=generate_uuid)


for model in (HayvanSilmeKaydi, GirisDenemePenceresi, TohumlamaSecenegi, HayvanOlay, SutKaydi):
    event.listen(
        model.__table__, "after_create",
        DDL("ALTER TABLE %(fullname)s ENABLE ROW LEVEL SECURITY").execute_if(dialect="postgresql"),
    )

from datetime import datetime, time
from typing import Any, Optional

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Time,
    func, # AGGIUNTO: Necessario per inserire in automatico il timestamp di creazione dell'OTP
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Shop(Base):
    __tablename__ = "shops"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    slug: Mapped[str] = mapped_column(String, unique=True, index=True, nullable=False)
    description: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    address: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    phone: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    instagram_url: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    facebook_url: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    whatsapp_number: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    opening_hours: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    images: Mapped[Optional[list[Any]]] = mapped_column(JSON, nullable=True)

    # NUOVO: tipo di attività ("barber" = barbiere, "beauty" = salone di bellezza).
    # Il frontend lo usa per scegliere il tema grafico. I negozi esistenti restano "barber".
    business_type: Mapped[str] = mapped_column(String, nullable=False, default="barber", server_default="barber")

    hashed_password: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    barbers: Mapped[list["Barber"]] = relationship(back_populates="shop")
    services: Mapped[list["Service"]] = relationship(back_populates="shop")
    # NUOVO: prodotti della Boutique. order_by garantisce un ordine stabile (per id = ordine di inserimento):
    # senza, dopo una modifica Postgres può restituire le righe in ordine diverso e le categorie "saltellerebbero".
    products: Mapped[list["Product"]] = relationship(back_populates="shop", order_by="Product.id")
    appointments: Mapped[list["Appointment"]] = relationship(back_populates="shop")
    admin_users: Mapped[list["AdminUser"]] = relationship(back_populates="shop")


class Barber(Base):
    __tablename__ = "barbers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    shop_id: Mapped[int] = mapped_column(ForeignKey("shops.id"), nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    shop: Mapped["Shop"] = relationship(back_populates="barbers")
    appointments: Mapped[list["Appointment"]] = relationship(back_populates="barber")
    shifts: Mapped[list["BarberShift"]] = relationship(back_populates="barber", cascade="all, delete-orphan")


class BarberShift(Base):
    __tablename__ = "barber_shifts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    barber_id: Mapped[int] = mapped_column(ForeignKey("barbers.id", ondelete="CASCADE"), nullable=False)
    
    # 0 = Lunedì, 1 = Martedì, ..., 6 = Domenica
    weekday: Mapped[int] = mapped_column(Integer, nullable=False)
    
    # Range di orari stile "Sveglia iPhone"
    start_time: Mapped[time] = mapped_column(Time, nullable=False)
    end_time: Mapped[time] = mapped_column(Time, nullable=False)

    barber: Mapped["Barber"] = relationship(back_populates="shifts")


class Service(Base):
    __tablename__ = "services"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    shop_id: Mapped[int] = mapped_column(ForeignKey("shops.id"), nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    price: Mapped[float] = mapped_column(Float, nullable=False)
    duration_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    category: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    shop: Mapped["Shop"] = relationship(back_populates="services")
    appointments: Mapped[list["Appointment"]] = relationship(back_populates="service")


# NUOVO: prodotti della Boutique (catalogo vetrina, nessun pagamento online).
# La tabella è NUOVA, quindi la crea da sola Base.metadata.create_all all'avvio (main.py): nessuna migrazione SQL.
class Product(Base):
    __tablename__ = "products"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    shop_id: Mapped[int] = mapped_column(ForeignKey("shops.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    price: Mapped[float] = mapped_column(Float, nullable=False)
    category: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # Link all'immagine (come shop.images): nessun upload, si salva solo l'indirizzo
    image_url: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    shop: Mapped["Shop"] = relationship(back_populates="products")


class Appointment(Base):
    __tablename__ = "appointments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    shop_id: Mapped[int] = mapped_column(ForeignKey("shops.id"), nullable=False)
    barber_id: Mapped[int] = mapped_column(ForeignKey("barbers.id"), nullable=False)
    service_id: Mapped[int] = mapped_column(ForeignKey("services.id"), nullable=False)
    customer_name: Mapped[str] = mapped_column(String, nullable=False)
    customer_surname: Mapped[str] = mapped_column(String, nullable=False)
    customer_phone: Mapped[str] = mapped_column(String, nullable=False)
    start_datetime: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_datetime: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String, default="confirmed", nullable=False)

    # NUOVO: hash (SHA-256) del token segreto che il cliente riceve alla prenotazione.
    # Serve a dimostrare che una prenotazione è "sua" (my-bookings). Nullable: le prenotazioni
    # create prima di questa modifica non hanno token e quindi non sono più visibili al cliente.
    manage_token_hash: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    shop: Mapped["Shop"] = relationship(back_populates="appointments")
    barber: Mapped["Barber"] = relationship(back_populates="appointments")
    service: Mapped["Service"] = relationship(back_populates="appointments")


class AdminUser(Base):
    __tablename__ = "admin_users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    shop_id: Mapped[int] = mapped_column(ForeignKey("shops.id"), nullable=False)
    username: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    hashed_password: Mapped[str] = mapped_column(String, nullable=False)

    shop: Mapped["Shop"] = relationship(back_populates="admin_users")


# /controlo telefono
class OtpSession(Base):
    __tablename__ = "otp_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    phone_number: Mapped[str] = mapped_column(String, index=True, nullable=False)
    otp_code: Mapped[str] = mapped_column(String, nullable=False)
    # Payload temporaneo: contiene Nome, Cognome, Data, Ora, Barbiere, Servizio in formato JSON
    booking_payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    # NUOVO: errori di digitazione del codice su questa sessione (dopo OTP_MAX_ATTEMPTS scatta il blocco)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)


# NUOVO: registro delle richieste OTP (= SMS inviati). Serve per i limiti per numero, per IP e il tetto giornaliero.
class OtpRequestLog(Base):
    __tablename__ = "otp_request_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    phone_number: Mapped[str] = mapped_column(String, index=True, nullable=False)
    ip_address: Mapped[Optional[str]] = mapped_column(String, index=True, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True, nullable=False)


# NUOVO: blocchi crescenti per numero di telefono dopo troppi codici sbagliati (10 min, 30 min, 1 h, ...)
class OtpPhoneLock(Base):
    __tablename__ = "otp_phone_locks"

    phone_number: Mapped[str] = mapped_column(String, primary_key=True)
    strikes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    blocked_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_strike_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
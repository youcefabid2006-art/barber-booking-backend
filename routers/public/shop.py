"""
routers/public/shop.py — ROTTE DI VETRINA E DISPONIBILITÀ (la "lettura"): /shops/{slug}, /shops/,
/availability, /shops/{shop_id}/my-bookings.

Contenuto estratto da bookings.py senza modifiche al codice (stesse rotte, stesso corpo, stessi nomi).
"""
from datetime import date, datetime, timedelta
from typing import Optional
import secrets

from pydantic import BaseModel, Field

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from database import get_db
from models import Appointment, Barber, Service, Shop
from schemas import (
    AppointmentResponse,
    ShopCreate,
    ShopResponse,
)
# La chiave master ora vive in auth.py (la usano anche le rotte admin)
from auth import require_master_key
from utils.limits import _hash_token
from utils.operations import ALGERIA_TZ, MAX_DAYS_AHEAD, SlotStatus, _slot_statuses

router = APIRouter()


# ==========================================
# SCHEMI PER LE PRENOTAZIONI DEL CLIENTE (my-bookings)
# ==========================================
class MyBookingItem(BaseModel):
    id: int = Field(..., ge=1, le=2_147_483_647)
    token: str = Field(..., min_length=20, max_length=200)


class MyBookingsRequest(BaseModel):
    items: list[MyBookingItem] = Field(default_factory=list, max_length=50)


# ==========================================
# ROTTE DI VETRINA E DISPONIBILITÀ
# ==========================================

@router.get("/shops/{slug}", response_model=ShopResponse)
def get_shop_by_slug(slug: str, db: Session = Depends(get_db)):
    shop = db.scalar(
        select(Shop)
        .options(selectinload(Shop.services), selectinload(Shop.barbers))
        .where(Shop.slug == slug)
    )
    if shop is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )
    return shop


# PROTETTA: serve la chiave master (X-Master-Key)
@router.post(
    "/shops/",
    response_model=ShopResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_master_key)],
)
def create_shop(payload: ShopCreate, db: Session = Depends(get_db)):
    existing = db.scalar(select(Shop).where(Shop.slug == payload.slug))
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Shop with this slug already exists",
        )

    shop = Shop(**payload.model_dump())
    db.add(shop)
    db.commit()
    db.refresh(shop)
    return shop

# RIMOSSE: create_service e create_barber (con chiave master). Servizi e barbieri si creano
# dalle rotte protette da token in admin.py (che controllano anche che il negozio sia quello giusto).


@router.get("/availability", response_model=list[SlotStatus])
def get_availability(
    shop_id: int,
    service_id: int,
    date: date,
    barber_id: Optional[int] = None,
    db: Session = Depends(get_db),
):
    """
    UNICA rotta pubblica per gli orari (ha sostituito /availability e /availability/detailed).
    Restituisce gli orari da mostrare, ognuno con available True/False: False = non prenotabile
    con questo servizio (il frontend lo mostra sbiadito). Gli orari passati e quelli già occupati
    da un appuntamento non vengono restituiti.
    """
    # 1. Validazione Shop e Service
    shop = db.get(Shop, shop_id)
    if shop is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Shop not found")

    service = db.get(Service, service_id)
    if service is None or service.shop_id != shop_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid service")

    # 2. NUOVO: intervallo di date ragionevole (niente passato, niente anni nel futuro)
    today = datetime.now(ALGERIA_TZ).date()
    if date < today:
        return []
    if date > today + timedelta(days=MAX_DAYS_AHEAD):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Date too far in the future")

    # 3. Barbieri (specifico o tutti quelli attivi)
    if barber_id is not None:
        barber = db.get(Barber, barber_id)
        if not barber or barber.shop_id != shop_id or not barber.is_active:
            raise HTTPException(status_code=400, detail="Invalid barber")
        barbers = [barber]
    else:
        barbers = list(
            db.scalars(
                select(Barber).where(
                    Barber.shop_id == shop_id,
                    Barber.is_active.is_(True)
                )
            )
        )

    if not barbers:
        return []

    duration = timedelta(minutes=service.duration_minutes)
    return _slot_statuses(db, shop_id, [b.id for b in barbers], date, duration)


@router.post("/shops/{shop_id}/my-bookings", response_model=list[AppointmentResponse])
def get_user_bookings(
    shop_id: int,
    payload: MyBookingsRequest,
    db: Session = Depends(get_db),
):
    """
    Restituisce SOLO le prenotazioni di cui il cliente conosce il token segreto
    (ricevuto alla prenotazione e salvato nel suo localStorage). Id e shop_id da soli non bastano:
    senza il token giusto la prenotazione non viene restituita, quindi non si possono vedere
    le prenotazioni di altri clienti né provando gli id né cambiando negozio.
    """
    if not payload.items:
        return []

    token_by_id = {item.id: item.token for item in payload.items}
    bookings = list(
        db.scalars(
            select(Appointment)
            .where(
                Appointment.shop_id == shop_id,
                Appointment.id.in_(list(token_by_id.keys())),
            )
            .order_by(Appointment.start_datetime.asc())
        )
    )

    own_bookings = []
    for appointment in bookings:
        if not appointment.manage_token_hash:
            continue  # prenotazione creata prima dei token: non è dimostrabile, non si mostra
        provided_hash = _hash_token(token_by_id[appointment.id])
        if secrets.compare_digest(provided_hash, appointment.manage_token_hash):
            own_bookings.append(appointment)
    return own_bookings


# ==========================================
# CANCELLAZIONE PRENOTAZIONE LATO CLIENTE: DISATTIVATA (ancora non è nel frontend).
# Era PUBBLICA: chiunque poteva cancellare qualsiasi prenotazione provando gli id.
# Quando la riattiveremo dovrà richiedere il token della prenotazione (header X-Booking-Token,
# confrontato con manage_token_hash) oltre alla regola delle 24 ore, e usare
# _to_algeria(appointment.start_datetime) - datetime.now(ALGERIA_TZ) per il calcolo (il codice
# sotto va in errore se start_datetime è naive).
# ==========================================
# @router.delete("/bookings/{appointment_id}", status_code=status.HTTP_204_NO_CONTENT)
# def delete_booking(appointment_id: int, db: Session = Depends(get_db)):
#     appointment = db.get(Appointment, appointment_id)
#     if appointment is None:
#         raise HTTPException(
#             status_code=status.HTTP_404_NOT_FOUND,
#             detail="Appointment not found",
#         )
#
#     now_utc = datetime.now(timezone.utc)
#     time_diff = appointment.start_datetime - now_utc
#
#     if time_diff.total_seconds() < 86400:
#         raise HTTPException(
#             status_code=status.HTTP_400_BAD_REQUEST,
#             detail="Cannot cancel appointment less than 24 hours in advance",
#         )
#
#     db.delete(appointment)
#     db.commit()
#     return
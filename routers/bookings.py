from datetime import date, datetime, time, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo
import random # Assicurati di averlo!

# AGGIUNTO per gestire gli schemi OTP al volo senza toccare schemas.py
from pydantic import BaseModel, Field

ALGERIA_TZ = ZoneInfo("Africa/Algiers")

from fastapi import APIRouter, Depends, HTTPException, status, Body
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from database import get_db
# AGGIUNTO: OtpSession per la tabella dei codici SMS
from models import Appointment, Barber, Service, Shop, BarberShift, OtpSession
from schemas import (
    AppointmentCreate,
    AppointmentResponse,
    BarberCreate,
    BarberResponse,
    ServiceCreate,
    ServiceResponse,
    ShopCreate,
    ShopResponse,
)

router = APIRouter()

# ==========================================
# SCHEMI PER GESTIONE OTP (Prevenzione Spam)
# ==========================================
class OTPRequest(BaseModel):
    phone_number: str
    booking_payload: AppointmentCreate # Riceviamo l'intera prenotazione e la mettiamo "in pausa"

# ==========================================
# ROTTE DI PRENOTAZIONE E OTP
# ==========================================

@router.post("/request-otp", status_code=status.HTTP_200_OK)
def request_otp(payload: OTPRequest, db: Session = Depends(get_db)):
    """
    Riceve i dati della prenotazione ma NON la salva. 
    Genera un codice OTP a 6 cifre, lo associa al numero di telefono e salva tutto temporaneamente.
    """
    # 1. Pulizia: Cancella eventuali OTP precedenti generati da questo numero negli ultimi minuti
    vecchi_otp = db.scalars(select(OtpSession).where(OtpSession.phone_number == payload.phone_number)).all()
    for v in vecchi_otp:
        db.delete(v)
    db.commit()

    # 2. Generazione Codice Sergreto
    codice_segreto = str(random.randint(100000, 999999))

    # 3. Salva la "Prenotazione in Sospeso"
    nuova_sessione = OtpSession(
        phone_number=payload.phone_number,
        otp_code=codice_segreto,
        # Convertiamo il pydantic model in dizionario compatibile con JSON
        booking_payload=payload.booking_payload.model_dump(mode='json') 
    )
    db.add(nuova_sessione)
    db.commit()

    # LOGICA DI INVIO (Per ora lo stampiamo nel terminale per testarlo gratis)
    print(f"\n{'='*40}")
    print(f"📱 SMS INVIATO AL NUMERO: {payload.phone_number}")
    print(f"🔑 CODICE DI CONFERMA: {codice_segreto}")
    print(f"{'='*40}\n")

    return {"message": "Codice inviato via SMS."}

@router.post(
    "/bookings/",
    response_model=AppointmentResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_booking_with_otp(phone_number: str = Body(...), otp_code: str = Body(...), db: Session = Depends(get_db)):
    """
    Verifica l'OTP. Se è corretto, preleva la prenotazione messa "in pausa" e la esegue 
    usando la tua logica originale di smistamento intelligente.
    """
    # 1. Verifica del codice OTP
    sessione = db.scalar(
        select(OtpSession).where(
            OtpSession.phone_number == phone_number,
            OtpSession.otp_code == otp_code
        )
    )
    if not sessione:
        raise HTTPException(status_code=400, detail="Codice OTP non valido o scaduto.")
    
    # 2. Recupero del payload originale (ricostruiamo l'oggetto AppointmentCreate)
    # Riconvertiamo le stringhe ISO 8601 del JSON in oggetti datetime
    payload_dict = sessione.booking_payload
    payload_dict['start_datetime'] = datetime.fromisoformat(payload_dict['start_datetime'])
    payload_dict['end_datetime'] = datetime.fromisoformat(payload_dict['end_datetime'])
    payload = AppointmentCreate(**payload_dict)

# 3. Pulizia (il codice OTP è monouso)
    db.delete(sessione)
    db.commit()

    # --- INIZIO DELLA TUA LOGICA ORIGINALE DI PRENOTAZIONE INTATTA ---
    if payload.end_datetime <= payload.start_datetime:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="end_datetime must be after start_datetime")

    shop = db.get(Shop, payload.shop_id)
    if shop is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Shop not found")

    service = db.get(Service, payload.service_id)
    if service is None or service.shop_id != payload.shop_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Service does not belong to this shop")

    # --- INIZIO LOGICA SMISTAMENTO INTELLIGENTE ---
    if payload.barber_id is None:
        active_barbers = list(
            db.scalars(
                select(Barber).where(
                    Barber.shop_id == payload.shop_id,
                    Barber.is_active.is_(True),
                )
            )
        )
        if not active_barbers:
            raise HTTPException(status_code=400, detail="No active barbers found in this shop")

        free_barbers = []
        for barber in active_barbers:
            overlapping = db.scalar(
                select(Appointment).where(
                    Appointment.barber_id == barber.id,
                    Appointment.shop_id == payload.shop_id,
                    Appointment.start_datetime < payload.end_datetime,
                    Appointment.end_datetime > payload.start_datetime,
                )
            )
            if overlapping is None:
                free_barbers.append(barber)

        if not free_barbers:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Time slot is fully booked for all barbers",
            )
            
        assigned_barber = random.choice(free_barbers)
        payload.barber_id = assigned_barber.id
        
    else:
        # --- LOGICA NORMALE ---
        overlapping = db.scalar(
            select(Appointment).where(
                Appointment.barber_id == payload.barber_id,
                Appointment.shop_id == payload.shop_id,
                Appointment.start_datetime < payload.end_datetime,
                Appointment.end_datetime > payload.start_datetime,
            )
        )
        if overlapping is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Time slot overlaps with an existing appointment",
            )

    appointment = Appointment(**payload.model_dump())
    db.add(appointment)
    db.commit()
    db.refresh(appointment)
    return appointment


# ==========================================
# ROTTE DI VETRINA E DISPONIBILITÀ (INTATTE)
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


@router.post(
    "/shops/",
    response_model=ShopResponse,
    status_code=status.HTTP_201_CREATED,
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

@router.post(
    "/services/",
    response_model=ServiceResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_service(payload: ServiceCreate, db: Session = Depends(get_db)):
    shop = db.get(Shop, payload.shop_id)
    if shop is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    service = Service(**payload.model_dump())
    db.add(service)
    db.commit()
    db.refresh(service)
    return service


@router.post(
    "/barbers/",
    response_model=BarberResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_barber(payload: BarberCreate, db: Session = Depends(get_db)):
    shop = db.get(Shop, payload.shop_id)
    if shop is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    barber = Barber(**payload.model_dump())
    db.add(barber)
    db.commit()
    db.refresh(barber)
    return barber


@router.get("/availability", response_model=list[str])
def get_availability(
    shop_id: int,
    service_id: int,
    date: date,
    barber_id: Optional[int] = None,
    db: Session = Depends(get_db),
):
    # 1. Validazione Shop e Service
    shop = db.get(Shop, shop_id)
    if shop is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Shop not found")

    service = db.get(Service, service_id)
    if service is None or service.shop_id != shop_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid service")

    # 2. Otteniamo il giorno della settimana (0 = Lunedì, ..., 6 = Domenica)
    weekday = date.weekday()

    # 3. Filtriamo i barbieri (specifico o tutti quelli attivi)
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

    barber_ids = [b.id for b in barbers]

    # 4. Recuperiamo tutti i TURNI (shifts) per i barbieri selezionati in QUESTO giorno della settimana
    shifts = list(
        db.scalars(
            select(BarberShift).where(
                BarberShift.barber_id.in_(barber_ids),
                BarberShift.weekday == weekday
            )
        )
    )

    # Se nessuno ha impostato orari per questo giorno della settimana, restituisci vuoto
    if not shifts:
        return []

    # 5. Recuperiamo tutti gli appuntamenti della giornata per sottrarli
    day_start = datetime.combine(date, datetime.min.time(), tzinfo=ALGERIA_TZ)
    day_end = datetime.combine(date, datetime.max.time(), tzinfo=ALGERIA_TZ)

    appointments = list(
        db.scalars(
            select(Appointment).where(
                Appointment.shop_id == shop_id,
                Appointment.barber_id.in_(barber_ids),
                Appointment.start_datetime >= day_start,
                Appointment.start_datetime <= day_end,
            )
        )
    )

    duration = timedelta(minutes=service.duration_minutes)
    step = timedelta(minutes=30)
    
    # Usiamo un "set" (insieme) per evitare di stampare "09:00" due volte se due barbieri sono liberi contemporaneamente
    available_slots = set()

    # 6. MOTORE DI CALCOLO SLOT
    for shift in shifts:
        shift_start = datetime.combine(date, shift.start_time, tzinfo=ALGERIA_TZ)
        shift_end = datetime.combine(date, shift.end_time, tzinfo=ALGERIA_TZ)
        
        slot = shift_start
        
        # Finchè lo slot + la durata del taglio non sfora l'orario di fine turno...
        while slot + duration <= shift_end:
            slot_end = slot + duration
            overlaps = False

# Controlla se questo slot sbatte contro un appuntamento di QUESTO specifico barbiere
            for app in appointments:
                if app.barber_id == shift.barber_id:
                    app_start = app.start_datetime.replace(tzinfo=ALGERIA_TZ) if app.start_datetime.tzinfo is None else app.start_datetime
                    app_end = app.end_datetime.replace(tzinfo=ALGERIA_TZ) if app.end_datetime.tzinfo is None else app.end_datetime
                    
                    if app_start < slot_end and app_end > slot:
                        overlaps = True
                        break
            
            if not overlaps:
                available_slots.add(slot.strftime("%H:%M"))
            
            slot += step

    # Ordiniamo gli orari dal più presto al più tardi prima di restituirli a React
    return sorted(list(available_slots))


@router.get("/shops/{shop_id}/my-bookings", response_model=list[AppointmentResponse])
def get_user_bookings(
    shop_id: int,
    ids: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """
    Restituisce esclusivamente le prenotazioni dell'utente i cui ID sono salvati nel localStorage.
    """
    if not ids:
        return []

    booking_ids = [int(x) for x in ids.split(",") if x.strip().isdigit()]
    if not booking_ids:
        return []

    bookings = list(
        db.scalars(
            select(Appointment)
            .where(
                Appointment.shop_id == shop_id,
                Appointment.id.in_(booking_ids),
            )
            .order_by(Appointment.start_datetime.asc())
        )
    )
    return bookings


@router.delete("/bookings/{appointment_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_booking(appointment_id: int, db: Session = Depends(get_db)):
    appointment = db.get(Appointment, appointment_id)
    if appointment is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Appointment not found",
        )

    now_utc = datetime.now(timezone.utc)
    time_diff = appointment.start_datetime - now_utc

    if time_diff.total_seconds() < 86400:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot cancel appointment less than 24 hours in advance",
        )

    db.delete(appointment)
    db.commit()
    return
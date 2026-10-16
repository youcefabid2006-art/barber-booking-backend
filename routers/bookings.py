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
# MOTORE SLOT (UNICA FONTE DI VERITÀ)
# Usato sia da /availability sia dalla creazione della prenotazione:
# quello che il cliente vede e quello che il server accetta coincidono sempre.
# ==========================================

# Griglia di default: gli orari di partenza sono ogni 30 minuti dall'inizio del turno.
# SHIFT: dopo ogni appuntamento la griglia RIPARTE dalla sua fine (es. 10:00 + 45 min -> 10:45, 11:15, 11:45...),
# così il barbiere non resta con buchi morti a metà giornata e i minuti "dispari" si accumulano
# a ridosso del prossimo appuntamento o della chiusura (dove sono innocui) e si ricompensano da soli.
BASE_STEP = timedelta(minutes=30)


class SlotStatus(BaseModel):
    """Un orario mostrato al cliente: available=False significa 'da mostrare sbiadito' (non prenotabile con questo servizio)."""
    time: str
    available: bool


def _to_algeria(dt: datetime) -> datetime:
    """Datetime naive = ora algerina; datetime con fuso = convertito in ora algerina."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=ALGERIA_TZ)
    return dt.astimezone(ALGERIA_TZ)


def _free_windows(shift_start: datetime, shift_end: datetime, busy) -> list:
    """
    Finestre libere di un turno: gli intervalli tra un appuntamento e l'altro (o tra inizio/fine turno
    e gli appuntamenti). Gli appuntamenti sovrapposti o attaccati vengono fusi.
    """
    intervals = sorted(
        (max(b_start, shift_start), min(b_end, shift_end))
        for b_start, b_end in busy
        if b_start < shift_end and b_end > shift_start
    )
    windows = []
    cursor = shift_start
    for b_start, b_end in intervals:
        if b_start > cursor:
            windows.append((cursor, b_start))
        cursor = max(cursor, b_end)
    if cursor < shift_end:
        windows.append((cursor, shift_end))
    return windows


def _window_starts(shift_start: datetime, shift_end: datetime, busy) -> list:
    """
    Orari di partenza possibili in un turno, come lista di (orario, fine_finestra).
    In ogni finestra libera la griglia da 30 min riparte dall'inizio della finestra (shift).
    """
    starts = []
    for window_start, window_end in _free_windows(shift_start, shift_end, busy):
        cursor = window_start
        while cursor < window_end:
            starts.append((cursor, window_end))
            cursor += BASE_STEP
    return starts


def _compute_start_times(shifts, busy, day, duration, now) -> set:
    """
    Funzione pura (nessun accesso al DB) che calcola gli orari di inizio PRENOTABILI di UN barbiere.

    shifts:   lista di (start_time, end_time) dei turni del barbiere in quel giorno
    busy:     lista di (start_datetime, end_datetime) degli appuntamenti del barbiere (con fuso)
    day:      data richiesta
    duration: durata del servizio (timedelta)
    now:      ora attuale in fuso algerino

    Uno slot è valido solo se:
      1. inizia su un orario della griglia della sua finestra libera (ogni 30 min dall'inizio del turno
         o dalla fine dell'appuntamento precedente);
      2. il servizio finisce entro la finestra, cioè prima del prossimo appuntamento e entro la fine del turno;
      3. è nel futuro (niente orari già passati).
    """
    starts = set()
    if duration <= timedelta(0):
        return starts

    for shift_start_t, shift_end_t in shifts:
        shift_start = datetime.combine(day, shift_start_t, tzinfo=ALGERIA_TZ)
        shift_end = datetime.combine(day, shift_end_t, tzinfo=ALGERIA_TZ)

        for cand, window_end in _window_starts(shift_start, shift_end, busy):
            # Niente orari già passati
            if cand <= now:
                continue

            # Il servizio deve finire prima del prossimo appuntamento / della chiusura
            if cand + duration > window_end:
                continue

            starts.add(cand)

    return starts


def _compute_visible_start_times(shifts, busy, day, duration, now) -> set:
    """
    Orari da MOSTRARE al cliente per UN barbiere. Un orario si mostra se, nella sua finestra libera,
    ci starebbe almeno uno slot base (30 min) o il servizio stesso se è più corto.
    Quelli che sono anche in _compute_start_times sono cliccabili, gli altri vanno mostrati sbiaditi
    (il servizio scelto non ci sta). Orari passati e già occupati non vengono mostrati.
    """
    visible = set()
    if duration <= timedelta(0):
        return visible

    min_length = min(duration, BASE_STEP)
    for shift_start_t, shift_end_t in shifts:
        shift_start = datetime.combine(day, shift_start_t, tzinfo=ALGERIA_TZ)
        shift_end = datetime.combine(day, shift_end_t, tzinfo=ALGERIA_TZ)

        for cand, window_end in _window_starts(shift_start, shift_end, busy):
            if cand <= now:
                continue
            if cand + min_length > window_end:
                continue
            visible.add(cand)
    return visible


def _load_barber_day_data(db: Session, shop_id: int, barber_ids: list[int], day: date):
    """Carica turni e appuntamenti del giorno. Restituisce ({barber_id: turni}, {barber_id: occupati}, now)."""
    shifts_by_barber = {barber_id: [] for barber_id in barber_ids}
    busy_by_barber = {barber_id: [] for barber_id in barber_ids}
    now = datetime.now(ALGERIA_TZ)
    if not barber_ids:
        return shifts_by_barber, busy_by_barber, now

    shifts = list(
        db.scalars(
            select(BarberShift).where(
                BarberShift.barber_id.in_(barber_ids),
                BarberShift.weekday == day.weekday(),
            )
        )
    )
    if not shifts:
        return shifts_by_barber, busy_by_barber, now

    # Tutti gli appuntamenti che toccano la giornata (anche quelli che la attraversano)
    day_start = datetime.combine(day, time.min, tzinfo=ALGERIA_TZ)
    day_end = day_start + timedelta(days=1)
    appointments = list(
        db.scalars(
            select(Appointment).where(
                Appointment.shop_id == shop_id,
                Appointment.barber_id.in_(barber_ids),
                Appointment.start_datetime < day_end,
                Appointment.end_datetime > day_start,
            )
        )
    )

    for s in shifts:
        shifts_by_barber[s.barber_id].append((s.start_time, s.end_time))
    for a in appointments:
        busy_by_barber[a.barber_id].append((_to_algeria(a.start_datetime), _to_algeria(a.end_datetime)))

    return shifts_by_barber, busy_by_barber, now


def _free_start_times(db: Session, shop_id: int, barber_ids: list[int], day: date, duration: timedelta) -> dict:
    """Restituisce {barber_id: set(datetime di inizio prenotabili)} per il giorno richiesto."""
    shifts_by_barber, busy_by_barber, now = _load_barber_day_data(db, shop_id, barber_ids, day)
    return {
        barber_id: _compute_start_times(shifts_by_barber[barber_id], busy_by_barber[barber_id], day, duration, now)
        for barber_id in barber_ids
    }


def _slot_statuses(db: Session, shop_id: int, barber_ids: list[int], day: date, duration: timedelta) -> list:
    """
    Tutti gli orari da mostrare nel giorno, ognuno con available True/False.
    Con più barbieri un orario è prenotabile se lo è per ALMENO uno di loro.
    """
    shifts_by_barber, busy_by_barber, now = _load_barber_day_data(db, shop_id, barber_ids, day)
    status_by_label = {}
    for barber_id in barber_ids:
        visible = _compute_visible_start_times(shifts_by_barber[barber_id], busy_by_barber[barber_id], day, duration, now)
        bookable = _compute_start_times(shifts_by_barber[barber_id], busy_by_barber[barber_id], day, duration, now)
        for cand in visible:
            label = cand.strftime("%H:%M")
            status_by_label[label] = status_by_label.get(label, False) or (cand in bookable)
    return [SlotStatus(time=label, available=status_by_label[label]) for label in sorted(status_by_label)]


def _validate_booking_slot(db: Session, payload: AppointmentCreate) -> list:
    """
    Controlli rigorosi sulla prenotazione, usati sia PRIMA di inviare l'OTP sia alla conferma.
    - imposta la fine come inizio + durata reale del servizio (non ci si fida del client)
    - verifica che lo slot sia prenotabile (dentro il turno, servizio completo entro la chiusura,
      nessuna sovrapposizione, non nel passato)
    Restituisce la lista dei barbieri che possono prendere quello slot.
    Solleva HTTPException se lo slot non è prenotabile.
    """
    if payload.end_datetime <= payload.start_datetime:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="end_datetime must be after start_datetime")

    shop = db.get(Shop, payload.shop_id)
    if shop is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Shop not found")

    service = db.get(Service, payload.service_id)
    if service is None or service.shop_id != payload.shop_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Service does not belong to this shop")

    if service.duration_minutes <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid service duration")
    duration = timedelta(minutes=service.duration_minutes)
    payload.end_datetime = payload.start_datetime + duration

    # Orario di inizio in ora algerina (secondi e microsecondi azzerati per il confronto con gli slot)
    start_local = _to_algeria(payload.start_datetime)
    if start_local <= datetime.now(ALGERIA_TZ):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot book a time slot in the past")
    start_key = start_local.replace(second=0, microsecond=0)

    if payload.barber_id is None:
        candidates = list(
            db.scalars(
                select(Barber).where(
                    Barber.shop_id == payload.shop_id,
                    Barber.is_active.is_(True),
                )
            )
        )
        if not candidates:
            raise HTTPException(status_code=400, detail="No active barbers found in this shop")
    else:
        barber = db.get(Barber, payload.barber_id)
        if barber is None or barber.shop_id != payload.shop_id or not barber.is_active:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid barber")
        candidates = [barber]

    slots_by_barber = _free_start_times(
        db, payload.shop_id, [b.id for b in candidates], start_local.date(), duration
    )
    free_barbers = [b for b in candidates if start_key in slots_by_barber[b.id]]

    if not free_barbers:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Time slot is not available for this service",
        )
    return free_barbers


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
    # 0. Controllo PRIMA di inviare il codice: se l'orario non è prenotabile per questo servizio
    #    (fuori turno, durata troppo lunga, già occupato, nel passato) non viene generato nessun OTP.
    _validate_booking_slot(db, payload.booking_payload)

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

    # --- INIZIO DELLA TUA LOGICA ORIGINALE DI PRENOTAZIONE ---
    # Stessi controlli di /request-otp: li rifacciamo perché, mentre l'utente inseriva il codice,
    # qualcun altro potrebbe aver preso lo slot.
    free_barbers = _validate_booking_slot(db, payload)

    # --- INIZIO LOGICA SMISTAMENTO INTELLIGENTE ---
    if payload.barber_id is None:
        assigned_barber = random.choice(free_barbers)
        payload.barber_id = assigned_barber.id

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

    # 4-6. MOTORE DI CALCOLO SLOT (turni, appuntamenti, orari passati e durata: tutto in _free_start_times)
    duration = timedelta(minutes=service.duration_minutes)
    slots_by_barber = _free_start_times(db, shop_id, barber_ids, date, duration)

    # Usiamo un "set" (insieme) per evitare di stampare "09:00" due volte se due barbieri sono liberi contemporaneamente
    available_slots = set()
    for barber_slots in slots_by_barber.values():
        for slot in barber_slots:
            available_slots.add(slot.strftime("%H:%M"))

    # Ordiniamo gli orari dal più presto al più tardi prima di restituirli a React
    return sorted(list(available_slots))


@router.get("/availability/detailed", response_model=list[SlotStatus])
def get_availability_detailed(
    shop_id: int,
    service_id: int,
    date: date,
    barber_id: Optional[int] = None,
    db: Session = Depends(get_db),
):
    """
    Come /availability, ma restituisce anche gli orari NON prenotabili con questo servizio
    (available=False) così il frontend può mostrarli sbiaditi. Gli orari passati e quelli
    già occupati da un appuntamento non vengono restituiti.
    """
    # 1. Validazione Shop e Service
    shop = db.get(Shop, shop_id)
    if shop is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Shop not found")

    service = db.get(Service, service_id)
    if service is None or service.shop_id != shop_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid service")

    # 2. Barbieri (specifico o tutti quelli attivi)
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
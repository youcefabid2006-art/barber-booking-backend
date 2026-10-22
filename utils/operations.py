"""
utils/operations.py — MOTORE SLOT: calcolo degli orari prenotabili e validazione dello slot.

Contenuto estratto da bookings.py senza modifiche al codice (stesse funzioni, stessi nomi).
Questo file NON importa da utils/limits.py: la dipendenza va in una sola direzione
(limits.py -> operations.py), così non si creano import circolari.
"""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from fastapi import HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from models import Appointment, Barber, BarberShift, Service, Shop
from schemas import AppointmentCreate

ALGERIA_TZ = ZoneInfo("Africa/Algiers")

# Finestra massima di prenotazione. In bookings.py stava insieme agli altri limiti, ma la usano
# _validate_booking_slot (qui sotto) e la rotta /availability: va tenuta in questo file perché
# limits.py importa da operations.py (e non il contrario), altrimenti si creerebbe un import circolare.
MAX_DAYS_AHEAD = 60                            # non si prenota oltre 60 giorni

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
    # NUOVO: non si prenota oltre MAX_DAYS_AHEAD giorni (la frase contiene "time slot" così il frontend mostra il popup orario)
    if start_local.date() > datetime.now(ALGERIA_TZ).date() + timedelta(days=MAX_DAYS_AHEAD):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Time slot is too far in the future")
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
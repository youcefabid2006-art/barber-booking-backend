from datetime import date, datetime, time, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo
import hashlib
import math
import os
import re
import secrets
import random # Ora serve solo per smistare il barbiere. I codici OTP usano "secrets".

# AGGIUNTO per gestire gli schemi OTP al volo senza toccare schemas.py
from pydantic import BaseModel, Field

ALGERIA_TZ = ZoneInfo("Africa/Algiers")

from fastapi import APIRouter, Depends, HTTPException, Request, status, Body
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, selectinload

from database import get_db
# AGGIUNTO: OtpSession per la tabella dei codici SMS, OtpRequestLog e OtpPhoneLock per limiti e blocchi
from models import Appointment, Barber, Service, Shop, BarberShift, OtpSession, OtpRequestLog, OtpPhoneLock
from schemas import (
    AppointmentCreate,
    AppointmentResponse,
    ShopCreate,
    ShopResponse,
)
# La chiave master ora vive in auth.py (la usano anche le rotte admin)
from auth import require_master_key

router = APIRouter()

# ==========================================
# LIMITI DI SICUREZZA (tutti modificabili qui)
# ==========================================
# Codice OTP (stessa logica dei servizi come Twilio Verify: 6 cifre, validità 10 min, 5 tentativi per codice)
OTP_TTL = timedelta(minutes=10)                # validità del codice
OTP_MAX_ATTEMPTS = 5                           # errori consentiti su un singolo codice
OTP_RESEND_COOLDOWN = timedelta(seconds=60)    # attesa minima tra due richieste per lo stesso numero
OTP_MAX_PER_PHONE_10MIN = 3                    # SMS per numero ogni 10 minuti
OTP_MAX_PER_PHONE_DAY = 5                      # SMS per numero ogni 24 ore
OTP_MAX_PER_IP_HOUR = 20                       # SMS per IP ogni ora (largo: sulle reti mobili molti clienti condividono l'IP)
OTP_DAILY_CAP = int(os.getenv("OTP_DAILY_CAP", "150"))  # TETTO GIORNALIERO TOTALE di SMS: protegge il tuo portafoglio
# Blocco dopo OTP_MAX_ATTEMPTS errori: cresce a ogni blocco successivo (10 min, 30 min, 1 h, 3 h, 12 h, 24 h)
OTP_LOCK_MINUTES = [10, 30, 60, 180, 720, 1440]
OTP_LOCK_DECAY = timedelta(days=2)             # senza nuovi blocchi per 2 giorni si riparte dal primo livello

# NEGOZI DEMO con OTP automatico: per gli shop_id elencati in OTP_AUTO_SHOP_IDS (variabile d'ambiente, es. "1")
# /request-otp NON manda l'SMS ma restituisce il codice nella risposta, e il frontend lo conferma da solo.
# Variabile assente o vuota = funzione SPENTA per tutti i negozi. Le voci non numeriche vengono ignorate.
# La verifica del codice in /bookings/ (scadenza, tentativi, blocchi) e tutti i limiti restano identici.
OTP_AUTO_SHOP_IDS = frozenset(
    int(item) for item in os.getenv("OTP_AUTO_SHOP_IDS", "").replace(" ", "").split(",")
    if item.isascii() and item.isdigit()
)
if OTP_AUTO_SHOP_IDS:
    print(f"⚠️  OTP AUTOMATICO attivo per i negozi {sorted(OTP_AUTO_SHOP_IDS)}: nessun SMS, il codice viene restituito dal server")

# Prenotazioni per numero di telefono (per negozio)
MAX_BOOKINGS_PER_PHONE_PER_DAY = 1             # una sola prenotazione nello stesso giorno
MAX_ACTIVE_BOOKINGS_PER_PHONE = 3              # prenotazioni future attive contemporaneamente
REQUIRE_SAME_NAME_PER_PHONE = True             # finché ha prenotazioni attive, un numero può usare un solo nome+cognome
MAX_DAYS_AHEAD = 60                            # non si prenota oltre 60 giorni

# Numeri locali che iniziano con 0 (es. 0555 12 34 56) vengono letti come algerini
DEFAULT_COUNTRY_CODE = "+213"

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


# ==========================================
# UTILITÀ DI SICUREZZA (telefono, OTP, limiti, token)
# ==========================================

def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(dt: datetime) -> datetime:
    """Datetime letto dal DB: se è naive (es. SQLite) lo trattiamo come UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _api_error(http_status: int, code: str, message: str, retry_after: Optional[float] = None) -> HTTPException:
    """
    Errore con 'code' (per il frontend) e 'message' (in francese, mostrabile al cliente).
    NB: gli errori sugli orari restano stringhe semplici ("time slot ..."): il frontend li riconosce così.
    """
    headers = {"Retry-After": str(max(int(math.ceil(retry_after)), 1))} if retry_after else None
    return HTTPException(status_code=http_status, detail={"code": code, "message": message}, headers=headers)


def _wait_label(seconds: float) -> str:
    """Es. 45 -> '45 secondes', 600 -> '10 minutes', 5400 -> '2 heures'."""
    seconds = max(1, int(math.ceil(seconds)))
    if seconds < 60:
        return f"{seconds} seconde" + ("s" if seconds > 1 else "")
    if seconds < 3600:
        minutes = (seconds + 59) // 60
        return f"{minutes} minute" + ("s" if minutes > 1 else "")
    hours = (seconds + 3599) // 3600
    return f"{hours} heure" + ("s" if hours > 1 else "")


def _normalize_phone(raw: str) -> str:
    """
    Porta qualsiasi scrittura dello stesso numero allo stesso formato (+213XXXXXXXXX), altrimenti
    "0555 12 34 56", "+213 555123456" e "00213555123456" sarebbero numeri diversi e aggirerebbero
    tutti i limiti. Solleva 400 se il numero non è valido (così non si spreca nemmeno un SMS).
    """
    invalid = _api_error(
        400, "invalid_phone",
        "Numéro de téléphone invalide. Utilisez le format +213 5XX XX XX XX ou 05XX XX XX XX.",
    )
    cleaned = re.sub(r"[\s\-\.\(\)]", "", raw or "")
    if cleaned.startswith("00"):
        cleaned = "+" + cleaned[2:]
    elif cleaned.startswith("0"):
        cleaned = DEFAULT_COUNTRY_CODE + cleaned[1:]
    # Errore comune: "+213 0555..." (lo zero iniziale locale non va dopo il prefisso)
    if cleaned.startswith(DEFAULT_COUNTRY_CODE + "0"):
        cleaned = DEFAULT_COUNTRY_CODE + cleaned[len(DEFAULT_COUNTRY_CODE) + 1:]
    if cleaned.startswith(DEFAULT_COUNTRY_CODE):
        if not re.fullmatch(re.escape(DEFAULT_COUNTRY_CODE) + r"\d{9}", cleaned):
            raise invalid
    elif not re.fullmatch(r"\+\d{8,15}", cleaned):
        raise invalid
    return cleaned


def _norm_name(value: str) -> str:
    """Nome confrontabile: senza spazi doppi e senza differenze di maiuscole."""
    return " ".join((value or "").split()).casefold()


def _hash_token(token: str) -> str:
    """Nel DB teniamo solo l'hash del token: se il DB trapela, i token dei clienti non trapelano."""
    return hashlib.sha256(token.encode()).hexdigest()


def _client_ip(request: Request) -> Optional[str]:
    """
    IP del cliente. Su Render arriva in X-Forwarded-For. Un attaccante potrebbe falsificare l'header
    e aggirare il solo limite per IP: restano comunque i limiti per numero e il tetto giornaliero.
    """
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        first = forwarded.split(",")[0].strip()
        if first:
            return first
    return request.client.host if request.client else None


def _generate_otp() -> str:
    """Codice di 6 cifre generato con 'secrets' (casuale crittografico, non prevedibile come random)."""
    return str(secrets.randbelow(900000) + 100000)


def _send_otp_sms(phone: str, code: str) -> None:
    """
    UNICO punto di invio dell'SMS. Per ora lo stampiamo nel terminale per testarlo gratis.
    Quando colleghi il provider SMS, sostituisci il contenuto di questa funzione
    e TOGLI la stampa del codice (nei log di Render il codice resterebbe visibile).
    """
    print(f"\n{'='*40}")
    print(f"📱 SMS INVIATO AL NUMERO: {phone}")
    print(f"🔑 CODICE DI CONFERMA: {code}")
    print(f"{'='*40}\n")


# --- Blocchi crescenti per numero di telefono ---

def _get_phone_lock(db: Session, phone: str, for_update: bool = False):
    stmt = select(OtpPhoneLock).where(OtpPhoneLock.phone_number == phone)
    if for_update:
        stmt = stmt.with_for_update()
    return db.scalar(stmt)


def _raise_if_phone_locked(db: Session, phone: str, now: datetime) -> None:
    lock = _get_phone_lock(db, phone)
    if lock is not None and lock.blocked_until is not None:
        remaining = (_as_utc(lock.blocked_until) - now).total_seconds()
        if remaining > 0:
            raise _api_error(
                429, "phone_locked",
                f"Trop de tentatives. Réessayez dans {_wait_label(remaining)}.",
                retry_after=remaining,
            )


def _register_strike(db: Session, phone: str, now: datetime) -> float:
    """Registra un blocco (sempre più lungo a ogni volta) e restituisce la sua durata in secondi."""
    lock = _get_phone_lock(db, phone, for_update=True)
    if lock is None:
        lock = OtpPhoneLock(phone_number=phone, strikes=0)
        db.add(lock)
    elif lock.last_strike_at is not None and now - _as_utc(lock.last_strike_at) > OTP_LOCK_DECAY:
        lock.strikes = 0  # nessun blocco da un bel po': si riparte dal livello più basso
    minutes = OTP_LOCK_MINUTES[min(lock.strikes, len(OTP_LOCK_MINUTES) - 1)]
    lock.strikes += 1
    lock.last_strike_at = now
    lock.blocked_until = now + timedelta(minutes=minutes)
    return minutes * 60


def _reset_phone_lock(db: Session, phone: str) -> None:
    lock = _get_phone_lock(db, phone)
    if lock is not None:
        lock.strikes = 0
        lock.blocked_until = None


# --- Limiti sulle richieste di OTP (= costo SMS) ---

def _count_otp_requests(db: Session, since: datetime, phone: Optional[str] = None, ip: Optional[str] = None) -> int:
    stmt = select(func.count()).select_from(OtpRequestLog).where(OtpRequestLog.created_at > since)
    if phone is not None:
        stmt = stmt.where(OtpRequestLog.phone_number == phone)
    if ip is not None:
        stmt = stmt.where(OtpRequestLog.ip_address == ip)
    return db.scalar(stmt) or 0


def _enforce_otp_rate_limits(db: Session, phone: str, ip: Optional[str], now: datetime) -> None:
    # 1. Attesa minima tra due invii allo stesso numero
    last_sent = db.scalar(select(func.max(OtpRequestLog.created_at)).where(OtpRequestLog.phone_number == phone))
    if last_sent is not None:
        wait = (OTP_RESEND_COOLDOWN - (now - _as_utc(last_sent))).total_seconds()
        if wait > 0:
            raise _api_error(
                429, "otp_cooldown",
                f"Veuillez patienter {_wait_label(wait)} avant de demander un nouveau code.",
                retry_after=wait,
            )
    # 2. Massimo per numero ogni 10 minuti
    if _count_otp_requests(db, now - timedelta(minutes=10), phone=phone) >= OTP_MAX_PER_PHONE_10MIN:
        raise _api_error(
            429, "otp_rate_limited",
            "Trop de demandes de code. Réessayez dans quelques minutes.",
            retry_after=600,
        )
    # 3. Massimo per numero ogni 24 ore
    if _count_otp_requests(db, now - timedelta(days=1), phone=phone) >= OTP_MAX_PER_PHONE_DAY:
        raise _api_error(
            429, "otp_daily_limit",
            "Limite quotidienne de codes atteinte pour ce numéro. Réessayez demain.",
            retry_after=3600,
        )
    # 4. Massimo per IP ogni ora
    if ip and _count_otp_requests(db, now - timedelta(hours=1), ip=ip) >= OTP_MAX_PER_IP_HOUR:
        raise _api_error(
            429, "otp_ip_limited",
            "Trop de demandes depuis cette connexion. Réessayez plus tard.",
            retry_after=3600,
        )
    # 5. Tetto giornaliero totale: il "fusibile" che limita quanto puoi spendere in SMS al giorno
    if _count_otp_requests(db, now - timedelta(days=1)) >= OTP_DAILY_CAP:
        raise _api_error(
            503, "otp_daily_cap",
            "Le service de confirmation par SMS est momentanément saturé. Réessayez plus tard ou contactez le salon.",
            retry_after=3600,
        )


# --- Limiti sulle prenotazioni per numero di telefono ---

def _enforce_booking_limits(db: Session, payload: AppointmentCreate) -> None:
    """
    Un numero di telefono (per negozio):
      - non può avere più di MAX_BOOKINGS_PER_PHONE_PER_DAY prenotazioni nello stesso giorno;
      - non può avere più di MAX_ACTIVE_BOOKINGS_PER_PHONE prenotazioni future attive;
      - finché ha prenotazioni attive, può usare un solo nome+cognome (se REQUIRE_SAME_NAME_PER_PHONE).
    Si controlla sia prima dell'SMS (non si paga un SMS inutile) sia alla conferma.
    """
    now = datetime.now(ALGERIA_TZ)
    existing = list(
        db.scalars(
            select(Appointment).where(
                Appointment.shop_id == payload.shop_id,
                Appointment.customer_phone == payload.customer_phone,
                Appointment.end_datetime > now,
            )
        )
    )

    new_day = _to_algeria(payload.start_datetime).date()
    same_day = sum(1 for a in existing if _to_algeria(a.start_datetime).date() == new_day)
    if same_day >= MAX_BOOKINGS_PER_PHONE_PER_DAY:
        raise _api_error(
            400, "daily_booking_limit",
            "Une seule réservation par jour est autorisée avec ce numéro de téléphone.",
        )
    if len(existing) >= MAX_ACTIVE_BOOKINGS_PER_PHONE:
        raise _api_error(
            400, "too_many_active_bookings",
            f"Vous avez déjà {len(existing)} réservations à venir dans ce salon. Attendez qu'une soit passée pour en faire une nouvelle.",
        )
    if REQUIRE_SAME_NAME_PER_PHONE and existing:
        new_name = (_norm_name(payload.customer_name), _norm_name(payload.customer_surname))
        if any((_norm_name(a.customer_name), _norm_name(a.customer_surname)) != new_name for a in existing):
            # Non si rivela il nome dell'altra prenotazione (privacy)
            raise _api_error(
                400, "phone_name_mismatch",
                "Ce numéro de téléphone est déjà utilisé pour une réservation à venir sous un autre nom. "
                "Utilisez le même nom et prénom, ou contactez le salon.",
            )


# ==========================================
# SCHEMI PER GESTIONE OTP E PRENOTAZIONI (Prevenzione Spam)
# ==========================================
class OTPRequest(BaseModel):
    phone_number: str
    booking_payload: AppointmentCreate # Riceviamo l'intera prenotazione e la mettiamo "in pausa"


class AppointmentCreatedResponse(AppointmentResponse):
    """Risposta alla creazione: come AppointmentResponse + il token segreto (si riceve UNA SOLA VOLTA)."""
    manage_token: str


class MyBookingItem(BaseModel):
    id: int = Field(..., ge=1, le=2_147_483_647)
    token: str = Field(..., min_length=20, max_length=200)


class MyBookingsRequest(BaseModel):
    items: list[MyBookingItem] = Field(default_factory=list, max_length=50)


# ==========================================
# ROTTE DI PRENOTAZIONE E OTP
# ==========================================

@router.post("/request-otp", status_code=status.HTTP_200_OK)
def request_otp(payload: OTPRequest, request: Request, db: Session = Depends(get_db)):
    """
    Riceve i dati della prenotazione ma NON la salva.
    Genera un codice OTP a 6 cifre, lo associa al numero di telefono e salva tutto temporaneamente.
    Prima di spendere un SMS controlla: numero valido e coerente, numero non bloccato, orario prenotabile,
    limiti di prenotazione del numero, limiti di invio.
    """
    now = _utcnow()
    ip = _client_ip(request)

    # 0. Telefono: stesso formato per tutti e UGUALE a quello scritto nella prenotazione
    #    (altrimenti uno verificherebbe il suo numero e prenoterebbe a nome di un altro)
    phone = _normalize_phone(payload.phone_number)
    booking = payload.booking_payload
    if _normalize_phone(booking.customer_phone) != phone:
        raise _api_error(400, "phone_mismatch", "Le numéro de téléphone ne correspond pas à celui de la réservation.")
    booking.customer_phone = phone

    # 1. Numero bloccato per troppi codici sbagliati?
    _raise_if_phone_locked(db, phone, now)

    # 2. Se l'orario non è prenotabile per questo servizio (fuori turno, durata troppo lunga, già occupato,
    #    nel passato) non viene generato nessun OTP.
    _validate_booking_slot(db, booking)

    # 3. Limiti di prenotazione per questo numero (controllati PRIMA di spendere un SMS)
    _enforce_booking_limits(db, booking)

    # 4. Limiti sugli invii di SMS
    _enforce_otp_rate_limits(db, phone, ip, now)

    # 5. Pulizia: sessioni scadute, log vecchi, e l'eventuale codice precedente di questo numero
    db.execute(delete(OtpSession).where(OtpSession.created_at < now - OTP_TTL))
    db.execute(delete(OtpRequestLog).where(OtpRequestLog.created_at < now - timedelta(days=2)))
    db.execute(delete(OtpSession).where(OtpSession.phone_number == phone))

    # 6. Generazione codice e salvataggio della "Prenotazione in Sospeso"
    codice_segreto = _generate_otp()
    db.add(
        OtpSession(
            phone_number=phone,
            otp_code=codice_segreto,
            attempts=0,
            created_at=now,
            # Convertiamo il pydantic model in dizionario compatibile con JSON
            booking_payload=booking.model_dump(mode='json'),
        )
    )
    db.add(OtpRequestLog(phone_number=phone, ip_address=ip, created_at=now))
    db.commit()

    # Negozio demo (vedi OTP_AUTO_SHOP_IDS): nessun SMS, il codice viene restituito e il frontend lo conferma da solo.
    # Si decide in base a booking.shop_id, già verificato da _validate_booking_slot (negozio esistente, servizio e
    # barbiere appartenenti a quel negozio): il client non può attivare la funzione per un altro negozio.
    
    if booking.shop_id in OTP_AUTO_SHOP_IDS:
        return {"message": "Codice generato automaticamente (negozio demo).", "auto_code": codice_segreto}

    _send_otp_sms(phone, codice_segreto)

    return {"message": "Codice inviato via SMS."}


@router.post(
    "/bookings/",
    response_model=AppointmentCreatedResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_booking_with_otp(phone_number: str = Body(...), otp_code: str = Body(...), db: Session = Depends(get_db)):
    """
    Verifica l'OTP. Se è corretto, preleva la prenotazione messa "in pausa" e la esegue
    usando la tua logica originale di smistamento intelligente.
    Il codice scade dopo 10 minuti; dopo 5 errori il numero viene bloccato (10 min, poi 30, poi 1 h, ...).
    """
    now = _utcnow()
    phone = _normalize_phone(phone_number)

    # 1. Numero bloccato?
    _raise_if_phone_locked(db, phone, now)

    # 2. Sessione OTP del numero. with_for_update = blocco di riga: più tentativi in parallelo
    #    non possono aggirare il contatore degli errori.
    sessione = db.scalar(
        select(OtpSession)
        .where(OtpSession.phone_number == phone)
        .order_by(OtpSession.created_at.desc())
        .with_for_update()
    )
    if sessione is None:
        raise _api_error(400, "otp_invalid", "Code invalide ou expiré. Demandez un nouveau code.")

    # 3. Scadenza (10 minuti)
    if now - _as_utc(sessione.created_at) > OTP_TTL:
        db.delete(sessione)
        db.commit()
        raise _api_error(400, "otp_expired", "Ce code a expiré. Demandez un nouveau code.")

    # 4. Confronto del codice (a tempo costante) e conteggio degli errori
    if not secrets.compare_digest(sessione.otp_code.encode(), (otp_code or "").strip().encode()):
        sessione.attempts = (sessione.attempts or 0) + 1
        if sessione.attempts >= OTP_MAX_ATTEMPTS:
            db.delete(sessione)
            seconds = _register_strike(db, phone, now)
            db.commit()
            raise _api_error(
                429, "otp_locked",
                f"Trop de codes erronés. Réessayez dans {_wait_label(seconds)}.",
                retry_after=seconds,
            )
        remaining = OTP_MAX_ATTEMPTS - sessione.attempts
        db.commit()
        raise _api_error(
            400, "otp_invalid",
            f"Code incorrect. Il vous reste {remaining} tentative" + ("s" if remaining > 1 else "") + ".",
        )

    # 5. Recupero del payload originale (ricostruiamo l'oggetto AppointmentCreate)
    # Riconvertiamo le stringhe ISO 8601 del JSON in oggetti datetime
    payload_dict = dict(sessione.booking_payload)
    payload_dict['start_datetime'] = datetime.fromisoformat(payload_dict['start_datetime'])
    payload_dict['end_datetime'] = datetime.fromisoformat(payload_dict['end_datetime'])
    payload = AppointmentCreate(**payload_dict)

    # 6. Pulizia (il codice OTP è monouso)
    db.delete(sessione)
    db.commit()

    # Difesa in profondità: il numero verificato deve essere quello della prenotazione
    if _normalize_phone(payload.customer_phone) != phone:
        raise _api_error(400, "phone_mismatch", "Le numéro de téléphone ne correspond pas à celui de la réservation.")
    payload.customer_phone = phone

    # --- INIZIO DELLA TUA LOGICA ORIGINALE DI PRENOTAZIONE ---
    # Stessi controlli di /request-otp: li rifacciamo perché, mentre l'utente inseriva il codice,
    # qualcun altro potrebbe aver preso lo slot.
    free_barbers = _validate_booking_slot(db, payload)
    _enforce_booking_limits(db, payload)

    # --- INIZIO LOGICA SMISTAMENTO INTELLIGENTE ---
    if payload.barber_id is None:
        assigned_barber = random.choice(free_barbers)
        payload.barber_id = assigned_barber.id

    # Token segreto della prenotazione: al cliente va in chiaro UNA volta, nel DB solo l'hash
    manage_token = secrets.token_urlsafe(32)
    appointment = Appointment(**payload.model_dump(), manage_token_hash=_hash_token(manage_token))
    db.add(appointment)
    _reset_phone_lock(db, phone)  # prenotazione riuscita: si azzerano i blocchi di questo numero
    db.commit()
    db.refresh(appointment)
    return AppointmentCreatedResponse(
        **AppointmentResponse.model_validate(appointment).model_dump(),
        manage_token=manage_token,
    )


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
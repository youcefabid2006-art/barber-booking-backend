"""
routers/public/otp.py — ROTTE DI PRENOTAZIONE E OTP (la "transazione"): /request-otp e /bookings/.

Contenuto estratto da bookings.py senza modifiche al codice (stesse rotte, stesso corpo, stessi nomi).
"""
from datetime import datetime, timedelta
import secrets
import random # Ora serve solo per smistare il barbiere. I codici OTP usano "secrets".

# AGGIUNTO per gestire gli schemi OTP al volo senza toccare schemas.py
from pydantic import BaseModel

from fastapi import APIRouter, Body, Depends, Request, status
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from database import get_db
# AGGIUNTO: OtpSession per la tabella dei codici SMS, OtpRequestLog per limiti e blocchi
from models import Appointment, OtpSession, OtpRequestLog
from schemas import (
    AppointmentCreate,
    AppointmentResponse,
)
from utils.limits import (
    OTP_AUTO_SHOP_IDS,
    OTP_MAX_ATTEMPTS,
    OTP_TTL,
    _api_error,
    _as_utc,
    _client_ip,
    _enforce_booking_limits,
    _enforce_otp_rate_limits,
    _generate_otp,
    _hash_token,
    _normalize_phone,
    _raise_if_phone_locked,
    _register_strike,
    _reset_phone_lock,
    _send_otp_sms,
    _utcnow,
    _wait_label,
)
from utils.operations import _validate_booking_slot

router = APIRouter()


# ==========================================
# SCHEMI PER GESTIONE OTP E PRENOTAZIONI (Prevenzione Spam)
# ==========================================
class OTPRequest(BaseModel):
    phone_number: str
    booking_payload: AppointmentCreate # Riceviamo l'intera prenotazione e la mettiamo "in pausa"


class AppointmentCreatedResponse(AppointmentResponse):
    """Risposta alla creazione: come AppointmentResponse + il token segreto (si riceve UNA SOLA VOLTA)."""
    manage_token: str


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
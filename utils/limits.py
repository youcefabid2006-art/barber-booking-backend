"""
utils/limits.py — LIMITI DI SICUREZZA e funzioni di supporto: telefono, OTP, rate limit, blocchi,
limiti di prenotazione per numero, token.

Contenuto estratto da bookings.py senza modifiche al codice (stesse funzioni, stessi nomi).
Importa da utils/operations.py (solo ALGERIA_TZ e _to_algeria); operations.py non importa da qui.
"""
from datetime import datetime, timedelta, timezone
from typing import Optional
import hashlib
import math
import os
import re
import secrets

from fastapi import HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from models import Appointment, OtpRequestLog, OtpPhoneLock
from schemas import AppointmentCreate
from utils.operations import ALGERIA_TZ, _to_algeria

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
# (MAX_DAYS_AHEAD, la finestra massima di prenotazione, ora sta in utils/operations.py)

# Numeri locali che iniziano con 0 (es. 0555 12 34 56) vengono letti come algerini
DEFAULT_COUNTRY_CODE = "+213"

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
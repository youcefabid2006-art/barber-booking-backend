"""
routers/master.py — DASHBOARD MASTER (il proprietario della piattaforma).

ACCESSO: login con username FISSO (MASTER_USERNAME, qui sotto) e come password la MASTER_KEY.
Il login restituisce un token (JWT) che vale solo per le rotte master: non è un token admin di un negozio
e un token admin di un negozio non apre le rotte master. TUTTE le altre rotte di questo file richiedono quel token.

Rotte (il prefisso /api/v1 lo aggiunge main.py):
  POST   /master/login                        username + password (= MASTER_KEY) -> token  (l'unica rotta pubblica)
  GET    /master/shops                        elenco negozi in ordine di id (dati del negozio, senza servizi/barbieri/prodotti)
  POST   /master/shops                        crea un negozio (password iniziale opzionale)
  PUT    /master/shops/{shop_id}              modifica i dati del negozio (slug, tipo, orari, immagini...)
  DELETE /master/shops/{shop_id}              elimina il negozio con TUTTI i suoi dati
  PUT    /master/shops/{shop_id}/password     imposta / reimposta la password dell'admin del negozio
  POST   /master/shops/{shop_id}/admin-token  emette un token admin per entrare nel gestionale di quel negozio
  POST   /master/upload-image                 carica un'immagine su Supabase Storage e restituisce il link pubblico

Nota: "admin-token" non contiene "/admin/" di proposito: l'intercettatore di api.js scatta solo sulle rotte "/admin/".
"""
import logging
import os
import re
import secrets
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import urlparse

import jwt

from fastapi import APIRouter, Body, Depends, File, HTTPException, UploadFile, status
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from auth import ALGORITHM, SECRET_KEY, create_access_token, get_password_hash
from database import get_db
from models import Appointment, Barber, BarberShift, Product, Service, Shop
from schemas import ShopCreate

logger = logging.getLogger(__name__)

# USERNAME FISSO DEL MASTER: scegli tu il valore (la password è la MASTER_KEY di Render). Cambialo prima del deploy.
MASTER_USERNAME = "SognoDzMatrimonio"
MASTER_TOKEN_HOURS = 12  # dopo questo tempo bisogna rifare il login

# "router" è quello che main.py include: contiene SOLO il login (pubblico) + il router protetto qui sotto.
# "protected" ha la protezione a livello di router: ogni rotta definita su "protected" richiede il token master.
router = APIRouter(prefix="/master")
master_oauth2 = OAuth2PasswordBearer(tokenUrl="/api/v1/master/login")


def require_master_session(token: str = Depends(master_oauth2)):
    """Guardia delle rotte master: accetta SOLO il token emesso da /master/login (sub e role = "master")."""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM], options={"require": ["exp", "sub"]})
    except jwt.PyJWTError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Sessione master scaduta o non valida")
    if payload.get("sub") != "master" or payload.get("role") != "master":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Sessione master scaduta o non valida")


protected = APIRouter(dependencies=[Depends(require_master_session)])

SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SLUG_MAX_LEN = 50
MAX_UPLOAD_BYTES = 8 * 1024 * 1024  # immagini fino a 8 MB
MAX_PASSWORD_BYTES = 72  # limite di bcrypt


# ==========================================
# SCHEMI (solo per il master, così schemas.py resta com'è)
# ==========================================
class MasterShopOut(BaseModel):
    """Un negozio come lo vede il master: tutti i campi della scheda + se ha già una password."""
    id: int
    name: str
    slug: str
    description: Optional[str] = None
    address: Optional[str] = None
    phone: Optional[str] = None
    instagram_url: Optional[str] = None
    facebook_url: Optional[str] = None
    whatsapp_number: Optional[str] = None
    opening_hours: Optional[dict[str, Any]] = None
    images: list[str] = Field(default_factory=list)
    business_type: str = "barber"
    has_password: bool = False


class MasterShopCreate(ShopCreate):
    """Come ShopCreate (stessi campi di shop.py) + password iniziale opzionale."""
    password: Optional[str] = None


# ==========================================
# FUNZIONI DI SUPPORTO
# ==========================================
def _to_out(shop: Shop) -> MasterShopOut:
    return MasterShopOut(
        id=shop.id,
        name=shop.name,
        slug=shop.slug,
        description=shop.description,
        address=shop.address,
        phone=shop.phone,
        instagram_url=shop.instagram_url,
        facebook_url=shop.facebook_url,
        whatsapp_number=shop.whatsapp_number,
        opening_hours=shop.opening_hours,
        images=[i for i in (shop.images or []) if isinstance(i, str)],
        business_type=shop.business_type or "barber",
        has_password=bool(shop.hashed_password),
    )


def _clean_text(value: Optional[str]) -> Optional[str]:
    """Toglie gli spazi ai bordi; stringa vuota / solo spazi = None (nel database non finiscono stringhe vuote)."""
    return (value or "").strip() or None


def _clean_slug(value: str) -> str:
    """Lo slug finisce in un link (/shop/slug) e fa da username di login: solo minuscole, numeri e trattini."""
    slug = (value or "").strip().lower()
    if not slug or len(slug) > SLUG_MAX_LEN or not SLUG_RE.match(slug):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Slug non valido: usa solo lettere minuscole, numeri e trattini (es. mio-salone), massimo 50 caratteri",
        )
    return slug


def _clean_images(images: list[Any]) -> list[str]:
    """Toglie spazi e voci vuote; accetta solo link http(s) (stessa regola delle immagini dei prodotti in admin.py)."""
    clean: list[str] = []
    for item in images:
        url = item.strip() if isinstance(item, str) else ""
        if not url:
            continue
        if not url.lower().startswith(("http://", "https://")) or len(url) > 2000:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Ogni immagine deve essere un link che inizia con http:// o https://",
            )
        clean.append(url)
    return clean


def _shop_fields(payload: ShopCreate, slug: str) -> dict:
    """Campi del negozio già puliti, pronti per Shop(**campi) o per essere assegnati a un negozio esistente."""
    name = (payload.name or "").strip()
    if not name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Il nome del negozio è obbligatorio")

    fields = {
        "name": name,
        "slug": slug,
        "description": _clean_text(payload.description),
        "address": _clean_text(payload.address),
        "phone": _clean_text(payload.phone),
        "instagram_url": _clean_text(payload.instagram_url),
        "facebook_url": _clean_text(payload.facebook_url),
        "whatsapp_number": _clean_text(payload.whatsapp_number),
        "opening_hours": payload.opening_hours or {},
        "business_type": payload.business_type,
    }
    # Come in admin.py: se le immagini non vengono inviate (None) quelle esistenti restano
    if payload.images is not None:
        fields["images"] = _clean_images(payload.images)
    return fields


def _check_password(password: str) -> str:
    if len(password) < 8:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="La password deve avere almeno 8 caratteri")
    if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Password troppo lunga (massimo 72 byte)")
    return password


def _detect_image(data: bytes) -> Optional[tuple[str, str]]:
    """(content-type, estensione) letti dai primi byte: non ci fidiamo del tipo dichiarato dal browser. SVG escluso di proposito."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif", "gif"
    return None


def _upload_to_supabase(data: bytes, content_type: str, ext: str) -> str:
    """
    Carica il file nel bucket pubblico di Supabase Storage e restituisce il link pubblico.
    Variabili d'ambiente (Render): SUPABASE_URL, SUPABASE_SERVICE_KEY, opzionale SUPABASE_BUCKET (default "shop-images").
    La chiave service resta SOLO sul server: il frontend non la vede mai.
    """
    # Dell'indirizzo teniamo solo "https://xxxx.supabase.co": se nella variabile c'è anche un pezzo di percorso
    # (es. /rest/v1 copiato dalla pagina Data API) la richiesta finirebbe nel posto sbagliato (errore PGRST125).
    parsed_url = urlparse((os.getenv("SUPABASE_URL") or "").strip())
    base_url = f"{parsed_url.scheme}://{parsed_url.netloc}" if parsed_url.scheme and parsed_url.netloc else ""
    key = os.getenv("SUPABASE_SERVICE_KEY")
    bucket = os.getenv("SUPABASE_BUCKET") or "shop-images"
    if not base_url or not key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Upload non configurato: mancano SUPABASE_URL (nel formato https://xxxx.supabase.co) e SUPABASE_SERVICE_KEY sul server",
        )

    path = f"shops/{uuid.uuid4().hex}.{ext}"  # nome casuale: nessun file ne sovrascrive un altro
    headers = {
        "apikey": key,
        "Content-Type": content_type,
        "Cache-Control": "max-age=31536000",
    }
    if key.startswith("eyJ"):
        # Chiave "legacy" (è un JWT): va mandata anche in Authorization. Le chiavi nuove (sb_secret_...) no.
        headers["Authorization"] = f"Bearer {key}"

    request = urllib.request.Request(
        f"{base_url}/storage/v1/object/{bucket}/{path}",
        data=data,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20):
            pass
    except urllib.error.HTTPError as exc:
        logger.error("Upload Supabase fallito: %s %s", exc.code, exc.read()[:300].decode("utf-8", "replace"))
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Il servizio immagini ha rifiutato il file (controlla bucket e chiave sul server)",
        )
    except OSError:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Servizio immagini non raggiungibile")

    return f"{base_url}/storage/v1/object/public/{bucket}/{path}"


# ==========================================
# 0. LOGIN (l'unica rotta pubblica del master)
# ==========================================
@router.post("/login")
def master_login(form_data: OAuth2PasswordRequestForm = Depends()):
    """
    Come il login admin (stesso formato: username + password), ma l'username è quello fisso del codice
    e la password è la MASTER_KEY. Se la MASTER_KEY non è impostata sul server il login resta chiuso.
    """
    expected_key = os.getenv("MASTER_KEY") or ""
    # Entrambi i controlli vengono sempre eseguiti: la risposta non dice quale dei due è sbagliato
    user_ok = secrets.compare_digest(form_data.username.encode("utf-8"), MASTER_USERNAME.encode("utf-8"))
    key_ok = bool(expected_key) and secrets.compare_digest(form_data.password.encode("utf-8"), expected_key.encode("utf-8"))
    if not (user_ok and key_ok):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Username o password errati")

    expire = datetime.now(timezone.utc) + timedelta(hours=MASTER_TOKEN_HOURS)
    token = jwt.encode({"sub": "master", "role": "master", "exp": expire}, SECRET_KEY, algorithm=ALGORITHM)
    return {"access_token": token, "token_type": "bearer"}


# ==========================================
# 1. NEGOZI
# ==========================================
@protected.get("/shops", response_model=list[MasterShopOut])
def list_shops(db: Session = Depends(get_db)):
    """Tutti i negozi in ordine di id. Ricerca per id / slug / nome: la fa il frontend sull'elenco."""
    shops = db.scalars(select(Shop).order_by(Shop.id.asc()))
    return [_to_out(shop) for shop in shops]


@protected.post("/shops", response_model=MasterShopOut, status_code=status.HTTP_201_CREATED)
def create_shop(payload: MasterShopCreate, db: Session = Depends(get_db)):
    slug = _clean_slug(payload.slug)
    if db.scalar(select(Shop).where(Shop.slug == slug)) is not None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Questo slug è già in uso")

    fields = _shop_fields(payload, slug)
    fields.setdefault("images", [])
    shop = Shop(**fields)

    # Password iniziale (opzionale): salviamo l'hash, MAI la password in chiaro
    if payload.password:
        shop.hashed_password = get_password_hash(_check_password(payload.password))

    db.add(shop)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Impossibile creare il negozio: slug già in uso o dati non validi")
    db.refresh(shop)
    return _to_out(shop)


@protected.put("/shops/{shop_id}", response_model=MasterShopOut)
def update_shop(shop_id: int, payload: ShopCreate, db: Session = Depends(get_db)):
    shop = db.get(Shop, shop_id)
    if shop is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Negozio non trovato")

    # Lo slug si controlla solo se cambia: un negozio esistente con uno slug "vecchio stile" non viene toccato
    raw_slug = (payload.slug or "").strip()
    if raw_slug == shop.slug:
        slug = shop.slug
    else:
        slug = _clean_slug(raw_slug)
        if db.scalar(select(Shop).where(Shop.slug == slug, Shop.id != shop_id)) is not None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Questo slug è già in uso")

    for field, value in _shop_fields(payload, slug).items():
        setattr(shop, field, value)

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Impossibile salvare: slug già in uso o dati non validi")
    db.refresh(shop)
    return _to_out(shop)


@protected.delete("/shops/{shop_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_shop(shop_id: int, db: Session = Depends(get_db)):
    """
    Elimina il negozio e tutto ciò che gli appartiene. IRREVERSIBILE.
    L'ordine conta: le prenotazioni puntano a barbieri e servizi, i turni puntano ai barbieri.
    Se esiste un'altra tabella collegata al negozio che qui non è elencata, il database rifiuta
    l'eliminazione (409) e non viene cancellato niente.
    """
    shop = db.get(Shop, shop_id)
    if shop is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Negozio non trovato")

    try:
        db.execute(delete(Appointment).where(Appointment.shop_id == shop_id).execution_options(synchronize_session=False))
        db.execute(
            delete(BarberShift)
            .where(BarberShift.barber_id.in_(select(Barber.id).where(Barber.shop_id == shop_id)))
            .execution_options(synchronize_session=False)
        )
        db.execute(delete(Barber).where(Barber.shop_id == shop_id).execution_options(synchronize_session=False))
        db.execute(delete(Service).where(Service.shop_id == shop_id).execution_options(synchronize_session=False))
        db.execute(delete(Product).where(Product.shop_id == shop_id).execution_options(synchronize_session=False))
        db.delete(shop)
        db.commit()
    except IntegrityError:
        db.rollback()
        logger.exception("Eliminazione del negozio %s non riuscita", shop_id)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Il negozio ha dati collegati in una tabella che questa rotta non gestisce: non è stato eliminato niente (dettagli nei log del server).",
        )
    return


# ==========================================
# 2. PASSWORD E ACCESSO ALL'ADMIN DEL NEGOZIO
# ==========================================
@protected.put("/shops/{shop_id}/password")
def set_shop_password(shop_id: int, password: str = Body(..., embed=True), db: Session = Depends(get_db)):
    """
    Imposta o SOSTITUISCE la password dell'admin del negozio (a differenza di setup-password in admin.py,
    che funziona solo la prima volta).
    """
    shop = db.get(Shop, shop_id)
    if shop is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Negozio non trovato")

    shop.hashed_password = get_password_hash(_check_password(password))
    db.commit()
    return {"message": "Password aggiornata"}


@protected.post("/shops/{shop_id}/admin-token")
def get_shop_admin_token(shop_id: int, db: Session = Depends(get_db)):
    """
    Token admin del negozio, identico a quello che si ottiene con il login (sub = id del negozio, stessa scadenza).
    Il frontend lo salva come fa il login e apre /admin: si entra nel gestionale senza password.
    """
    shop = db.get(Shop, shop_id)
    if shop is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Negozio non trovato")

    return {"access_token": create_access_token(data={"sub": str(shop.id)}), "slug": shop.slug}


# ==========================================
# 3. UPLOAD IMMAGINI
# ==========================================
@protected.post("/upload-image")
def upload_image(file: UploadFile = File(...)):
    """Riceve un'immagine (JPG, PNG, WEBP o GIF), la salva su Supabase Storage e restituisce {"url": ...}."""
    data = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"Immagine troppo grande (massimo {MAX_UPLOAD_BYTES // (1024 * 1024)} MB)",
        )

    kind = _detect_image(data)
    if kind is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Formato non valido: sono accettati solo JPG, PNG, WEBP e GIF")

    content_type, ext = kind
    return {"url": _upload_to_supabase(data, content_type, ext)}


# Va SEMPRE in fondo al file: include in "router" tutte le rotte protette definite sopra
# (una rotta aggiunta dopo questa riga non verrebbe registrata).
router.include_router(protected)
from fastapi import APIRouter, Depends, HTTPException, status, Body
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
import jwt

from database import get_db
from models import Appointment, Barber, BarberShift, Product, Shop, Service
from schemas import (
    AppointmentResponse,
    BarberShiftCreate,
    BarberResponse,
    BarberCreate,
    ProductCreate,
    ProductResponse,
    ShopCreate,
    ShopResponse,
    ServiceCreate,
    ServiceResponse
)

# Importiamo le funzioni di sicurezza che abbiamo appena creato in auth.py
from auth import verify_password, get_password_hash, create_access_token, SECRET_KEY, ALGORITHM, require_master_key

# Creiamo un router dedicato all'admin
router = APIRouter()

# Schema di sicurezza: indica a FastAPI/Swagger qual è la rotta di login
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/admin/login")

# FUNZIONE GUARDIA: Ora attiva. Proteggerà tutte le rotte in cui viene inserita.
def get_current_shop(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    """
    Decodifica il token, estrae l'ID del negozio (claim 'sub') e restituisce l'oggetto Shop.
    Il token è legato all'ID (che non cambia mai) e non allo slug (che il negozio può modificare):
    così un vecchio token non può mai "passare" a un altro negozio che riusa uno slug.
    'exp' e 'sub' sono obbligatori: un token senza scadenza viene rifiutato.
    """
    try:
        payload = jwt.decode(
            token,
            SECRET_KEY,
            algorithms=[ALGORITHM],
            options={"require": ["exp", "sub"]},
        )
        shop_id = int(payload["sub"])
    except (jwt.PyJWTError, ValueError, TypeError, KeyError):
        raise HTTPException(status_code=401, detail="Token scaduto o non valido")
   
    shop = db.get(Shop, shop_id)
    if shop is None:
        raise HTTPException(status_code=401, detail="Negozio non trovato")
   
    return shop

# ==========================================
# ROTTE DI SICUREZZA (LOGIN & SETUP)
# Il login rimane pubblico; stato e creazione della prima password richiedono la chiave master
# ==========================================

# PROTETTA: serve la chiave master (X-Master-Key). Il frontend non la usa più (il modulo "prima password"
# è stato tolto dalla pagina di login) e così non si può scoprire da fuori quali negozi non hanno password.
@router.get("/admin/shops/{shop_id}/password-status", dependencies=[Depends(require_master_key)])
def check_password_status(shop_id: int, db: Session = Depends(get_db)):
    """
    Verifica se il negozio ha già una password impostata (True/False).
    Serve al frontend per nascondere il setup iniziale se la password esiste già.
    """
    shop = db.get(Shop, shop_id)
    if not shop:
        raise HTTPException(status_code=404, detail="Negozio non trovato")
    return {"has_password": bool(shop.hashed_password)}

# PROTETTA: serve la chiave master (X-Master-Key). Prima era pubblica: chiunque poteva impostare
# la prima password di un negozio appena creato e prenderne il controllo.
@router.post("/admin/shops/{shop_id}/setup-password", dependencies=[Depends(require_master_key)])
def setup_initial_password(shop_id: int, password: str = Body(..., embed=True), db: Session = Depends(get_db)):
    """
    Rotta nascosta per impostare la PRIMA password del negozio.
    Funziona solo se la password nel database è ancora vuota.
    """
    shop = db.get(Shop, shop_id)
    if not shop:
        raise HTTPException(status_code=404, detail="Negozio non trovato")
    if shop.hashed_password:
        raise HTTPException(status_code=400, detail="Il negozio ha già una password impostata.")
   
    # Salviamo l'hash, MAI la password in chiaro
    shop.hashed_password = get_password_hash(password)
    db.commit()
    return {"message": "Password impostata con successo!"}

@router.post("/admin/login")
def login_for_access_token(form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    """
    Riceve 'username' (lo slug del negozio) e 'password'.
    Se validi, restituisce un Token JWT per autorizzare le chiamate successive.
    """
    shop = db.scalar(select(Shop).where(Shop.slug == form_data.username))
    if not shop or not shop.hashed_password:
        raise HTTPException(status_code=401, detail="Username (slug) o password errati")
   
    if not verify_password(form_data.password, shop.hashed_password):
        raise HTTPException(status_code=401, detail="Username (slug) o password errati")
   
    # Genera il token inserendo l'ID del negozio come parametro 'sub' (subject).
    # Deve essere una stringa (lo richiedono le versioni recenti di PyJWT).
    access_token = create_access_token(data={"sub": str(shop.id)})
    return {"access_token": access_token, "token_type": "bearer"}

# ==========================================
# 1. PRENOTAZIONI (PROTETTE)
# ==========================================

@router.get("/admin/shops/{shop_id}/bookings", response_model=list[AppointmentResponse])
def get_all_bookings(shop_id: int, db: Session = Depends(get_db), current_shop: Shop = Depends(get_current_shop)):
    """
    Recupera tutte le prenotazioni di un negozio per la dashboard admin.
    PROTETTA: Solo il proprietario del negozio può vederle.
    """
    if current_shop.id != shop_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Accesso negato ai dati di un altro negozio")

    bookings = list(
        db.scalars(
            select(Appointment)
            .where(Appointment.shop_id == shop_id)
            .order_by(Appointment.start_datetime.asc())
        )
    )
    return bookings

@router.delete("/admin/bookings/{appointment_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_admin_booking(appointment_id: int, db: Session = Depends(get_db), current_shop: Shop = Depends(get_current_shop)):
    """
    Elimina una prenotazione.
    PROTETTA: L'admin può cancellare solo prenotazioni appartenenti al suo negozio.
    """
    appointment = db.get(Appointment, appointment_id)
    if appointment is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Prenotazione non trovata")
   
    # Controllo Tenant Isolation
    if appointment.shop_id != current_shop.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Non puoi eliminare una prenotazione di un altro negozio")

    db.delete(appointment)
    db.commit()
    return

# ==========================================
# 2. GESTIONE SHOP E VETRINA (PROTETTE)
# ==========================================

@router.put("/admin/shops/{shop_id}", response_model=ShopResponse)
def update_shop_details(shop_id: int, payload: ShopCreate, db: Session = Depends(get_db), current_shop: Shop = Depends(get_current_shop)):
    """
    Aggiorna i dettagli pubblici del negozio.
    PROTETTA: Solo il proprietario può modificare le proprie info.
    """
    if current_shop.id != shop_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Non puoi modificare i dati di un altro negozio")

    shop = db.get(Shop, shop_id)
    if not shop:
        raise HTTPException(status_code=404, detail="Negozio non trovato")
   
    if payload.slug != shop.slug:
        existing = db.scalar(select(Shop).where(Shop.slug == payload.slug))
        if existing:
            raise HTTPException(status_code=400, detail="Questo slug è già in uso")

    shop.name = payload.name
    shop.slug = payload.slug
    shop.description = payload.description
    shop.address = payload.address
    shop.phone = payload.phone
    shop.instagram_url = payload.instagram_url
    shop.facebook_url = payload.facebook_url
    shop.whatsapp_number = payload.whatsapp_number
    shop.opening_hours = payload.opening_hours
    if payload.images is not None:
        shop.images = payload.images

    db.commit()
    db.refresh(shop)
    return shop

# PROTETTA: serve il token dell'admin del negozio E la chiave master (X-Master-Key).
# Pensata per l'uso dallo Swagger: sostituisce le immagini della vetrina
# (la PRIMA della lista è la copertina mostrata in cima alla pagina del negozio).
@router.put(
    "/admin/shops/{shop_id}/images",
    response_model=ShopResponse,
    dependencies=[Depends(require_master_key)],
)
def update_shop_images(
    shop_id: int,
    images: list[str] = Body(..., embed=True),
    db: Session = Depends(get_db),
    current_shop: Shop = Depends(get_current_shop)
):
    """
    Sostituisce l'elenco delle immagini della vetrina (la prima è la copertina).
    PROTETTA: token admin del negozio + chiave master.
    Lista vuota = nessuna immagine (la pagina mostra l'immagine di default).
    """
    if current_shop.id != shop_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Non puoi modificare le immagini di un altro negozio")

    shop = db.get(Shop, shop_id)
    if not shop:
        raise HTTPException(status_code=404, detail="Negozio non trovato")

    # Togliamo gli spazi ai bordi e scartiamo le voci vuote: nel database non finisce mai un'immagine "vuota"
    shop.images = [url.strip() for url in images if url and url.strip()]

    db.commit()
    db.refresh(shop)
    return shop

# ==========================================
# 3. GESTIONE SERVIZI (PROTETTE)
# ==========================================

def _clean_category(value: str | None) -> str | None:
    """
    Normalizza la categoria di un servizio: toglie gli spazi ai bordi e
    trasforma stringa vuota / solo spazi in None (= nessuna categoria).
    """
    return (value or "").strip() or None

@router.post("/admin/shops/{shop_id}/services", response_model=ServiceResponse, status_code=status.HTTP_201_CREATED)
def add_service(shop_id: int, payload: ServiceCreate, db: Session = Depends(get_db), current_shop: Shop = Depends(get_current_shop)):
    """
    Aggiunge un nuovo servizio al negozio.
    PROTETTA: Verifica token e corrispondenza ID.
    """
    if current_shop.id != shop_id or payload.shop_id != shop_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Non autorizzato ad aggiungere servizi per questo negozio")

    shop = db.get(Shop, shop_id)
    if not shop:
        raise HTTPException(status_code=404, detail="Negozio non trovato")

    # La categoria passa da _clean_category: così nel database non finisce mai una categoria "vuota"
    service_data = payload.model_dump()
    service_data["category"] = _clean_category(service_data.get("category"))
    new_service = Service(**service_data)
    db.add(new_service)
    db.commit()
    db.refresh(new_service)
    return new_service

@router.put("/admin/services/{service_id}", response_model=ServiceResponse)
def update_service(
    service_id: int,
    name: str = Body(..., min_length=1),
    description: str | None = Body(None),
    duration_minutes: int = Body(..., gt=0),
    price: float = Body(..., ge=0),
    category: str | None = Body(None),
    db: Session = Depends(get_db),
    current_shop: Shop = Depends(get_current_shop)
):
    """
    Modifica nome, descrizione, durata, prezzo e categoria di un servizio.
    PROTETTA: Verifica che il servizio appartenga al negozio loggato.
    """
    service = db.get(Service, service_id)
    if not service:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Servizio non trovato")

    # Controllo Tenant Isolation
    if service.shop_id != current_shop.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Non puoi modificare un servizio di un altro negozio")

    service.name = name
    service.description = description
    service.duration_minutes = duration_minutes
    service.price = price
    service.category = _clean_category(category)

    db.commit()
    db.refresh(service)
    return service

@router.delete("/admin/services/{service_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_service(service_id: int, db: Session = Depends(get_db), current_shop: Shop = Depends(get_current_shop)):
    """
    Elimina un servizio dal listino.
    PROTETTA: Verifica che il servizio appartenga al negozio loggato.
    """
    service = db.get(Service, service_id)
    if not service:
        raise HTTPException(status_code=404, detail="Servizio non trovato")
   
    # Controllo Tenant Isolation
    if service.shop_id != current_shop.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Non puoi eliminare un servizio di un altro negozio")
   
    try:
        db.delete(service)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Il servizio ha prenotazioni collegate e non può essere eliminato.",
        )
        
    return

# ==========================================
# 4. GESTIONE BARBIERI E TURNI (PROTETTE)
# ==========================================

@router.get("/admin/shops/{shop_id}/barbers", response_model=list[BarberResponse])
def get_admin_barbers(shop_id: int, db: Session = Depends(get_db), current_shop: Shop = Depends(get_current_shop)):
    """
    Recupera tutti i barbieri di un negozio.
    PROTETTA.
    """
    if current_shop.id != shop_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Accesso negato")

    barbers = list(
        db.scalars(
            select(Barber).where(Barber.shop_id == shop_id)
        )
    )
    return barbers

@router.post("/admin/shops/{shop_id}/barbers", response_model=BarberResponse, status_code=status.HTTP_201_CREATED)
def add_barber(shop_id: int, payload: BarberCreate, db: Session = Depends(get_db), current_shop: Shop = Depends(get_current_shop)):
    """
    Aggiunge un nuovo collaboratore al team.
    PROTETTA.
    """
    if current_shop.id != shop_id or payload.shop_id != shop_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Accesso negato")
        
    shop = db.get(Shop, shop_id)
    if not shop:
        raise HTTPException(status_code=404, detail="Negozio non trovato")

    new_barber = Barber(**payload.model_dump())
    db.add(new_barber)
    db.commit()
    db.refresh(new_barber)
    return new_barber

@router.put("/admin/barbers/{barber_id}", response_model=BarberResponse)
def update_barber(
    barber_id: int,
    name: str = Body(..., embed=True),
    db: Session = Depends(get_db),
    current_shop: Shop = Depends(get_current_shop)
):
    """
    Modifica il nome di un barbiere.
    PROTETTA: Verifica che il barbiere appartenga al negozio loggato.
    """
    barber = db.get(Barber, barber_id)
    if not barber:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Barbiere non trovato")

    if barber.shop_id != current_shop.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Non puoi modificare un barbiere di un altro negozio")

    barber.name = name
    db.commit()
    db.refresh(barber)
    return barber

@router.delete("/admin/barbers/{barber_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_barber(
    barber_id: int,
    db: Session = Depends(get_db),
    current_shop: Shop = Depends(get_current_shop)
):
    """
    Elimina un barbiere dal team.
    PROTETTA: Verifica che il barbiere appartenga al negozio loggato.
    """
    barber = db.get(Barber, barber_id)
    if not barber:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Barbiere non trovato")

    if barber.shop_id != current_shop.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Non puoi eliminare un barbiere di un altro negozio")

    turni = list(db.scalars(select(BarberShift).where(BarberShift.barber_id == barber_id)))
    for t in turni:
        db.delete(t)

    appuntamenti = list(db.scalars(select(Appointment).where(Appointment.barber_id == barber_id)))
    for a in appuntamenti:
        a.barber_id = None

    db.delete(barber)
    db.commit()
    return

@router.put("/admin/barbers/{barber_id}/shifts", status_code=status.HTTP_200_OK)
def update_barber_shifts(
    barber_id: int,
    shifts: list[BarberShiftCreate],
    db: Session = Depends(get_db),
    current_shop: Shop = Depends(get_current_shop)
):
    """
    Aggiorna i turni lavorativi di un barbiere.
    PROTETTA: Verifica che il barbiere faccia parte del team del negozio loggato.
    """
    barber = db.get(Barber, barber_id)
    if barber is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Barbiere non trovato")
   
    # Controllo Tenant Isolation
    if barber.shop_id != current_shop.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Non puoi modificare i turni di un barbiere di un altro negozio")
   
    for shift in shifts:
        if shift.barber_id != barber_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Mancata corrispondenza tra l'ID del barbiere nella rotta e nei turni",
            )

    vecchi_turni = list(
        db.scalars(
            select(BarberShift).where(BarberShift.barber_id == barber_id)
        )
    )
    for t in vecchi_turni:
        db.delete(t)
    db.commit()

    nuovi_turni_db = []
    for shift_data in shifts:
        nuovo_turno = BarberShift(
            barber_id=shift_data.barber_id,
            weekday=shift_data.weekday,
            start_time=shift_data.start_time,
            end_time=shift_data.end_time
        )
        db.add(nuovo_turno)
        nuovi_turni_db.append(nuovo_turno)
   
    db.commit()
   
    return {"message": f"Orari aggiornati con successo. Inseriti {len(nuovi_turni_db)} turni."}

# ==========================================
# 5. GESTIONE PRODOTTI DELLA BOUTIQUE (PROTETTE)
# NUOVO: il catalogo dei prodotti che il negozio mostra nella sezione "Boutique" della vetrina.
# Stesso schema delle rotte dei servizi: token admin + controllo che tutto appartenga al negozio loggato.
# ==========================================

def _clean_image_url(value: str | None) -> str | None:
    """
    Normalizza il link dell'immagine di un prodotto: toglie gli spazi ai bordi e
    trasforma stringa vuota / solo spazi in None (= nessuna immagine, il frontend mostra un segnaposto).
    Accetta solo indirizzi http(s): nel database non finisce mai altro (es. "javascript:...").
    """
    url = (value or "").strip()
    if not url:
        return None
    if not url.lower().startswith(("http://", "https://")):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="L'immagine deve essere un link che inizia con http:// o https://",
        )
    return url

@router.post("/admin/shops/{shop_id}/products", response_model=ProductResponse, status_code=status.HTTP_201_CREATED)
def add_product(shop_id: int, payload: ProductCreate, db: Session = Depends(get_db), current_shop: Shop = Depends(get_current_shop)):
    """
    Aggiunge un prodotto al catalogo della Boutique.
    PROTETTA: Verifica token e corrispondenza ID.
    """
    if current_shop.id != shop_id or payload.shop_id != shop_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Non autorizzato ad aggiungere prodotti per questo negozio")

    # Categoria, descrizione e immagine "vuote" diventano None: nel database non finiscono stringhe vuote
    product_data = payload.model_dump()
    product_data["category"] = _clean_category(product_data.get("category"))
    product_data["description"] = _clean_category(product_data.get("description"))
    product_data["image_url"] = _clean_image_url(product_data.get("image_url"))
    new_product = Product(**product_data)
    db.add(new_product)
    db.commit()
    db.refresh(new_product)
    return new_product

@router.put("/admin/products/{product_id}", response_model=ProductResponse)
def update_product(
    product_id: int,
    name: str = Body(..., min_length=1, max_length=200),
    description: str | None = Body(None, max_length=2000),
    price: float = Body(..., ge=0),
    category: str | None = Body(None, max_length=80),
    image_url: str | None = Body(None, max_length=2000),
    db: Session = Depends(get_db),
    current_shop: Shop = Depends(get_current_shop)
):
    """
    Modifica nome, descrizione, prezzo, categoria e immagine di un prodotto.
    PROTETTA: Verifica che il prodotto appartenga al negozio loggato.
    """
    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Prodotto non trovato")

    # Controllo Tenant Isolation
    if product.shop_id != current_shop.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Non puoi modificare un prodotto di un altro negozio")

    clean_name = name.strip()
    if not clean_name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Il nome del prodotto non può essere vuoto")

    product.name = clean_name
    product.description = _clean_category(description)
    product.price = price
    product.category = _clean_category(category)
    product.image_url = _clean_image_url(image_url)

    db.commit()
    db.refresh(product)
    return product

@router.delete("/admin/products/{product_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_product(product_id: int, db: Session = Depends(get_db), current_shop: Shop = Depends(get_current_shop)):
    """
    Elimina un prodotto dal catalogo.
    PROTETTA: Verifica che il prodotto appartenga al negozio loggato.
    (Nessun vincolo con altre tabelle: i prodotti non sono collegati alle prenotazioni.)
    """
    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Prodotto non trovato")

    # Controllo Tenant Isolation
    if product.shop_id != current_shop.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Non puoi eliminare un prodotto di un altro negozio")

    db.delete(product)
    db.commit()
    return
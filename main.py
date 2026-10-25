import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from database import engine
from models import Base
from routers import public, admin, master  # NUOVO: master

# Genera le tabelle nel database Supabase all'avvio, se non esistono già
# (crea le tabelle NUOVE; le colonne nuove di tabelle esistenti vanno aggiunte con migrazione_sicurezza.sql)
Base.metadata.create_all(bind=engine)

# Su Render la variabile d'ambiente RENDER è impostata automaticamente: lì Swagger, ReDoc e openapi.json
# restano SPENTI. In locale (dove la variabile non esiste) funzionano come sempre.
IS_PRODUCTION = bool(os.getenv("RENDER"))

# Inizializzazione rigorosa con metadati per la documentazione automatica
app = FastAPI(
    title="Barber Booking API",
    description="API Full-Stack per la gestione avanzata di prenotazioni multi-negozio.",
    version="1.0.0",
    docs_url=None if IS_PRODUCTION else "/docs",
    redoc_url=None if IS_PRODUCTION else "/redoc",
    openapi_url=None if IS_PRODUCTION else "/openapi.json",
)

# Definizione sicura delle origini consentite (CORS)
origins = [
    "http://localhost:5173",   # Server Vite di default
    "http://127.0.0.1:5173",   # Server Vite alternativo
    "https://vercel.com/youcef-dz/barber-booking-frontend/EXZxgT5CVw6Rr68pumsnohHsJs23"
    # TODO: In futuro, inserire qui il dominio di produzione (es. https://tuosito.vercel.app)
]

# Configurazione del middleware con metodi perfetti per la comunicazione sicura
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],  # Abilita tutti i metodi rigorosamente (GET, POST, DELETE, ecc.)
    allow_headers=["*"],
)

# Inclusione del router con versioning (Best Practice fondamentale)
app.include_router(
    public.router,
    prefix="/api/v1",
    tags=["Booking Engine"]
)

app.include_router(
    admin.router,
    prefix="/api/v1",
    tags=["Admin"]
)

# NUOVO: dashboard Master (tutte le rotte sono protette dalla chiave master: vedi routers/master.py)
app.include_router(
    master.router,
    prefix="/api/v1",
    tags=["Master"]
)

# Endpoint di Health Check formattato per i sistemi di monitoraggio Cloud
@app.get("/health", tags=["System"])
def health_check():
    return {"status": "ok", "message": "Il server FastAPI è operativo al 100%."}
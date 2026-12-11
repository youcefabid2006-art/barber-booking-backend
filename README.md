# Coupeo — Backend API

**API REST e logica server-side per Coupeo, piattaforma SaaS multi-tenant di prenotazione online per barbieri, parrucchieri e centri estetici.**

Questo repository contiene il backend dell'applicazione: gestione dei dati relazionali, calcolo della disponibilità in tempo reale (fuso `Africa/Algiers`), autenticazione multi-ruolo e controlli anti-abuso OTP. Per la panoramica funzionale completa e gli screenshot dell'interfaccia, consulta il [repository del frontend](https://github.com/youcefabid2006-art/barber-booking-frontend).

![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-REST_API-009688?logo=fastapi&logoColor=white)
![SQLAlchemy](https://img.shields.io/badge/SQLAlchemy-2-D71F00?logo=sqlalchemy&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-Supabase-4169E1?logo=postgresql&logoColor=white)
![Render](https://img.shields.io/badge/Deploy-Render-46E3B7?logo=render&logoColor=black)

**Demo live:** [link alla pagina demo] · **Frontend:** [barber-booking-frontend](https://github.com/youcefabid2006-art/barber-booking-frontend)

---

## Architettura

```mermaid
flowchart LR
    F["Frontend React<br/>Vercel"] -- "API REST (JSON)<br/>JWT / OTP" --> B["Backend FastAPI<br/>Render"]
    B --> D[("PostgreSQL<br/>Supabase")]
    B --> S["Supabase Storage<br/>immagini vetrina"]
```

| Componente | Tecnologie |
|---|---|
| Framework & API | Python 3.11+, FastAPI, Pydantic |
| ORM & Database | SQLAlchemy 2, PostgreSQL (Supabase) |
| Autenticazione & Sicurezza | PyJWT, passlib / bcrypt |
| Storage & Hosting | Supabase Storage, Render |

---

## Modello dati e Multi-tenancy

- **Isolamento multi-tenant:** tutte le attività condividono la stessa infrastruttura mantenendo i dati strettamente separati. Ogni rotta protetta verifica che la risorsa richiesta (servizio, collaboratore, prenotazione, prodotto) appartenga all'attività associata al token JWT, restituendo `403 Forbidden` in caso contrario.
- **Schema relazionale (10 tabelle):** attività, collaboratori, turni settimanali, servizi, prodotti, appuntamenti, utenti amministratori e tre tabelle dedicate a sessioni OTP, registro degli invii e blocchi anti-abuso.
- **Calcolo degli slot disponibili:** gli orari prenotabili vengono calcolati lato server incrociando i turni del personale, la durata del servizio, gli appuntamenti esistenti e il fuso orario `Africa/Algiers`. Prima del salvataggio di una prenotazione, il server riesegue sempre il controllo di disponibilità per evitare sovrapposizioni.
- **Accesso clienti senza account:** alla creazione di una prenotazione viene generato un token segreto restituito al client; nel database viene salvato esclusivamente il relativo hash, permettendo al cliente di consultare le proprie prenotazioni senza registrazione.

---

## Sicurezza e controlli anti-abuso

- **Password:** salvate esclusivamente come hash `bcrypt`.
- **Autenticazione JWT:** token separati per il pannello gestionale delle singole attività (`/admin`) e per l'area di amministrazione della piattaforma (`/master`).
- **Verifica telefonica OTP** (codice a 6 cifre, validità 10 minuti, massimo 5 tentativi) protetta da rate limiting:
  - 60 secondi di attesa tra due richieste per lo stesso numero;
  - massimo 3 codici ogni 10 minuti e 5 al giorno per numero;
  - massimo 20 richieste all'ora per indirizzo IP;
  - tetto giornaliero globale configurabile via variabile d'ambiente;
  - blocchi progressivi dopo troppi errori (da 10 minuti fino a 24 ore).
- **Regole sulle prenotazioni:** massimo una prenotazione al giorno per numero di telefono, al massimo tre prenotazioni future attive e coerenza del nominativo associato al numero.
- **Hardening di produzione:** credenziali e segreti gestiti solo tramite variabili d'ambiente e documentazione interattiva Swagger disattivata in produzione.

---

## Struttura del repository

```text
.
├── main.py                # inizializzazione FastAPI, configurazione CORS e registrazione router
├── models.py              # modelli ORM SQLAlchemy (10 tabelle)
├── schemas.py             # schemi di validazione e serializzazione Pydantic
├── auth.py                # hashing bcrypt e generazione/verifica JWT
├── routers/
│   ├── public/            # vetrina pubblica, disponibilità, OTP, prenotazioni
│   ├── admin.py           # rotte protette del gestionale attività
│   └── master.py          # rotte di amministrazione piattaforma e upload immagini
└── utils/
    ├── operations.py      # algoritmo di calcolo degli slot disponibili
    └── limits.py          # rate limiting, gestione OTP e blocchi progressivi
```

---

## API principali

Tutte le rotte sono esposte con prefisso `/api/v1`.

| Area | Autenticazione | Endpoint principali |
|---|---|---|
| **Pubblica** | Nessuna / OTP | `GET /shops/{slug}` · `GET /availability` · `POST /request-otp` · `POST /bookings/` · `POST /shops/{id}/my-bookings` |
| **Gestionale** | JWT (`admin`) | `POST /admin/login` · CRUD per prenotazioni, servizi, collaboratori, turni, prodotti e profilo attività |
| **Master** | JWT (`master`) | `POST /master/login` · CRUD attività, gestione password, accesso ai gestionali, upload immagini su Supabase Storage |

---

## Avvio in locale

Requisito: **Python 3.11 o superiore**.

```bash
python -m venv .venv
source .venv/bin/activate        # su Windows: .venv\Scripts\activate
pip install -r requirements.txt
uvicorn main:app --reload        # API su http://localhost:8000 · Docs su /docs
```

Crea un file `.env` nella root del progetto con le seguenti variabili:

```env
DATABASE_URL=postgresql://...
SECRET_KEY=...
MASTER_KEY=...
SUPABASE_URL=...
SUPABASE_SERVICE_KEY=...
SUPABASE_BUCKET=shop-images
OTP_DAILY_CAP=150
OTP_AUTO_SHOP_IDS=1              # attività demo: conferma automatica del codice OTP
```

---

## Prossimi passi

- [ ] Integrare un provider SMS esterno (l'invio è già isolato in un'unica funzione, attualmente configurata per scrivere il codice nei log del server).
- [ ] Endpoint per l'annullamento autonomo della prenotazione tramite token cliente.
- [ ] Suite di test automatici (`pytest`) per il calcolo degli slot e i limiti anti-abuso.

---

## Autore

**Youcef Abid** · Studente di Ingegneria Informatica  
[GitHub](https://github.com/youcefabid2006-art) · [Email](mailto:youcefabid2006@gmail.com)

© 2026 Youcef Abid. Tutti i diritti riservati. Il codice è pubblicato a scopo di portfolio.

# auth.py
import os
import secrets
import jwt
from datetime import datetime, timedelta
from typing import Optional

from fastapi import Depends, HTTPException, status
from fastapi.security import APIKeyHeader
from passlib.context import CryptContext

# La chiave segreta viene letta dalle variabili d'ambiente (Render in produzione, .env in locale)
SECRET_KEY = os.getenv("SECRET_KEY")
if not SECRET_KEY:
    raise RuntimeError("Variabile d'ambiente SECRET_KEY mancante: impostala prima di avviare il server.")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24 * 7  # Il token scade dopo 7 giorni

# Configuriamo l'algoritmo Bcrypt per hashere le password
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

def verify_password(plain_password: str, hashed_password: str):
    """Verifica che la password inserita combaci con l'hash nel DB"""
    return pwd_context.verify(plain_password, hashed_password)

def get_password_hash(password: str):
    """Crea l'hash irreversibile di una nuova password"""
    return pwd_context.hash(password)

def create_access_token(data: dict):
    """Genera il JWT Token che il Frontend userà per farsi riconoscere"""
    to_encode = data.copy()
    expire = datetime.utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


# ==========================================
# CHIAVE MASTER (operazioni da proprietario della piattaforma)
# Spostata qui da bookings.py perché la usano sia bookings.py sia admin.py
# (e in futuro master.py).
# La chiave si legge dalla variabile d'ambiente MASTER_KEY (Render in produzione, .env in locale).
# Se la variabile non esiste, le rotte protette restano chiuse (401).
# Da Swagger: pulsante Authorize -> campo X-Master-Key -> incolla la chiave.
# ==========================================
master_key_header = APIKeyHeader(name="X-Master-Key", auto_error=False)


def require_master_key(key: Optional[str] = Depends(master_key_header)):
    expected = os.getenv("MASTER_KEY")
    if not expected or not key or not secrets.compare_digest(key.encode(), expected.encode()):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Chiave master mancante o non valida",
        )
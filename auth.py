# auth.py
import jwt
from datetime import datetime, timedelta
from passlib.context import CryptContext

# In produzione questa chiave andrà nascosta in un file .env
SECRET_KEY = "super-chiave-segreta-barber-saas-premium"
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
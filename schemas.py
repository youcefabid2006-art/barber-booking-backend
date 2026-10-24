from datetime import datetime, time # AGGIUNTO time
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


# --- Barber Shift (NUOVO) ---

class BarberShiftBase(BaseModel):
    weekday: int # 0=Lunedì, 1=Martedì, ecc.
    start_time: time
    end_time: time

class BarberShiftCreate(BarberShiftBase):
    barber_id: int

class BarberShiftResponse(BarberShiftBase):
    model_config = ConfigDict(from_attributes=True)
    id: int
    barber_id: int


# --- Barber ---

class BarberBase(BaseModel):
    name: str
    is_active: bool = True


class BarberCreate(BarberBase):
    shop_id: int


class BarberResponse(BarberBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    shop_id: int
    # AGGIUNTO: Include automaticamente i turni del barbiere
    shifts: list[BarberShiftResponse] = Field(default_factory=list)


# --- Service ---

class ServiceBase(BaseModel):
    name: str
    description: Optional[str] = None
    price: float
    duration_minutes: int
    category: Optional[str] = None


class ServiceCreate(ServiceBase):
    shop_id: int


class ServiceResponse(ServiceBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    shop_id: int


# --- Product (NUOVO: Boutique) ---

class ProductBase(BaseModel):
    # Volutamente SENZA limiti: ProductResponse eredita da qui, e un limite in uscita farebbe
    # fallire (500) l'intera pagina del negozio se nel database c'è un valore fuori misura.
    # I limiti si applicano solo in ingresso, in ProductCreate.
    name: str
    description: Optional[str] = None
    price: float
    category: Optional[str] = None
    image_url: Optional[str] = None


class ProductCreate(ProductBase):
    # Toglie gli spazi ai bordi di tutte le stringhe prima di controllare le lunghezze
    model_config = ConfigDict(str_strip_whitespace=True)

    shop_id: int
    name: str = Field(..., min_length=1, max_length=200)
    description: Optional[str] = Field(None, max_length=2000)
    price: float = Field(..., ge=0)
    category: Optional[str] = Field(None, max_length=80)
    image_url: Optional[str] = Field(None, max_length=2000)


class ProductResponse(ProductBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    shop_id: int


# --- Shop ---

class ShopBase(BaseModel):
    name: str
    slug: str
    description: Optional[str] = None
    address: Optional[str] = None
    phone: Optional[str] = None
    instagram_url: Optional[str] = None
    facebook_url: Optional[str] = None
    whatsapp_number: Optional[str] = None
    opening_hours: Optional[dict[str, Any]] = None
    images: Optional[list[Any]] = None
    # NUOVO: tipo di attività, decide il tema grafico del frontend
    business_type: Literal["barber", "beauty"] = "barber"


class ShopCreate(ShopBase):
    pass


class ShopResponse(ShopBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    services: list[ServiceResponse] = Field(default_factory=list)
    barbers: list[BarberResponse] = Field(default_factory=list)
    # NUOVO: prodotti della Boutique (lista vuota = il negozio non ha catalogo e il frontend non mostra la sezione)
    products: list[ProductResponse] = Field(default_factory=list)


# --- Appointment ---

class AppointmentBase(BaseModel):
    shop_id: int
    service_id: int
    customer_name: str
    customer_surname: str
    customer_phone: str
    start_datetime: datetime
    end_datetime: datetime


class AppointmentCreate(AppointmentBase):
    barber_id: Optional[int] = None


class AppointmentResponse(AppointmentBase):
    model_config = ConfigDict(from_attributes=True)
    
    id: int
    barber_id: int 
    status: str
    
    barber: Optional[BarberResponse] = None
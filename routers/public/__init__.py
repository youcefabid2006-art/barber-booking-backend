"""
routers/public — rotte pubbliche (clienti). Unisce otp.py e shop.py in UN SOLO router,
così in main.py basta una riga di import al posto di quella di bookings.py
(stesso prefisso, stesso comportamento: le rotte sono le stesse, nello stesso ordine di prima).
"""
from fastapi import APIRouter

from . import otp, shop

router = APIRouter()
router.include_router(otp.router)
router.include_router(shop.router)
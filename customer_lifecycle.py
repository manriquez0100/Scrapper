"""Reactivación manual en Messenger. Las decisiones de consentimiento son locales."""
import re
import unicodedata
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field


class FacebookInput(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    action: Literal["message", "invite"]
    message: str = Field(default="", max_length=4000)
    request_id: UUID


def normalized(text):
    return " ".join(unicodedata.normalize("NFKD", text.casefold()).encode("ascii", "ignore").decode().split()).strip(" ¡!¿?.,")


def subscription(profile):
    return profile.setdefault("recommendations", {"status": "NOT_INVITED", "interests": []})


def eligible(profile):
    return bool(profile.get("conversation_ids") or profile.get("events")) and subscription(profile)["status"] == "NOT_INVITED"


def route(profile, message, now):
    sub = subscription(profile)
    status = sub["status"]
    words = normalized(message)
    if re.search(r"^(cancelar|baja|stop)(?:$|\s+(?:recomendaciones|mensajes|por favor|porque)\b)|\b(no mas mensajes|dejar de recibir|no quiero recibir|dame de baja)\b", words):
        sub.update(status="OPTED_OUT", unsubscribed_at=now)
        return "baja", "Registramos tu baja. Ya no recibirás recomendaciones ni invitaciones promocionales."
    if status in ("AWAITING_RESPONSE", "AWAITING_INTERESTS") and re.match(r"^(no\b|paso\b|no me interesa)", words):
        sub.update(status="DECLINED", declined_at=now)
        return "rechazo", "Gracias por responder. Queda registrada tu decisión."
    if re.search(r"\b(busco|estoy buscando|quiero encontrar|necesito conseguir)\b", words):
        searches = profile.setdefault("searches", [])
        if any(s["key"] == words and s["status"] == "SEARCHING_BOOK" for s in searches):
            return "seguimiento", "Tu búsqueda sigue abierta. Te avisaremos cuando tengamos opciones verificadas."
        searches.append(dict(key=words, request=message, status="SEARCHING_BOOK", created_at=now))
        return "busqueda", "Registramos tu búsqueda. Nuestro equipo verificará las opciones personalmente. Puede tomar un par de horas y te escribiremos cuando tengamos resultados."
    if re.search(r"\b(pago|pague|envio|guia|pedido|comprobante)\b", words):
        return "revision_humana", "Gracias por escribirnos. Revisaremos los detalles de tu compra para darte información confirmada."
    explicit = bool(re.search(r"\b(quiero|deseo) (suscribirme|reactivar mis recomendaciones|recibir recomendaciones)\b", words)) and not re.search(r"\bno\b", words)
    pending = status in ("AWAITING_RESPONSE", "AWAITING_INTERESTS")
    if (pending or explicit) and ("?" in message or "¿" in message):
        return "informacion", "Te proponemos libros una vez por semana según tus gustos. Puedes darte de baja escribiendo CANCELAR. ¿Te gustaría recibirlos?"
    preference = re.search(r"\b(?:me gustan?|me interesan?|mis favoritos son)\s+(.+)", message, re.I)
    if pending and preference and not re.search(r"\bno\b", words):
        interests = preference[1].strip()
    elif status == "AWAITING_INTERESTS" and words not in ("si", "ok", "gracias", "hola") and not re.search(r"\b(no|quiza|tal vez|luego)\b", words):
        interests = message
    else:
        interests = ""
    if interests:
        sub.update(status="SUBSCRIBED", interests=[interests], subscribed_at=now, consent_channel="Messenger", consent_source="Facebook manual")
        return "suscripcion", "Ya estás registrado para recibir recomendaciones semanales según tus gustos. Puedes escribir CANCELAR en cualquier momento."
    if explicit or (pending and words in ("si", "si gracias", "si quiero", "acepto", "me interesa", "claro")):
        sub.update(status="AWAITING_INTERESTS", accepted_at=now)
        return "preferencias", "¿Qué géneros, autores o temas te gustaría recibir en tus recomendaciones semanales?"
    if pending:
        return "aclaracion", "¿Quieres recibir recomendaciones semanales? Si te interesa, cuéntanos qué géneros o autores te gustan."
    return "atencion", "¡Hola! ¿Qué libro buscas o en qué podemos ayudarte?"

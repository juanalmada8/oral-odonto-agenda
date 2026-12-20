"""Shared helpers for server-rendered pages: templates, filters, flash redirects."""

import hashlib
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote, urlencode

from fastapi import Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import __version__
from app.core import clock
from app.core.config import get_settings
from app.core.enums import (
    APPOINTMENT_STATUS_LABELS,
    PAYMENT_STATUS_LABELS,
    ROLE_LABELS,
    AppointmentStatus,
    PaymentStatus,
    UserRole,
)
from app.core.exceptions import DomainError
from app.integrations.whatsapp import whatsapp_recipient
from app.models.user import User
from app.services.booking_service import PUBLIC_ACTOR
from app.services.messages import MessageComposer
from app.services.professional_service import ProfessionalService
from app.utils.formatting import DAY_LABELS, format_long_date, format_money, format_short_date, mask_email
from app.utils.validation import format_phone_for_display

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
templates = Jinja2Templates(directory=TEMPLATES_DIR)


@lru_cache(maxsize=128)
def _asset_fingerprint(path: str) -> str:
    """Huella del contenido del archivo. Se cachea: en producción la imagen es inmutable."""
    file = STATIC_DIR / path
    if not file.exists():
        return __version__
    return hashlib.sha256(file.read_bytes()).hexdigest()[:12]


def asset_url(path: str) -> str:
    """URL del estático con una huella que cambia cuando cambia el archivo.

    Antes en producción se usaba la versión de la app, que solo cambia al publicar un
    release: cualquier arreglo de CSS desplegado entre dos releases conservaba la misma
    URL y los navegadores seguían sirviendo la copia vieja de su caché.
    """
    if get_settings().is_production:
        return f"/static/{path}?v={_asset_fingerprint(path)}"
    # Al desarrollar interesa que cambie en cada edición, sin cachear la huella.
    file = STATIC_DIR / path
    return f"/static/{path}?v={int(file.stat().st_mtime) if file.exists() else 0}"


def status_label(status: AppointmentStatus | PaymentStatus | str | None) -> str:
    if isinstance(status, AppointmentStatus):
        return APPOINTMENT_STATUS_LABELS[status]
    if isinstance(status, PaymentStatus):
        return PAYMENT_STATUS_LABELS[status]
    return str(status or "")


# Turnos a los que tiene sentido recordarles la cita (spec 0012): una seña en espera todavía no es un turno.
WHATSAPP_REMINDER_STATUSES = (AppointmentStatus.RESERVED, AppointmentStatus.CONFIRMED)


def whatsapp_reminder_url(appointment) -> str | None:
    """Link a WhatsApp con el recordatorio ya escrito (spec 0012), o None si no corresponde."""
    phone = appointment.notification_phone
    if not phone or appointment.status not in WHATSAPP_REMINDER_STATUSES or appointment.starts_at <= clock.now():
        return None
    text = MessageComposer(get_settings()).whatsapp_reminder_text(appointment)
    return f"https://wa.me/{whatsapp_recipient(phone)}?text={quote(text, safe='')}"


def duration_label(minutes: int) -> str:
    """90 → "1 h 30", 60 → "1 h", 45 → "45 min": como se dice en el consultorio."""
    hours, rest = divmod(int(minutes), 60)
    if not hours:
        return f"{rest} min"
    return f"{hours} h {rest:02d}" if rest else f"{hours} h"


templates.env.filters["money"] = format_money
templates.env.filters["duration"] = duration_label
templates.env.filters["long_date"] = format_long_date
templates.env.filters["short_date"] = format_short_date
templates.env.filters["mask_email"] = mask_email
templates.env.filters["status_label"] = status_label
templates.env.filters["phone"] = format_phone_for_display
templates.env.filters["role_label"] = lambda role: ROLE_LABELS.get(role, str(role))
templates.env.filters["percent"] = lambda value: "—" if value is None else f"{value * 100:.0f}%"
# Para un <input>: número pelado, sin símbolo ni separadores, y vacío cuando no hay dato.
templates.env.filters["money_input"] = lambda value: "" if value is None else f"{value:.2f}".rstrip("0").rstrip(".")
templates.env.globals["settings"] = get_settings()
templates.env.globals["clock_now"] = lambda: clock.now()
templates.env.globals["asset_url"] = asset_url
templates.env.globals["whatsapp_reminder_url"] = whatsapp_reminder_url


def redirect_with_message(
    path: str,
    *,
    message: str | None = None,
    error: str | None = None,
    fragment: str | None = None,
) -> RedirectResponse:
    params: dict[str, str] = {}
    if message:
        params["message"] = message
    if error:
        params["error"] = error
    separator = "&" if "?" in path else "?"
    target = f"{path}{separator}{urlencode(params)}" if params else path
    if fragment:
        target = f"{target}#{fragment}"
    return RedirectResponse(url=target, status_code=303)


def render_admin(
    request: Request,
    *,
    template_name: str,
    current_user: User,
    page_title: str,
    page_subtitle: str,
    active_page: str,
    **context,
):
    return templates.TemplateResponse(
        request,
        template_name,
        {
            "current_user": current_user,
            "page_title": page_title,
            "page_subtitle": page_subtitle,
            "active_page": active_page,
            "message": request.query_params.get("message"),
            "error": request.query_params.get("error"),
            "day_labels": DAY_LABELS,
            **context,
        },
    )


def ensure_admin(current_user: User) -> None:
    if current_user.role != UserRole.ADMIN:
        raise DomainError("Solo admin puede acceder a esta sección", status_code=403)


def active_professionals(db: Session, professional_service: ProfessionalService):
    return [professional for professional in professional_service.list_professionals(db) if professional.is_active]


def appointment_origins(db: Session, appointments: list) -> dict[int, dict]:
    """Quién creó cada turno, listo para mostrar (spec 0011). Una sola consulta para toda la lista.

    El texto nunca lleva el nombre de usuario ni valores técnicos como "seed_demo": si no hay una
    persona del equipo detrás, dice que se cargó en el consultorio.
    """
    usernames = {item.created_by for item in appointments if item.created_by != PUBLIC_ACTOR}
    users = {}
    if usernames:
        users = {user.username: user for user in db.scalars(select(User).where(User.username.in_(usernames)))}
    origins = {}
    for item in appointments:
        user = users.get(item.created_by)
        if item.created_by == PUBLIC_ACTOR:
            origins[item.id] = {"online": True, "label": "Reservó el paciente"}
        elif user:
            origins[item.id] = {"online": False, "label": f"Cargó {user.full_name} ({ROLE_LABELS[user.role].lower()})"}
        else:
            origins[item.id] = {"online": False, "label": "Cargado en el consultorio"}
    return origins


def serialize_status_counts(appointments: list) -> dict[str, int]:
    counts = {status.value: 0 for status in AppointmentStatus}
    for appointment in appointments:
        counts[appointment.status.value] += 1
    return counts


def filter_patients_collection(patients: list, query: str | None):
    if not query:
        return patients
    normalized = query.strip().lower()
    return [
        patient
        for patient in patients
        if normalized in patient.first_name.lower()
        or normalized in patient.last_name.lower()
        or normalized in patient.dni.lower()
    ]

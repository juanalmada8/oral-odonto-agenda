"""Patient-facing message content (emails and WhatsApp), rendered from app/templates/emails."""

from dataclasses import dataclass
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from app.core.config import Settings
from app.core.enums import AppointmentStatus, PaymentStatus
from app.models.appointment import Appointment
from app.utils.confirmation import confirmation_path
from app.utils.formatting import format_long_date, format_money

EMAIL_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates" / "emails"


@dataclass(frozen=True)
class EmailContent:
    subject: str
    text: str
    html: str


@dataclass(frozen=True)
class WhatsAppTemplateContent:
    template: str
    language: str
    body_params: list[str]
    button_payloads: list[str]
    preview: str

    def as_payload(self) -> dict:
        return {
            "kind": "template",
            "template": self.template,
            "language": self.language,
            "body_params": self.body_params,
            "button_payloads": self.button_payloads,
        }


class MessageComposer:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        # Autoescape only the HTML parts: the plain-text version must keep "O'Connor" as typed.
        self.env = Environment(
            loader=FileSystemLoader(EMAIL_TEMPLATES_DIR),
            autoescape=select_autoescape(["html"]),
            undefined=StrictUndefined,
            trim_blocks=True,
            lstrip_blocks=True,
        )
        self.env.filters["money"] = format_money

    def confirmation(self, appointment: Appointment, *, ask_to_confirm: bool = False) -> EmailContent:
        """`ask_to_confirm`: booked less than a day ahead, so this email already carries the confirm button."""
        context = self._context(appointment, ask_to_confirm=ask_to_confirm)
        if appointment.status == AppointmentStatus.CONFIRMED:
            subject = f"Turno confirmado: {context['when_short']}"
        else:
            subject = f"Turno reservado: {context['when_short']}"
        return self._render("confirmation", subject, context)

    def reminder(self, appointment: Appointment, *, ask_to_confirm: bool = False) -> EmailContent:
        """The day-before email. While the appointment is not confirmed it asks the patient to confirm it."""
        context = self._context(appointment, ask_to_confirm=ask_to_confirm)
        if ask_to_confirm:
            return self._render("reminder", f"Confirmá tu turno: {context['when_short']}", context)
        return self._render("reminder", f"Recordatorio de tu turno: {context['when_short']}", context)

    def cancellation(self, appointment: Appointment) -> EmailContent:
        context = self._context(appointment)
        return self._render("cancellation", f"Turno cancelado: {context['when_short']}", context)

    def waitlist_offer(self, appointment: Appointment, patient_first_name: str) -> EmailContent:
        """El turno es de otro paciente: el nombre viene de quien está en la lista."""
        context = self._context(appointment) | {"patient_first_name": patient_first_name}
        return self._render("waitlist", f"Se liberó un turno: {context['when_short']}", context)

    def series(self, appointments: list[Appointment]) -> EmailContent:
        """Un solo mail con todas las fechas: doce confirmaciones seguidas son spam."""
        first = appointments[0]
        context = self._context(first) | {
            "appointments": [{"when": self.when_text(item).capitalize()} for item in appointments],
        }
        subject = f"Tus {len(appointments)} turnos: desde el {context['when_short']}"
        return self._render("series", subject, context)

    def reschedule(
        self, appointment: Appointment, previous_when: str | None = None, *, ask_to_confirm: bool = False
    ) -> EmailContent:
        """`previous_when` is the old date in words, so the patient sees what changed."""
        context = self._context(appointment, ask_to_confirm=ask_to_confirm) | {"previous_when": previous_when}
        return self._render("reschedule", f"Cambiamos tu turno: ahora {context['when_short']}", context)

    # ------------------------------------------------------------ avisos al profesional
    #
    # Contenido mínimo a propósito: nombre, día, hora y un enlace al panel. Nada de DNI, teléfono, email
    # ni motivo: esos datos viven en el panel y no tienen por qué viajar por correo.

    def professional_booking(self, appointments: list[Appointment]) -> EmailContent:
        """Uno o varios turnos nuevos del mismo paciente (una serie va en un solo mensaje)."""
        first = appointments[0]
        patient = self._patient_name(first)
        context = self._professional_context(first.professional, day=first.starts_at.date()) | {
            "kicker": "Turno nuevo" if len(appointments) == 1 else f"{len(appointments)} turnos nuevos",
            "accent": "#005075",
            # Neutral on purpose: it may have been booked online or loaded by the clinic.
            "heading": "Tenés un turno nuevo" if len(appointments) == 1 else f"Tenés {len(appointments)} turnos nuevos",
            "intro": None,
            "rows": [self._professional_row(item) for item in appointments],
            "previous_when": None,
        }
        if len(appointments) == 1:
            subject = f"Nuevo turno: {patient}, {self._when_short(first)}"
        else:
            subject = f"Nuevos turnos: {patient} ({len(appointments)}), desde {self._when_short(first)}"
        return self._render("professional_notice", subject, context)

    def professional_cancellation(self, appointment: Appointment) -> EmailContent:
        patient = self._patient_name(appointment)
        context = self._professional_context(appointment.professional, day=appointment.starts_at.date()) | {
            "kicker": "Turno cancelado",
            "accent": "#bf4b4b",
            "heading": f"Se canceló el turno de {patient}",
            "intro": "Este horario quedó libre en tu agenda.",
            "rows": [self._professional_row(appointment)],
            "previous_when": None,
        }
        return self._render(
            "professional_notice", f"Turno cancelado: {patient}, {self._when_short(appointment)}", context
        )

    def professional_reschedule(self, appointment: Appointment, previous_when: str | None) -> EmailContent:
        patient = self._patient_name(appointment)
        context = self._professional_context(appointment.professional, day=appointment.starts_at.date()) | {
            "kicker": "Turno movido",
            "accent": "#ff5e37",
            "heading": f"Cambió el horario del turno de {patient}",
            "intro": None,
            "rows": [self._professional_row(appointment)],
            "previous_when": previous_when,
        }
        return self._render(
            "professional_notice", f"Turno movido: {patient}, ahora {self._when_short(appointment)}", context
        )

    def professional_unconfirmed(self, appointment: Appointment) -> EmailContent:
        """The patient was asked to confirm and has not: the professional decides whether to call."""
        patient = self._patient_name(appointment)
        context = self._professional_context(appointment.professional, day=appointment.starts_at.date()) | {
            "kicker": "Sin confirmar",
            "accent": "#b87b22",
            "heading": f"{patient} todavía no confirmó su turno",
            "intro": (
                "Le pedimos por email que confirme y todavía no lo hizo. El turno sigue en tu agenda: "
                "la app nunca lo cancela sola."
            ),
            "rows": [self._professional_row(appointment)],
            "previous_when": None,
        }
        return self._render(
            "professional_notice", f"Sin confirmar: {patient}, {self._when_short(appointment)}", context
        )

    def professional_digest(self, professional, day, appointments: list[Appointment]) -> EmailContent:
        """La agenda de un día, para recibirla la víspera."""
        count = len(appointments)
        label = format_long_date(day)
        context = self._professional_context(professional, day=day) | {
            "kicker": "Agenda de mañana",
            "accent": "#005075",
            "heading": f"Mañana, {label}",
            "intro": f"Tenés {count} {'turno' if count == 1 else 'turnos'}:",
            "rows": [self._professional_row(item, with_date=False) for item in appointments],
            "previous_when": None,
        }
        subject = f"Tu agenda de mañana: {label} ({count} {'turno' if count == 1 else 'turnos'})"
        return self._render("professional_notice", subject, context)

    def whatsapp_reminder(self, appointment: Appointment) -> WhatsAppTemplateContent:
        context = self._context(appointment)
        params = [
            appointment.patient.first_name,
            context["date_long"],
            context["time"],
            context["professional_name"],
        ]
        return WhatsAppTemplateContent(
            template=self.settings.whatsapp_reminder_template,
            language=self.settings.whatsapp_template_language,
            body_params=params,
            button_payloads=[f"CONFIRM:{appointment.public_token}", f"CANCEL:{appointment.public_token}"],
            preview=(
                f"Hola {params[0]}, te recordamos tu turno en {self.settings.clinic_name} el {params[1]} "
                f"a las {params[2]} h con {params[3]}. ¿Confirmás tu asistencia? [Confirmo asistencia] [Necesito cancelar]"
            ),
        )

    def whatsapp_reminder_text(self, appointment: Appointment) -> str:
        """Reminder that reception sends from its own WhatsApp (spec 0012).

        Until the patient confirms, it carries the same confirmation link as the email, tagged so the
        confirmation is recorded as coming from WhatsApp.
        """
        base_url = self.settings.public_base_url
        professional = appointment.professional
        opening = (
            f"Hola {appointment.patient.first_name}, te recordamos tu turno en {self.settings.clinic_name} "
            f"el {format_long_date(appointment.starts_at)} a las {appointment.starts_at:%H:%M} h "
            f"con {professional.first_name} {professional.last_name}."
        )
        if self.settings.clinic_address:
            opening += f" Te esperamos en {self.settings.clinic_address}."
        if appointment.attendance_confirmed_at is None:
            link = f"{base_url}{confirmation_path(self.settings.secret_key, appointment)}&canal=whatsapp"
            follow_up = f"Para confirmarlo o avisarnos que no podés venir, entrá acá: {link}"
        else:
            follow_up = f"Si necesitás cambiarlo, entrá acá: {base_url}/reservar/turno/{appointment.public_token}"
        return f"{opening}\n\n{follow_up}"

    def when_text(self, appointment: Appointment) -> str:
        return f"{format_long_date(appointment.starts_at)} a las {appointment.starts_at:%H:%M} h"

    def _context(self, appointment: Appointment, *, ask_to_confirm: bool = False) -> dict:
        base_url = self.settings.public_base_url
        professional = appointment.professional
        payment = appointment.latest_payment
        return {
            "clinic_name": self.settings.clinic_name,
            "clinic_address": self.settings.clinic_address,
            "clinic_phone": self.settings.clinic_phone,
            # Resolved against the image the EmailClient embeds in the message itself.
            "logo_url": "cid:oral-logo",
            "booking_url": f"{base_url}/reservar",
            "status_url": f"{base_url}/reservar/turno/{appointment.public_token}",
            "calendar_url": f"{base_url}/reservar/turno/{appointment.public_token}/calendario.ics",
            "patient_first_name": appointment.patient.first_name,
            "professional_name": f"{professional.first_name} {professional.last_name}",
            "specialty": professional.specialty,
            "date_long": format_long_date(appointment.starts_at),
            "date_long_capitalized": format_long_date(appointment.starts_at).capitalize(),
            "when_short": f"{appointment.starts_at:%d/%m} {appointment.starts_at:%H:%M} h",
            "time": appointment.starts_at.strftime("%H:%M"),
            "end_time": appointment.ends_at.strftime("%H:%M"),
            "status": appointment.status.value,
            "deposit_paid": (
                payment.amount if payment is not None and payment.status == PaymentStatus.APPROVED else None
            ),
            "deposit_policy": self.settings.deposit_policy,
            "cancellation_notice_hours": self.settings.cancellation_notice_hours,
            "confirm_url": (
                f"{base_url}{confirmation_path(self.settings.secret_key, appointment)}" if ask_to_confirm else None
            ),
            "reschedule_url": f"{base_url}/reservar/turno/{appointment.public_token}/reprogramar",
            "reminder_hours": self.settings.reminder_hours_ahead,
            "whatsapp_enabled": bool(self.settings.whatsapp_access_token and self.settings.whatsapp_phone_number_id),
        }

    def _patient_name(self, appointment: Appointment) -> str:
        return f"{appointment.patient.first_name} {appointment.patient.last_name}"

    @staticmethod
    def _when_short(appointment: Appointment) -> str:
        return f"{appointment.starts_at:%d/%m} {appointment.starts_at:%H:%M} h"

    def _professional_row(self, appointment: Appointment, *, with_date: bool = True) -> dict:
        when = f"{format_long_date(appointment.starts_at).capitalize()} · " if with_date else ""
        return {
            "when": f"{when}{appointment.starts_at:%H:%M} h",
            "patient": self._patient_name(appointment),
            "duration": appointment.duration_minutes,
        }

    def _professional_context(self, professional, *, day) -> dict:
        return {
            "clinic_name": self.settings.clinic_name,
            "clinic_address": self.settings.clinic_address,
            "clinic_phone": self.settings.clinic_phone,
            "logo_url": "cid:oral-logo",
            "professional_first_name": professional.first_name,
            "panel_url": f"{self.settings.public_base_url}/app?selected_date={day.isoformat()}",
        }

    def _render(self, name: str, subject: str, context: dict) -> EmailContent:
        context = {**context, "subject": subject}
        return EmailContent(
            subject=subject,
            text=self.env.get_template(f"{name}.txt").render(context).strip() + "\n",
            html=self.env.get_template(f"{name}.html").render(context),
        )

"""Schedule service: manages availability and protects the clinic calendar."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload

from app.core import clock
from app.core.config import Settings
from app.core.enums import BLOCKING_APPOINTMENT_STATUSES, UPCOMING_APPOINTMENT_STATUSES, AppointmentStatus
from app.core.exceptions import DomainError
from app.models.appointment import Appointment
from app.models.availability_window import AvailabilityWindow
from app.models.professional import Professional
from app.schemas.appointment import (
    AppointmentCreate,
    AppointmentReschedule,
    AppointmentSeriesCreate,
    AppointmentUpdate,
)
from app.schemas.availability import (
    AvailabilityBulkResult,
    AvailabilitySlot,
    AvailabilityWindowCreate,
    AvailabilityWindowUpdate,
    RecurringAvailabilityCreate,
)
from app.services.followup_service import FollowUpService
from app.services.reception_service import ReceptionService
from app.services.waitlist_service import WaitlistService
from app.utils.audit import create_audit_log
from app.utils.formatting import format_long_date
from app.utils.datetime import calculate_end, combine_date_time, date_range_end, date_range_start, ensure_local_naive


SLOT_TAKEN_MESSAGE = "Ese horario ya no está disponible. Elegí otro, por favor."

ALLOWED_TRANSITIONS: dict[AppointmentStatus, set[AppointmentStatus]] = {
    AppointmentStatus.PENDING_PAYMENT: {
        AppointmentStatus.CONFIRMED,
        AppointmentStatus.RESERVED,
        AppointmentStatus.CANCELLED,
        AppointmentStatus.EXPIRED,
    },
    AppointmentStatus.RESERVED: {
        AppointmentStatus.CONFIRMED,
        AppointmentStatus.CANCELLED,
        AppointmentStatus.COMPLETED,
        AppointmentStatus.NO_SHOW,
    },
    AppointmentStatus.CONFIRMED: {
        AppointmentStatus.CANCELLED,
        AppointmentStatus.COMPLETED,
        AppointmentStatus.NO_SHOW,
    },
    AppointmentStatus.CANCELLED: {AppointmentStatus.RESERVED},
    AppointmentStatus.EXPIRED: {AppointmentStatus.RESERVED, AppointmentStatus.CONFIRMED},
    AppointmentStatus.COMPLETED: {AppointmentStatus.NO_SHOW},
    AppointmentStatus.NO_SHOW: {AppointmentStatus.COMPLETED},
}

# Moving into these states takes the slot again, so the calendar must be re-validated.
REACTIVATING_SOURCES = {AppointmentStatus.CANCELLED, AppointmentStatus.EXPIRED}

# Coming from one of these, reaching RESERVED/CONFIRMED means an appointment that did not exist for the
# professional until now (a paid deposit, a reactivation). From RESERVED it is only a confirmation.
BECOMES_AN_APPOINTMENT = (AppointmentStatus.PENDING_PAYMENT, AppointmentStatus.CANCELLED, AppointmentStatus.EXPIRED)


@dataclass(frozen=True)
class SeriesResult:
    created: list[Appointment]
    skipped: list[tuple[datetime, str]]


# Shorter free stretches are leftovers, not something reception can offer (spec 0013).
MIN_FREE_GAP = timedelta(minutes=15)


@dataclass(frozen=True)
class TimelineEntry:
    """One stretch of the chair's day (spec 0013).

    kind: "appointment" (one the viewer may see), "busy" (another professional's, shown without
    the patient) or "free" (nobody in the chair while someone attends).
    """

    kind: str
    starts_at: datetime
    ends_at: datetime
    appointment: Appointment | None = None
    professional_name: str | None = None

    @property
    def minutes(self) -> int:
        return int((self.ends_at - self.starts_at).total_seconds() // 60)


@dataclass(frozen=True)
class DayTimeline:
    entries: list[TimelineEntry]
    cancelled: list[Appointment]


class ScheduleService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.timezone_name = settings.app_timezone
        self.waitlist = WaitlistService()

    # ------------------------------------------------------------------ queries

    def list_appointments(
        self,
        db: Session,
        *,
        professional_id: int | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        status: AppointmentStatus | None = None,
    ) -> list[Appointment]:
        query = (
            select(Appointment)
            .options(
                joinedload(Appointment.patient),
                joinedload(Appointment.professional),
                # El badge de seña de cada fila lee latest_payment: sin esto la agenda
                # hace una consulta de pagos por turno mostrado.
                selectinload(Appointment.payments),
            )
            .order_by(Appointment.starts_at)
        )
        if professional_id:
            query = query.where(Appointment.professional_id == professional_id)
        if date_from:
            query = query.where(Appointment.starts_at >= ensure_local_naive(date_from, self.timezone_name))
        if date_to:
            query = query.where(Appointment.starts_at <= ensure_local_naive(date_to, self.timezone_name))
        if status:
            query = query.where(Appointment.status == status)
        return list(db.scalars(query))

    def get_appointment(self, db: Session, appointment_id: int) -> Appointment:
        appointment = db.scalar(
            select(Appointment)
            .options(joinedload(Appointment.patient), joinedload(Appointment.professional))
            .where(Appointment.id == appointment_id)
        )
        if not appointment:
            raise DomainError("No encontramos el turno.", status_code=404)
        return appointment

    def get_appointment_by_token(self, db: Session, public_token: str) -> Appointment:
        appointment = db.scalar(
            select(Appointment)
            .options(joinedload(Appointment.patient), joinedload(Appointment.professional))
            .where(Appointment.public_token == public_token)
        )
        if not appointment:
            raise DomainError("No encontramos el turno.", status_code=404)
        return appointment

    def get_daily_agenda(self, db: Session, *, day: date, professional_id: int | None = None) -> list[Appointment]:
        return self.list_appointments(
            db,
            professional_id=professional_id,
            date_from=date_range_start(day),
            date_to=date_range_end(day),
        )

    def day_timeline(
        self, db: Session, *, day: date, appointments: list[Appointment], professional_id: int | None = None
    ) -> DayTimeline:
        """The chair's day in order (spec 0013): the visible appointments, the free gaps between them
        within opening hours, and, when only one professional is shown, the others' turns as busy.

        `appointments` is the viewer's agenda for the day, already narrowed to `professional_id`.
        """
        cancelled = [item for item in appointments if item.status == AppointmentStatus.CANCELLED]
        shown = [item for item in appointments if item.status not in (AppointmentStatus.CANCELLED, AppointmentStatus.EXPIRED)]
        entries = [TimelineEntry("appointment", item.starts_at, item.ends_at, appointment=item) for item in shown]

        in_the_chair = db.scalars(
            select(Appointment)
            .options(joinedload(Appointment.professional))
            .where(Appointment.starts_at < date_range_start(day + timedelta(days=1)))
            .where(Appointment.ends_at > date_range_start(day))
            .where(self._blocking_filter())
        ).all()
        windows = select(AvailabilityWindow).where(AvailabilityWindow.availability_date == day)
        if professional_id:
            windows = windows.where(AvailabilityWindow.professional_id == professional_id)
        spans = self._merged_spans_by_day(db.scalars(windows).all()).get(day, [])

        if professional_id:
            # Only what takes the chair during this professional's hours, one entry per stretch.
            others: dict[str, list[tuple[datetime, datetime]]] = defaultdict(list)
            for item in in_the_chair:
                if item.professional_id != professional_id:
                    name = f"{item.professional.first_name} {item.professional.last_name}"
                    others[name].append((item.starts_at, item.ends_at))
            entries += [
                TimelineEntry("busy", start, end, professional_name=name)
                for name, intervals in others.items()
                for start, end in self._merge_spans(intervals)
                if any(start < span_end and end > span_start for span_start, span_end in spans)
            ]

        if day >= clock.today():
            busy = self._merge_spans([(item.starts_at, item.ends_at) for item in in_the_chair])
            now = clock.now()
            entries += [
                TimelineEntry("free", start, end)
                for start, end in self._subtract_spans(spans, busy)
                if end - start >= MIN_FREE_GAP and end > now
            ]

        order = {"appointment": 0, "busy": 1, "free": 2}
        entries.sort(key=lambda entry: (entry.starts_at, order[entry.kind]))
        return DayTimeline(entries=entries, cancelled=cancelled)

    @staticmethod
    def _subtract_spans(
        spans: list[tuple[datetime, datetime]], busy: list[tuple[datetime, datetime]]
    ) -> list[tuple[datetime, datetime]]:
        """What is left of `spans` once the (merged, sorted) `busy` intervals are taken out."""
        free: list[tuple[datetime, datetime]] = []
        for start, end in spans:
            cursor = start
            for busy_start, busy_end in busy:
                if busy_end <= cursor or busy_start >= end:
                    continue
                if busy_start > cursor:
                    free.append((cursor, busy_start))
                cursor = max(cursor, busy_end)
            if cursor < end:
                free.append((cursor, end))
        return free

    def get_weekly_agenda(self, db: Session, *, week_start: date, professional_id: int | None = None) -> list[Appointment]:
        return self.list_appointments(
            db,
            professional_id=professional_id,
            date_from=date_range_start(week_start),
            date_to=date_range_end(week_start + timedelta(days=6)),
        )

    # ------------------------------------------------------------- appointments

    def create_appointment(
        self,
        db: Session,
        payload: AppointmentCreate,
        *,
        reception_service: ReceptionService,
        followup_service: FollowUpService,
        actor: str = "schedule_service",
    ) -> Appointment:
        """Staff/API booking: no deposit, lands directly as reserved.

        Any day and time, inside the published availability or not (spec 0004): availability is
        what is offered online, the agenda belongs to the clinic. It never overlaps another appointment.
        """
        professional = self.lock_professional(db, payload.professional_id)
        patient = reception_service.resolve_patient(
            db,
            patient_id=payload.patient_id,
            patient_payload=payload.patient,
            actor=actor,
        )
        starts_at = ensure_local_naive(payload.starts_at, self.timezone_name)
        duration = payload.duration_minutes or professional.default_appointment_duration
        appointment = self.insert_appointment(
            db,
            professional=professional,
            patient_id=patient.id,
            starts_at=starts_at,
            duration_minutes=duration,
            status=AppointmentStatus.RESERVED,
            reason=payload.reason,
            notes=payload.notes,
            created_by=payload.created_by,
            actor=actor,
            within_availability=False,
        )
        followup_service.queue_confirmation(db, appointment, actor=actor)
        followup_service.queue_professional_booking(db, appointment, actor=actor)
        self.commit(db)
        return self.get_appointment(db, appointment.id)


    def create_series(
        self,
        db: Session,
        payload: AppointmentSeriesCreate,
        *,
        reception_service: ReceptionService,
        followup_service: FollowUpService,
        actor: str = "schedule_service",
    ) -> SeriesResult:
        """Carga de una vez los turnos de un tratamiento que repite.

        Sobre un año de controles siempre hay fechas que caen en un feriado o en un
        horario ya tomado: esas se saltean y se informan, en vez de hacer fallar todo.
        """
        professional = self.lock_professional(db, payload.professional_id)
        patient = reception_service.resolve_patient(db, patient_id=payload.patient_id, actor=actor)
        duration = payload.duration_minutes or professional.default_appointment_duration
        first = ensure_local_naive(payload.starts_at, self.timezone_name)

        created: list[Appointment] = []
        skipped: list[tuple[datetime, str]] = []
        for index in range(payload.occurrences):
            starts_at = first + timedelta(weeks=payload.every_weeks * index)
            try:
                self.validate_slot(
                    db,
                    professional=professional,
                    starts_at=starts_at,
                    ends_at=calculate_end(starts_at, duration),
                    patient_id=patient.id,
                )
                created.append(
                    self.insert_appointment(
                        db,
                        professional=professional,
                        patient_id=patient.id,
                        starts_at=starts_at,
                        duration_minutes=duration,
                        status=AppointmentStatus.RESERVED,
                        reason=payload.reason,
                        notes=payload.notes,
                        created_by=payload.created_by,
                        actor=actor,
                    )
                )
            except DomainError as exc:
                skipped.append((starts_at, exc.detail))

        if not created:
            raise DomainError(
                "No pudimos cargar ninguno de los turnos de la serie: revisá la disponibilidad del profesional.",
                status_code=409,
            )
        # Un solo email con todas las fechas: doce confirmaciones seguidas son spam.
        followup_service.queue_series(db, created, actor=actor)
        followup_service.queue_professional_booking(db, created, actor=actor)
        self.commit(db)
        return SeriesResult(created=created, skipped=skipped)

    def insert_appointment(
        self,
        db: Session,
        *,
        professional: Professional,
        patient_id: int,
        starts_at: datetime,
        duration_minutes: int,
        status: AppointmentStatus,
        actor: str,
        created_by: str,
        reason: str | None = None,
        notes: str | None = None,
        contact_email: str | None = None,
        contact_phone: str | None = None,
        hold_expires_at: datetime | None = None,
        deposit_amount: Decimal | None = None,
        public_rules: bool = False,
        within_availability: bool = True,
    ) -> Appointment:
        """Validate and add an appointment to the session. The caller must hold the professional lock."""
        ends_at = calculate_end(starts_at, duration_minutes)
        self.release_expired_holds(db, professional_id=professional.id)
        self.validate_slot(
            db,
            professional=professional,
            starts_at=starts_at,
            ends_at=ends_at,
            patient_id=patient_id,
            public_rules=public_rules,
            within_availability=within_availability,
        )
        appointment = Appointment(
            patient_id=patient_id,
            professional_id=professional.id,
            starts_at=starts_at,
            ends_at=ends_at,
            duration_minutes=duration_minutes,
            status=status,
            reason=reason,
            notes=notes,
            contact_email=contact_email,
            contact_phone=contact_phone,
            hold_expires_at=hold_expires_at,
            deposit_amount=deposit_amount,
            confirmed_at=clock.now() if status == AppointmentStatus.CONFIRMED else None,
            created_by=created_by,
        )
        db.add(appointment)
        self.flush(db)
        create_audit_log(
            db,
            action="appointment.created",
            entity_name="appointment",
            entity_id=str(appointment.id),
            actor=actor,
            description="Appointment created",
            details={
                "patient_id": patient_id,
                "professional_id": professional.id,
                "starts_at": starts_at.isoformat(),
                "status": status.value,
            },
        )
        db.refresh(appointment)
        return appointment

    def update_appointment(
        self,
        db: Session,
        appointment_id: int,
        payload: AppointmentUpdate,
        *,
        followup_service: FollowUpService | None = None,
        actor: str = "schedule_service",
    ) -> Appointment:
        appointment = self.get_appointment(db, appointment_id)
        changes = payload.model_dump(exclude_unset=True)
        new_status = changes.get("status")
        if new_status == appointment.status:
            new_status = None

        if "starts_at" in changes or "duration_minutes" in changes:
            starts_at = ensure_local_naive(changes.get("starts_at") or appointment.starts_at, self.timezone_name)
            duration = changes.get("duration_minutes") or appointment.duration_minutes
            ends_at = calculate_end(starts_at, duration)
            if (starts_at, ends_at) != (appointment.starts_at, appointment.ends_at):
                professional = self.lock_professional(db, appointment.professional_id)
                self.release_expired_holds(db, professional_id=professional.id)
                self.validate_slot(
                    db,
                    professional=professional,
                    starts_at=starts_at,
                    ends_at=ends_at,
                    patient_id=appointment.patient_id,
                    exclude_appointment_id=appointment.id,
                    within_availability=False,
                )
                # The patient cares about when it starts, not when it ends (spec 0008): a change of duration alone
                # is not news to them and keeps their confirmation and reminder.
                start_changed = starts_at != appointment.starts_at
                previous_when = f"{format_long_date(appointment.starts_at)} a las {appointment.starts_at:%H:%M} h"
                appointment.starts_at = starts_at
                appointment.ends_at = ends_at
                appointment.duration_minutes = duration
                if start_changed:
                    # A confirmation was for the old time (spec 0005): the patient confirms the new one.
                    appointment.attendance_confirmed_at = None
                    if appointment.status == AppointmentStatus.CONFIRMED:
                        appointment.status = AppointmentStatus.RESERVED
                        appointment.confirmed_at = None
                if followup_service:
                    if start_changed:
                        followup_service.discard_pending_reminders(db, appointment)
                        # Sin este aviso el paciente se presenta en el horario viejo.
                        if appointment.status in UPCOMING_APPOINTMENT_STATUSES:
                            followup_service.queue_reschedule(db, appointment, previous_when=previous_when, actor=actor)
                    # A held (unpaid) slot is not on the professional's agenda yet, so there is nothing to move.
                    if appointment.status in (AppointmentStatus.RESERVED, AppointmentStatus.CONFIRMED):
                        followup_service.queue_professional_reschedule(
                            db, appointment, previous_when=previous_when if start_changed else None, actor=actor
                        )

        for field in ("reason", "notes", "charged_amount"):
            if field in changes:
                setattr(appointment, field, changes[field])

        if new_status:
            self.apply_transition(db, appointment, new_status, followup_service=followup_service)

        create_audit_log(
            db,
            action="appointment.updated",
            entity_name="appointment",
            entity_id=str(appointment.id),
            actor=actor,
            description="Appointment updated",
            details=changes,
        )
        self.commit(db)
        return self.get_appointment(db, appointment.id)

    def reschedule_appointment(
        self,
        db: Session,
        appointment_id: int,
        payload: AppointmentReschedule,
        *,
        followup_service: FollowUpService | None = None,
        actor: str = "schedule_service",
    ) -> Appointment:
        return self.update_appointment(
            db,
            appointment_id,
            AppointmentUpdate(starts_at=payload.starts_at, duration_minutes=payload.duration_minutes),
            followup_service=followup_service,
            actor=actor,
        )

    def change_status(
        self,
        db: Session,
        appointment_id: int,
        new_status: AppointmentStatus,
        *,
        followup_service: FollowUpService | None = None,
        notes: str | None = None,
        actor: str = "schedule_service",
    ) -> Appointment:
        appointment = self.get_appointment(db, appointment_id)
        if appointment.status == new_status:
            raise DomainError("El turno ya está en ese estado.", status_code=409)
        self.apply_transition(db, appointment, new_status, followup_service=followup_service)
        if notes:
            appointment.notes = notes
        create_audit_log(
            db,
            action=f"appointment.{new_status.value}",
            entity_name="appointment",
            entity_id=str(appointment.id),
            actor=actor,
            description=f"Appointment moved to {new_status.value}",
        )
        self.commit(db)
        return self.get_appointment(db, appointment.id)

    def confirm_by_patient(self, db: Session, appointment: Appointment, *, channel: str) -> Appointment:
        """The patient says they will come (email link or WhatsApp). Confirms it; nobody gets emailed."""
        if appointment.status not in (AppointmentStatus.RESERVED, AppointmentStatus.CONFIRMED):
            raise DomainError("Este turno ya no está activo.", status_code=409)
        if appointment.starts_at <= clock.now():
            raise DomainError("Este turno ya pasó.", status_code=409)
        if appointment.attendance_confirmed_at is not None:
            return appointment
        appointment.attendance_confirmed_at = clock.now()
        if appointment.status == AppointmentStatus.RESERVED:
            self.apply_transition(db, appointment, AppointmentStatus.CONFIRMED)
        create_audit_log(
            db,
            action="appointment.attendance_confirmed",
            entity_name="appointment",
            entity_id=str(appointment.id),
            actor=f"patient:{channel}",
            description=f"Patient confirmed attendance ({channel})",
        )
        self.commit(db)
        return appointment

    def confirm_appointment(self, db: Session, appointment_id: int, *, followup_service: FollowUpService | None = None, actor: str = "schedule_service") -> Appointment:
        return self.change_status(db, appointment_id, AppointmentStatus.CONFIRMED, followup_service=followup_service, actor=actor)

    def cancel_appointment(self, db: Session, appointment_id: int, *, notes: str | None = None, followup_service: FollowUpService | None = None, actor: str = "schedule_service") -> Appointment:
        return self.change_status(db, appointment_id, AppointmentStatus.CANCELLED, followup_service=followup_service, notes=notes, actor=actor)

    def complete_appointment(self, db: Session, appointment_id: int, *, notes: str | None = None, actor: str = "schedule_service") -> Appointment:
        return self.change_status(db, appointment_id, AppointmentStatus.COMPLETED, notes=notes, actor=actor)

    def mark_no_show(self, db: Session, appointment_id: int, *, actor: str = "schedule_service") -> Appointment:
        return self.change_status(db, appointment_id, AppointmentStatus.NO_SHOW, actor=actor)

    def reserve_appointment(self, db: Session, appointment_id: int, *, actor: str = "schedule_service") -> Appointment:
        return self.change_status(db, appointment_id, AppointmentStatus.RESERVED, actor=actor)

    def release_expired_holds(
        self,
        db: Session,
        *,
        professional_id: int | None = None,
        followup_service: FollowUpService | None = None,
    ) -> list[Appointment]:
        """Mark unpaid holds whose deadline passed as expired so their slots become bookable."""
        query = (
            select(Appointment)
            .where(Appointment.status == AppointmentStatus.PENDING_PAYMENT)
            .where(Appointment.hold_expires_at.is_not(None))
            .where(Appointment.hold_expires_at <= clock.now())
        )
        if professional_id:
            query = query.where(Appointment.professional_id == professional_id)
        expired = list(db.scalars(query))
        for appointment in expired:
            appointment.status = AppointmentStatus.EXPIRED
            create_audit_log(
                db,
                action="appointment.expired",
                entity_name="appointment",
                entity_id=str(appointment.id),
                actor="schedule_service",
                description="Unpaid hold expired",
            )
            # El horario vuelve a estar libre: también se ofrece a la lista de espera.
            self.waitlist.notify_freed_slot(db, appointment, followup_service=followup_service)
        if expired:
            db.flush()
        return expired

    def apply_transition(
        self,
        db: Session,
        appointment: Appointment,
        new_status: AppointmentStatus,
        *,
        followup_service: FollowUpService | None = None,
    ) -> None:
        current = appointment.status
        if new_status not in ALLOWED_TRANSITIONS.get(current, set()):
            raise DomainError(
                f"No se puede pasar un turno de «{current.value}» a «{new_status.value}».",
                status_code=409,
            )
        if current in REACTIVATING_SOURCES:
            professional = self.lock_professional(db, appointment.professional_id)
            self.release_expired_holds(db, professional_id=professional.id)
            if appointment.starts_at < clock.now():
                raise DomainError("No se puede reactivar un turno que ya pasó.", status_code=409)
            self._assert_slot_free(
                db,
                professional_id=professional.id,
                patient_id=appointment.patient_id,
                starts_at=appointment.starts_at,
                ends_at=appointment.ends_at,
                exclude_appointment_id=appointment.id,
                name_the_conflict=True,
            )

        now = clock.now()
        appointment.status = new_status
        if new_status != AppointmentStatus.PENDING_PAYMENT:
            appointment.hold_expires_at = None
        if new_status == AppointmentStatus.RESERVED:
            appointment.confirmed_at = None
            appointment.cancelled_at = None
            # The slot becomes a real appointment: a held one released without payment, or a cancelled
            # one brought back. The professional had not heard of it (or heard it was cancelled).
            if followup_service and current in BECOMES_AN_APPOINTMENT:
                followup_service.queue_professional_booking(db, appointment)
        elif new_status == AppointmentStatus.CONFIRMED:
            appointment.confirmed_at = now
            appointment.cancelled_at = None
            if followup_service:
                followup_service.queue_confirmation(db, appointment)
                # Confirming one that was already reserved is not news; paying a deposit is.
                if current in BECOMES_AN_APPOINTMENT:
                    followup_service.queue_professional_booking(db, appointment)
        elif new_status == AppointmentStatus.CANCELLED:
            appointment.cancelled_at = now
            if followup_service:
                followup_service.discard_pending_reminders(db, appointment)
                # An abandoned unpaid hold was never a real booking for the patient: no email.
                if current in (AppointmentStatus.RESERVED, AppointmentStatus.CONFIRMED):
                    followup_service.queue_cancellation(db, appointment)
                    followup_service.queue_professional_cancellation(db, appointment)
                # El horario quedó libre: se lo ofrecemos a quien esté esperando.
                self.waitlist.notify_freed_slot(db, appointment, followup_service=followup_service)
        self.flush(db)

    # ------------------------------------------------------------ availability

    def list_availability_windows(
        self,
        db: Session,
        *,
        professional_id: int | None = None,
        date_from: date | None = None,
    ) -> list[AvailabilityWindow]:
        query = select(AvailabilityWindow).order_by(
            AvailabilityWindow.availability_date,
            AvailabilityWindow.start_time,
            AvailabilityWindow.professional_id,
        )
        if professional_id:
            query = query.where(AvailabilityWindow.professional_id == professional_id)
        if date_from:
            query = query.where(AvailabilityWindow.availability_date >= date_from)
        return list(db.scalars(query))

    def create_availability_window(
        self,
        db: Session,
        payload: AvailabilityWindowCreate,
        *,
        actor: str = "admin",
    ) -> AvailabilityWindow:
        self._get_professional(db, payload.professional_id)
        if payload.availability_date < clock.today():
            raise DomainError("No se puede cargar disponibilidad en una fecha pasada.", status_code=422)
        self._validate_availability_window(
            db,
            professional_id=payload.professional_id,
            availability_date=payload.availability_date,
            start_time=payload.start_time,
            end_time=payload.end_time,
        )
        availability_window = AvailabilityWindow(**payload.model_dump())
        db.add(availability_window)
        db.flush()
        create_audit_log(
            db,
            action="availability_window.created",
            entity_name="availability_window",
            entity_id=str(availability_window.id),
            actor=actor,
            description="Availability window created",
        )
        db.commit()
        db.refresh(availability_window)
        return availability_window

    def update_availability_window(
        self,
        db: Session,
        availability_window_id: int,
        payload: AvailabilityWindowUpdate,
        *,
        actor: str = "admin",
    ) -> AvailabilityWindow:
        availability_window = self.get_availability_window(db, availability_window_id)
        changes = payload.model_dump(exclude_unset=True)
        next_date = changes.get("availability_date", availability_window.availability_date)
        next_start = changes.get("start_time", availability_window.start_time)
        next_end = changes.get("end_time", availability_window.end_time)
        self._validate_availability_window(
            db,
            professional_id=availability_window.professional_id,
            availability_date=next_date,
            start_time=next_start,
            end_time=next_end,
            exclude_window_id=availability_window.id,
        )
        self._assert_window_keeps_appointments(
            db,
            availability_window,
            new_start=combine_date_time(next_date, next_start),
            new_end=combine_date_time(next_date, next_end),
        )
        for field, value in changes.items():
            setattr(availability_window, field, value)
        create_audit_log(
            db,
            action="availability_window.updated",
            entity_name="availability_window",
            entity_id=str(availability_window.id),
            actor=actor,
            description="Availability window updated",
            details={key: str(value) for key, value in changes.items()},
        )
        db.commit()
        db.refresh(availability_window)
        return availability_window

    def create_recurring_windows(
        self,
        db: Session,
        payload: RecurringAvailabilityCreate,
        *,
        actor: str = "admin",
    ) -> AvailabilityBulkResult:
        """Create the same block on every selected weekday; dates that clash or already passed are skipped."""
        self._get_professional(db, payload.professional_id)
        today = clock.today()
        created, skipped = 0, []
        day = payload.date_from
        while day <= payload.date_to:
            if day.weekday() in payload.weekdays:
                clashes = db.scalar(
                    select(AvailabilityWindow.id)
                    .where(AvailabilityWindow.professional_id == payload.professional_id)
                    .where(AvailabilityWindow.availability_date == day)
                    .where(AvailabilityWindow.start_time < payload.end_time)
                    .where(AvailabilityWindow.end_time > payload.start_time)
                    .limit(1)
                )
                if day < today or clashes:
                    skipped.append(day)
                else:
                    db.add(
                        AvailabilityWindow(
                            professional_id=payload.professional_id,
                            availability_date=day,
                            start_time=payload.start_time,
                            end_time=payload.end_time,
                            slot_duration_minutes=payload.slot_duration_minutes,
                            notes=payload.notes,
                        )
                    )
                    created += 1
            day += timedelta(days=1)
        create_audit_log(
            db,
            action="availability_window.bulk_created",
            entity_name="professional",
            entity_id=str(payload.professional_id),
            actor=actor,
            description="Recurring availability created",
            details={"created": created, "skipped": [item.isoformat() for item in skipped]},
        )
        db.commit()
        return AvailabilityBulkResult(created=created, skipped_dates=skipped)

    def clear_windows(
        self,
        db: Session,
        *,
        professional_id: int,
        date_from: date,
        date_to: date,
        actor: str = "admin",
    ) -> AvailabilityBulkResult:
        """Block days (vacations): remove windows in the range, keeping those with active appointments."""
        if date_to < date_from:
            raise DomainError("La fecha final tiene que ser igual o posterior a la inicial.", status_code=422)
        windows = db.scalars(
            select(AvailabilityWindow)
            .where(AvailabilityWindow.professional_id == professional_id)
            .where(AvailabilityWindow.availability_date >= max(date_from, clock.today()))
            .where(AvailabilityWindow.availability_date <= date_to)
        ).all()
        removed, kept = 0, []
        for window in windows:
            try:
                self._assert_window_keeps_appointments(db, window, new_start=None, new_end=None)
            except DomainError:
                kept.append(window.availability_date)
                continue
            db.delete(window)
            removed += 1
        create_audit_log(
            db,
            action="availability_window.bulk_deleted",
            entity_name="professional",
            entity_id=str(professional_id),
            actor=actor,
            description="Availability cleared for a date range",
            details={"removed": removed, "kept": [item.isoformat() for item in kept]},
        )
        db.commit()
        return AvailabilityBulkResult(removed=removed, skipped_dates=sorted(set(kept)))

    def get_availability_window(self, db: Session, availability_window_id: int) -> AvailabilityWindow:
        availability_window = db.get(AvailabilityWindow, availability_window_id)
        if not availability_window:
            raise DomainError("No encontramos esa disponibilidad.", status_code=404)
        return availability_window

    def delete_availability_window(self, db: Session, availability_window_id: int, *, actor: str = "admin") -> None:
        availability_window = self.get_availability_window(db, availability_window_id)
        self._assert_window_keeps_appointments(db, availability_window, new_start=None, new_end=None)
        create_audit_log(
            db,
            action="availability_window.deleted",
            entity_name="availability_window",
            entity_id=str(availability_window.id),
            actor=actor,
            description="Availability window deleted",
        )
        db.delete(availability_window)
        db.commit()

    def public_booking_bounds(self) -> tuple[datetime, date]:
        """Earliest start and last date a patient may book online."""
        now = clock.now()
        earliest = now + timedelta(minutes=self.settings.booking_min_lead_minutes)
        last_date = now.date() + timedelta(days=self.settings.booking_max_days_ahead)
        return earliest, last_date

    def compute_availability(
        self,
        db: Session,
        *,
        professional_id: int,
        date_from: date,
        date_to: date,
        earliest_start: datetime | None = None,
        duration_minutes: int | None = None,
    ) -> dict[date, list[AvailabilitySlot]]:
        """Free slots per day in [date_from, date_to], computed with two queries.

        The grid restarts where a booked appointment ends (see `_open_slots`), so an appointment
        loaded by hand at 10:00-11:30 on a 40-minute grid leaves 11:30 free, not 11:40.

        With `duration_minutes` it answers a different question: where can an appointment of that
        length start? Starts stay on the published grid, but the appointment may run past the end of
        the block it starts in as long as the next block is contiguous (a morning loaded in two
        pieces is still one morning) and nothing else is booked in between.
        """
        professional = self._get_professional(db, professional_id)
        earliest_start = earliest_start or clock.now()
        windows = db.scalars(
            select(AvailabilityWindow)
            .where(AvailabilityWindow.professional_id == professional.id)
            .where(AvailabilityWindow.availability_date >= date_from)
            .where(AvailabilityWindow.availability_date <= date_to)
            .order_by(AvailabilityWindow.availability_date, AvailabilityWindow.start_time)
        ).all()
        if not windows:
            return {}
        # One chair (spec 0006): any professional's appointment takes it.
        busy = db.execute(
            select(Appointment.starts_at, Appointment.ends_at)
            .where(Appointment.starts_at < date_range_start(date_to + timedelta(days=1)))
            .where(Appointment.ends_at > date_range_start(date_from))
            .where(self._blocking_filter())
        ).all()

        needed = timedelta(minutes=duration_minutes) if duration_minutes else None
        spans = self._merged_spans_by_day(windows) if needed else {}
        availability: dict[date, list[AvailabilitySlot]] = defaultdict(list)
        for window in windows:
            if needed is None:
                slots = self._open_slots(window, professional, busy)
            else:
                slots = self._window_slots(window, professional)
            for slot_start, slot_end in slots:
                if slot_start < earliest_start:
                    continue
                if needed is not None:
                    slot_end = slot_start + needed
                    span_end = next(
                        (end for start, end in spans[window.availability_date] if start <= slot_start < end), None
                    )
                    if span_end is None or slot_end > span_end:
                        continue
                    if any(busy_start < slot_end and busy_end > slot_start for busy_start, busy_end in busy):
                        continue
                availability[window.availability_date].append(
                    AvailabilitySlot(starts_at=slot_start, ends_at=slot_end, available=True)
                )
        return dict(availability)

    @staticmethod
    def _merge_spans(intervals: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
        """Join blocks that touch or overlap: 9-11 and 11-13 are one span, 9-11 and 12-14 are two."""
        merged: list[tuple[datetime, datetime]] = []
        for start, end in sorted(intervals):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        return merged

    def _merged_spans_by_day(self, windows) -> dict[date, list[tuple[datetime, datetime]]]:
        per_day: dict[date, list[tuple[datetime, datetime]]] = defaultdict(list)
        for window in windows:
            per_day[window.availability_date].append(
                (
                    combine_date_time(window.availability_date, window.start_time),
                    combine_date_time(window.availability_date, window.end_time),
                )
            )
        return {day: self._merge_spans(items) for day, items in per_day.items()}

    def get_daily_availability(
        self,
        db: Session,
        *,
        professional_id: int,
        day: date,
        earliest_start: datetime | None = None,
        duration_minutes: int | None = None,
    ) -> list[AvailabilitySlot]:
        return self.compute_availability(
            db,
            professional_id=professional_id,
            date_from=day,
            date_to=day,
            earliest_start=earliest_start,
            duration_minutes=duration_minutes,
        ).get(day, [])

    def list_available_dates(
        self,
        db: Session,
        *,
        professional_id: int,
        date_from: date | None = None,
        date_to: date | None = None,
        earliest_start: datetime | None = None,
        limit: int = 12,
    ) -> list[tuple[date, int]]:
        start_date = date_from or clock.today()
        end_date = date_to or start_date + timedelta(days=self.settings.booking_max_days_ahead)
        availability = self.compute_availability(
            db,
            professional_id=professional_id,
            date_from=start_date,
            date_to=end_date,
            earliest_start=earliest_start,
        )
        return [(day, len(slots)) for day, slots in sorted(availability.items()) if slots][:limit]

    def get_weekly_availability(self, db: Session, *, professional_id: int, week_start: date) -> dict[date, list[AvailabilitySlot]]:
        availability = self.compute_availability(
            db,
            professional_id=professional_id,
            date_from=week_start,
            date_to=week_start + timedelta(days=6),
        )
        return {week_start + timedelta(days=index): availability.get(week_start + timedelta(days=index), []) for index in range(7)}

    def published_slot_duration(self, db: Session, *, professional: Professional, starts_at: datetime) -> int | None:
        """Duration of the free published slot starting exactly at `starts_at`, if there is one."""
        for slot_start, slot_end in self._open_slots_of_day(db, professional=professional, day=starts_at.date()):
            if slot_start == starts_at:
                return int((slot_end - slot_start).total_seconds() // 60)
        return None

    def day_plan(self, db: Session, *, professional_id: int, day: date) -> dict:
        """What the manual-appointment form shows: the day's availability and what is already booked."""
        professional = self._get_professional(db, professional_id)
        windows = db.scalars(
            select(AvailabilityWindow)
            .where(AvailabilityWindow.professional_id == professional.id)
            .where(AvailabilityWindow.availability_date == day)
        ).all()
        spans = self._merged_spans_by_day(windows).get(day, [])
        # Everything in the chair that day, whoever it belongs to (spec 0006).
        in_the_chair = db.scalars(
            select(Appointment)
            .options(joinedload(Appointment.professional))
            .where(Appointment.starts_at < date_range_start(day + timedelta(days=1)))
            .where(Appointment.ends_at > date_range_start(day))
            .where(self._blocking_filter())
            .order_by(Appointment.starts_at)
        ).all()
        return {
            "spans": [{"start": f"{start:%H:%M}", "end": f"{end:%H:%M}"} for start, end in spans],
            "busy": [
                {
                    "start": f"{item.starts_at:%H:%M}",
                    "end": f"{item.ends_at:%H:%M}",
                    "professional_id": item.professional_id,
                    "professional": f"{item.professional.first_name} {item.professional.last_name}",
                }
                for item in in_the_chair
            ],
        }

    def upcoming_for_patient(self, db: Session, patient_id: int) -> list[Appointment]:
        """Appointments the patient is still expected to attend (live holds included)."""
        return list(
            db.scalars(
                select(Appointment)
                .where(Appointment.patient_id == patient_id)
                .where(Appointment.status.in_(UPCOMING_APPOINTMENT_STATUSES))
                .where(self._blocking_filter())
                .where(Appointment.starts_at >= clock.now())
                .order_by(Appointment.starts_at)
            )
        )

    # --------------------------------------------------------------- validation

    def lock_professional(self, db: Session, professional_id: int) -> Professional:
        """Serialize every agenda write in the clinic (SELECT ... FOR UPDATE on PostgreSQL).

        One chair (spec 0006, ADR 0010): a booking for one professional can collide with one for
        another, so all of them are locked, always in id order so two writers never deadlock.
        """
        locked = db.scalars(select(Professional).order_by(Professional.id).with_for_update()).all()
        professional = next((item for item in locked if item.id == professional_id), None)
        if not professional:
            raise DomainError("No encontramos el profesional.", status_code=404)
        if not professional.is_active:
            raise DomainError("El profesional no está tomando turnos en este momento.", status_code=409)
        return professional

    def validate_slot(
        self,
        db: Session,
        *,
        professional: Professional,
        starts_at: datetime,
        ends_at: datetime,
        patient_id: int | None = None,
        exclude_appointment_id: int | None = None,
        public_rules: bool = False,
        within_availability: bool = True,
    ) -> None:
        """`within_availability=False`: the clinic loading or moving one by hand may go outside its hours."""
        if starts_at >= ends_at:
            raise DomainError("El horario de fin debe ser posterior al de inicio.", status_code=422)
        now = clock.now()
        if starts_at < now:
            raise DomainError("No se pueden reservar turnos en horarios que ya pasaron.", status_code=422)
        if public_rules:
            earliest, last_date = self.public_booking_bounds()
            if starts_at < earliest:
                raise DomainError(
                    f"Los turnos online se reservan con al menos {self._format_lead_time()} de anticipación.",
                    status_code=422,
                )
            if starts_at.date() > last_date:
                raise DomainError(
                    f"Solo se pueden reservar turnos online hasta {self.settings.booking_max_days_ahead} días hacia adelante.",
                    status_code=422,
                )
            if not self._is_published_slot(db, professional=professional, starts_at=starts_at, ends_at=ends_at):
                raise DomainError(SLOT_TAKEN_MESSAGE, status_code=409)
        elif within_availability and not self._fits_availability_windows(
            db, professional_id=professional.id, starts_at=starts_at, ends_at=ends_at
        ):
            raise DomainError("El horario está fuera de la disponibilidad del profesional para esa fecha.", status_code=409)
        self._assert_slot_free(
            db,
            professional_id=professional.id,
            patient_id=patient_id,
            starts_at=starts_at,
            ends_at=ends_at,
            exclude_appointment_id=exclude_appointment_id,
            # The clinic needs to know what is in the way; a patient must never learn about someone else's booking.
            name_the_conflict=not public_rules,
        )

    def flush(self, db: Session) -> None:
        """Flush, translating the PostgreSQL overlap constraint into a friendly domain error."""
        try:
            db.flush()
        except IntegrityError as exc:
            db.rollback()
            if "no_overlap" in str(exc.orig):
                raise DomainError(SLOT_TAKEN_MESSAGE, status_code=409) from exc
            raise

    def commit(self, db: Session) -> None:
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            if "no_overlap" in str(exc.orig):
                raise DomainError(SLOT_TAKEN_MESSAGE, status_code=409) from exc
            raise

    def _assert_slot_free(
        self,
        db: Session,
        *,
        professional_id: int,
        patient_id: int | None,
        starts_at: datetime,
        ends_at: datetime,
        exclude_appointment_id: int | None = None,
        name_the_conflict: bool = False,
    ) -> None:
        # The patient's own clash first: it is the more precise message.
        if patient_id and self._has_patient_overlap(
            db,
            patient_id=patient_id,
            starts_at=starts_at,
            ends_at=ends_at,
            exclude_appointment_id=exclude_appointment_id,
        ):
            raise DomainError("El paciente ya tiene otro turno en ese horario.", status_code=409)
        conflict = self._first_overlap(
            db,
            starts_at=starts_at,
            ends_at=ends_at,
            exclude_appointment_id=exclude_appointment_id,
        )
        if conflict is not None:
            if not name_the_conflict:
                raise DomainError(SLOT_TAKEN_MESSAGE, status_code=409)
            if conflict.professional_id == professional_id:
                who = "Atención, tenés"
            else:
                name = f"{conflict.professional.first_name} {conflict.professional.last_name}"
                who = f"Atención, el sillón está ocupado: {name} tiene"
            if conflict.starts_at > starts_at:
                detail = (
                    f"{who} un turno a las {conflict.starts_at:%H:%M} (hasta {conflict.ends_at:%H:%M}). "
                    f"Acortá este turno para que termine a las {conflict.starts_at:%H:%M} o elegí otro horario."
                )
            else:
                detail = (
                    f"{who} un turno de {conflict.starts_at:%H:%M} a {conflict.ends_at:%H:%M}. "
                    f"Empezá este turno a las {conflict.ends_at:%H:%M} o elegí otro horario."
                )
            raise DomainError(detail, status_code=409)

    def _blocking_filter(self):
        return and_(
            Appointment.status.in_(BLOCKING_APPOINTMENT_STATUSES),
            or_(
                Appointment.status != AppointmentStatus.PENDING_PAYMENT,
                Appointment.hold_expires_at.is_(None),
                Appointment.hold_expires_at > clock.now(),
            ),
        )

    def _window_slots(self, window: AvailabilityWindow, professional: Professional):
        cursor = combine_date_time(window.availability_date, window.start_time)
        window_end = combine_date_time(window.availability_date, window.end_time)
        step = timedelta(minutes=window.slot_duration_minutes or professional.default_appointment_duration)
        while cursor + step <= window_end:
            yield cursor, cursor + step
            cursor += step

    def _open_slots(self, window: AvailabilityWindow, professional: Professional, busy):
        """Free slots of a window, with the grid restarting where a booked appointment ends.

        Online bookings sit on the grid, so around them nothing moves. An appointment loaded by
        hand can start and end anywhere: the slots it touches disappear and the grid picks up again
        right where it ends, so no time is wasted between it and the next online patient.
        """
        cursor = combine_date_time(window.availability_date, window.start_time)
        window_end = combine_date_time(window.availability_date, window.end_time)
        step = timedelta(minutes=window.slot_duration_minutes or professional.default_appointment_duration)
        while cursor + step <= window_end:
            slot_end = cursor + step
            in_the_way = [busy_end for busy_start, busy_end in busy if busy_start < slot_end and busy_end > cursor]
            if in_the_way:
                cursor = max(in_the_way)
                continue
            yield cursor, slot_end
            cursor = slot_end

    def _busy_intervals(self, db: Session, *, day: date) -> list[tuple[datetime, datetime]]:
        """Time the chair is taken that day, by any professional (spec 0006)."""
        return [
            (start, end)
            for start, end in db.execute(
                select(Appointment.starts_at, Appointment.ends_at)
                .where(Appointment.starts_at < date_range_start(day + timedelta(days=1)))
                .where(Appointment.ends_at > date_range_start(day))
                .where(self._blocking_filter())
            )
        ]

    def _open_slots_of_day(self, db: Session, *, professional: Professional, day: date) -> list[tuple[datetime, datetime]]:
        windows = db.scalars(
            select(AvailabilityWindow)
            .where(AvailabilityWindow.professional_id == professional.id)
            .where(AvailabilityWindow.availability_date == day)
        ).all()
        busy = self._busy_intervals(db, day=day)
        return [slot for window in windows for slot in self._open_slots(window, professional, busy)]

    def _is_published_slot(self, db: Session, *, professional: Professional, starts_at: datetime, ends_at: datetime) -> bool:
        return (starts_at, ends_at) in self._open_slots_of_day(db, professional=professional, day=starts_at.date())

    def _fits_availability_windows(self, db: Session, *, professional_id: int, starts_at: datetime, ends_at: datetime) -> bool:
        blocks = db.scalars(
            select(AvailabilityWindow)
            .where(AvailabilityWindow.professional_id == professional_id)
            .where(AvailabilityWindow.availability_date == starts_at.date())
        ).all()
        # Contiguous blocks count as one: a long appointment may span 9-11 and 11-13.
        spans = self._merge_spans(
            [
                (
                    combine_date_time(starts_at.date(), block.start_time),
                    combine_date_time(starts_at.date(), block.end_time),
                )
                for block in blocks
            ]
        )
        return any(start <= starts_at and ends_at <= end for start, end in spans)

    def _validate_availability_window(
        self,
        db: Session,
        *,
        professional_id: int,
        availability_date: date,
        start_time: time,
        end_time: time,
        exclude_window_id: int | None = None,
    ) -> None:
        if end_time <= start_time:
            raise DomainError("La hora de fin debe ser posterior a la de inicio.", status_code=422)
        query = (
            select(AvailabilityWindow)
            .where(AvailabilityWindow.professional_id == professional_id)
            .where(AvailabilityWindow.availability_date == availability_date)
            .where(AvailabilityWindow.start_time < end_time)
            .where(AvailabilityWindow.end_time > start_time)
        )
        if exclude_window_id:
            query = query.where(AvailabilityWindow.id != exclude_window_id)
        if db.scalar(query):
            raise DomainError(
                "El profesional ya tiene otra disponibilidad que se superpone en esa fecha.",
                status_code=409,
            )

    def _assert_window_keeps_appointments(
        self,
        db: Session,
        window: AvailabilityWindow,
        *,
        new_start: datetime | None,
        new_end: datetime | None,
    ) -> None:
        """Refuse to remove or shrink a window that still has upcoming appointments inside it."""
        window_start = combine_date_time(window.availability_date, window.start_time)
        window_end = combine_date_time(window.availability_date, window.end_time)
        booked = db.scalars(
            select(Appointment)
            .where(Appointment.professional_id == window.professional_id)
            .where(Appointment.starts_at >= window_start)
            .where(Appointment.ends_at <= window_end)
            .where(Appointment.starts_at >= clock.now())
            .where(self._blocking_filter())
        ).all()
        stranded = [
            appointment
            for appointment in booked
            if new_start is None or appointment.starts_at < new_start or appointment.ends_at > new_end
        ]
        if stranded:
            raise DomainError(
                f"Hay {len(stranded)} turno(s) activos dentro de esa disponibilidad. "
                "Cancelalos o reprogramalos antes de modificarla.",
                status_code=409,
            )

    def _first_overlap(
        self,
        db: Session,
        *,
        starts_at: datetime,
        ends_at: datetime,
        exclude_appointment_id: int | None = None,
    ) -> Appointment | None:
        """The first active appointment in the chair during [starts_at, ends_at), of any professional."""
        query = (
            select(Appointment)
            .options(joinedload(Appointment.professional))
            .where(self._blocking_filter())
            .where(Appointment.starts_at < ends_at)
            .where(Appointment.ends_at > starts_at)
            .order_by(Appointment.starts_at)
        )
        if exclude_appointment_id:
            query = query.where(Appointment.id != exclude_appointment_id)
        return db.scalar(query.limit(1))

    def _has_patient_overlap(
        self,
        db: Session,
        *,
        patient_id: int,
        starts_at: datetime,
        ends_at: datetime,
        exclude_appointment_id: int | None = None,
    ) -> bool:
        query = (
            select(Appointment.id)
            .where(Appointment.patient_id == patient_id)
            .where(self._blocking_filter())
            .where(Appointment.starts_at < ends_at)
            .where(Appointment.ends_at > starts_at)
        )
        if exclude_appointment_id:
            query = query.where(Appointment.id != exclude_appointment_id)
        return db.scalar(query.limit(1)) is not None

    def _get_professional(self, db: Session, professional_id: int) -> Professional:
        professional = db.get(Professional, professional_id)
        if not professional:
            raise DomainError("No encontramos el profesional.", status_code=404)
        if not professional.is_active:
            raise DomainError("El profesional no está tomando turnos en este momento.", status_code=409)
        return professional

    def _format_lead_time(self) -> str:
        minutes = self.settings.booking_min_lead_minutes
        if minutes % 60 == 0:
            hours = minutes // 60
            return f"{hours} hora{'s' if hours != 1 else ''}"
        return f"{minutes} minutos"

"""Spec 0013: la agenda del día como línea de tiempo del sillón, con los huecos libres."""

import re
from datetime import date, datetime

import pytest

from app.core.enums import AppointmentStatus, UserRole
from tests.conftest import create_user
from tests.test_panel import add_appointment, login

MONDAY = "2026-03-30"


@pytest.fixture()
def clinic(db_session, make_professional):
    # Las dos atienden los lunes de 9 a 12 (make_professional).
    laura = make_professional(name="Laura")
    pedro = make_professional(name="Pedro")
    create_user(db_session, username="recepcion", role=UserRole.RECEPTIONIST)
    create_user(db_session, username="laura", role=UserRole.PROFESSIONAL, professional_id=laura)
    return {"laura": laura, "pedro": pedro}


def _timeline(client, day: str = MONDAY, **params) -> str:
    """Texto plano de la línea de tiempo del resumen, sin etiquetas ni espacios de más."""
    query = "&".join(f"{key}={value}" for key, value in {"selected_date": day, **params}.items())
    page = client.get(f"/app?{query}").text
    block = page.split("data-timeline", 1)[1].split("data-timeline-end", 1)[0]
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", block))


def at(hour: int, minute: int = 0, day: date = date(2026, 3, 30)) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute)


def test_the_agenda_lists_appointments_in_order_with_their_end(client, db_session, clinic):
    add_appointment(db_session, clinic["laura"], starts_at=at(10), dni="30111002")
    add_appointment(db_session, clinic["laura"], starts_at=at(9), dni="30111001")
    login(client, "recepcion")

    text = _timeline(client)

    assert text.index("Paciente001") < text.index("Paciente002")
    assert "09:00 09:30" in text
    assert "10:00 10:30" in text


def test_a_free_gap_between_appointments_is_shown(client, db_session, clinic):
    add_appointment(db_session, clinic["laura"], starts_at=at(9), dni="30111001")
    add_appointment(db_session, clinic["pedro"], starts_at=at(11), dni="30111002")
    login(client, "recepcion")

    text = _timeline(client)

    assert "Libre · 09:30 a 11:00 · 1 h 30" in text
    assert "Libre · 11:30 a 12:00 · 30 min" in text
    assert text.index("Paciente001") < text.index("09:30 a 11:00") < text.index("Paciente002")


def test_gaps_under_15_minutes_are_hidden(client, db_session, clinic):
    add_appointment(db_session, clinic["laura"], starts_at=at(9), dni="30111001")
    add_appointment(db_session, clinic["laura"], starts_at=at(9, 40), dni="30111002")
    login(client, "recepcion")

    text = _timeline(client)

    assert "09:30 a 09:40" not in text
    assert "Libre · 10:10 a 12:00 · 1 h 50" in text


def test_a_past_day_shows_no_gaps(client, db_session, make_professional):
    laura = make_professional(name="Laura", days=(date(2026, 3, 23),))
    create_user(db_session, username="recepcion", role=UserRole.RECEPTIONIST)
    add_appointment(db_session, laura, starts_at=at(9, day=date(2026, 3, 23)), status=AppointmentStatus.COMPLETED)
    login(client, "recepcion")

    text = _timeline(client, "2026-03-23")

    assert "Paciente222" in text
    assert "Libre" not in text


def test_today_a_gap_that_already_ended_is_hidden(client, db_session, clinic, frozen_clock):
    add_appointment(db_session, clinic["laura"], starts_at=at(9), dni="30111001")
    add_appointment(db_session, clinic["laura"], starts_at=at(10), dni="30111002")
    frozen_clock.set(at(10, 45))
    login(client, "recepcion")

    text = _timeline(client)

    assert "09:30 a 10:00" not in text
    assert "Libre · 10:30 a 12:00 · 1 h 30" in text


def test_another_professionals_appointment_shows_as_a_busy_chair(client, db_session, clinic):
    add_appointment(db_session, clinic["pedro"], starts_at=at(10), dni="30111333")
    login(client, "recepcion")

    text = _timeline(client, professional_id=clinic["laura"])

    assert "Sillón ocupado · Pedro Gómez" in text
    assert "Paciente333" not in text
    assert "Libre · 09:00 a 10:00 · 1 h" in text
    assert "Libre · 10:30 a 12:00 · 1 h 30" in text


def test_a_professional_sees_the_chair_busy_without_the_patient(client, db_session, clinic):
    add_appointment(db_session, clinic["pedro"], starts_at=at(10), dni="30111333")
    add_appointment(db_session, clinic["laura"], starts_at=at(11), dni="30111444")
    login(client, "laura")

    text = _timeline(client)

    assert "Sillón ocupado · Pedro Gómez" in text
    assert "Paciente333" not in text
    assert "Paciente444" in text


def test_busy_chair_is_merged_and_limited_to_the_professionals_hours(client, db_session, make_professional):
    laura = make_professional(name="Laura")
    pedro = make_professional(name="Pedro")
    create_user(db_session, username="recepcion", role=UserRole.RECEPTIONIST)
    add_appointment(db_session, pedro, starts_at=at(10), dni="30111001")
    add_appointment(db_session, pedro, starts_at=at(10, 30), dni="30111002")
    add_appointment(db_session, pedro, starts_at=at(15), dni="30111003")  # cargado a mano fuera del horario
    login(client, "recepcion")

    text = _timeline(client, professional_id=laura)

    assert "Sillón ocupado · Pedro Gómez · 10:00 a 11:00" in text
    assert text.count("Sillón ocupado") == 1


def test_cancelled_appointments_are_listed_apart_and_free_the_gap(client, db_session, clinic):
    add_appointment(db_session, clinic["laura"], starts_at=at(10), status=AppointmentStatus.CANCELLED, dni="30111555")
    login(client, "recepcion")

    page = client.get(f"/app?selected_date={MONDAY}").text
    text = _timeline(client)

    assert "Libre · 09:00 a 12:00 · 3 h" in text
    assert "Paciente555" not in text
    cancelled = page.split("data-cancelled", 1)[1]
    assert "Cancelados" in cancelled
    assert "Paciente555" in cancelled


def test_a_day_with_hours_and_no_appointments_is_all_free(client, db_session, clinic):
    login(client, "recepcion")

    assert "Libre · 09:00 a 12:00 · 3 h" in _timeline(client)


def test_a_day_without_hours_or_appointments_says_so(client, db_session, clinic):
    login(client, "recepcion")

    assert "No hay turnos ni horario de atención este día." in _timeline(client, "2026-03-31")

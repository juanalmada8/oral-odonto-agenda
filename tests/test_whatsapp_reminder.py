"""Spec 0012: recordatorio por WhatsApp desde el panel, con el link para confirmar."""

import html
import re
from datetime import datetime
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.core.enums import AppointmentStatus, UserRole
from app.models.audit_log import AuditLog
from tests.conftest import create_user
from tests.test_panel import add_appointment, login

MONDAY_9 = datetime(2026, 3, 30, 9, 0)
DASHBOARD = "/app?selected_date=2026-03-30"
LIST = "/app/appointments?selected_date=2026-03-30"
PHONE = "+5491155555555"
WA_LINK = re.compile(r'href="(https://wa\.me/[^"]+)"')
CONFIRM_PATH = re.compile(r"(/reservar/turno/[^/\s]+/confirmar\?[^\s]+)")


@pytest.fixture()
def clinic(db_session, make_professional):
    laura = make_professional(name="Laura")
    create_user(db_session, username="recepcion", role=UserRole.RECEPTIONIST)
    return {"laura": laura}


def _whatsapp_links(page: str) -> list[tuple[str, str]]:
    """(número, mensaje) de cada botón de WhatsApp de la página."""
    links = []
    for href in WA_LINK.findall(page):
        url = urlparse(html.unescape(href))
        links.append((url.path.strip("/"), parse_qs(url.query)["text"][0]))
    return links


def test_a_reserved_appointment_offers_whatsapp(client, db_session, clinic):
    add_appointment(db_session, clinic["laura"], starts_at=MONDAY_9, contact_phone=PHONE)
    login(client, "recepcion")

    [(number, _message)] = _whatsapp_links(client.get(DASHBOARD).text)

    assert number == "5491155555555"


def test_the_message_carries_the_confirmation_link(client, db_session, clinic):
    appointment = add_appointment(db_session, clinic["laura"], starts_at=MONDAY_9, contact_phone=PHONE)
    login(client, "recepcion")

    [(_number, message)] = _whatsapp_links(client.get(DASHBOARD).text)

    assert message.startswith("Hola Paciente222,")
    assert "ORAL odontología familiar" in message
    assert "lunes 30 de marzo" in message
    assert "09:00" in message
    assert "Laura Gómez" in message
    link = CONFIRM_PATH.search(message).group(1)
    assert appointment.public_token in link
    page = client.get(link)
    assert "Sí, voy a ir" in page.text


def test_an_already_confirmed_patient_gets_a_plain_reminder(client, db_session, clinic):
    appointment = add_appointment(
        db_session,
        clinic["laura"],
        starts_at=MONDAY_9,
        status=AppointmentStatus.CONFIRMED,
        contact_phone=PHONE,
        attendance_confirmed_at=datetime(2026, 3, 27, 9, 0),
    )
    login(client, "recepcion")

    [(_number, message)] = _whatsapp_links(client.get(DASHBOARD).text)

    assert "confirmar" not in message.lower()
    assert f"/reservar/turno/{appointment.public_token}" in message


def test_the_message_includes_the_clinic_address(client, db_session, clinic, monkeypatch):
    monkeypatch.setattr(get_settings(), "clinic_address", "Soloeta 443")
    add_appointment(db_session, clinic["laura"], starts_at=MONDAY_9, contact_phone=PHONE)
    login(client, "recepcion")

    [(_number, message)] = _whatsapp_links(client.get(DASHBOARD).text)

    assert "Soloeta 443" in message


def test_no_phone_no_whatsapp_button(client, db_session, clinic):
    add_appointment(db_session, clinic["laura"], starts_at=MONDAY_9)
    login(client, "recepcion")

    assert _whatsapp_links(client.get(DASHBOARD).text) == []


def test_no_whatsapp_button_for_inactive_or_started_appointments(client, db_session, clinic, frozen_clock):
    add_appointment(db_session, clinic["laura"], starts_at=MONDAY_9, status=AppointmentStatus.CANCELLED, contact_phone=PHONE, dni="30111001")
    add_appointment(
        db_session,
        clinic["laura"],
        starts_at=datetime(2026, 3, 30, 10, 0),
        status=AppointmentStatus.PENDING_PAYMENT,
        contact_phone=PHONE,
        dni="30111002",
    )
    add_appointment(db_session, clinic["laura"], starts_at=datetime(2026, 3, 30, 11, 0), contact_phone=PHONE, dni="30111003")
    frozen_clock.set(datetime(2026, 3, 30, 11, 5))
    login(client, "recepcion")

    assert _whatsapp_links(client.get(DASHBOARD).text) == []


def test_the_appointments_list_offers_whatsapp(client, db_session, clinic):
    add_appointment(db_session, clinic["laura"], starts_at=MONDAY_9, contact_phone=PHONE)
    login(client, "recepcion")

    [(number, _message)] = _whatsapp_links(client.get(LIST).text)

    assert number == "5491155555555"


def test_confirming_from_a_whatsapp_link_is_audited_as_whatsapp(client, db_session, clinic):
    appointment = add_appointment(db_session, clinic["laura"], starts_at=MONDAY_9, contact_phone=PHONE)
    login(client, "recepcion")
    [(_number, message)] = _whatsapp_links(client.get(DASHBOARD).text)
    link = urlparse(CONFIRM_PATH.search(message).group(1))
    form = {key: values[0] for key, values in parse_qs(link.query).items()}

    page = client.get(f"{link.path}?{link.query}").text
    assert 'name="canal" value="whatsapp"' in page
    response = client.post(link.path, data=form, follow_redirects=False)

    assert response.status_code == 303
    db_session.expire_all()
    actors = db_session.scalars(
        select(AuditLog.actor).where(
            AuditLog.action == "appointment.attendance_confirmed", AuditLog.entity_id == str(appointment.id)
        )
    ).all()
    assert actors == ["patient:whatsapp"]

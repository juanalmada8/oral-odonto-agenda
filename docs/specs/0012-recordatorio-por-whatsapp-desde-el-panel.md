# 0012 · Recordatorio por WhatsApp desde el panel

**Estado:** Implementada · **Fecha:** diciembre de 2026

## Objetivo

Que recepción pueda recordarle un turno a un paciente por WhatsApp con un toque, desde su propio
celular o WhatsApp Web, sin escribir el mensaje. El mensaje trae el mismo link de confirmación que el
email (spec [0005](0005-confirmacion-del-paciente.md)): si el paciente confirma, el turno cambia solo en
el panel. No usa la API de WhatsApp de Meta, así que no tiene costo por mensaje ni requiere activar el
bot ([ADR 0003](../decisions/0003-lanzamiento-sin-sena-ni-whatsapp.md)).

## Fuera de alcance

- Mandar el mensaje automáticamente: lo envía una persona desde su WhatsApp. El automático sigue siendo
  el bot, que está apagado.
- Registrar si el mensaje se mandó: la app solo abre WhatsApp, no sabe si la persona tocó *Enviar*.
- Otros mensajes (cancelación, reprogramación, lista de espera): solo el recordatorio.

## Reglas

1. Cada turno **reservado o confirmado** que todavía no empezó y que tiene un celular de contacto muestra,
   en la agenda del resumen y en la lista de turnos, el botón **WhatsApp**.
2. El botón abre WhatsApp (`wa.me`) con el número del paciente y el mensaje escrito, en una pestaña nueva.
   La persona lo revisa y lo manda.
3. El mensaje saluda al paciente por su nombre y dice el consultorio, el día, la hora y la profesional.
   Si el consultorio tiene la dirección cargada, la incluye.
4. Si el paciente **todavía no confirmó**, el mensaje trae el link para confirmar o avisar que no va (el
   mismo del email, spec 0005). Si ya confirmó, es un recordatorio sin link de confirmación, con el link
   de su turno por si necesita cambiarlo.
5. El link de confirmación vale solo para ese horario, como el del email: si el turno se reprograma, el
   link viejo deja de confirmar.
6. Cuando el paciente confirma desde un link mandado por WhatsApp, el registro de auditoría lo anota como
   confirmado por WhatsApp, no por email. El panel muestra lo mismo que siempre: *Confirmó el paciente*.
7. Sin celular de contacto, o con el turno pendiente de seña, cancelado, vencido, atendido, ausente o ya
   empezado, no hay botón.

## Criterios de aceptación

| # | Criterio | Test |
| --- | --- | --- |
| 1 | Un turno reservado con celular muestra el botón con el número del paciente | `test_a_reserved_appointment_offers_whatsapp` |
| 2 | Sin confirmar: el mensaje trae nombre, día, hora, profesional y el link de confirmación válido | `test_the_message_carries_the_confirmation_link` |
| 3 | Ya confirmó el paciente: el mensaje no pide confirmar y trae el link del turno | `test_an_already_confirmed_patient_gets_a_plain_reminder` |
| 4 | Con dirección cargada, el mensaje la incluye | `test_the_message_includes_the_clinic_address` |
| 5 | Sin celular no hay botón | `test_no_phone_no_whatsapp_button` |
| 6 | Turno cancelado, pendiente de seña o ya empezado: no hay botón | `test_no_whatsapp_button_for_inactive_or_started_appointments` |
| 7 | La lista de turnos también ofrece el botón | `test_the_appointments_list_offers_whatsapp` |
| 8 | Confirmar desde un link de WhatsApp queda auditado como WhatsApp | `test_confirming_from_a_whatsapp_link_is_audited_as_whatsapp` |

## Casos límite y errores

- Un link de WhatsApp viejo (el turno se movió después) se comporta igual que un email viejo: muestra el
  horario nuevo y no confirma.
- Si el número no tiene WhatsApp, lo dice WhatsApp al abrirse; el panel no puede saberlo antes.

## Configuración

- `CLINIC_ADDRESS`: si está cargada, va en el mensaje. Sin valor por defecto.
- `PUBLIC_BASE_URL`: la base de los links del mensaje (la misma que la de los emails).

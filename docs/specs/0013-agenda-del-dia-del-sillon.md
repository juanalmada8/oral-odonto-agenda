# 0013 · La agenda del día, como el día del sillón

**Estado:** Implementada · **Fecha:** diciembre de 2026

## Objetivo

Que recepción vea de un vistazo cómo está el día del sillón: qué turnos hay, en qué estado y, sobre todo,
**qué huecos quedan libres** para ofrecer cuando un paciente llama. Hasta ahora el resumen mostraba una
tabla de turnos y los huecos había que deducirlos mirando las horas.

## Fuera de alcance

- La lista de turnos (`/app/appointments`): sigue siendo una tabla con filtros y búsqueda.
- Cargar un turno tocando un hueco: el hueco informa, el turno se carga como siempre.
- Una vista semanal o por columnas de profesional: hay un solo sillón (spec [0006](0006-un-solo-sillon.md)).

## Reglas

1. La agenda del resumen (`/app`) muestra el día en orden de hora, como una línea de tiempo: cada turno
   con su hora de inicio y de fin, paciente, motivo, profesional, estado, seña, origen y acciones.
2. Cada turno lleva a la izquierda una franja con el color de su estado. El estado sigue escrito al lado:
   el color nunca es la única señal.
3. Entre turnos, dentro del horario en que alguien atiende ese día, aparecen los **huecos libres**:
   *«Libre · 11:00 a 12:30 · 1 h 30»*. Sin filtro cuentan los horarios de todas las profesionales; con
   filtro, los de esa profesional.
4. Un hueco de menos de 15 minutos no se muestra. En un día pasado no hay huecos. Hoy, un hueco que ya
   terminó no se muestra.
5. Un hueco tiene en cuenta todo lo que ocupa el sillón, sea de quien sea. Cuando la agenda muestra solo a
   una profesional (por filtro o porque quien mira es profesional), los turnos de las demás que caen dentro
   de su horario aparecen como *«Sillón ocupado · {profesional} · 10:00 a 11:00»*, sin datos del paciente.
   Turnos seguidos de la misma profesional se muestran como un solo tramo.
6. Los turnos cancelados no ocupan lugar en la línea de tiempo: se listan debajo, bajo *«Cancelados»*.
   Los vencidos no se muestran, como hasta ahora.
7. Si el día no tiene turnos ni horario de atención, se ve *«No hay turnos ni horario de atención este
   día.»*; si tiene horario pero ningún turno, se ven solo los huecos.

## Criterios de aceptación

| # | Criterio | Test |
| --- | --- | --- |
| 1 | Los turnos del día aparecen en orden con hora de inicio y de fin | `test_the_agenda_lists_appointments_in_order_with_their_end` |
| 2 | Entre dos turnos, dentro del horario, se ve el hueco libre con su duración | `test_a_free_gap_between_appointments_is_shown` |
| 3 | Un hueco de menos de 15 minutos no se muestra | `test_gaps_under_15_minutes_are_hidden` |
| 4 | Un día pasado no muestra huecos | `test_a_past_day_shows_no_gaps` |
| 5 | Hoy, un hueco que ya terminó no se muestra | `test_today_a_gap_that_already_ended_is_hidden` |
| 6 | Filtrando por profesional, el turno de otra aparece como sillón ocupado sin el paciente | `test_another_professionals_appointment_shows_as_a_busy_chair` |
| 7 | Una profesional ve el sillón ocupado por otra, sin el paciente | `test_a_professional_sees_the_chair_busy_without_the_patient` |
| 8 | El sillón ocupado fuera del horario de la profesional no se muestra, y los turnos seguidos de otra se ven como un tramo | `test_busy_chair_is_merged_and_limited_to_the_professionals_hours` |
| 9 | Los cancelados van aparte y no tapan el hueco | `test_cancelled_appointments_are_listed_apart_and_free_the_gap` |
| 10 | Un día con horario y sin turnos muestra el hueco de todo el horario | `test_a_day_with_hours_and_no_appointments_is_all_free` |
| 11 | Un día sin turnos ni horario lo dice | `test_a_day_without_hours_or_appointments_says_so` |

## Casos límite y errores

- Un turno cargado fuera del horario de atención aparece igual en la línea de tiempo; simplemente no hay
  huecos a su alrededor.
- Una seña vencida libera el sillón: el hueco aparece aunque el turno todavía figure pendiente hasta que
  corra la tarea programada.

## Configuración

No tiene.

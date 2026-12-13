"""Default wording for the attendance (truancy) notification letters.

Used until an administrator saves their own version on the Attendance Letter Settings page
(stored in LetterTemplate). The tier 1 text covers the notices California Education Code
48260.5 requires in a first truancy notification; tiers 2 and 3 follow 48261 (second report)
and 48262/48263 (habitual truant, SARB referral). Have district counsel review the wording
before first use. It is a starting point, not legal advice.

Placeholders, filled in when a letter is printed:
  {parent_name} {student_name} {student_first_name} {student_id} {grade} {school_name}
  {school_year} {unexcused_count} {date} {principal_name} {district_name}
"""

DEFAULT_LETTERS = {
    (1, 'en'): {
        'title': 'Notification of Truancy',
        'body': """{date}

Dear {parent_name},

Our records show that {student_name} (student ID {student_id}, grade {grade}) has been absent from school without a valid excuse, or tardy more than 30 minutes, on {unexcused_count} days during the {school_year} school year. Under California Education Code section 48260, your child is now classified as truant.

California law (Education Code 48260.5) requires us to inform you that:

1. Your child is truant.
2. As the parent or guardian, you are obligated to compel your child's attendance at school.
3. A parent or guardian who fails to meet this obligation may be guilty of an infraction and subject to prosecution under Education Code sections 48290 to 48296.
4. Alternative educational programs are available in the district.
5. You have the right to meet with appropriate school personnel to discuss solutions to your child's truancy.
6. Your child may be subject to prosecution under Education Code section 48264.
7. Your child may be subject to suspension, restriction, or delay of their driving privilege under Vehicle Code section 13202.7.
8. It is recommended that you accompany your child to school and attend classes with them for one day.

Regular attendance is one of the strongest predictors of success in school. Please contact the school office to schedule a meeting so we can work together to support {student_first_name}.

Sincerely,

{principal_name}
{school_name}
{district_name}""",
    },
    (2, 'en'): {
        'title': 'Second Notification of Truancy',
        'body': """{date}

Dear {parent_name},

We previously notified you that {student_name} (student ID {student_id}, grade {grade}) was truant. Our records now show {unexcused_count} days of unexcused absence or tardiness of more than 30 minutes during the {school_year} school year. Under Education Code section 48261, your child has been reported as truant a second time.

Because the attendance problem has continued, your child may be assigned to an after-school or weekend study program, and the school may refer your family to the School Attendance Review Team or a similar intervention.

Please contact the school within five school days to schedule a conference. We want to understand what is keeping {student_first_name} from school and to agree on a plan that helps.

Sincerely,

{principal_name}
{school_name}
{district_name}""",
    },
    (3, 'en'): {
        'title': 'Notification of Habitual Truancy',
        'body': """{date}

Dear {parent_name},

{student_name} (student ID {student_id}, grade {grade}) has now been absent without a valid excuse, or tardy more than 30 minutes, on {unexcused_count} days during the {school_year} school year, and has been reported as truant three or more times. Under Education Code section 48262, your child is classified as a habitual truant.

Under Education Code section 48263, the school may refer your child to the School Attendance Review Board (SARB) or to the county probation department. SARB may require you and your child to attend a hearing and to follow its directions, and failure to do so may lead to a referral to the district attorney.

Please contact the school immediately to schedule a meeting. We remain committed to working with your family to get {student_first_name} back in school every day.

Sincerely,

{principal_name}
{school_name}
{district_name}""",
    },
    (1, 'es'): {
        'title': 'Notificación de Ausentismo Escolar',
        'body': """{date}

Estimado(a) {parent_name}:

Nuestros registros indican que {student_name} (número de estudiante {student_id}, grado {grade}) ha faltado a la escuela sin una justificación válida, o ha llegado con más de 30 minutos de retraso, en {unexcused_count} días durante el año escolar {school_year}. Según la sección 48260 del Código de Educación de California, su hijo(a) se considera ahora en situación de ausentismo escolar.

La ley de California (Código de Educación 48260.5) nos exige informarle que:

1. Su hijo(a) se encuentra en situación de ausentismo escolar.
2. Como padre, madre o tutor, usted tiene la obligación de hacer que su hijo(a) asista a la escuela.
3. El padre, la madre o el tutor que no cumpla con esta obligación puede ser culpable de una infracción y estar sujeto a enjuiciamiento según las secciones 48290 a 48296 del Código de Educación.
4. El distrito ofrece programas educativos alternativos.
5. Usted tiene derecho a reunirse con el personal escolar correspondiente para hablar sobre soluciones al ausentismo de su hijo(a).
6. Su hijo(a) puede estar sujeto(a) a enjuiciamiento según la sección 48264 del Código de Educación.
7. Su hijo(a) puede estar sujeto(a) a la suspensión, restricción o aplazamiento de su privilegio de conducir según la sección 13202.7 del Código de Vehículos.
8. Se recomienda que usted acompañe a su hijo(a) a la escuela y asista a clases con él o ella durante un día.

La asistencia regular es uno de los factores que más influyen en el éxito escolar. Por favor, comuníquese con la oficina de la escuela para programar una reunión y trabajar juntos para apoyar a {student_first_name}.

Atentamente,

{principal_name}
{school_name}
{district_name}""",
    },
    (2, 'es'): {
        'title': 'Segunda Notificación de Ausentismo Escolar',
        'body': """{date}

Estimado(a) {parent_name}:

Anteriormente le notificamos que {student_name} (número de estudiante {student_id}, grado {grade}) se encontraba en situación de ausentismo escolar. Nuestros registros muestran ahora {unexcused_count} días de ausencias injustificadas o retrasos de más de 30 minutos durante el año escolar {school_year}. Según la sección 48261 del Código de Educación, su hijo(a) ha sido reportado(a) por ausentismo por segunda vez.

Debido a que el problema de asistencia continúa, su hijo(a) podría ser asignado(a) a un programa de estudio después de clases o en fin de semana, y la escuela podría remitir a su familia al Equipo de Revisión de Asistencia Escolar o a una intervención similar.

Por favor, comuníquese con la escuela dentro de cinco días escolares para programar una reunión. Queremos entender qué está impidiendo que {student_first_name} asista a la escuela y acordar un plan que le ayude.

Atentamente,

{principal_name}
{school_name}
{district_name}""",
    },
    (3, 'es'): {
        'title': 'Notificación de Ausentismo Escolar Habitual',
        'body': """{date}

Estimado(a) {parent_name}:

{student_name} (número de estudiante {student_id}, grado {grade}) ha faltado a la escuela sin una justificación válida, o ha llegado con más de 30 minutos de retraso, en {unexcused_count} días durante el año escolar {school_year}, y ha sido reportado(a) por ausentismo tres o más veces. Según la sección 48262 del Código de Educación, su hijo(a) se considera en situación de ausentismo escolar habitual.

Según la sección 48263 del Código de Educación, la escuela puede remitir a su hijo(a) a la Junta de Revisión de Asistencia Escolar (SARB) o al departamento de libertad condicional del condado. La SARB puede exigir que usted y su hijo(a) asistan a una audiencia y sigan sus indicaciones; no hacerlo puede dar lugar a una remisión a la fiscalía.

Por favor, comuníquese con la escuela de inmediato para programar una reunión. Seguimos comprometidos a trabajar con su familia para que {student_first_name} asista a la escuela todos los días.

Atentamente,

{principal_name}
{school_name}
{district_name}""",
    },
}

LETTER_PLACEHOLDERS = [
    'parent_name', 'student_name', 'student_first_name', 'student_id', 'grade', 'school_name',
    'school_year', 'unexcused_count', 'date', 'principal_name', 'district_name',
]

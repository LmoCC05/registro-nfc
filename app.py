import argparse
import csv
import hashlib
import io
import os
import secrets
import threading
from datetime import date, time
from getpass import getpass
from pathlib import Path
from time import monotonic
from typing import Annotated, Literal
from uuid import UUID

import psycopg
import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from psycopg.rows import dict_row
from pwdlib import PasswordHash
from pydantic import AwareDatetime, BaseModel, Field, StringConstraints

ROOT = Path(__file__).resolve().parent


def load_env_file(path):
    """Carga las variables de un archivo .env (NOMBRE=valor) que no estén ya definidas.

    Así la aplicación y el puente usan el mismo NFC_LECTOR_TOKEN sin tener que
    definirlo a mano en cada terminal."""
    try:
        lines = path.read_text(encoding='utf-8-sig').splitlines()
    except FileNotFoundError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        name, value = line.split('=', 1)
        name, value = name.strip(), value.strip().strip('"').strip("'")
        if name and not os.environ.get(name):
            os.environ[name] = value


load_env_file(ROOT / '.env')
COOKIE = 'nfc_sesion'
ZONE = 'America/Santiago'
password_hash = PasswordHash.recommended()
app = FastAPI(title='Control de Acceso')
app.mount('/assets', StaticFiles(directory=ROOT / 'web'), name='assets')

ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
OptionalText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)]
Role = Literal['administrador', 'consulta']


def int_setting(name, default):
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        raise SystemExit(f'{name} debe ser un número entero.') from None
    if value < 1:
        raise SystemExit(f'{name} debe ser mayor que cero.')
    return value


BLOCK_DAY = int_setting('NFC_DIAS_BLOQUEO', 30)
UNLOCK_SECONDS = int_setting('NFC_SEGUNDOS_DESBLOQUEO', 5)
REPEAT_SECONDS = int_setting('NFC_SEGUNDOS_REPETICION', 30)
RULES = {'zone': ZONE, 'days': BLOCK_DAY}


def blocked_sql(alias):
    return (f'({alias}.ultimo_uso IS NOT NULL AND (now() AT TIME ZONE %(zone)s)::date'
            f' - ({alias}.ultimo_uso AT TIME ZONE %(zone)s)::date >= %(days)s::integer)')


def full_name(row):
    return ' '.join(part for part in (row['nombre'], row['apellido']) if part)


def connection():
    return psycopg.connect(
        host=os.getenv('PGHOST', '127.0.0.1'), port=os.getenv('PGPORT', '5432'),
        dbname=os.getenv('PGDATABASE', 'registro_nfc'), user=os.getenv('PGUSER', 'postgres'),
        connect_timeout=5, row_factory=dict_row,
    )


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def current_user(request: Request):
    token = request.cookies.get(COOKIE)
    if token:
        with connection() as db:
            user = db.execute('''
                SELECT u.usuario, u.rol FROM public.nfc_sesiones s
                JOIN public.nfc_usuarios u ON u.id = s.usuario_id
                WHERE s.token_hash = %s AND s.expira_en > now()
            ''', (digest(token),)).fetchone()
            if user:
                return user
    raise HTTPException(401, 'Inicia sesión para continuar.')


def administrator(user=Depends(current_user)):
    if user['rol'] != 'administrador':
        raise HTTPException(403, 'Esta acción requiere permisos de administrador.')
    return user


class Login(BaseModel):
    usuario: ShortText
    clave: str = Field(min_length=1, max_length=256)


PersonType = Literal['residente', 'visitante']


class Person(BaseModel):
    tipo: PersonType = 'residente'
    rut: ShortText
    nombre: ShortText
    apellido: OptionalText = ''
    departamento: OptionalText = ''


class PersonUpdate(BaseModel):
    tipo: PersonType | None = None
    rut: ShortText | None = None
    nombre: ShortText | None = None
    apellido: OptionalText | None = None
    departamento: OptionalText | None = None
    activa: bool | None = None


def normalize_rut(value):
    """Valida el dígito verificador y devuelve el RUT como 12.345.678-5."""
    clean = ''.join(c for c in value.upper() if c.isdigit() or c == 'K')
    body, check = clean[:-1], clean[-1:]
    if not body.isdigit() or not 1 <= len(body) <= 8:
        raise HTTPException(422, 'El RUT no es válido. Escríbelo con su dígito verificador, por ejemplo 12.345.678-5.')
    total, factor = 0, 2
    for digit in reversed(body):
        total += int(digit) * factor
        factor = 2 if factor == 7 else factor + 1
    expected = {11: '0', 10: 'K'}.get(11 - total % 11, str(11 - total % 11))
    if check != expected:
        raise HTTPException(422, 'El dígito verificador del RUT no coincide. Revisa el número.')
    return f'{int(body):,}'.replace(',', '.') + '-' + check


PERSON_COLUMNS = 'id, tipo, rut, nombre, apellido, departamento, activa'


class Card(BaseModel):
    identificador_nfc: ShortText
    persona_id: int | None = Field(default=None, gt=0)
    activa: bool = True


class CardUpdate(BaseModel):
    persona_id: int | None = Field(default=None, gt=0)
    activa: bool


class Reading(BaseModel):
    identificador_nfc: ShortText
    tipo: Literal['entrada', 'salida'] | None = None
    lector_id: ShortText
    evento_id: UUID
    ocurrido_en: AwareDatetime | None = None


class Enrollment(BaseModel):
    identificador_nfc: ShortText
    lector_id: ShortText


class WriteRequest(BaseModel):
    persona_id: int = Field(gt=0)


class WriteResult(BaseModel):
    identificador_nfc: ShortText
    lector_id: ShortText
    ok: bool
    # False cuando no se pudo grabar el nombre (DESFire, bancarias, bloqueadas o con clave):
    # la tarjeta se registra igual, solo por su UID.
    datos_grabados: bool = True


@app.get('/', include_in_schema=False)
def home():
    return FileResponse(ROOT / 'web' / 'index.html')


@app.post('/api/sesion')
def login(data: Login, request: Request, response: Response):
    with connection() as db:
        user = db.execute('SELECT * FROM public.nfc_usuarios WHERE usuario = %s',
                          (data.usuario.lower(),)).fetchone()
        if user is None or not password_hash.verify(data.clave, user['clave_hash']):
            raise HTTPException(401, 'Usuario o contraseña incorrectos.')
        token = secrets.token_urlsafe(32)
        db.execute('DELETE FROM public.nfc_sesiones WHERE expira_en <= now() OR token_hash = %s',
                   (digest(request.cookies.get(COOKIE, '')),))
        db.execute('''INSERT INTO public.nfc_sesiones (token_hash, usuario_id, expira_en)
                      VALUES (%s, %s, now() + interval '8 hours')''', (digest(token), user['id']))
    response.set_cookie(COOKIE, token, max_age=28800, httponly=True, samesite='strict',
                        secure=os.getenv('NFC_COOKIE_SECURE') == '1')
    return {'usuario': user['usuario'], 'rol': user['rol']}


@app.delete('/api/sesion', status_code=204)
def logout(request: Request, response: Response):
    token = request.cookies.get(COOKIE)
    if token:
        with connection() as db:
            db.execute('DELETE FROM public.nfc_sesiones WHERE token_hash = %s', (digest(token),))
    response.delete_cookie(COOKIE)


@app.get('/api/sesion')
def session(user=Depends(current_user)):
    return user


@app.get('/api/personas')
def people(_=Depends(current_user)):
    with connection() as db:
        return db.execute(f'SELECT {PERSON_COLUMNS} FROM public.personas ORDER BY nombre, apellido, id').fetchall()


@app.post('/api/personas', status_code=201)
def add_person(data: Person, _=Depends(administrator)):
    rut = normalize_rut(data.rut)
    try:
        with connection() as db:
            return db.execute(f'''INSERT INTO public.personas (tipo, rut, nombre, apellido, departamento)
                VALUES (%s, %s, %s, %s, %s) RETURNING {PERSON_COLUMNS}''',
                (data.tipo, rut, data.nombre, data.apellido, data.departamento)).fetchone()
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, f'Ya existe una persona con el RUT {rut}.') from None


@app.patch('/api/personas/{person_id}')
def update_person(person_id: int, data: PersonUpdate, _=Depends(administrator)):
    rut = normalize_rut(data.rut) if data.rut is not None else None
    try:
        with connection() as db:
            person = db.execute(f'''UPDATE public.personas
                SET tipo = COALESCE(%s, tipo), rut = COALESCE(%s, rut), nombre = COALESCE(%s, nombre),
                    apellido = COALESCE(%s, apellido), departamento = COALESCE(%s, departamento),
                    activa = COALESCE(%s, activa)
                WHERE id = %s RETURNING {PERSON_COLUMNS}''',
                (data.tipo, rut, data.nombre, data.apellido, data.departamento, data.activa, person_id)).fetchone()
            if person is None:
                raise HTTPException(404, 'La persona no existe.')
            if data.activa is False:
                db.execute('''UPDATE public.tarjetas SET activa = false, persona_id = NULL, ultimo_uso = NULL
                    WHERE persona_id = %s''', (person_id,))
            return person
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, f'Ya existe otra persona con el RUT {rut}.') from None


@app.delete('/api/personas/{person_id}', status_code=204)
def delete_person(person_id: int, _=Depends(administrator)):
    """Borra la persona, sus marcaciones y sus tarjetas. No se puede deshacer."""
    with connection() as db:
        if db.execute('SELECT 1 FROM public.personas WHERE id = %s FOR UPDATE', (person_id,)).fetchone() is None:
            raise HTTPException(404, 'La persona no existe.')
        db.execute('DELETE FROM public.registros WHERE persona_id = %s', (person_id,))
        # Una tarjeta que antes fue de otra persona conserva esas marcaciones: se retira en vez de borrarse.
        db.execute('''DELETE FROM public.tarjetas t WHERE t.persona_id = %s
            AND NOT EXISTS (SELECT 1 FROM public.registros r WHERE r.tarjeta_id = t.id)''', (person_id,))
        db.execute('''UPDATE public.tarjetas SET activa = false, persona_id = NULL, ultimo_uso = NULL
            WHERE persona_id = %s''', (person_id,))
        db.execute('DELETE FROM public.personas WHERE id = %s', (person_id,))
    with write_lock:
        if write_job and write_job['persona_id'] == person_id and write_view()['estado'] in ('esperando', 'escribiendo'):
            write_job.update(estado='cancelada', mensaje='Grabación cancelada: la persona fue eliminada.')


def require_active_assignee(db, person_id):
    if person_id is None:
        return
    person = db.execute('SELECT activa FROM public.personas WHERE id = %s FOR SHARE', (person_id,)).fetchone()
    if person is None:
        raise HTTPException(422, 'La persona indicada no existe.')
    if not person['activa']:
        raise HTTPException(409, 'La tarjeta solo se puede asignar a una persona activa.')


@app.get('/api/tarjetas')
def cards(_=Depends(administrator)):
    with connection() as db:
        return db.execute(f'''SELECT t.id, t.identificador_nfc, t.persona_id, t.activa, t.ultimo_uso,
                (t.ultimo_uso AT TIME ZONE %(zone)s)::date + %(days)s::integer AS bloqueo_el,
                {blocked_sql('t')} AS bloqueada
            FROM public.tarjetas t ORDER BY t.id DESC''', RULES).fetchall()


@app.post('/api/tarjetas', status_code=201)
def add_card(data: Card, _=Depends(administrator)):
    try:
        with connection() as db:
            require_active_assignee(db, data.persona_id)
            return db.execute('''INSERT INTO public.tarjetas (identificador_nfc, persona_id, activa)
                VALUES (%s, %s, %s) RETURNING id, identificador_nfc, persona_id, activa''',
                (data.identificador_nfc, data.persona_id, data.activa)).fetchone()
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, 'Ese identificador NFC ya existe.') from None


@app.patch('/api/tarjetas/{card_id}')
def update_card(card_id: int, data: CardUpdate, _=Depends(administrator)):
    with connection() as db:
        require_active_assignee(db, data.persona_id)
        row = db.execute('''UPDATE public.tarjetas
            SET ultimo_uso = CASE WHEN persona_id IS DISTINCT FROM %s::bigint THEN NULL ELSE ultimo_uso END,
                persona_id = %s, activa = %s
            WHERE id = %s RETURNING id, identificador_nfc, persona_id, activa''',
            (data.persona_id, data.persona_id, data.activa, card_id)).fetchone()
        if row is None:
            raise HTTPException(404, 'La tarjeta no existe.')
        return row


@app.post('/api/tarjetas/{card_id}/rehabilitar')
def reenable_card(card_id: int, _=Depends(administrator)):
    with connection() as db:
        row = db.execute('''UPDATE public.tarjetas SET ultimo_uso = NULL WHERE id = %s
            RETURNING id, identificador_nfc, persona_id, activa''', (card_id,)).fetchone()
        if row is None:
            raise HTTPException(404, 'La tarjeta no existe.')
        return row


def reader(request: Request):
    expected = os.getenv('NFC_LECTOR_TOKEN')
    supplied = request.headers.get('Authorization', '')
    if not expected or not secrets.compare_digest(supplied.encode(), f'Bearer {expected}'.encode()):
        raise HTTPException(401, 'Credencial del lector inválida.')


def opening(person, **result):
    return {'abrir': True, 'segundos': UNLOCK_SECONDS, 'persona': full_name(person), **result}


def replay(db, data):
    row = db.execute('''SELECT r.id, r.tipo, r.lector_id, r.ocurrido_en, t.identificador_nfc, p.nombre, p.apellido
        FROM public.registros r JOIN public.tarjetas t ON t.id = r.tarjeta_id
        JOIN public.personas p ON p.id = r.persona_id
        WHERE r.evento_id = %s''', (data.evento_id,)).fetchone()
    if row is None:
        return None
    if (row['lector_id'], row['identificador_nfc']) != (data.lector_id, data.identificador_nfc) or (
        data.tipo is not None and data.tipo != row['tipo']
    ) or (data.ocurrido_en is not None and data.ocurrido_en != row['ocurrido_en']):
        raise HTTPException(409, 'Ese evento ya se usó con otros datos.')
    return opening(row, id=row['id'], tipo=row['tipo'], duplicado=True, repetido=False)


def record_reading(data):
    with connection() as db:
        previous = replay(db, data)
        if previous:
            return previous
        card = db.execute(f'''SELECT t.id, t.persona_id, t.activa, p.nombre, p.apellido,
                {blocked_sql('t')} AS bloqueada
            FROM public.tarjetas t LEFT JOIN public.personas p ON p.id = t.persona_id
            WHERE t.identificador_nfc = %(nfc)s FOR NO KEY UPDATE OF t''',
            {**RULES, 'nfc': data.identificador_nfc}).fetchone()
        if card is None:
            raise HTTPException(404, 'Tarjeta desconocida.')
        if not card['activa'] or card['persona_id'] is None:
            raise HTTPException(409, 'La tarjeta debe estar activa y asignada a una persona.')
        if card['bloqueada']:
            raise HTTPException(409, f'La tarjeta está bloqueada por {BLOCK_DAY} días sin uso. '
                                     'Un administrador debe rehabilitarla.')
        moment = data.ocurrido_en
        tipo = data.tipo
        if tipo is None:
            last = db.execute('''SELECT id, tipo,
                    ocurrido_en >= COALESCE(%s::timestamptz, now()) - make_interval(secs => %s::integer) AS reciente
                FROM public.registros WHERE persona_id = %s
                ORDER BY ocurrido_en DESC, id DESC LIMIT 1''',
                (moment, REPEAT_SECONDS, card['persona_id'])).fetchone()
            if last and last['reciente']:
                db.execute('''UPDATE public.tarjetas SET ultimo_uso = GREATEST(ultimo_uso, COALESCE(%s::timestamptz, now()))
                    WHERE id = %s''', (moment, card['id']))
                return opening(card, id=last['id'], tipo=last['tipo'], duplicado=False, repetido=True)
            tipo = 'salida' if last and last['tipo'] == 'entrada' else 'entrada'
        row = db.execute('''INSERT INTO public.registros
            (persona_id, tarjeta_id, tipo, lector_id, evento_id, ocurrido_en)
            VALUES (%s, %s, %s, %s, %s, COALESCE(%s::timestamptz, now()))
            ON CONFLICT (evento_id) DO NOTHING RETURNING id, ocurrido_en''',
            (card['persona_id'], card['id'], tipo, data.lector_id, data.evento_id, moment)).fetchone()
        if row is None:
            return replay(db, data)
        db.execute('UPDATE public.tarjetas SET ultimo_uso = GREATEST(ultimo_uso, %s) WHERE id = %s',
                   (row['ocurrido_en'], card['id']))
        return opening(card, id=row['id'], tipo=tipo, duplicado=False, repetido=False)


# Grabación de tarjetas desde el panel: el administrador elige a la persona, el panel pide
# acercar una tarjeta y la siguiente lectura del lector graba los datos en vez de abrir.
WRITE_WAIT_SECONDS = 60
WRITE_CONFIRM_SECONDS = 15
write_lock = threading.Lock()
write_job = None


def write_view():
    """Estado de la grabación pendiente. Se llama con write_lock tomado."""
    job = write_job
    if job is None:
        return {'estado': 'inactiva'}
    if job['estado'] in ('esperando', 'escribiendo') and monotonic() > job['vence']:
        if job['estado'] == 'esperando':
            job.update(estado='expirada', mensaje='No se acercó ninguna tarjeta a tiempo. Vuelve a intentarlo.')
        else:
            job.update(estado='error', mensaje='El lector no confirmó la grabación. Vuelve a intentarlo.')
    return {'estado': job['estado'], 'persona': full_name(job), 'persona_id': job['persona_id'],
            'identificador_nfc': job['uid'], 'mensaje': job['mensaje'],
            'segundos_restantes': max(0, round(job['vence'] - monotonic()))}


@app.post('/api/grabacion')
def start_write(data: WriteRequest, _=Depends(administrator)):
    global write_job
    with connection() as db:
        person = db.execute('SELECT id, nombre, apellido, activa FROM public.personas WHERE id = %s',
                            (data.persona_id,)).fetchone()
    if person is None:
        raise HTTPException(404, 'La persona no existe.')
    if not person['activa']:
        raise HTTPException(409, 'Solo se pueden grabar tarjetas de personas activas.')
    with write_lock:
        write_job = {'persona_id': person['id'], 'nombre': person['nombre'], 'apellido': person['apellido'],
                     'estado': 'esperando', 'uid': None, 'mensaje': '', 'vence': monotonic() + WRITE_WAIT_SECONDS}
        return write_view()


@app.get('/api/grabacion')
def write_status(_=Depends(administrator)):
    with write_lock:
        return write_view()


@app.delete('/api/grabacion', status_code=204)
def cancel_write(_=Depends(administrator)):
    with write_lock:
        if write_job and write_view()['estado'] in ('esperando', 'escribiendo'):
            write_job.update(estado='cancelada', mensaje='Grabación cancelada.')


def claim_write(data):
    """Si hay una grabación esperando, la lectura se usa para grabar la tarjeta.

    Una tarjeta que ya pertenece a otra persona también se graba: al confirmar la grabación
    se libera de su dueño anterior y queda asignada desde cero a la persona nueva."""
    with write_lock:
        state = write_view()['estado'] if write_job else None
        retried = state == 'escribiendo' and write_job['uid'] == data.identificador_nfc
        if state != 'esperando' and not retried:
            return None
        write_job.update(estado='escribiendo', uid=data.identificador_nfc, vence=monotonic() + WRITE_CONFIRM_SECONDS)
        return {'abrir': False, 'grabar': True, 'rechazada': False, 'persona': full_name(write_job),
                'nombre': write_job['nombre'], 'apellido': write_job['apellido']}


@app.post('/api/registros')
def reader_record(data: Reading, _=Depends(reader)):
    return claim_write(data) or record_reading(data)


@app.post('/api/lector/grabacion')
def finish_write(data: WriteResult, _=Depends(reader)):
    with write_lock:
        if write_job is None or write_view()['estado'] != 'escribiendo' or write_job['uid'] != data.identificador_nfc:
            raise HTTPException(409, 'No hay una grabación pendiente para esa tarjeta.')
        if not data.ok:
            write_job.update(estado='error', mensaje='No se pudo escribir la tarjeta. Debe ser MIFARE Classic, '
                                                     'NTAG o Ultralight y mantenerse sobre el lector hasta que '
                                                     'se encienda el LED.')
            return write_view()
        try:
            with connection() as db:
                require_active_assignee(db, write_job['persona_id'])
                previous = db.execute('''SELECT p.id, p.nombre, p.apellido FROM public.tarjetas t
                    JOIN public.personas p ON p.id = t.persona_id
                    WHERE t.identificador_nfc = %s FOR NO KEY UPDATE OF t''', (data.identificador_nfc,)).fetchone()
                db.execute('''INSERT INTO public.tarjetas (identificador_nfc, persona_id, activa) VALUES (%s, %s, true)
                    ON CONFLICT (identificador_nfc) DO UPDATE SET activa = true, persona_id = EXCLUDED.persona_id,
                        ultimo_uso = CASE WHEN tarjetas.persona_id IS DISTINCT FROM EXCLUDED.persona_id
                                          THEN NULL ELSE tarjetas.ultimo_uso END''',
                           (data.identificador_nfc, write_job['persona_id']))
        except HTTPException as error:
            write_job.update(estado='error', mensaje=error.detail)
            return write_view()
        if data.datos_grabados:
            message = f'Tarjeta {data.identificador_nfc} grabada y asignada a {full_name(write_job)}.'
        else:
            message = (f'Tarjeta {data.identificador_nfc} asignada a {full_name(write_job)}. No se pudo grabar '
                       'el nombre (tipo no compatible, bloqueada o con clave), así que se reconoce solo por su UID.')
        if previous and previous['id'] != write_job['persona_id']:
            message += f' Se liberó de {full_name(previous)}; sus marcaciones anteriores se conservan.'
        write_job.update(estado='completada', mensaje=message)
        return write_view()


@app.post('/api/lector/enrolar')
def enroll(data: Enrollment, _=Depends(reader)):
    with connection() as db:
        created = db.execute('''INSERT INTO public.tarjetas (identificador_nfc) VALUES (%s)
            ON CONFLICT (identificador_nfc) DO NOTHING RETURNING id''', (data.identificador_nfc,)).fetchone()
        card = db.execute('''SELECT t.id, t.activa, t.persona_id, p.nombre, p.apellido
            FROM public.tarjetas t LEFT JOIN public.personas p ON p.id = t.persona_id
            WHERE t.identificador_nfc = %s''', (data.identificador_nfc,)).fetchone()
    if created:
        state = 'nueva'
    elif not card['activa']:
        state = 'inactiva'
    elif card['persona_id'] is None:
        state = 'sin_asignar'
    else:
        return {'tarjeta_id': card['id'], 'estado': 'asignada', 'nombre': card['nombre'], 'apellido': card['apellido']}
    return {'tarjeta_id': card['id'], 'estado': state, 'nombre': None, 'apellido': None}


def history(db, persona_id, desde, hasta, *, dia=None, hora=None, limit=None, offset=0):
    if dia is not None:
        desde = hasta = dia
    if desde and hasta and desde > hasta:
        raise HTTPException(422, 'La fecha desde debe ser anterior o igual a la fecha hasta.')
    if hora is not None:
        if hora.tzinfo is not None or hora.second or hora.microsecond:
            raise HTTPException(422, 'Indica la hora en formato HH:MM, en hora de Santiago.')
    return db.execute('''SELECT r.id, concat_ws(' ', p.nombre, NULLIF(p.apellido, '')) AS persona,
        p.rut, p.departamento, p.tipo AS tipo_persona, t.identificador_nfc, r.tipo,
        r.ocurrido_en AT TIME ZONE %s AS hora_santiago, r.lector_id
        FROM public.registros r JOIN public.personas p ON p.id = r.persona_id
        JOIN public.tarjetas t ON t.id = r.tarjeta_id
        WHERE (%s::bigint IS NULL OR r.persona_id = %s)
          AND (%s::date IS NULL OR r.ocurrido_en >= (%s::date::timestamp AT TIME ZONE %s))
          AND (%s::date IS NULL OR r.ocurrido_en < ((%s::date + 1)::timestamp AT TIME ZONE %s))
          AND (%s::time IS NULL OR date_trunc('minute', r.ocurrido_en AT TIME ZONE %s)::time = %s::time)
        ORDER BY r.ocurrido_en DESC, r.id DESC LIMIT %s OFFSET %s''',
        (ZONE, persona_id, persona_id, desde, desde, ZONE, hasta, hasta, ZONE, hora, ZONE, hora, limit, offset))


@app.get('/api/registros')
def records(persona_id: int | None = None, desde: date | None = None, hasta: date | None = None,
            dia: date | None = None, hora: time | None = None, pagina: int = 1, _=Depends(current_user)):
    if pagina < 1 or pagina > 1_000_000:
        raise HTTPException(422, 'Página fuera de rango.')
    with connection() as db:
        rows = history(db, persona_id, desde, hasta, dia=dia, hora=hora, limit=51, offset=(pagina - 1) * 50).fetchall()
    return {'registros': rows[:50], 'hay_mas': len(rows) > 50}


def spreadsheet_cell(value):
    if isinstance(value, str) and (
        value.startswith(('\t', '\r', '\n')) or value.lstrip().startswith(('=', '+', '-', '@'))
    ):
        return "'" + value
    return value


@app.get('/api/reportes/registros.csv')
def export(persona_id: int | None = None, desde: date | None = None, hasta: date | None = None,
           dia: date | None = None, hora: time | None = None, _=Depends(current_user)):
    output = io.StringIO(newline='')
    writer = csv.writer(output, delimiter=';')
    writer.writerow(['ID', 'Persona', 'RUT', 'Departamento', 'Tipo de persona', 'Tarjeta NFC', 'Movimiento',
                     'Hora de Santiago', 'Lector'])
    with connection() as db:
        for row in history(db, persona_id, desde, hasta, dia=dia, hora=hora):
            writer.writerow([spreadsheet_cell(value) for value in row.values()])
    return Response(output.getvalue().encode('utf-8-sig'), media_type='text/csv; charset=utf-8',
                    headers={'Content-Disposition': 'attachment; filename="registros-nfc.csv"', 'Cache-Control': 'no-store'})


def main():
    parser = argparse.ArgumentParser(description='Control de Acceso local')
    parser.add_argument('accion', choices=['iniciar', 'crear-usuario'])
    parser.add_argument('--usuario')
    parser.add_argument('--rol', choices=['administrador', 'consulta'], default='administrador')
    parser.add_argument('--primer-admin', action='store_true', help='Prepara la primera cuenta al iniciar.')
    args = parser.parse_args()
    if args.primer_admin and (args.accion != 'iniciar' or args.rol != 'administrador'):
        parser.error('--primer-admin se usa con iniciar y el rol administrador.')
    if not os.getenv('PGPASSWORD'):
        os.environ['PGPASSWORD'] = getpass('Contraseña de PostgreSQL: ')
    with connection() as db:
        db.execute((ROOT / 'autenticacion.sql').read_text(encoding='utf-8'))
        has_admin = db.execute("SELECT EXISTS (SELECT 1 FROM public.nfc_usuarios WHERE rol = 'administrador') AS existe").fetchone()['existe']
    if args.accion == 'crear-usuario' or (args.primer_admin and not has_admin):
        name = (args.usuario or input('Nombre de usuario: ')).strip().lower()
        if not 1 <= len(name) <= 120:
            parser.error('El nombre debe tener entre 1 y 120 caracteres.')
        secret = getpass('Contraseña de la cuenta (mínimo 12 caracteres): ')
        if not 12 <= len(secret) <= 256 or secret != getpass('Repite la contraseña: '):
            parser.error('La contraseña debe coincidir y tener entre 12 y 256 caracteres.')
        try:
            with connection() as db:
                db.execute('INSERT INTO public.nfc_usuarios (usuario, rol, clave_hash) VALUES (%s,%s,%s)',
                           (name, args.rol, password_hash.hash(secret)))
        except psycopg.errors.UniqueViolation:
            parser.error('Ese usuario ya existe.')
        print(f'Cuenta {name} creada con rol {args.rol}.')
    if args.accion == 'iniciar':
        if not os.getenv('NFC_LECTOR_TOKEN'):
            print('AVISO: NFC_LECTOR_TOKEN no está definido (ni en .env ni en la terminal). '
                  'El lector recibirá 401 y no podrá registrar pasadas ni grabar tarjetas.')
        uvicorn.run(app, host='127.0.0.1', port=8000)


if __name__ == '__main__':
    main()

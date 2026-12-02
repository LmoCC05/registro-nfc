import argparse
import csv
import hashlib
import io
import os
import secrets
from datetime import date, time
from getpass import getpass
from pathlib import Path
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
COOKIE = 'nfc_sesion'
ZONE = 'America/Santiago'
password_hash = PasswordHash.recommended()
app = FastAPI(title='Registro NFC')
app.mount('/assets', StaticFiles(directory=ROOT / 'web'), name='assets')

ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Role = Literal['administrador', 'consulta']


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


class Person(BaseModel):
    nombre: ShortText


class PersonStatus(BaseModel):
    activa: bool


class Card(BaseModel):
    identificador_nfc: ShortText
    persona_id: int | None = Field(default=None, gt=0)
    activa: bool = True


class CardUpdate(BaseModel):
    persona_id: int | None = Field(default=None, gt=0)
    activa: bool


class Reading(BaseModel):
    identificador_nfc: ShortText
    tipo: Literal['entrada', 'salida']
    lector_id: ShortText
    evento_id: UUID
    ocurrido_en: AwareDatetime | None = None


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
        return db.execute('SELECT id, nombre, activa FROM public.personas ORDER BY nombre, id').fetchall()


@app.post('/api/personas', status_code=201)
def add_person(data: Person, _=Depends(administrator)):
    with connection() as db:
        return db.execute('INSERT INTO public.personas (nombre) VALUES (%s) RETURNING id, nombre, activa',
                          (data.nombre,)).fetchone()


@app.patch('/api/personas/{person_id}')
def update_person_status(person_id: int, data: PersonStatus, _=Depends(administrator)):
    with connection() as db:
        person = db.execute('''UPDATE public.personas SET activa = %s WHERE id = %s
            RETURNING id, nombre, activa''', (data.activa, person_id)).fetchone()
        if person is None:
            raise HTTPException(404, 'La persona no existe.')
        if not data.activa:
            db.execute('UPDATE public.tarjetas SET activa = false, persona_id = NULL WHERE persona_id = %s',
                       (person_id,))
        return person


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
        return db.execute('SELECT id, identificador_nfc, persona_id, activa FROM public.tarjetas ORDER BY id').fetchall()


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
        row = db.execute('''UPDATE public.tarjetas SET persona_id = %s, activa = %s WHERE id = %s
            RETURNING id, identificador_nfc, persona_id, activa''',
            (data.persona_id, data.activa, card_id)).fetchone()
        if row is None:
            raise HTTPException(404, 'La tarjeta no existe.')
        return row


def replay(db, data):
    row = db.execute('''SELECT r.id, r.tipo, r.lector_id, r.ocurrido_en, t.identificador_nfc
        FROM public.registros r JOIN public.tarjetas t ON t.id = r.tarjeta_id
        WHERE r.evento_id = %s''', (data.evento_id,)).fetchone()
    if row is None:
        return None
    if (row['tipo'], row['lector_id'], row['identificador_nfc']) != (data.tipo, data.lector_id, data.identificador_nfc) or (
        data.ocurrido_en is not None and data.ocurrido_en != row['ocurrido_en']
    ):
        raise HTTPException(409, 'Ese evento ya se usó con otros datos.')
    return {'id': row['id'], 'duplicado': True}


def record_reading(data):
    with connection() as db:
        previous = replay(db, data)
        if previous:
            return previous
        card = db.execute('''SELECT id, persona_id, activa FROM public.tarjetas
            WHERE identificador_nfc = %s FOR SHARE''', (data.identificador_nfc,)).fetchone()
        if card is None:
            raise HTTPException(404, 'Tarjeta desconocida.')
        if not card['activa'] or card['persona_id'] is None:
            raise HTTPException(409, 'La tarjeta debe estar activa y asignada a una persona.')
        row = db.execute('''INSERT INTO public.registros
            (persona_id, tarjeta_id, tipo, lector_id, evento_id, ocurrido_en)
            VALUES (%s, %s, %s, %s, %s, COALESCE(%s::timestamptz, now()))
            ON CONFLICT (evento_id) DO NOTHING RETURNING id''',
            (card['persona_id'], card['id'], data.tipo, data.lector_id, data.evento_id, data.ocurrido_en)).fetchone()
        return {'id': row['id'], 'duplicado': False} if row else replay(db, data)


@app.post('/api/registros')
def reader_record(data: Reading, request: Request):
    expected = os.getenv('NFC_LECTOR_TOKEN')
    supplied = request.headers.get('Authorization', '')
    if expected is None or not secrets.compare_digest(supplied.encode(), f'Bearer {expected}'.encode()):
        raise HTTPException(401, 'Credencial del lector inválida.')
    return record_reading(data)


@app.post('/api/registros/simular')
def simulate(data: Reading, _=Depends(administrator)):
    return record_reading(data.model_copy(update={'lector_id': 'SIMULADOR'}))


def history(db, persona_id, desde, hasta, *, dia=None, hora=None, limit=None, offset=0):
    if dia is not None:
        desde = hasta = dia
    if desde and hasta and desde > hasta:
        raise HTTPException(422, 'La fecha desde debe ser anterior o igual a la fecha hasta.')
    if hora is not None:
        if hora.tzinfo is not None or hora.second or hora.microsecond:
            raise HTTPException(422, 'Indica la hora en formato HH:MM, en hora de Santiago.')
    return db.execute('''SELECT r.id, p.nombre AS persona, t.identificador_nfc, r.tipo,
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
    writer.writerow(['ID', 'Persona', 'Tarjeta NFC', 'Movimiento', 'Hora de Santiago', 'Lector'])
    with connection() as db:
        for row in history(db, persona_id, desde, hasta, dia=dia, hora=hora):
            writer.writerow([spreadsheet_cell(value) for value in row.values()])
    return Response(output.getvalue().encode('utf-8-sig'), media_type='text/csv; charset=utf-8',
                    headers={'Content-Disposition': 'attachment; filename="registros-nfc.csv"', 'Cache-Control': 'no-store'})


def main():
    parser = argparse.ArgumentParser(description='Registro NFC local')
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
        uvicorn.run(app, host='127.0.0.1', port=8000)


if __name__ == '__main__':
    main()

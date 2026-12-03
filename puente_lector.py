"""Puente entre el Arduino conectado por USB y la API de Control de Acceso.

El Arduino envía líneas que empiezan con '@' y el puente responde con otra línea:

  Arduino -> PC                PC -> Arduino
  @LEER <UID>                  @ABRIR <segundos> <entrada|salida>
                               @DENEGAR <DESCONOCIDA|INACTIVA|BLOQUEADA|RECHAZADA>
                               @GRABAR <apellido>|<nombre>   (el panel pidió grabar esta tarjeta)
                               @GRABAR_RECHAZADA             (la tarjeta es de otra persona)
                               @SIN_SERVIDOR
  @GRABADO <UID>               (sin respuesta: el puente avisa al servidor)
  @GRABAR_ERROR <UID>          (sin respuesta: el puente avisa al servidor)
  @GRABADO_SIN_DATOS <UID>     (sin respuesta: tarjeta sin memoria grabable, se registra por UID)
  @REG <UID>                   @REG_OK <apellido>|<nombre>
                               @REG_PENDIENTE
                               @REG_INACTIVA
                               @SIN_SERVIDOR

Las demás líneas del Arduino se muestran en la consola como registro.
"""
import argparse
import json
import os
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

import serial

RETRIES = 2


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


def log(text):
    print(f'{datetime.now():%Y-%m-%d %H:%M:%S}  {text}', flush=True)


def card_text(value):
    """Texto apto para grabar en la tarjeta: ASCII imprimible, sin '|', máximo 30 caracteres."""
    text = unicodedata.normalize('NFKD', value or '').encode('ascii', 'ignore').decode()
    text = ''.join(c for c in text if 32 <= ord(c) <= 126 and c != '|')
    return text.strip()[:30]


class Api:
    def __init__(self, server, token, reader_id):
        self.server = server.rstrip('/')
        self.token = token
        self.reader_id = reader_id

    def post(self, path, body):
        """Devuelve (status, datos). status None significa que no hubo respuesta del servidor."""
        request = urllib.request.Request(
            f'{self.server}{path}', data=json.dumps(body).encode(), method='POST',
            headers={'Content-Type': 'application/json', 'Authorization': f'Bearer {self.token}'})
        for attempt in range(RETRIES):
            try:
                # Dos intentos deben caber en los 3 s que el Arduino espera la respuesta.
                with urllib.request.urlopen(request, timeout=1.2) as response:
                    return response.status, json.load(response)
            except urllib.error.HTTPError as error:
                try:
                    detail = json.load(error).get('detail', '')
                except (ValueError, AttributeError):
                    detail = ''
                return error.code, {'detail': detail}
            except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
                log(f'Sin respuesta del servidor ({error}); intento {attempt + 1} de {RETRIES}.')
                time.sleep(0.3)
        return None, {}

    def read(self, uid):
        # El mismo evento_id en el reintento evita registrar dos veces la misma pasada.
        status, data = self.post('/api/registros', {
            'identificador_nfc': uid, 'lector_id': self.reader_id, 'evento_id': str(uuid.uuid4())})
        if status == 200 and data.get('grabar'):
            surname, name = card_text(data['apellido']), card_text(data['nombre'])
            log(f'{uid}: el panel pidió grabar los datos de {name} {surname}.')
            return f'@GRABAR {surname}|{name}'
        if status == 200 and data.get('rechazada'):
            log(f'{uid}: grabación rechazada. {data.get("mensaje", "")}')
            return '@GRABAR_RECHAZADA'
        if status == 200:
            log(f'{uid}: {data["tipo"]} de {data["persona"]}{" (pasada repetida)" if data.get("repetido") else ""}.')
            return f'@ABRIR {data["segundos"]} {data["tipo"]}'
        if status in (404, 409, 422):
            detail = str(data.get('detail', ''))
            code = {404: 'DESCONOCIDA', 422: 'RECHAZADA'}.get(status)
            code = code or ('BLOQUEADA' if 'bloqueada' in detail.lower() else 'INACTIVA')
            log(f'{uid}: denegada ({detail or code}).')
            return f'@DENEGAR {code}'
        if status == 401:
            log('El servidor rechazó la credencial del lector: revisa NFC_LECTOR_TOKEN en ambos lados.')
        elif status is not None:
            log(f'Respuesta inesperada del servidor: {status} {data}.')
        return '@SIN_SERVIDOR'

    def written(self, uid, ok, data_written=True):
        status, data = self.post('/api/lector/grabacion', {'identificador_nfc': uid, 'lector_id': self.reader_id,
                                                           'ok': ok, 'datos_grabados': data_written})
        if status == 200:
            log(f'{uid}: {data.get("mensaje", "")}')
        else:
            log(f'{uid}: el servidor no aceptó el resultado de la grabación ({status} {data.get("detail", "")}).')

    def enroll(self, uid):
        status, data = self.post('/api/lector/enrolar', {'identificador_nfc': uid, 'lector_id': self.reader_id})
        if status != 200:
            if status == 401:
                log('El servidor rechazó la credencial del lector: revisa NFC_LECTOR_TOKEN en ambos lados.')
            return '@SIN_SERVIDOR'
        state = data['estado']
        if state == 'asignada':
            surname, name = card_text(data['apellido']), card_text(data['nombre'])
            log(f'{uid}: registro de {name} {surname}; el Arduino grabará los datos en la tarjeta.')
            return f'@REG_OK {surname}|{name}'
        if state == 'inactiva':
            log(f'{uid}: la tarjeta está retirada. Actívala en el panel antes de registrarla.')
            return '@REG_INACTIVA'
        log(f'{uid}: tarjeta {"nueva" if state == "nueva" else "sin asignar"}. '
            'Asígnala a una persona en el panel y vuelve a pasarla en modo registro.')
        return '@REG_PENDIENTE'


def handle(line, api):
    command, _, uid = line.partition(' ')
    uid = uid.strip().upper()
    if not uid or not all(c in '0123456789ABCDEF' for c in uid):
        log(f'Línea ignorada: {line!r}')
        return None
    if command == '@LEER':
        return api.read(uid)
    if command == '@REG':
        return api.enroll(uid)
    if command in ('@GRABADO', '@GRABAR_ERROR', '@GRABADO_SIN_DATOS'):
        api.written(uid, command != '@GRABAR_ERROR', command != '@GRABADO_SIN_DATOS')
        return None
    log(f'Comando desconocido: {line!r}')
    return None


def run(port, baud, api):
    with serial.Serial(port, baud, timeout=0.2) as device:
        time.sleep(2)  # El UNO se reinicia al abrir el puerto.
        device.reset_input_buffer()
        log(f'Conectado a {port}. Esperando lecturas...')
        while True:
            raw = device.readline()
            if not raw:
                continue
            line = raw.decode('ascii', 'replace').strip()
            if not line.startswith('@'):
                if line:
                    log(f'[arduino] {line}')
                continue
            reply = handle(line, api)
            if reply:
                device.write((reply + '\n').encode('ascii'))


def main():
    parser = argparse.ArgumentParser(description='Puente USB entre el lector Arduino y Control de Acceso')
    parser.add_argument('--puerto', required=True, help='Puerto serie del Arduino, por ejemplo COM3.')
    parser.add_argument('--baudios', type=int, default=9600)
    parser.add_argument('--servidor', default='http://127.0.0.1:8000')
    parser.add_argument('--lector', default='ASCENSOR', help='Nombre del lector en el historial.')
    args = parser.parse_args()
    load_env_file(Path(__file__).resolve().parent / '.env')
    token = os.getenv('NFC_LECTOR_TOKEN')
    if not token:
        parser.error('Define NFC_LECTOR_TOKEN en el archivo .env (o en la terminal) con el mismo valor que usa el servidor.')
    api = Api(args.servidor, token, args.lector)
    while True:
        try:
            run(args.puerto, args.baudios, api)
        except serial.SerialException as error:
            log(f'No se pudo usar {args.puerto} ({error}). Reintento en 3 segundos...')
            time.sleep(3)
        except KeyboardInterrupt:
            log('Puente detenido.')
            return


if __name__ == '__main__':
    main()

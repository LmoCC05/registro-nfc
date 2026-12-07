"""Puente entre los lectores (Arduino UNO por USB, ESP32 por WiFi) y la API de Control de Acceso.

El lector envía líneas que empiezan con '@' y el puente responde con otra línea:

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

Por WiFi (--udp) se usan los mismos comandos dentro de datagramas UDP firmados con
HMAC-SHA256 y la clave NFC_CLAVE_ESP32, que el PC y el ESP32 comparten:

  <firma> NFC1 <lector> <sesion> <n> <comando>      ESP32 -> PC
  <firma> NFC1R <lector> <sesion> <n> <respuesta>   PC -> ESP32

<firma> son los primeros 32 caracteres hexadecimales del HMAC del resto de la línea.
  - '@BUSCAR <reto>' (sesion '-', n 0) se envía por broadcast al iniciar. El puente
    responde '@AQUI <sesion> <reto>' y así el ESP32 conoce la IP del PC.
  - Cada comando de la sesión lleva un n mayor que el anterior. Un reintento con el mismo n
    recibe la misma respuesta sin volver a consultar al servidor; un n menor se descarta.
  - '@GRABADO', '@GRABAR_ERROR' y '@GRABADO_SIN_DATOS' reciben '@OK' como confirmación.
  - '@LOG <texto>' con n 0 solo se muestra en la consola, sin respuesta.
  - Si la sesión no existe (por ejemplo, porque el puente se reinició), la respuesta es
    '@SESION_INVALIDA' y el ESP32 vuelve a buscar el puente.
"""
import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import threading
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
        unreadable = 0
        while True:
            raw = device.readline()
            if not raw:
                continue
            line = raw.decode('ascii', 'replace').strip()
            if '�' in line:
                # Velocidad distinta o una placa que no es el UNO (por ejemplo, el ESP32).
                unreadable += 1
                if unreadable == 3:
                    log(f'{port} entrega datos ilegibles. Si es el ESP32, no uses --puerto: '
                        'se comunica por WiFi, inicia el puente con --udp. Si es el UNO, revisa --baudios.')
                continue
            if not line.startswith('@'):
                if line:
                    log(f'[arduino] {line}')
                continue
            reply = handle(line, api)
            if reply:
                device.write((reply + '\n').encode('ascii'))


def run_serial_forever(port, baud, api):
    while True:
        try:
            run(port, baud, api)
        except serial.SerialException as error:
            log(f'No se pudo usar {port} ({error}). Reintento en 3 segundos...')
            time.sleep(3)


PROTOCOL = 'NFC1'
VALID_READER = re.compile(r'[A-Za-z0-9_-]{1,40}')
VALID_TOKEN = re.compile(r'[0-9a-f]{1,32}')
MAX_SESSIONS = 1000


def sign(key, text):
    return hmac.new(key, text.encode('ascii'), hashlib.sha256).hexdigest()[:32]


class UdpBridge:
    """Atiende a los lectores ESP32 que se conectan por WiFi (ver el protocolo al inicio)."""

    def __init__(self, key, server, token):
        self.key = key
        self.server = server
        self.token = token
        self.apis = {}
        self.sessions = {}  # sesion -> {'lector', 'n', 'respuesta', 'ip'}
        self.last_warning = 0.0

    def api(self, reader):
        if reader not in self.apis:
            self.apis[reader] = Api(self.server, self.token, reader)
        return self.apis[reader]

    def warn(self, text):
        # Un equipo mal configurado puede enviar muchos paquetes: un aviso cada 30 s basta.
        if time.monotonic() - self.last_warning > 30:
            self.last_warning = time.monotonic()
            log(text)

    def reply(self, sock, address, reader, session, number, text):
        body = f'{PROTOCOL}R {reader} {session} {number} {text}'
        sock.sendto(f'{sign(self.key, body)} {body}'.encode('ascii'), address)

    def process(self, sock, data, address):
        """Procesa un datagrama. Devuelve la respuesta enviada (o None) para facilitar las pruebas."""
        try:
            text = data.decode('ascii').strip()
        except UnicodeDecodeError:
            return None
        signature, _, body = text.partition(' ')
        if not hmac.compare_digest(signature.lower(), sign(self.key, body)):
            self.warn(f'Paquete UDP con firma inválida desde {address[0]}: '
                      'revisa que NFC_CLAVE_ESP32 sea igual en el .env y en secretos.h del ESP32.')
            return None
        parts = body.split(' ', 4)
        if len(parts) != 5 or parts[0] != PROTOCOL or not parts[3].isdigit():
            return None
        _, reader, session, number, command = parts
        number = int(number)
        if not VALID_READER.fullmatch(reader):
            return None

        if command.startswith('@BUSCAR ') and session == '-' and number == 0:
            challenge = command[8:].strip()
            if not VALID_TOKEN.fullmatch(challenge):
                return None
            new = secrets.token_hex(8)
            if len(self.sessions) >= MAX_SESSIONS:
                self.sessions.pop(next(iter(self.sessions)))
            self.sessions[new] = {'lector': reader, 'n': 0, 'respuesta': None, 'ip': address[0]}
            log(f'[{reader}] Lector conectado por WiFi desde {address[0]}.')
            answer = f'@AQUI {new} {challenge}'
            self.reply(sock, address, reader, '-', 0, answer)
            return answer

        state = self.sessions.get(session)
        if state is None or state['lector'] != reader:
            self.reply(sock, address, reader, session, number, '@SESION_INVALIDA')
            return '@SESION_INVALIDA'
        if state['ip'] != address[0]:
            log(f'[{reader}] El lector ahora usa la IP {address[0]}.')
            state['ip'] = address[0]

        if number == 0:
            if command.startswith('@LOG '):
                log(f'[{reader}] {command[5:]}')
            return None
        if number == state['n'] and state['respuesta'] is not None:
            # Reintento: la respuesta anterior se perdió en la red.
            self.reply(sock, address, reader, session, number, state['respuesta'])
            return state['respuesta']
        if number <= state['n']:
            return None

        state['n'], state['respuesta'] = number, None
        answer = handle(command, self.api(reader)) or '@OK'
        state['respuesta'] = answer
        self.reply(sock, address, reader, session, number, answer)
        return answer

    def serve(self, port):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            try:
                sock.bind(('0.0.0.0', port))
            except OSError as error:
                raise SystemExit(f'No se pudo abrir el puerto UDP {port} ({error}). '
                                 '¿Hay otro puente abierto?') from None
            sock.settimeout(0.5)  # permite detener el puente con Ctrl+C
            log(f'Esperando lectores ESP32 por WiFi en el puerto UDP {port}...')
            while True:
                try:
                    data, address = sock.recvfrom(1024)
                except socket.timeout:
                    continue
                except ConnectionResetError:
                    continue  # Windows avisa así que un envío anterior no llegó; se ignora.
                self.process(sock, data, address)


def main():
    parser = argparse.ArgumentParser(description='Puente entre los lectores NFC (USB o WiFi) y Control de Acceso')
    parser.add_argument('--puerto', help='Puerto serie del Arduino UNO, por ejemplo COM3.')
    parser.add_argument('--baudios', type=int, default=9600)
    parser.add_argument('--servidor', default='http://127.0.0.1:8000')
    parser.add_argument('--lector', default='ASCENSOR', help='Nombre del lector USB en el historial.')
    parser.add_argument('--udp', action='store_true', help='Atender también a los lectores ESP32 por WiFi.')
    parser.add_argument('--puerto-udp', type=int, default=5005)
    args = parser.parse_args()
    if not args.puerto and not args.udp:
        parser.error('Indica --puerto COMx para el Arduino UNO, --udp para el ESP32 por WiFi, o ambos.')
    load_env_file(Path(__file__).resolve().parent / '.env')
    token = os.getenv('NFC_LECTOR_TOKEN')
    if not token:
        parser.error('Define NFC_LECTOR_TOKEN en el archivo .env (o en la terminal) con el mismo valor que usa el servidor.')
    key = os.getenv('NFC_CLAVE_ESP32', '')
    if args.udp and len(key) < 16:
        parser.error('Para --udp define NFC_CLAVE_ESP32 en el archivo .env (al menos 16 caracteres), '
                     'con el mismo valor que CLAVE_PUENTE en secretos.h del ESP32.')
    try:
        if args.puerto and args.udp:
            threading.Thread(target=run_serial_forever, daemon=True,
                             args=(args.puerto, args.baudios, Api(args.servidor, token, args.lector))).start()
        if args.udp:
            UdpBridge(key.encode(), args.servidor, token).serve(args.puerto_udp)
        else:
            run_serial_forever(args.puerto, args.baudios, Api(args.servidor, token, args.lector))
    except KeyboardInterrupt:
        log('Puente detenido.')


if __name__ == '__main__':
    main()

# Control de Acceso

Control de acceso NFC para la botonera de un ascensor. Un lector RC522 con un relé mantiene la botonera bloqueada y la habilita 5 segundos al pasar una tarjeta válida. El lector puede ser un Arduino UNO conectado por USB o un ESP32 conectado por WiFi, y ambos pueden funcionar a la vez. En el PC, `puente_lector.py` recibe las lecturas y consulta la aplicación local en Python y FastAPI. El panel web permite administrar personas y tarjetas, consultar el historial y exportarlo a CSV. PostgreSQL guarda los datos. `crear_registro_nfc.sql` es el script de instalación del esquema.

## Ejecutar desde VS Code

Abre esta carpeta y usa la terminal PowerShell integrada. Si aún no existe el entorno `.venv`, créalo e instala las dependencias.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Con PostgreSQL activo, crea la base y sus tablas una sola vez con `psql`. Si `psql` no está en el PATH, usa la ruta completa, por ejemplo `C:\Program Files\PostgreSQL\17\bin\psql.exe`.

```powershell
psql -U postgres -f crear_registro_nfc.sql
```

Después registra tu primera cuenta. La terminal pedirá la contraseña de PostgreSQL y después te permitirá elegir la contraseña de la aplicación. Los caracteres de las contraseñas quedan ocultos al escribir. Cada vez que inicia, el comando aplica `autenticacion.sql`: crea las tablas de autenticación si faltan y agrega las columnas nuevas (`apellido`, `rut`, `departamento` y `tipo` en personas, y `ultimo_uso` en tarjetas) a una base existente.

```powershell
.\.venv\Scripts\python.exe app.py iniciar --primer-admin --usuario admin
```

Abre [el panel local](http://127.0.0.1:8000/) e inicia sesión con la cuenta de la aplicación. El servidor solo escucha en este equipo. Detén el servidor con `Ctrl+C`.

El rol `administrador` puede registrar y eliminar personas, grabar, asignar y desactivar tarjetas. Para crear una cuenta que solo vea el historial y descargue CSV, ejecuta `.\.venv\Scripts\python.exe app.py crear-usuario --rol consulta`.

En el historial puedes combinar los filtros de persona, rango de fechas (desde y hasta) y hora. La hora coincide con el minuto completo en horario de Santiago. El CSV descarga todas las filas que coinciden con los filtros aplicados.

En **Personas y tarjetas**, cada persona tiene tipo (residente o visitante), RUT, nombre, apellido y departamento. El RUT se valida con su dígito verificador, se guarda con el formato `12.345.678-5` y no puede repetirse. Usa **Editar** para corregir sus datos. **Eliminar** borra a la persona, sus tarjetas y todas sus marcaciones del historial; no se puede deshacer, así que descarga el CSV antes si necesitas conservar ese registro. Para un cambio de tarjeta, usa **Retirar tarjeta** en la anterior y **Grabar tarjeta** en la persona para registrar la nueva.

## Reglas de acceso

- **Entrada y salida automáticas.** El lector del ascensor no indica el movimiento: la primera pasada de una persona es una entrada, la siguiente una salida, y así sucesivamente.
- **Pasada repetida.** Si la misma persona vuelve a pasar la tarjeta dentro de 30 segundos (por ejemplo, porque no alcanzó a elegir el piso), la botonera se abre otra vez, pero no se crea un movimiento nuevo. Pasados los 30 segundos, la siguiente pasada se registra como el movimiento contrario (salida después de una entrada).
- **Bloqueo por inactividad.** El plazo parte con el primer uso y cada uso lo renueva. Si la tarjeta pasa 29 días sin usarse, el día 30 (en horario de Santiago) deja de abrir. El panel muestra la fecha de bloqueo de cada tarjeta y el botón **Rehabilitar**, que reinicia el plazo hasta el próximo uso. Al asignar la tarjeta a otra persona, el plazo también se reinicia.

Estos valores se ajustan con variables de entorno antes de iniciar la aplicación: `NFC_DIAS_BLOQUEO` (30), `NFC_SEGUNDOS_DESBLOQUEO` (5) y `NFC_SEGUNDOS_REPETICION` (30).

## Lector del ascensor (Arduino UNO)

El sketch está en [arduino/lector_ascensor](arduino/lector_ascensor/lector_ascensor.ino) y necesita la biblioteca **MFRC522** (de GithubCommunity), instalable desde el gestor de bibliotecas del IDE de Arduino.

| Componente | Pin del UNO |
|---|---|
| RC522: SDA (SS), SCK, MOSI, MISO, RST | D10, D13, D11, D12, D9 (alimentación en 3,3 V) |
| Botón de registro (a GND) | D8 |
| LED verde / LED rojo (con resistencia) | D7 / D6 |
| Entrada del módulo relé | D5 |

El contacto del relé se intercala en el cable común de la botonera. Esa conexión la debe hacer o validar la empresa mantenedora del ascensor. La mayoría de los módulos de relé se activan con `LOW`; si el tuyo se activa con `HIGH`, cambia `RELE_ACTIVO` y `RELE_REPOSO` al inicio del sketch.

**Uso normal.** Al pasar una tarjeta, el Arduino consulta al servidor a través del puente. Si el acceso es válido, activa el relé por 5 segundos y enciende el LED verde. Si el servidor rechaza la tarjeta, enciende el LED rojo.

**Tarjetas compatibles.** Cualquier tarjeta se registra y se reconoce por su UID. El nombre solo se graba en MIFARE Classic 1K/4K (bloques 1 y 4) y NTAG213/215/216 / MIFARE Ultralight (páginas 4 a 15). Si no se puede grabar el nombre (DESFire, bancarias, celulares, o NTAG/Ultralight bloqueadas o protegidas con clave), la tarjeta queda registrada igual, solo por su UID; el panel lo indica con «se reconoce solo por su UID». Cada lectura muestra en la consola del puente el tipo de tarjeta y su SAK, y cuando una NTAG/Ultralight rechaza la escritura, el puente muestra su modelo, los bits de bloqueo y desde qué página exige clave. Si una tarjeta se queda sobre el lector, no se vuelve a procesar hasta retirarla.

**Registrar persona y tarjeta desde el panel.** En **Personas y tarjetas**, completa tipo, RUT, nombre, apellido y departamento, y presiona **Registrar y escanear tarjeta**, o usa **Grabar tarjeta** en una persona existente. El panel pide acercar la tarjeta durante 60 segundos. La siguiente tarjeta que pase por el lector no abre la botonera: el Arduino graba en ella el apellido y el nombre, guarda su UID en la lista local y el panel la deja asignada a esa persona. Si la tarjeta ya pertenecía a otra persona, se libera de ella y queda asignada desde cero a la persona nueva, con el plazo de inactividad reiniciado. Las marcaciones anteriores siguen a nombre de quien las hizo. Si cancelas o se acaba el tiempo, la persona queda registrada sin tarjeta y puedes usar **Grabar tarjeta** más tarde.

**Modo registro con el botón.** También puedes registrar desde el lector. Presiona el botón (se encienden los dos LED) y pasa una tarjeta compatible:

1. Si la tarjeta es nueva, queda agregada en el panel sin asignar y los dos LED se encienden 2 segundos. Asígnala a una persona en el panel.
2. Vuelve a presionar el botón y pasa la tarjeta. El Arduino graba el apellido y el nombre en la tarjeta (sin tildes, máximo 30 caracteres cada uno en MIFARE Classic y 24 en NTAG/Ultralight) y guarda el UID en su lista local.

Si cambias el nombre de una persona en el panel, repite el paso 2 para actualizar los datos grabados.

**Sin servidor.** Si el puente o el servidor no responden en 3 segundos, el Arduino usa la lista local de su EEPROM. Las tarjetas autorizadas por el servidor se agregan solas a esa lista y las rechazadas se quitan. Las pasadas sin servidor no quedan en el historial ni aplican la regla de inactividad. La EEPROM del UNO guarda hasta 92 tarjetas; el servidor no tiene límite.

### Puente USB

Con la aplicación corriendo, abre otra terminal en esta carpeta y usa el puerto COM que muestra el IDE de Arduino. Cierra el monitor serie del IDE, porque el puente necesita el puerto.

```powershell
.\.venv\Scripts\python.exe puente_lector.py --puerto COM3 --lector ASCENSOR
```

La aplicación y el puente leen `NFC_LECTOR_TOKEN` del archivo `.env` de esta carpeta (una línea `NFC_LECTOR_TOKEN=un-valor-secreto-largo`), así que no hace falta definirlo en cada terminal. Si la variable ya está definida en la terminal, se usa esa. Si al iniciar la aplicación aparece el aviso de que falta el token, o el servidor responde `401 Unauthorized` a `POST /api/registros`, revisa que el `.env` exista y que no haya un valor distinto definido en la terminal.

El puente muestra en la consola cada lectura y los mensajes del Arduino. Si se desconecta el USB, reintenta cada 3 segundos.

## Lector del ascensor (ESP32 por WiFi)

El sketch está en [arduino/lector_ascensor_esp32](arduino/lector_ascensor_esp32/lector_ascensor_esp32.ino). Funciona igual que el del UNO (relé, LED, botón de registro, grabación desde el panel y lista local sin servidor), pero se comunica con el puente por WiFi. En el historial aparece como lector `ESP32`; el nombre se cambia en `LECTOR_ID`, al inicio del sketch.

| Componente | Pin del ESP32 |
|---|---|
| RC522: SDA (SS), SCK, MOSI, MISO, RST | GPIO 5, 18, 23, 19, 22 (alimentación en 3V3, IRQ sin conectar) |
| Botón de registro (a GND) | GPIO 32 |
| LED verde / LED rojo (con resistencia) | GPIO 25 / GPIO 33 |
| Entrada del módulo relé | GPIO 26 |

**Preparar el PC y el ESP32 (una sola vez).**

1. Instala el driver USB de la placa si Windows no le asigna un puerto COM. La placa usada lleva un chip CP2102, cuyo driver es el *CP210x USB to UART Bridge VCP* de Silicon Labs.
2. En el IDE de Arduino, agrega el soporte de placas ESP32 de Espressif (versión 3.3) y la biblioteca **MFRC522**.
3. Agrega al `.env` del PC una clave compartida larga, por ejemplo `NFC_CLAVE_ESP32=` seguida de 48 caracteres al azar. Puedes generarla con `.\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_hex(24))"`.
4. En la carpeta del sketch, copia `secretos.h.ejemplo` como `secretos.h` y completa la red WiFi, su clave y `CLAVE_PUENTE` con el mismo valor de `NFC_CLAVE_ESP32`. `secretos.h` no se sube a GitHub.
5. Carga el sketch con la placa **ESP32 Dev Module**, **Flash Mode: DIO** y **Flash Frequency: 40MHz**. Con el modo QIO predeterminado, algunas placas se reinician sin parar (`Failed to set QIE bit`).

**Usar.** Con la aplicación corriendo, inicia el puente con `--udp`. Si también usas el UNO, agrega `--puerto` con el puerto del UNO en el mismo comando. No uses `--puerto` con el puerto COM del ESP32: su USB solo sirve para alimentarlo y cargar el sketch, y abrir ese puerto lo reinicia. Ejecuta un solo puente a la vez, porque solo uno puede escuchar el puerto UDP 5005.

```powershell
.\.venv\Scripts\python.exe puente_lector.py --udp
```

```powershell
.\.venv\Scripts\python.exe puente_lector.py --puerto COM3 --udp
```

Al conectarse al WiFi, el ESP32 busca el puente en la red por broadcast y la consola del puente muestra `Lector conectado por WiFi`. Si el PC cambia de IP, el ESP32 lo vuelve a buscar solo. Si la red bloquea el broadcast, define la IP del PC en `IP_PUENTE` en `secretos.h`. El PC y el ESP32 deben estar en la misma red, y el firewall de Windows debe permitir que Python reciba UDP en el puerto 5005; Windows lo pregunta la primera vez que se abre el puente.

Cada mensaje va firmado con `NFC_CLAVE_ESP32` y lleva un número que no se repite, así que otro equipo de la red no puede abrir la botonera ni repetir una lectura anterior. Si la clave no coincide, la consola del puente lo avisa. Si el puente no responde en unos 3 segundos, el ESP32 usa su lista local, igual que el UNO. La lista local guarda hasta 300 tarjetas y conserva las que tenía el sketch anterior del ESP32.

## Contrato del lector

El puente usa `POST /api/registros` con JSON y `Authorization: Bearer <token-del-lector>`. Define un valor secreto en `NFC_LECTOR_TOKEN`, en el archivo `.env` o como variable de entorno. Sin esa variable, o si está vacía, el endpoint rechaza las lecturas externas.

```json
{
  "identificador_nfc": "04A1B2C3",
  "lector_id": "ASCENSOR",
  "evento_id": "cb543242-30bc-4987-9f4e-7245ece88010"
}
```

`tipo` es opcional: si se omite, el servidor aplica la alternancia y la ventana de 30 segundos; si se envía (`entrada` o `salida`), se usa tal cual. `ocurrido_en` también es opcional y, si se omite, PostgreSQL usa la hora de recepción. El lector debe generar un UUID por evento y reutilizar el mismo UUID y los mismos datos al reintentar. Una lectura válida responde `abrir: true`, `segundos`, `tipo`, `persona`, `duplicado` y `repetido`. La API devuelve `duplicado: true` si ya recibió el evento, `404` si la tarjeta no existe y `409` si está inactiva, sin asignar, bloqueada por inactividad o si el evento se reutiliza con datos distintos.

`POST /api/lector/enrolar` recibe `identificador_nfc` y `lector_id` con la misma credencial. Crea la tarjeta si no existe y responde su `estado`: `nueva`, `sin_asignar`, `inactiva` o `asignada` (con `nombre` y `apellido`).

La documentación interactiva está en [la página de la API](http://127.0.0.1:8000/docs).

El modo local usa PostgreSQL en `127.0.0.1:5432`, con la base `registro_nfc` y el usuario `postgres`. Se pueden ajustar `PGHOST`, `PGPORT`, `PGDATABASE` y `PGUSER` desde la terminal. Mantén el servicio en modo local hasta definir el despliegue, el acceso del lector y las credenciales del servicio.

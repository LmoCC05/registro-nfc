// Lector NFC del ascensor para Control de Acceso (Arduino UNO + RC522 + relé).
//
// Funcionamiento normal: al pasar una tarjeta, el Arduino envía "@LEER <UID>" por USB.
// El puente del PC (puente_lector.py) consulta al servidor y responde:
//   @ABRIR <segundos> <tipo>   -> activa el relé de la botonera durante esos segundos
//   @DENEGAR <motivo>          -> no abre y quita la tarjeta de la lista local
//   @SIN_SERVIDOR (o silencio) -> usa la lista local de la EEPROM
//   @GRABAR <apellido>|<nombre> -> el panel pidió grabar esta tarjeta: la graba, no abre,
//                                  y avisa con "@GRABADO <UID>" o "@GRABAR_ERROR <UID>".
//                                  Si la tarjeta no tiene memoria grabable (DESFire, bancarias,
//                                  celulares) o está bloqueada / protegida con clave, avisa
//                                  "@GRABADO_SIN_DATOS <UID>": queda registrada solo por su UID.
//
// Modo registro (botón): la siguiente tarjeta se envía como "@REG <UID>".
//   @REG_OK <apellido>|<nombre> -> graba los datos en la tarjeta y guarda el UID en la EEPROM
//   @REG_PENDIENTE              -> la tarjeta quedó en el panel; asígnala y vuelve a registrarla
//   @REG_INACTIVA               -> la tarjeta está retirada en el panel
//
// Tarjetas compatibles para grabar: MIFARE Classic 1K/4K (bloques 1 y 4, como la versión
// anterior) y NTAG / MIFARE Ultralight (páginas 4-9 y 10-15, hasta 24 caracteres por campo).
// Cualquier tarjeta se puede leer y registrar por su UID.

#include <SPI.h>
#include <MFRC522.h>
#include <EEPROM.h>

// Pines
#define SS_PIN 10
#define RST_PIN 9
#define BOTON 8
#define LED_VERDE 7
#define LED_ROJO 6
#define RELE 5

// La mayoría de los módulos de relé de 1 canal se activan con LOW.
// Si el tuyo se activa con HIGH, cambia estos dos valores.
const byte RELE_ACTIVO = LOW;
const byte RELE_REPOSO = HIGH;

// Tiempos
const unsigned long ESPERA_RESPUESTA_MS = 3000;  // espera máxima por el puente
const unsigned long SEGUNDOS_SIN_SERVIDOR = 5;  // apertura con la lista local
const unsigned long DURACION_LEDS_MS = 2000;
const unsigned long PAUSA_ENTRE_LECTURAS_MS = 1000;
const unsigned long TIEMPO_RETIRO_MS = 2500;  // la misma tarjeta se ignora hasta retirarla

// Configuración EEPROM (igual que la versión anterior, mantiene los UID ya guardados)
const int INICIO = 2;
const int TAM_REGISTRO = 11;

// Páginas de usuario en NTAG / Ultralight (4 bytes por página, 6 páginas por campo)
const byte PAGINA_APELLIDO = 4;
const byte PAGINA_NOMBRE = 10;
const byte PAGINAS_CAMPO = 6;

MFRC522 rfid(SS_PIN, RST_PIN);
MFRC522::MIFARE_Key key;

bool modoRegistro = false;
bool estadoAnterior = HIGH;

bool releAbierto = false;
unsigned long releInicio = 0;
unsigned long releDuracion = 0;

bool ledsEncendidos = false;
unsigned long ledsInicio = 0;

unsigned long ultimaLectura = 0;
unsigned long ultimaVista = 0;
char uidAnterior[21] = "";

char uidTexto[21];   // hasta 10 bytes en hexadecimal
char respuesta[72];  // "@REG_OK " + 30 + "|" + 30

// ==============================
// CONFIGURACION INICIAL
// ==============================

void setup() {

  Serial.begin(9600);

  SPI.begin();
  rfid.PCD_Init();

  pinMode(BOTON, INPUT_PULLUP);
  pinMode(LED_VERDE, OUTPUT);
  pinMode(LED_ROJO, OUTPUT);
  pinMode(RELE, OUTPUT);

  digitalWrite(RELE, RELE_REPOSO);
  digitalWrite(LED_VERDE, LOW);
  digitalWrite(LED_ROJO, LOW);

  estadoAnterior = digitalRead(BOTON);

  for (byte i = 0; i < 6; i++) {
    key.keyByte[i] = 0xFF;
  }

  iniciarEEPROM();

  Serial.println(F("=========================="));
  Serial.println(F("LECTOR NFC DEL ASCENSOR"));
  Serial.println(F("=========================="));
  Serial.print(F("Tarjetas en lista local: "));
  Serial.println(contarUsuarios());
  Serial.println(F("Esperando tarjeta..."));
}

// ==============================
// PROGRAMA PRINCIPAL
// ==============================

void loop() {

  actualizarSalidas();
  revisarBoton();

  if (millis() - ultimaLectura < PAUSA_ENTRE_LECTURAS_MS) return;

  // Esperar tarjeta
  if (!rfid.PICC_IsNewCardPresent()) return;
  if (!rfid.PICC_ReadCardSerial()) return;

  ultimaLectura = millis();
  prepararUID();

  // Una tarjeta que se queda sobre el lector (por ejemplo, después de un error de
  // escritura) vuelve a detectarse; no se procesa otra vez hasta retirarla.
  bool mismaTarjeta = strcmp(uidTexto, uidAnterior) == 0 &&
                      millis() - ultimaVista < TIEMPO_RETIRO_MS;
  ultimaVista = millis();

  if (mismaTarjeta) {
    rfid.PICC_HaltA();
    rfid.PCD_StopCrypto1();
    return;
  }

  strcpy(uidAnterior, uidTexto);

  Serial.print(F("UID: "));
  Serial.print(uidTexto);
  Serial.print(F(" - "));
  Serial.print(rfid.PICC_GetTypeName(rfid.PICC_GetType(rfid.uid.sak)));
  Serial.print(F(" (SAK "));
  Serial.print(rfid.uid.sak, HEX);
  Serial.println(F(")"));

  if (modoRegistro) {
    modoRegistro = false;
    registrarUsuario();
    Serial.println(F("MODO LECTURA ACTIVADO"));
  } else {
    leerTarjeta();
  }

  // Finalizar comunicacion RFID
  rfid.PICC_HaltA();
  rfid.PCD_StopCrypto1();

  // La espera por el puente puede tardar; el plazo de retiro cuenta desde aquí.
  ultimaVista = millis();
}

// ==============================
// BOTON DE REGISTRO
// ==============================

void revisarBoton() {

  bool estadoBoton = digitalRead(BOTON);

  if (estadoBoton == LOW && estadoAnterior == HIGH) {

    delay(30);

    if (digitalRead(BOTON) == LOW) {

      modoRegistro = !modoRegistro;

      if (modoRegistro) {
        Serial.println(F("MODO REGISTRO ACTIVADO: acerque la tarjeta"));
        mostrarLeds(HIGH, HIGH);
      } else {
        Serial.println(F("REGISTRO CANCELADO"));
        mostrarLeds(LOW, LOW);
      }
    }
  }

  estadoAnterior = digitalRead(BOTON);
}

// ==============================
// RELE Y LEDS (sin bloquear el programa)
// ==============================

void abrirBotonera(unsigned long segundos) {

  digitalWrite(RELE, RELE_ACTIVO);
  releAbierto = true;
  releInicio = millis();
  releDuracion = segundos * 1000UL;

  Serial.print(F("BOTONERA HABILITADA POR "));
  Serial.print(segundos);
  Serial.println(F(" s"));
}

void mostrarLeds(byte verde, byte rojo) {

  digitalWrite(LED_VERDE, verde);
  digitalWrite(LED_ROJO, rojo);
  ledsEncendidos = true;
  ledsInicio = millis();
}

void actualizarSalidas() {

  if (releAbierto && millis() - releInicio >= releDuracion) {
    digitalWrite(RELE, RELE_REPOSO);
    releAbierto = false;
    Serial.println(F("BOTONERA BLOQUEADA"));
  }

  // En modo registro los dos LED quedan encendidos hasta pasar la tarjeta.
  if (ledsEncendidos && !modoRegistro && millis() - ledsInicio >= DURACION_LEDS_MS) {
    digitalWrite(LED_VERDE, LOW);
    digitalWrite(LED_ROJO, LOW);
    ledsEncendidos = false;
  }
}

// ==============================
// COMUNICACION CON EL PUENTE
// ==============================

void prepararUID() {

  const char hex[] = "0123456789ABCDEF";
  byte n = 0;

  for (byte i = 0; i < rfid.uid.size && i < 10; i++) {
    uidTexto[n++] = hex[rfid.uid.uidByte[i] >> 4];
    uidTexto[n++] = hex[rfid.uid.uidByte[i] & 0x0F];
  }

  uidTexto[n] = '\0';
}

// Envía un comando y espera una línea que empiece con '@'.
// Devuelve false si el puente no responde a tiempo.
bool consultar(const __FlashStringHelper* comando) {

  while (Serial.available()) Serial.read();

  Serial.print(comando);
  Serial.println(uidTexto);

  unsigned long inicio = millis();
  byte n = 0;

  while (millis() - inicio < ESPERA_RESPUESTA_MS) {

    actualizarSalidas();

    while (Serial.available()) {

      char c = Serial.read();

      if (c == '\r') continue;

      if (c == '\n') {
        respuesta[n] = '\0';
        if (n > 0 && respuesta[0] == '@') return true;
        n = 0;
        continue;
      }

      if (n < sizeof(respuesta) - 1) {
        respuesta[n++] = c;
      }
    }
  }

  respuesta[0] = '\0';
  return false;
}

bool empiezaCon(const char* texto, const char* prefijo) {
  return strncmp(texto, prefijo, strlen(prefijo)) == 0;
}

// ==============================
// LEER TARJETA Y VERIFICAR ACCESO
// ==============================

void leerTarjeta() {

  bool hayRespuesta = consultar(F("@LEER "));

  if (hayRespuesta && empiezaCon(respuesta, "@ABRIR ")) {

    // Formato: @ABRIR <segundos> <tipo>
    unsigned long segundos = strtoul(respuesta + 7, NULL, 10);
    if (segundos == 0) segundos = SEGUNDOS_SIN_SERVIDOR;

    const char* tipo = strchr(respuesta + 7, ' ');
    Serial.print(F("ACCESO PERMITIDO"));
    if (tipo) {
      Serial.print(F(" -"));
      Serial.print(tipo);
    }
    Serial.println();

    // Mantiene la lista local al día para cuando no haya servidor.
    guardarAutorizado();

    abrirBotonera(segundos);
    mostrarLeds(HIGH, LOW);
    return;
  }

  if (hayRespuesta && empiezaCon(respuesta, "@GRABAR ")) {

    // El panel pidió grabar esta tarjeta: no se abre la botonera.
    if (!esGrabable()) {
      Serial.println(F("TARJETA SIN MEMORIA GRABABLE: se registra solo por su UID"));
      guardarAutorizado();
      Serial.print(F("@GRABADO_SIN_DATOS "));
      Serial.println(uidTexto);
      mostrarLeds(HIGH, LOW);
      return;
    }

    Serial.println(F("GRABANDO DATOS DESDE EL PANEL - no retire la tarjeta"));

    // El nombre grabado es solo informativo: si no se puede grabar, la tarjeta
    // queda registrada igual por su UID.
    guardarAutorizado();

    if (grabarDatos(respuesta + 8)) {
      Serial.println(F("DATOS GRABADOS CORRECTAMENTE"));
      Serial.print(F("@GRABADO "));
    } else {
      Serial.println(F("NO SE PUDO GRABAR EL NOMBRE: la tarjeta se registra solo por su UID"));
      Serial.print(F("@GRABADO_SIN_DATOS "));
    }

    Serial.println(uidTexto);
    mostrarLeds(HIGH, LOW);
    return;
  }

  if (hayRespuesta && empiezaCon(respuesta, "@GRABAR_RECHAZADA")) {
    Serial.println(F("GRABACION RECHAZADA: la tarjeta pertenece a otra persona"));
    mostrarLeds(LOW, HIGH);
    return;
  }

  if (hayRespuesta && empiezaCon(respuesta, "@DENEGAR")) {

    Serial.print(F("ACCESO DENEGADO:"));
    Serial.println(respuesta + 8);

    // El servidor la rechazó: ya no debe abrir sin servidor.
    eliminarAutorizado();

    mostrarLeds(LOW, HIGH);
    return;
  }

  // Sin servidor: se usa la lista local de la EEPROM.
  Serial.println(F("SIN SERVIDOR: se usa la lista local"));

  if (buscarUID() < 0) {
    Serial.println(F("TARJETA NO REGISTRADA - ACCESO DENEGADO"));
    mostrarLeds(LOW, HIGH);
    return;
  }

  String nombre;
  String apellido;

  if (leerDatos(nombre, apellido)) {
    Serial.print(F("Nombre: "));
    Serial.print(nombre);
    Serial.print(F(" "));
    Serial.println(apellido);
  }

  Serial.println(F("ACCESO PERMITIDO (lista local)"));
  abrirBotonera(SEGUNDOS_SIN_SERVIDOR);
  mostrarLeds(HIGH, LOW);
}

// ==============================
// REGISTRAR TARJETA
// ==============================

void registrarUsuario() {

  Serial.println(F("REGISTRANDO TARJETA - no la retire"));

  if (!consultar(F("@REG "))) {
    Serial.println(F("SIN SERVIDOR: no se puede registrar ahora"));
    mostrarLeds(LOW, HIGH);
    return;
  }

  if (empiezaCon(respuesta, "@REG_PENDIENTE")) {
    Serial.println(F("TARJETA AGREGADA AL PANEL: asignela a una persona y vuelva a registrarla"));
    mostrarLeds(HIGH, HIGH);
    return;
  }

  if (empiezaCon(respuesta, "@REG_INACTIVA")) {
    Serial.println(F("TARJETA RETIRADA: activela en el panel antes de registrarla"));
    mostrarLeds(LOW, HIGH);
    return;
  }

  if (!empiezaCon(respuesta, "@REG_OK ")) {
    Serial.println(F("SIN SERVIDOR: no se puede registrar ahora"));
    mostrarLeds(LOW, HIGH);
    return;
  }

  // Formato: @REG_OK <apellido>|<nombre>
  if (!esGrabable()) {
    Serial.println(F("TARJETA SIN MEMORIA GRABABLE: se guarda solo su UID"));
  } else if (grabarDatos(respuesta + 8)) {
    Serial.println(F("DATOS GRABADOS CORRECTAMENTE"));
  } else {
    Serial.println(F("NO SE PUDO GRABAR EL NOMBRE: se guarda solo su UID"));
  }

  if (guardarAutorizado()) {
    Serial.print(F("UID GUARDADO EN EEPROM. Total en lista local: "));
    Serial.println(contarUsuarios());
    mostrarLeds(HIGH, LOW);
  } else {
    Serial.println(F("ERROR: MEMORIA LLENA O UID INVALIDO"));
    mostrarLeds(LOW, HIGH);
  }
}

// Graba "<apellido>|<nombre>" en la tarjeta.
// MIFARE Classic: bloques 1 y 4, como la versión anterior.
// NTAG / Ultralight: páginas 4-9 (apellido) y 10-15 (nombre), 24 bytes cada campo.
bool grabarDatos(char* datos) {

  bool classic = esMifareClassic();

  if (!esGrabable()) {
    return false;
  }

  byte apellido[32];
  byte nombre[32];
  char* separador = strchr(datos, '|');

  if (separador == NULL) {
    Serial.println(F("RESPUESTA INVALIDA DEL PUENTE"));
    return false;
  }

  *separador = '\0';
  copiarCampo(apellido, datos);
  copiarCampo(nombre, separador + 1);

  if (classic) {
    return escribirCampo(1, apellido) && escribirCampo(4, nombre);
  }

  return escribirPaginas(PAGINA_APELLIDO, apellido) && escribirPaginas(PAGINA_NOMBRE, nombre);
}

// Lee nombre y apellido grabados, según el tipo de tarjeta.
bool leerDatos(String &nombre, String &apellido) {

  if (esMifareClassic()) {
    return leerCampo(4, nombre) && leerCampo(1, apellido);
  }

  if (esUltralight()) {
    return leerPaginas(PAGINA_NOMBRE, nombre) && leerPaginas(PAGINA_APELLIDO, apellido);
  }

  return false;
}

// Copia hasta 30 caracteres y rellena con espacios, como la versión anterior.
void copiarCampo(byte* destino, const char* texto) {

  memset(destino, ' ', 32);

  for (byte i = 0; i < 30 && texto[i] != '\0'; i++) {
    destino[i] = texto[i];
  }
}

// Tarjetas en las que este lector puede grabar apellido y nombre.
bool esGrabable() {
  return esMifareClassic() || esUltralight();
}

// NTAG213/215/216 y MIFARE Ultralight responden con el mismo tipo (SAK 0x00).
bool esUltralight() {
  return rfid.PICC_GetType(rfid.uid.sak) == MFRC522::PICC_TYPE_MIFARE_UL;
}

bool esMifareClassic() {

  MFRC522::PICC_Type tipo = rfid.PICC_GetType(rfid.uid.sak);

  return tipo == MFRC522::PICC_TYPE_MIFARE_1K ||
         tipo == MFRC522::PICC_TYPE_MIFARE_4K;
}

// ==============================
// EEPROM: LISTA LOCAL DE TARJETAS
// ==============================

void iniciarEEPROM() {

  if (EEPROM.read(0) != 0x52 ||
      EEPROM.read(1) != 0x46) {

    for (int dir = INICIO;
         dir + TAM_REGISTRO <= EEPROM.length();
         dir += TAM_REGISTRO) {

      EEPROM.update(dir, 0);
    }

    EEPROM.update(0, 0x52);
    EEPROM.update(1, 0x46);
  }
}

int contarUsuarios() {

  int cantidad = 0;

  for (int dir = INICIO;
       dir + TAM_REGISTRO <= EEPROM.length();
       dir += TAM_REGISTRO) {

    byte longitud = EEPROM.read(dir);

    if (longitud == 4 ||
        longitud == 7 ||
        longitud == 10) {

      cantidad++;
    }
  }

  return cantidad;
}

// Devuelve la dirección del UID leído en la EEPROM, o -1 si no está.
int buscarUID() {

  for (int dir = INICIO;
       dir + TAM_REGISTRO <= EEPROM.length();
       dir += TAM_REGISTRO) {

    if (EEPROM.read(dir) != rfid.uid.size) {
      continue;
    }

    bool coincide = true;

    for (byte i = 0; i < rfid.uid.size; i++) {

      if (EEPROM.read(dir + 1 + i) != rfid.uid.uidByte[i]) {
        coincide = false;
        break;
      }
    }

    if (coincide) {
      return dir;
    }
  }

  return -1;
}

bool guardarAutorizado() {

  byte longitud = rfid.uid.size;

  if (longitud != 4 &&
      longitud != 7 &&
      longitud != 10) {

    return false;
  }

  // Evitar registros duplicados
  if (buscarUID() >= 0) {
    return true;
  }

  for (int dir = INICIO;
       dir + TAM_REGISTRO <= EEPROM.length();
       dir += TAM_REGISTRO) {

    if (EEPROM.read(dir) == 0) {

      for (byte i = 0; i < longitud; i++) {
        EEPROM.update(dir + 1 + i, rfid.uid.uidByte[i]);
      }

      EEPROM.update(dir, longitud);

      return true;
    }
  }

  return false;
}

void eliminarAutorizado() {

  int dir = buscarUID();

  if (dir >= 0) {
    EEPROM.update(dir, 0);
    Serial.println(F("UID QUITADO DE LA LISTA LOCAL"));
  }
}

// ==============================
// LECTURA Y ESCRITURA EN LA TARJETA
// ==============================

bool autenticar(byte bloque) {

  MFRC522::StatusCode estado;

  estado = rfid.PCD_Authenticate(
    MFRC522::PICC_CMD_MF_AUTH_KEY_A,
    bloque,
    &key,
    &rfid.uid
  );

  return estado == MFRC522::STATUS_OK;
}

bool escribirCampo(byte bloque, byte* datos) {

  if (!autenticar(bloque)) {
    Serial.print(F("FALLO LA CLAVE DEL BLOQUE "));
    Serial.print(bloque);
    Serial.println(F(" (la tarjeta no usa la clave de fabrica FFFFFFFFFFFF)"));
    return false;
  }

  for (byte i = 0; i < 2; i++) {

    MFRC522::StatusCode estado = rfid.MIFARE_Write(bloque + i, datos + i * 16, 16);

    if (estado != MFRC522::STATUS_OK) {
      Serial.print(F("FALLO AL ESCRIBIR EL BLOQUE "));
      Serial.print(bloque + i);
      Serial.print(F(": "));
      Serial.println(rfid.GetStatusCodeName(estado));
      return false;
    }
  }

  return true;
}

bool leerCampo(byte bloque, String &texto) {

  if (!autenticar(bloque)) {
    return false;
  }

  texto = "";

  for (byte b = bloque; b <= bloque + 1; b++) {

    byte buffer[18];
    byte longitud = sizeof(buffer);

    if (rfid.MIFARE_Read(b, buffer, &longitud) != MFRC522::STATUS_OK) {
      return false;
    }

    for (byte i = 0; i < 16; i++) {
      if (buffer[i] >= 32 && buffer[i] <= 126) {
        texto += (char)buffer[i];
      }
    }
  }

  texto.trim();

  return true;
}

// NTAG / Ultralight: escribe 24 bytes (6 páginas de 4 bytes) desde la página indicada.
bool escribirPaginas(byte pagina, byte* datos) {

  for (byte i = 0; i < PAGINAS_CAMPO; i++) {

    MFRC522::StatusCode estado = rfid.MIFARE_Ultralight_Write(pagina + i, datos + i * 4, 4);

    if (estado != MFRC522::STATUS_OK) {
      Serial.print(F("FALLO AL ESCRIBIR LA PAGINA "));
      Serial.print(pagina + i);
      Serial.print(F(": "));
      Serial.println(rfid.GetStatusCodeName(estado));
      diagnosticarUltralight();
      return false;
    }
  }

  return true;
}

// NTAG / Ultralight: lee 24 bytes desde la página indicada (cada lectura trae 4 páginas).
bool leerPaginas(byte pagina, String &texto) {

  texto = "";
  byte leidos = 0;

  while (leidos < PAGINAS_CAMPO * 4) {

    byte buffer[18];
    byte longitud = sizeof(buffer);

    if (rfid.MIFARE_Read(pagina + leidos / 4, buffer, &longitud) != MFRC522::STATUS_OK) {
      return false;
    }

    for (byte i = 0; i < 16 && leidos < PAGINAS_CAMPO * 4; i++, leidos++) {
      if (buffer[i] >= 32 && buffer[i] <= 126) {
        texto += (char)buffer[i];
      }
    }
  }

  texto.trim();

  return true;
}

// ==============================
// DIAGNOSTICO DE NTAG / ULTRALIGHT
// ==============================

// Después de un error la tarjeta queda en reposo: se despierta y se vuelve a seleccionar.
bool reactivarTarjeta() {

  byte atqa[2];
  byte largo = sizeof(atqa);

  rfid.PICC_WakeupA(atqa, &largo);

  return rfid.PICC_Select(&rfid.uid) == MFRC522::STATUS_OK;
}

void imprimirHex(byte* datos, byte cantidad) {

  for (byte i = 0; i < cantidad; i++) {
    if (datos[i] < 0x10) Serial.print('0');
    Serial.print(datos[i], HEX);
    Serial.print(' ');
  }

  Serial.println();
}

// Muestra el modelo, los bits de bloqueo y la protección con clave de la tarjeta,
// para saber por qué no se pudo escribir.
void diagnosticarUltralight() {

  byte buffer[18];
  byte largo;
  byte paginaConfig = 0;

  // GET_VERSION (0x60): solo responde en NTAG21x y Ultralight EV1.
  if (reactivarTarjeta()) {

    byte comando[3] = {0x60, 0, 0};
    largo = 10;

    if (rfid.PCD_CalculateCRC(comando, 1, &comando[1]) == MFRC522::STATUS_OK &&
        rfid.PCD_TransceiveData(comando, 3, buffer, &largo, NULL, 0, true) == MFRC522::STATUS_OK) {

      Serial.print(F("VERSION: "));
      imprimirHex(buffer, 8);

      switch (buffer[6]) {
        case 0x0F: Serial.println(F("MODELO: NTAG213")); paginaConfig = 0x29; break;
        case 0x11: Serial.println(F("MODELO: NTAG215")); paginaConfig = 0x83; break;
        case 0x13: Serial.println(F("MODELO: NTAG216")); paginaConfig = 0xE3; break;
        case 0x0B: Serial.println(F("MODELO: Ultralight EV1 (48 bytes)")); paginaConfig = 0x10; break;
        case 0x0E: Serial.println(F("MODELO: Ultralight EV1 (128 bytes)")); paginaConfig = 0x25; break;
        default: Serial.println(F("MODELO: desconocido"));
      }
    } else {
      Serial.println(F("MODELO: Ultralight / Ultralight C (sin GET_VERSION)"));
    }
  }

  // Páginas 2 y 3: bits de bloqueo estático y Capability Container (NDEF).
  if (reactivarTarjeta()) {

    largo = sizeof(buffer);

    if (rfid.MIFARE_Read(2, buffer, &largo) == MFRC522::STATUS_OK) {

      Serial.print(F("BLOQUEO: "));
      imprimirHex(buffer + 2, 2);
      Serial.print(F("CC: "));
      imprimirHex(buffer + 4, 4);

      if ((buffer[2] & 0xF0) || buffer[3]) {
        Serial.println(F("CAUSA: paginas de datos bloqueadas de forma permanente (solo lectura)"));
      }

      if ((buffer[7] & 0x0F) != 0) {
        Serial.println(F("CAUSA: el CC marca la tarjeta como NDEF de solo lectura"));
      }
    }
  }

  // Configuración: AUTH0 indica desde qué página se exige clave.
  if (paginaConfig && reactivarTarjeta()) {

    largo = sizeof(buffer);

    if (rfid.MIFARE_Read(paginaConfig, buffer, &largo) == MFRC522::STATUS_OK) {

      Serial.print(F("AUTH0: "));
      imprimirHex(buffer + 3, 1);

      if (buffer[3] < PAGINA_NOMBRE + PAGINAS_CAMPO) {
        Serial.print(F("CAUSA: protegida con clave desde la pagina "));
        Serial.println(buffer[3]);
      }
    }
  }
}

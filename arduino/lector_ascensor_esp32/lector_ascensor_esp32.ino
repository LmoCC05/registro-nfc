// Lector NFC del ascensor para Control de Acceso (ESP32 + RC522 + relé, conectado por WiFi).
//
// Funciona igual que el sketch del Arduino UNO (arduino/lector_ascensor), pero en vez de
// hablar con el puente por USB lo hace por WiFi, con datagramas UDP firmados:
//
//   1. Al conectarse al WiFi busca el puente (puente_lector.py --udp) por broadcast,
//      o en IP_PUENTE si está definida, y recibe una sesión.
//   2. Al pasar una tarjeta envía "@LEER <UID>" y el puente responde lo mismo que al UNO:
//        @ABRIR <segundos> <tipo>    -> activa el relé de la botonera esos segundos
//        @DENEGAR <motivo>           -> no abre y quita la tarjeta de la lista local
//        @GRABAR <apellido>|<nombre> -> el panel pidió grabar esta tarjeta
//        @GRABAR_RECHAZADA, @SIN_SERVIDOR
//      Sin respuesta en unos 3 segundos usa la lista local guardada en la memoria flash.
//   3. Modo registro (botón): la siguiente tarjeta se envía como "@REG <UID>".
//
// Cada mensaje lleva la firma HMAC-SHA256 de CLAVE_PUENTE (secretos.h), que debe ser igual
// a NFC_CLAVE_ESP32 en el .env del PC. Sin esa clave nadie puede abrir la botonera desde la red.
//
// Copia secretos.h.ejemplo como secretos.h y completa la red WiFi y la clave.
// Biblioteca necesaria: MFRC522 (GithubCommunity). Placa: "ESP32 Dev Module".

#include <SPI.h>
#include <MFRC522.h>
#include <WiFi.h>
#include <WiFiUdp.h>
#include <Preferences.h>
#include <stdarg.h>
#include "esp_random.h"
#include "mbedtls/md.h"
#include "secretos.h"

// Nombre de este lector en el historial del panel (letras, números, '-' o '_').
const char* LECTOR_ID = "ESP32";

// Pines del RC522 (3,3 V)
#define PIN_SS 5
#define PIN_SCK 18
#define PIN_MOSI 23
#define PIN_MISO 19
#define PIN_RST 22

// Botón, LED y relé
#define BOTON 32
#define LED_VERDE 25
#define LED_ROJO 33
#define RELE 26

// La mayoría de los módulos de relé de 1 canal se activan con LOW.
// Si el tuyo se activa con HIGH, cambia estos dos valores.
const byte RELE_ACTIVO = LOW;
const byte RELE_REPOSO = HIGH;

// Red
const uint16_t PUERTO_UDP = 5005;
const unsigned long ESPERA_INTENTO_MS = 1000;      // espera por respuesta antes de reenviar
const byte INTENTOS = 3;                           // 3 envíos: unos 3 s en total, como el UNO
const unsigned long ESPERA_BUSQUEDA_MS = 600;
const unsigned long INTERVALO_BUSQUEDA_MS = 15000;  // reintento de búsqueda sin puente

// Tiempos
const unsigned long SEGUNDOS_SIN_SERVIDOR = 5;  // apertura con la lista local
const unsigned long DURACION_LEDS_MS = 2000;
const unsigned long PAUSA_ENTRE_LECTURAS_MS = 1000;
const unsigned long TIEMPO_RETIRO_MS = 2500;  // la misma tarjeta se ignora hasta retirarla

// Lista local en la memoria flash. Usa el mismo espacio ("rfid" / "usuarios") y el mismo
// formato que el sketch anterior del ESP32, así que conserva las tarjetas ya guardadas.
struct Usuario {
  byte longitud;
  byte uid[10];
};
const int MAX_USUARIOS = 300;

// Páginas de usuario en NTAG / Ultralight (4 bytes por página, 6 páginas por campo)
const byte PAGINA_APELLIDO = 4;
const byte PAGINA_NOMBRE = 10;
const byte PAGINAS_CAMPO = 6;

MFRC522 rfid(PIN_SS, PIN_RST);
MFRC522::MIFARE_Key key;
WiFiUDP udp;
Preferences prefs;

Usuario usuarios[MAX_USUARIOS];
int cantidadUsuarios = 0;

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
char respuesta[96];  // "@REG_OK " + 30 + "|" + 30

// Estado de la conexión con el puente
bool wifiConectado = false;
bool puenteConocido = false;
bool busquedaPendiente = false;
bool avisoSinPuente = false;
unsigned long ultimaBusqueda = 0;
IPAddress ipPuente;
IPAddress ipRespuesta;
char sesion[17] = "";
uint32_t contador = 0;

// ==============================
// CONFIGURACION INICIAL
// ==============================

void setup() {

  // El relé queda en reposo antes de configurar el pin, para que no se active al encender.
  digitalWrite(RELE, RELE_REPOSO);
  pinMode(RELE, OUTPUT);
  digitalWrite(RELE, RELE_REPOSO);

  Serial.begin(115200);

  SPI.begin(PIN_SCK, PIN_MISO, PIN_MOSI, PIN_SS);
  rfid.PCD_Init();

  pinMode(BOTON, INPUT_PULLUP);
  pinMode(LED_VERDE, OUTPUT);
  pinMode(LED_ROJO, OUTPUT);
  digitalWrite(LED_VERDE, LOW);
  digitalWrite(LED_ROJO, LOW);

  estadoAnterior = digitalRead(BOTON);

  for (byte i = 0; i < 6; i++) {
    key.keyByte[i] = 0xFF;
  }

  cargarLista();

  Serial.println("==========================");
  Serial.println("LECTOR NFC DEL ASCENSOR (ESP32 WIFI)");
  Serial.println("==========================");
  Serial.printf("Lector: %s\n", LECTOR_ID);
  Serial.printf("Tarjetas en lista local: %d de %d\n", cantidadUsuarios, MAX_USUARIOS);

  if (strlen(CLAVE_PUENTE) < 16) {
    Serial.println("ATENCION: CLAVE_PUENTE en secretos.h debe tener al menos 16 caracteres");
  }

  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);  // sin ahorro de energía, las respuestas UDP llegan sin demora
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_CLAVE);

  Serial.printf("Conectando al WiFi %s...\n", WIFI_SSID);
  Serial.println("Esperando tarjeta...");
}

// ==============================
// PROGRAMA PRINCIPAL
// ==============================

void loop() {

  actualizarSalidas();
  revisarBoton();
  revisarWifi();

  if (millis() - ultimaLectura < PAUSA_ENTRE_LECTURAS_MS) return;

  // Esperar tarjeta
  if (!rfid.PICC_IsNewCardPresent()) return;
  if (!rfid.PICC_ReadCardSerial()) return;

  ultimaLectura = millis();
  prepararUID();

  // Una tarjeta que se queda sobre el lector vuelve a detectarse; no se procesa
  // otra vez hasta retirarla.
  bool mismaTarjeta = strcmp(uidTexto, uidAnterior) == 0 &&
                      millis() - ultimaVista < TIEMPO_RETIRO_MS;
  ultimaVista = millis();

  if (mismaTarjeta) {
    rfid.PICC_HaltA();
    rfid.PCD_StopCrypto1();
    return;
  }

  strcpy(uidAnterior, uidTexto);

  informar("UID: %s - %s (SAK %X)", uidTexto,
           String(rfid.PICC_GetTypeName(rfid.PICC_GetType(rfid.uid.sak))).c_str(),
           rfid.uid.sak);

  if (modoRegistro) {
    modoRegistro = false;
    registrarUsuario();
    Serial.println("MODO LECTURA ACTIVADO");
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
        Serial.println("MODO REGISTRO ACTIVADO: acerque la tarjeta");
        mostrarLeds(HIGH, HIGH);
      } else {
        Serial.println("REGISTRO CANCELADO");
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

  Serial.printf("BOTONERA HABILITADA POR %lu s\n", segundos);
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
    Serial.println("BOTONERA BLOQUEADA");
  }

  // En modo registro los dos LED quedan encendidos hasta pasar la tarjeta.
  if (ledsEncendidos && !modoRegistro && millis() - ledsInicio >= DURACION_LEDS_MS) {
    digitalWrite(LED_VERDE, LOW);
    digitalWrite(LED_ROJO, LOW);
    ledsEncendidos = false;
  }
}

// ==============================
// WIFI Y PUENTE
// ==============================

void revisarWifi() {

  bool conectado = WiFi.status() == WL_CONNECTED;

  if (conectado && !wifiConectado) {
    Serial.printf("WIFI CONECTADO: IP %s\n", WiFi.localIP().toString().c_str());
    udp.begin(PUERTO_UDP);
    puenteConocido = false;
    busquedaPendiente = true;
  } else if (!conectado && wifiConectado) {
    Serial.println("WIFI DESCONECTADO: se usa la lista local");
    udp.stop();
    puenteConocido = false;
  }

  wifiConectado = conectado;

  if (wifiConectado && !puenteConocido &&
      (busquedaPendiente || millis() - ultimaBusqueda >= INTERVALO_BUSQUEDA_MS)) {
    buscarPuente(1);
  }
}

// Firma: primeros 16 bytes del HMAC-SHA256 en hexadecimal (32 caracteres).
void firmar(const char* texto, char* firma) {

  byte salida[32];

  mbedtls_md_hmac(mbedtls_md_info_from_type(MBEDTLS_MD_SHA256),
                  (const unsigned char*)CLAVE_PUENTE, strlen(CLAVE_PUENTE),
                  (const unsigned char*)texto, strlen(texto), salida);

  const char hex[] = "0123456789abcdef";

  for (byte i = 0; i < 16; i++) {
    firma[i * 2] = hex[salida[i] >> 4];
    firma[i * 2 + 1] = hex[salida[i] & 0x0F];
  }

  firma[32] = '\0';
}

void enviarFirmado(IPAddress destino, const char* cuerpo) {

  char firma[33];
  firmar(cuerpo, firma);

  udp.beginPacket(destino, PUERTO_UDP);
  udp.print(firma);
  udp.print(' ');
  udp.print(cuerpo);
  udp.endPacket();
}

// Espera una respuesta firmada del puente para la sesión y el número indicados.
// Deja el texto de la respuesta en "respuesta" y descarta todo lo demás.
bool esperarRespuesta(const char* sesionEsperada, uint32_t numero, unsigned long esperaMs) {

  char prefijo[80];
  snprintf(prefijo, sizeof(prefijo), "NFC1R %s %s %lu ", LECTOR_ID, sesionEsperada, (unsigned long)numero);
  size_t largoPrefijo = strlen(prefijo);

  char paquete[200];
  unsigned long inicio = millis();

  while (millis() - inicio < esperaMs) {

    actualizarSalidas();

    if (udp.parsePacket() <= 0) {
      delay(2);
      continue;
    }

    int leidos = udp.read((uint8_t*)paquete, sizeof(paquete) - 1);
    if (leidos <= 0) continue;
    paquete[leidos] = '\0';

    while (leidos > 0 && (paquete[leidos - 1] == '\n' || paquete[leidos - 1] == '\r')) {
      paquete[--leidos] = '\0';
    }

    if (leidos < 34 || paquete[32] != ' ') continue;

    const char* cuerpo = paquete + 33;
    char firma[33];
    firmar(cuerpo, firma);

    if (strncmp(firma, paquete, 32) != 0) continue;
    if (strncmp(cuerpo, prefijo, largoPrefijo) != 0) continue;

    strncpy(respuesta, cuerpo + largoPrefijo, sizeof(respuesta) - 1);
    respuesta[sizeof(respuesta) - 1] = '\0';
    ipRespuesta = udp.remoteIP();
    return true;
  }

  return false;
}

bool buscarPuente(byte intentos) {

  busquedaPendiente = false;
  ultimaBusqueda = millis();

  if (!wifiConectado) return false;

  char reto[17];
  snprintf(reto, sizeof(reto), "%08lx%08lx", (unsigned long)esp_random(), (unsigned long)esp_random());

  char cuerpo[96];
  snprintf(cuerpo, sizeof(cuerpo), "NFC1 %s - 0 @BUSCAR %s", LECTOR_ID, reto);

  IPAddress destino;
  if (strlen(IP_PUENTE) == 0 || !destino.fromString(IP_PUENTE)) {
    destino = WiFi.broadcastIP();
  }

  for (byte i = 0; i < intentos; i++) {

    enviarFirmado(destino, cuerpo);

    if (!esperarRespuesta("-", 0, ESPERA_BUSQUEDA_MS)) continue;

    // Formato: @AQUI <sesion> <reto>
    char nueva[17];
    char eco[17];

    if (sscanf(respuesta, "@AQUI %16s %16s", nueva, eco) == 2 && strcmp(eco, reto) == 0) {
      strcpy(sesion, nueva);
      contador = 0;
      ipPuente = ipRespuesta;
      puenteConocido = true;
      avisoSinPuente = false;
      Serial.printf("PUENTE ENCONTRADO EN %s\n", ipPuente.toString().c_str());
      return true;
    }
  }

  if (!avisoSinPuente) {
    Serial.println("PUENTE NO ENCONTRADO: se reintenta cada 15 s; mientras tanto se usa la lista local");
    avisoSinPuente = true;
  }

  return false;
}

// Envía "<comando><UID>" al puente y espera su respuesta en "respuesta".
// Devuelve false si el puente no responde a tiempo.
bool consultar(const char* comando) {

  respuesta[0] = '\0';

  // Una segunda vuelta solo si el puente se reinició y la sesión ya no existe.
  for (byte vuelta = 0; vuelta < 2; vuelta++) {

    if (!puenteConocido && !buscarPuente(2)) return false;

    contador++;

    char cuerpo[128];
    snprintf(cuerpo, sizeof(cuerpo), "NFC1 %s %s %lu %s%s",
             LECTOR_ID, sesion, (unsigned long)contador, comando, uidTexto);

    bool sesionInvalida = false;

    for (byte i = 0; i < INTENTOS && !sesionInvalida; i++) {

      enviarFirmado(ipPuente, cuerpo);

      if (esperarRespuesta(sesion, contador, ESPERA_INTENTO_MS)) {
        if (!empiezaCon(respuesta, "@SESION_INVALIDA")) return true;
        sesionInvalida = true;
      }
    }

    // Sin respuesta (el PC cambió de IP o el puente está detenido) o sesión vencida:
    // la próxima vez se busca el puente de nuevo.
    puenteConocido = false;

    if (!sesionInvalida) {
      Serial.println("EL PUENTE NO RESPONDE");
      return false;
    }
  }

  respuesta[0] = '\0';
  return false;
}

// Muestra un mensaje en el monitor serie y en la consola del puente.
void informar(const char* formato, ...) {

  char texto[160];
  va_list argumentos;
  va_start(argumentos, formato);
  vsnprintf(texto, sizeof(texto), formato, argumentos);
  va_end(argumentos);

  Serial.println(texto);

  if (puenteConocido) {
    char cuerpo[220];
    snprintf(cuerpo, sizeof(cuerpo), "NFC1 %s %s 0 @LOG %s", LECTOR_ID, sesion, texto);
    enviarFirmado(ipPuente, cuerpo);
  }
}

void prepararUID() {

  const char hex[] = "0123456789ABCDEF";
  byte n = 0;

  for (byte i = 0; i < rfid.uid.size && i < 10; i++) {
    uidTexto[n++] = hex[rfid.uid.uidByte[i] >> 4];
    uidTexto[n++] = hex[rfid.uid.uidByte[i] & 0x0F];
  }

  uidTexto[n] = '\0';
}

bool empiezaCon(const char* texto, const char* prefijo) {
  return strncmp(texto, prefijo, strlen(prefijo)) == 0;
}

// ==============================
// LEER TARJETA Y VERIFICAR ACCESO
// ==============================

void confirmarGrabacion(const char* comando) {

  if (!consultar(comando)) {
    informar("NO SE PUDO CONFIRMAR LA GRABACION AL PANEL");
  }
}

void leerTarjeta() {

  bool hayRespuesta = consultar("@LEER ");

  if (hayRespuesta && empiezaCon(respuesta, "@ABRIR ")) {

    // Formato: @ABRIR <segundos> <tipo>
    unsigned long segundos = strtoul(respuesta + 7, NULL, 10);
    if (segundos == 0) segundos = SEGUNDOS_SIN_SERVIDOR;

    const char* tipo = strchr(respuesta + 7, ' ');
    informar("ACCESO PERMITIDO%s%s", tipo ? " -" : "", tipo ? tipo : "");

    // Mantiene la lista local al día para cuando no haya servidor.
    guardarAutorizado();

    abrirBotonera(segundos);
    mostrarLeds(HIGH, LOW);
    return;
  }

  if (hayRespuesta && empiezaCon(respuesta, "@GRABAR ")) {

    // El panel pidió grabar esta tarjeta: no se abre la botonera.
    // El nombre grabado es solo informativo: si no se puede grabar, la tarjeta
    // queda registrada igual por su UID.
    guardarAutorizado();

    if (!esGrabable()) {
      informar("TARJETA SIN MEMORIA GRABABLE: se registra solo por su UID");
      confirmarGrabacion("@GRABADO_SIN_DATOS ");
      mostrarLeds(HIGH, LOW);
      return;
    }

    informar("GRABANDO DATOS DESDE EL PANEL - no retire la tarjeta");

    char datos[sizeof(respuesta)];
    strcpy(datos, respuesta + 8);

    if (grabarDatos(datos)) {
      informar("DATOS GRABADOS CORRECTAMENTE");
      confirmarGrabacion("@GRABADO ");
    } else {
      informar("NO SE PUDO GRABAR EL NOMBRE: la tarjeta se registra solo por su UID");
      confirmarGrabacion("@GRABADO_SIN_DATOS ");
    }

    mostrarLeds(HIGH, LOW);
    return;
  }

  if (hayRespuesta && empiezaCon(respuesta, "@GRABAR_RECHAZADA")) {
    informar("GRABACION RECHAZADA: la tarjeta pertenece a otra persona");
    mostrarLeds(LOW, HIGH);
    return;
  }

  if (hayRespuesta && empiezaCon(respuesta, "@DENEGAR")) {

    informar("ACCESO DENEGADO:%s", respuesta + 8);

    // El servidor la rechazó: ya no debe abrir sin servidor.
    eliminarAutorizado();

    mostrarLeds(LOW, HIGH);
    return;
  }

  // Sin servidor: se usa la lista local.
  Serial.println("SIN SERVIDOR: se usa la lista local");

  if (buscarUID() < 0) {
    Serial.println("TARJETA NO REGISTRADA - ACCESO DENEGADO");
    mostrarLeds(LOW, HIGH);
    return;
  }

  String nombre;
  String apellido;

  if (leerDatos(nombre, apellido)) {
    Serial.printf("Nombre: %s %s\n", nombre.c_str(), apellido.c_str());
  }

  Serial.println("ACCESO PERMITIDO (lista local)");
  abrirBotonera(SEGUNDOS_SIN_SERVIDOR);
  mostrarLeds(HIGH, LOW);
}

// ==============================
// REGISTRAR TARJETA
// ==============================

void registrarUsuario() {

  informar("REGISTRANDO TARJETA - no la retire");

  if (!consultar("@REG ") || empiezaCon(respuesta, "@SIN_SERVIDOR")) {
    Serial.println("SIN SERVIDOR: no se puede registrar ahora");
    mostrarLeds(LOW, HIGH);
    return;
  }

  if (empiezaCon(respuesta, "@REG_PENDIENTE")) {
    informar("TARJETA AGREGADA AL PANEL: asignela a una persona y vuelva a registrarla");
    mostrarLeds(HIGH, HIGH);
    return;
  }

  if (empiezaCon(respuesta, "@REG_INACTIVA")) {
    informar("TARJETA RETIRADA: activela en el panel antes de registrarla");
    mostrarLeds(LOW, HIGH);
    return;
  }

  if (!empiezaCon(respuesta, "@REG_OK ")) {
    Serial.println("RESPUESTA INESPERADA DEL PUENTE: no se puede registrar ahora");
    mostrarLeds(LOW, HIGH);
    return;
  }

  // Formato: @REG_OK <apellido>|<nombre>
  char datos[sizeof(respuesta)];
  strcpy(datos, respuesta + 8);

  if (!esGrabable()) {
    informar("TARJETA SIN MEMORIA GRABABLE: se guarda solo su UID");
  } else if (grabarDatos(datos)) {
    informar("DATOS GRABADOS CORRECTAMENTE");
  } else {
    informar("NO SE PUDO GRABAR EL NOMBRE: se guarda solo su UID");
  }

  if (guardarAutorizado()) {
    informar("UID GUARDADO EN LA LISTA LOCAL. Total: %d", cantidadUsuarios);
    mostrarLeds(HIGH, LOW);
  } else {
    informar("ERROR: LISTA LOCAL LLENA O UID INVALIDO");
    mostrarLeds(LOW, HIGH);
  }
}

// Graba "<apellido>|<nombre>" en la tarjeta.
// MIFARE Classic: bloques 1 y 4. NTAG / Ultralight: páginas 4-9 (apellido) y 10-15 (nombre).
bool grabarDatos(char* datos) {

  if (!esGrabable()) {
    return false;
  }

  byte apellido[32];
  byte nombre[32];
  char* separador = strchr(datos, '|');

  if (separador == NULL) {
    informar("RESPUESTA INVALIDA DEL PUENTE");
    return false;
  }

  *separador = '\0';
  copiarCampo(apellido, datos);
  copiarCampo(nombre, separador + 1);

  if (esMifareClassic()) {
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

// Copia hasta 30 caracteres y rellena con espacios.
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
// LISTA LOCAL DE TARJETAS (memoria flash)
// ==============================

bool longitudValida(byte longitud) {
  return longitud == 4 || longitud == 7 || longitud == 10;
}

void cargarLista() {

  prefs.begin("rfid", false);
  cantidadUsuarios = 0;

  size_t largo = prefs.getBytesLength("usuarios");

  if (largo == 0 || largo % sizeof(Usuario) != 0 || largo > sizeof(usuarios)) {
    return;
  }

  prefs.getBytes("usuarios", usuarios, largo);

  // El sketch anterior guardaba posiciones vacías: se compacta la lista.
  int total = largo / sizeof(Usuario);

  for (int i = 0; i < total; i++) {
    if (longitudValida(usuarios[i].longitud)) {
      usuarios[cantidadUsuarios++] = usuarios[i];
    }
  }

  if (cantidadUsuarios != total) {
    guardarLista();
  }
}

void guardarLista() {

  if (cantidadUsuarios == 0) {
    prefs.remove("usuarios");
  } else {
    prefs.putBytes("usuarios", usuarios, cantidadUsuarios * sizeof(Usuario));
  }
}

// Devuelve la posición del UID leído en la lista local, o -1 si no está.
int buscarUID() {

  for (int i = 0; i < cantidadUsuarios; i++) {
    if (usuarios[i].longitud == rfid.uid.size &&
        memcmp(usuarios[i].uid, rfid.uid.uidByte, rfid.uid.size) == 0) {
      return i;
    }
  }

  return -1;
}

bool guardarAutorizado() {

  if (!longitudValida(rfid.uid.size)) {
    return false;
  }

  // Evitar registros duplicados
  if (buscarUID() >= 0) {
    return true;
  }

  if (cantidadUsuarios >= MAX_USUARIOS) {
    return false;
  }

  Usuario &nuevo = usuarios[cantidadUsuarios];
  memset(&nuevo, 0, sizeof(Usuario));
  nuevo.longitud = rfid.uid.size;
  memcpy(nuevo.uid, rfid.uid.uidByte, rfid.uid.size);
  cantidadUsuarios++;

  guardarLista();
  return true;
}

void eliminarAutorizado() {

  int i = buscarUID();

  if (i >= 0) {
    usuarios[i] = usuarios[cantidadUsuarios - 1];
    cantidadUsuarios--;
    guardarLista();
    informar("UID QUITADO DE LA LISTA LOCAL");
  }
}

// ==============================
// LECTURA Y ESCRITURA EN LA TARJETA
// ==============================

bool autenticar(byte bloque) {

  MFRC522::StatusCode estado = rfid.PCD_Authenticate(
    MFRC522::PICC_CMD_MF_AUTH_KEY_A,
    bloque,
    &key,
    &rfid.uid
  );

  return estado == MFRC522::STATUS_OK;
}

bool escribirCampo(byte bloque, byte* datos) {

  if (!autenticar(bloque)) {
    informar("FALLO LA CLAVE DEL BLOQUE %d (la tarjeta no usa la clave de fabrica FFFFFFFFFFFF)", bloque);
    return false;
  }

  for (byte i = 0; i < 2; i++) {

    MFRC522::StatusCode estado = rfid.MIFARE_Write(bloque + i, datos + i * 16, 16);

    if (estado != MFRC522::STATUS_OK) {
      informar("FALLO AL ESCRIBIR EL BLOQUE %d: %s", bloque + i,
               String(rfid.GetStatusCodeName(estado)).c_str());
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
      informar("FALLO AL ESCRIBIR LA PAGINA %d: %s", pagina + i,
               String(rfid.GetStatusCodeName(estado)).c_str());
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

// Convierte bytes a texto hexadecimal separado por espacios.
const char* textoHex(const byte* datos, byte cantidad) {

  static char texto[40];
  byte n = 0;

  for (byte i = 0; i < cantidad && n + 3 < sizeof(texto); i++) {
    n += snprintf(texto + n, sizeof(texto) - n, "%02X ", datos[i]);
  }

  texto[n] = '\0';
  return texto;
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

      informar("VERSION: %s", textoHex(buffer, 8));

      switch (buffer[6]) {
        case 0x0F: informar("MODELO: NTAG213"); paginaConfig = 0x29; break;
        case 0x11: informar("MODELO: NTAG215"); paginaConfig = 0x83; break;
        case 0x13: informar("MODELO: NTAG216"); paginaConfig = 0xE3; break;
        case 0x0B: informar("MODELO: Ultralight EV1 (48 bytes)"); paginaConfig = 0x10; break;
        case 0x0E: informar("MODELO: Ultralight EV1 (128 bytes)"); paginaConfig = 0x25; break;
        default: informar("MODELO: desconocido");
      }
    } else {
      informar("MODELO: Ultralight / Ultralight C (sin GET_VERSION)");
    }
  }

  // Páginas 2 y 3: bits de bloqueo estático y Capability Container (NDEF).
  if (reactivarTarjeta()) {

    largo = sizeof(buffer);

    if (rfid.MIFARE_Read(2, buffer, &largo) == MFRC522::STATUS_OK) {

      informar("BLOQUEO: %s", textoHex(buffer + 2, 2));
      informar("CC: %s", textoHex(buffer + 4, 4));

      if ((buffer[2] & 0xF0) || buffer[3]) {
        informar("CAUSA: paginas de datos bloqueadas de forma permanente (solo lectura)");
      }

      if ((buffer[7] & 0x0F) != 0) {
        informar("CAUSA: el CC marca la tarjeta como NDEF de solo lectura");
      }
    }
  }

  // Configuración: AUTH0 indica desde qué página se exige clave.
  if (paginaConfig && reactivarTarjeta()) {

    largo = sizeof(buffer);

    if (rfid.MIFARE_Read(paginaConfig, buffer, &largo) == MFRC522::STATUS_OK) {

      informar("AUTH0: %s", textoHex(buffer + 3, 1));

      if (buffer[3] < PAGINA_NOMBRE + PAGINAS_CAMPO) {
        informar("CAUSA: protegida con clave desde la pagina %d", buffer[3]);
      }
    }
  }
}

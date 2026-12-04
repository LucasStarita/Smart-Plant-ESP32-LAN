// ============================================================
//  Regador automatico - Trabajo Final Redes de Datos
//  VARIANTE B: el nodo (ESP32) inicia la comunicacion y envia
//  sus lecturas a la PC por HTTP POST (push).
//
//  ESP32 (192.168.2.101)  --POST /datos-->  PC (192.168.1.10:8000)
//  Las dos redes (192.168.2.x y 192.168.1.x) se unen por el router.
//  PC                     --POST /regar-->  ESP32   (riego manual)
//  PC                     --POST /config--> ESP32   (planta, duracion y bloqueo)
//
//  RIEGO AUTOMATICO: lo decide esta placa, sin depender de la red.
//  Riega sola cuando la humedad baja del minimo de la planta elegida y
//  hay luz suficiente. La PC solo le manda el perfil de la planta.
//
//  Placa en Arduino IDE: "NodeMCU-32S" (o "ESP32 Dev Module")
// ============================================================
#include <WiFi.h>
#include <WebServer.h>
#include <HTTPClient.h>

// ----------------------- Pines -----------------------
#define LDR_PIN   34      // ADC1, solo entrada
#define SOIL_PIN  35      // ADC1, solo entrada
#define RELAY_PIN 26      // salida al modulo rele

#define RELE_ENCENDIDO HIGH   // el modulo rele se activa con nivel alto
#define RELE_APAGADO   LOW

// ----------------------- Red -------------------------
const char* WIFI_SSID = "WIFI_LAB_1";    // WiFi del router del lab
const char* WIFI_PASS = "CLAVE_DEL_WIFI";  // completar antes de cargar (no se publica en el repo)

IPAddress IP_NODO(192, 168, 2, 101);          // IP fija de esta ESP32
IPAddress IP_GATEWAY(192, 168, 2, 1);         // router
IPAddress MASCARA(255, 255, 255, 0);          // red de los nodos: 192.168.2.0/24

const char* URL_SERVIDOR = "http://192.168.1.10:8000/datos";   // PC del lab (otra red: se llega por el router)

// ----------------------- Tiempos ---------------------
// MODO_DEMO 1: envia cada 5 s (para probar y mostrar en vivo)
// MODO_DEMO 0: envia cada 5 min (lo que dice la presentacion)
#define MODO_DEMO 1

#if MODO_DEMO
const unsigned long INTERVALO_ENVIO_MS = 5UL * 1000UL;
#else
const unsigned long INTERVALO_ENVIO_MS = 5UL * 60UL * 1000UL;
#endif

// Duracion de cada riego. La elige la PC desde el dashboard (3, 5 o 10 s).
unsigned long duracionRiegoMs = 5000UL;
const long RIEGO_MAXIMO_S = 30L;                  // tope: 30 segundos

// Bloqueo de seguridad: tiempo minimo entre el fin de un riego y el siguiente.
// Lo configura la PC desde el dashboard (0 = sin bloqueo). Este es el valor
// con el que arranca la placa hasta que la PC le manda el suyo.
unsigned long bloqueoMs = 60UL * 1000UL;
const long BLOQUEO_MAXIMO_S = 24L * 60L * 60L;    // tope: 24 horas

// Riego automatico (lo decide la ESP32). El perfil de la planta lo elige la
// PC desde el dashboard; estos son los valores con los que arranca la placa.
bool autoActivo = true;
int humedadMin = 50;              // riega si la humedad baja de este %
int luzMin = 20;                  // ... y solo si hay al menos este % de luz
const unsigned long REVISION_AUTO_MS = 2000UL;    // cada cuanto mira los sensores
const unsigned long PAUSA_AUTO_MS = 30UL * 1000UL; // minimo entre riegos automaticos
const unsigned long ESPERA_INICIAL_MS = 10UL * 1000UL; // al arrancar, espera el perfil de la PC

// ----------------------- Estado ----------------------
WebServer server(80);             // solo para recibir la orden de riego

bool bombaActiva = false;
bool huboRiego = false;
unsigned long inicioRiego = 0;
unsigned long finRiego = 0;
const char* riegoPor = "";        // "auto" o "manual": quien pidio el ultimo riego
unsigned long ultimaRevisionAuto = 0;

unsigned long ultimoEnvio = 0;
unsigned long secuencia = 0;      // numero de mensaje: la PC detecta si falta alguno
bool envioPendiente = true;       // enviar apenas arranca
unsigned long ultimoIntentoWiFi = 0;

// Prototipos
void conectarWiFi();
int leerPorcentaje(int pin);
unsigned long bloqueoRestanteMs();
void activarBomba(const char* motivo);
void revisarRiegoAutomatico();
void actualizarBomba();
void enviarLecturas();
void handleRegar();
void handleConfig();
void aplicarBloqueo(String valor);
void aplicarDuracion(String valor);
void aplicarAjustes();
String textoTiempo(unsigned long segundos);


// ===========================
//          SETUP
// ===========================
void setup() {
  Serial.begin(115200);

  pinMode(LDR_PIN, INPUT);
  pinMode(SOIL_PIN, INPUT);
  pinMode(RELAY_PIN, OUTPUT);
  digitalWrite(RELAY_PIN, RELE_APAGADO);

  conectarWiFi();

  server.on("/regar", handleRegar);     // orden de riego que manda la PC
  server.on("/config", handleConfig);   // duracion y bloqueo que elige la PC
  server.begin();
  Serial.println("Nodo listo.");
}


// ===========================
//           LOOP
// ===========================
void loop() {
  server.handleClient();
  actualizarBomba();
  revisarRiegoAutomatico();       // va antes del WiFi: riega aunque no haya red

  // Si se cae el WiFi, reintenta cada 5 s sin frenar el resto
  if (WiFi.status() != WL_CONNECTED) {
    if (millis() - ultimoIntentoWiFi > 5000UL) {
      ultimoIntentoWiFi = millis();
      Serial.println("WiFi caido, reconectando...");
      WiFi.reconnect();
    }
    return;
  }

  // Envio periodico (push): el nodo inicia la comunicacion
  if (envioPendiente || millis() - ultimoEnvio >= INTERVALO_ENVIO_MS) {
    envioPendiente = false;
    ultimoEnvio = millis();
    enviarLecturas();
  }
}


// ============================================================
//  WiFi como estacion, con IP fija
// ============================================================
void conectarWiFi() {
  WiFi.mode(WIFI_STA);
  WiFi.config(IP_NODO, IP_GATEWAY, MASCARA);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASS);

  Serial.print("Conectando a ");
  Serial.print(WIFI_SSID);
  unsigned long inicio = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - inicio < 20000UL) {
    delay(500);
    Serial.print(".");
  }
  Serial.println();

  if (WiFi.status() == WL_CONNECTED) {
    Serial.print("Conectado. IP del nodo: ");
    Serial.println(WiFi.localIP());
    Serial.print("MAC: ");
    Serial.println(WiFi.macAddress());
  } else {
    Serial.println("No se pudo conectar. Se sigue intentando en el loop.");
  }
}


// ============================================================
//  Sensores: promedio de 8 muestras, devuelto en 0-100 %
// ============================================================
int leerPorcentaje(int pin) {
  long suma = 0;
  for (int i = 0; i < 8; i++) {
    suma += analogRead(pin);
  }
  int crudo = suma / 8;
  return constrain(map(crudo, 0, 4095, 100, 0), 0, 100);
}


// ============================================================
//  Envio de lecturas a la PC (HTTP POST con JSON, sobre TCP)
// ============================================================
void enviarLecturas() {
  int humedad = leerPorcentaje(SOIL_PIN);
  int luz = leerPorcentaje(LDR_PIN);

  secuencia++;                      // cuenta cada intento, llegue o no a la PC

  String json = "{\"nodo\":\"riego\",\"seq\":" + String(secuencia) +
                ",\"humedad\":" + String(humedad) +
                ",\"luz\":" + String(luz) +
                ",\"bomba\":" + (bombaActiva ? "true" : "false") +
                ",\"bloqueo_s\":" + String((bloqueoRestanteMs() + 999UL) / 1000UL) +
                ",\"bloqueo_cfg_s\":" + String(bloqueoMs / 1000UL) +
                ",\"riego_cfg_s\":" + String(duracionRiegoMs / 1000UL) +
                ",\"auto\":" + (autoActivo ? "true" : "false") +
                ",\"hum_min\":" + String(humedadMin) +
                ",\"luz_min\":" + String(luzMin) +
                ",\"riego_por\":\"" + String(riegoPor) + "\"" +
                ",\"intervalo_s\":" + String(INTERVALO_ENVIO_MS / 1000UL) + "}";

  HTTPClient http;
  http.setConnectTimeout(1500);
  http.setTimeout(2000);
  http.begin(URL_SERVIDOR);
  http.addHeader("Content-Type", "application/json");
  int codigo = http.POST(json);
  http.end();

  Serial.print("POST ");
  Serial.print(json);
  Serial.print(" -> ");
  if (codigo > 0) {
    Serial.println(codigo);                       // 200 = la PC lo recibio
  } else {
    Serial.println(HTTPClient::errorToString(codigo));   // PC apagada o inalcanzable
  }
}


// ============================================================
//  Riego automatico: lo decide la ESP32 con el perfil de la planta
// ============================================================
void revisarRiegoAutomatico() {
  if (millis() - ultimaRevisionAuto < REVISION_AUTO_MS) return;
  ultimaRevisionAuto = millis();

  if (!autoActivo || bombaActiva) return;
  if (millis() < ESPERA_INICIAL_MS) return;

  // Entre riegos automaticos se respeta el bloqueo de seguridad y, como
  // minimo, una pausa para que el agua llegue al sensor.
  if (huboRiego) {
    unsigned long espera = (bloqueoMs > PAUSA_AUTO_MS) ? bloqueoMs : PAUSA_AUTO_MS;
    if (millis() - finRiego < espera) return;
  }

  int humedad = leerPorcentaje(SOIL_PIN);
  int luz = leerPorcentaje(LDR_PIN);
  if (humedad < humedadMin && luz >= luzMin) {
    Serial.print("Riego automatico: humedad ");
    Serial.print(humedad);
    Serial.print(" % (minimo ");
    Serial.print(humedadMin);
    Serial.print(" %), luz ");
    Serial.print(luz);
    Serial.println(" %");
    activarBomba("auto");
  }
}


// ============================================================
//  Riego manual: orden que manda la PC
// ============================================================
void handleRegar() {
  aplicarAjustes();   // la orden trae los ajustes vigentes, por si la placa se reinicio
  if (bombaActiva) {
    server.send(409, "text/plain", "La bomba ya esta regando");
    return;
  }
  unsigned long resto = bloqueoRestanteMs();
  if (resto > 0) {
    server.send(409, "text/plain",
                "Riego bloqueado: faltan " + textoTiempo((resto + 999UL) / 1000UL));
    return;
  }
  activarBomba("manual");
  server.send(200, "text/plain",
              "Riego iniciado (" + String(duracionRiegoMs / 1000UL) + " s)");
}

// Tiempo que falta para poder volver a regar (0 = habilitado).
// El bloqueo se cuenta desde que termina el riego.
unsigned long bloqueoRestanteMs() {
  if (!huboRiego || bombaActiva || bloqueoMs == 0) return 0;
  unsigned long pasado = millis() - finRiego;
  return (pasado >= bloqueoMs) ? 0 : bloqueoMs - pasado;
}


// ============================================================
//  Ajustes que configura la PC
//  POST /config?bloqueo=<s>&riego=<s>&auto=<0|1>&hum=<%>&luz=<%>
//    bloqueo: tiempo minimo entre riegos (0 = sin bloqueo)
//    riego:   cuanto dura cada riego
//    auto:    riego automatico activado (1) o no (0)
//    hum:     humedad minima de la planta elegida
//    luz:     luz minima de la planta elegida
// ============================================================
void handleConfig() {
  if (server.args() == 0) {
    server.send(400, "text/plain", "Faltan los parametros");
    return;
  }
  aplicarAjustes();
  envioPendiente = true;            // informa a la PC el nuevo estado
  String bloqueo = "sin bloqueo";
  if (bloqueoMs > 0) {
    bloqueo = "bloqueo de " + textoTiempo(bloqueoMs / 1000UL);
  }
  String automatico = "automatico desactivado";
  if (autoActivo) {
    automatico = "automatico con humedad menor a " + String(humedadMin) +
                 " % y luz desde " + String(luzMin) + " %";
  }
  server.send(200, "text/plain",
              "Riego de " + String(duracionRiegoMs / 1000UL) + " s, " + bloqueo +
              ", " + automatico);
}

void aplicarAjustes() {
  if (server.hasArg("bloqueo")) aplicarBloqueo(server.arg("bloqueo"));
  if (server.hasArg("riego")) aplicarDuracion(server.arg("riego"));

  bool antes = autoActivo;
  int humAntes = humedadMin, luzAntes = luzMin;
  if (server.hasArg("auto")) autoActivo = server.arg("auto").toInt() != 0;
  if (server.hasArg("hum")) humedadMin = constrain((int)server.arg("hum").toInt(), 0, 100);
  if (server.hasArg("luz")) luzMin = constrain((int)server.arg("luz").toInt(), 0, 100);
  if (antes != autoActivo || humAntes != humedadMin || luzAntes != luzMin) {
    Serial.print("Riego automatico: ");
    if (autoActivo) {
      Serial.print("activado, humedad minima ");
      Serial.print(humedadMin);
      Serial.print(" %, luz minima ");
      Serial.print(luzMin);
      Serial.println(" %");
    } else {
      Serial.println("desactivado");
    }
  }
}

void aplicarDuracion(String valor) {
  long segundos = valor.toInt();
  if (segundos < 1) segundos = 1;
  if (segundos > RIEGO_MAXIMO_S) segundos = RIEGO_MAXIMO_S;
  unsigned long nuevo = (unsigned long)segundos * 1000UL;
  if (nuevo != duracionRiegoMs) {
    duracionRiegoMs = nuevo;
    Serial.print("Duracion del riego: ");
    Serial.print(segundos);
    Serial.println(" s");
  }
}

void aplicarBloqueo(String valor) {
  long segundos = valor.toInt();
  if (segundos < 0) segundos = 0;
  if (segundos > BLOQUEO_MAXIMO_S) segundos = BLOQUEO_MAXIMO_S;
  unsigned long nuevo = (unsigned long)segundos * 1000UL;
  if (nuevo != bloqueoMs) {
    bloqueoMs = nuevo;
    Serial.print("Bloqueo de seguridad: ");
    Serial.println(bloqueoMs == 0 ? String("desactivado") : textoTiempo(segundos));
  }
}

String textoTiempo(unsigned long segundos) {
  if (segundos >= 3600UL) {
    return String(segundos / 3600UL) + " h " + String((segundos % 3600UL) / 60UL) + " min";
  }
  if (segundos >= 60UL) {
    return String(segundos / 60UL) + " min " + String(segundos % 60UL) + " s";
  }
  return String(segundos) + " s";
}


// ============================================================
//  Bomba no bloqueante
// ============================================================
void activarBomba(const char* motivo) {
  riegoPor = motivo;
  bombaActiva = true;
  huboRiego = true;
  inicioRiego = millis();
  digitalWrite(RELAY_PIN, RELE_ENCENDIDO);
  envioPendiente = true;            // avisa a la PC que empezo a regar
  Serial.print("Bomba encendida (riego ");
  Serial.print(motivo);
  Serial.println(").");
}

void actualizarBomba() {
  if (bombaActiva && millis() - inicioRiego >= duracionRiegoMs) {
    bombaActiva = false;
    finRiego = millis();            // desde aca corre el bloqueo
    digitalWrite(RELAY_PIN, RELE_APAGADO);
    envioPendiente = true;          // avisa a la PC que termino
    Serial.println("Bomba apagada.");
  }
}

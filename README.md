# Smart-Plant-ESP32-LAN

Regador automático de plantas en red local. Trabajo final de **Redes de Datos** (Facultad de Ingeniería, UNMdP, 2026).

Autores: Sebastián Nehuén Garré y Lucas Starita.

Un nodo ESP32 mide la humedad del suelo y la luz, y enciende una bomba de agua con un relé. Una PC en la red del laboratorio recibe las lecturas, las muestra en un dashboard y puede mandar la orden de riego.

![Dashboard del regador](dashboard.png)

*Captura del dashboard con datos de un nodo simulado.*

## Cómo funciona

Es la **variante B** de la consigna: el nodo inicia la comunicación y empuja sus lecturas a la PC.

```
ESP32 (192.168.2.101)  --POST /datos-->   PC (192.168.1.10:8000)   lecturas
PC                     --POST /regar-->   ESP32 (puerto 80)        riego manual
PC                     --POST /config-->  ESP32 (puerto 80)        planta, duración y bloqueo
```

- El nodo y la PC están en **dos redes /24 distintas** (192.168.2.0 y 192.168.1.0), unidas por el router del laboratorio. El nodo llega a la PC a través de su gateway (192.168.2.1).
- El nodo se conecta por WiFi y la PC por cable.
- Cada mensaje es una petición HTTP sobre su propia conexión TCP: se abre, se envía, se responde y se cierra.
- Los dos equipos son cliente y servidor a la vez: el nodo es cliente cuando envía lecturas y servidor cuando recibe órdenes.

### Riego

- **Automático:** lo decide la ESP32, sin depender de la red. Riega cuando la humedad baja del mínimo de la planta elegida y hay luz suficiente. Si se corta la comunicación, sigue regando con el último perfil recibido.
- **Manual:** botón "Regar ahora" del dashboard, que envía un POST al nodo.
- **Duración:** 3, 5 o 10 segundos, elegible desde el dashboard.
- **Bloqueo de seguridad:** tiempo mínimo entre el fin de un riego y el siguiente (1 minuto, 1 hora u 8 horas). Lo aplica la ESP32. Entre riegos automáticos hay además una pausa mínima de 30 segundos.

### Tipos de planta

El dashboard permite elegir la planta. Cada una tiene un perfil que la PC le envía al nodo. Los valores son orientativos y se cambian en la tabla `PLANTAS` de `servidor_riego.py`.

| Planta | Riega si la humedad baja de | Luz mínima para regar |
|---|---|---|
| Prueba | 70 % | cualquiera |
| Suculenta | 20 % | 50 % |
| Potus | 50 % | 20 % |
| Tomate | 60 % | 50 % |
| Helecho | 70 % | 15 % |

### Número de secuencia

Cada lectura lleva un número de secuencia que el nodo incrementa en cada envío. Con ese número la PC detecta mensajes perdidos y reinicios del nodo, y lo informa en el dashboard.

## Archivos

| Archivo | Qué es |
|---|---|
| `Riego_VarianteB/Riego_VarianteB.ino` | Programa de la ESP32 (Arduino IDE) |
| `servidor_riego.py` | Servidor y dashboard de la PC (Python, sin dependencias externas) |

## Hardware

- Placa NodeMCU ESP-32S (ESP32, 38 pines)
- Sensor de humedad de suelo FC-28 (salida analógica)
- Sensor de luz LDR (salida analógica)
- Módulo relé de un canal, activo en nivel alto
- Bomba de agua

| Señal | Pin de la ESP32 |
|---|---|
| LDR | GPIO 34 |
| Sensor de humedad | GPIO 35 |
| Relé | GPIO 26 |

Los sensores usan pines del ADC1 porque el ADC2 no funciona con el WiFi encendido.

## Puesta en marcha

### 1. Servidor en la PC

Requiere Python 3. No hay que instalar nada más.

```
python servidor_riego.py
```

El servidor escucha en el puerto 8000 y muestra en la terminal la dirección del dashboard y la dirección a la que tiene que enviar la ESP32. El dashboard se abre en `http://localhost:8000/`.

Si el nodo tiene otra dirección, se cambia `ESP32_IP` al principio del archivo. En Windows puede hacer falta permitir el puerto 8000 en el firewall.

Al correr, el servidor crea dos archivos: `historial.csv` (lecturas recibidas) y `config_riego.json` (ajustes elegidos).

### 2. Sketch en la ESP32

1. Abrir `Riego_VarianteB/Riego_VarianteB.ino` en Arduino IDE.
2. Elegir la placa "NodeMCU-32S" (o "ESP32 Dev Module").
3. Completar `WIFI_SSID` y `WIFI_PASS`, y revisar `IP_NODO`, `IP_GATEWAY`, `MASCARA` y `URL_SERVIDOR`.
4. Cargar el programa y abrir el monitor serie a 115200 baudios.

`MODO_DEMO 1` envía una lectura cada 5 segundos. Con `MODO_DEMO 0` envía cada 5 minutos.

## Mensajes

Lectura que envía el nodo (`POST /datos`, JSON):

```json
{"nodo":"riego","seq":42,"humedad":61,"luz":37,"bomba":false,
 "bloqueo_s":0,"bloqueo_cfg_s":60,"riego_cfg_s":5,"intervalo_s":5,
 "auto":true,"hum_min":50,"luz_min":20,"riego_por":"auto"}
```

Órdenes que envía la PC al nodo:

| Petición | Efecto |
|---|---|
| `POST /regar` | Enciende la bomba si no está regando ni bloqueada |
| `POST /config?bloqueo=<s>&riego=<s>&auto=<0\|1>&hum=<%>&luz=<%>` | Cambia el bloqueo, la duración, el riego automático y el perfil de la planta |

Rutas del servidor de la PC:

| Ruta | Uso |
|---|---|
| `GET /` | Dashboard |
| `GET /api/estado` | Estado completo en JSON (lo consulta el dashboard cada 2 segundos) |
| `GET /historial.csv` | Descarga del historial |
| `POST /datos` | Entrada de lecturas del nodo |
| `POST /api/regar` | Botón "Regar ahora" |
| `POST /api/config` | Ajustes elegidos en el dashboard |

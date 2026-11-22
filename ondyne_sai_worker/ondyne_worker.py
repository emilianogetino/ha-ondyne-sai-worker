#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import time
import json
import os
import errno
import termios
import threading
import paho.mqtt.client as mqtt


BAUD = 1200
CACHE_DIR = "/data"
CACHE_FILE = os.path.join(CACHE_DIR, "sai_cache.json")
TEMP_FILE = os.path.join(CACHE_DIR, "sai_cache.tmp")

# Tiempos optimizados para 1200 baudios (1 byte = ~8.3 ms):
# - Espera inicial tras enviar comando: 80 ms
# - Espera máxima hasta recibir el primer byte: 600 ms
# - Ventana de silencio tras recibir datos para dar por cerrada la trama: 120 ms (~14 bytes a 1200 baudios)
# - Pausa breve entre registros para no saturar el microcontrolador Ondyne: 40 ms
SERIAL_DRAIN_MAX_TIME = 0.15
SERIAL_POST_WRITE_DELAY = 0.08
SERIAL_FIRST_BYTE_TIMEOUT = 0.60
SERIAL_IDLE_TIMEOUT = 0.12
SERIAL_INTER_CMD_DELAY = 0.04
SERIAL_MAX_READ_TIME = 1.50
SERIAL_MAX_BUFFER_BYTES = 512

fase_actual = "inicializando"
ultima_actividad_bucle = time.monotonic()
ultimas_tramas_hex = {}

try:
    with open("/data/options.json", "r", encoding="utf-8") as f:
        addon_options = json.load(f)
except FileNotFoundError:
    addon_options = {}

PORT = str(addon_options.get("device") or "/dev/ttyUSB_SAI").strip()

MQTT_HOST = str(addon_options.get("mqtt_host") or "core-mosquitto").strip()
MQTT_PORT = int(addon_options.get("mqtt_port") or 1883)
MQTT_USER = str(addon_options.get("mqtt_user") or "").strip()
MQTT_PASS = str(addon_options.get("mqtt_password") or "")

# Tópico base y prefijo de autodescubrimiento configurables (por defecto los valores históricos)
MQTT_BASE_TOPIC = str(addon_options.get("mqtt_base_topic") or "sai/chloride_ups").strip().strip("/")
if not MQTT_BASE_TOPIC:
    MQTT_BASE_TOPIC = "sai/chloride_ups"

DISCOVERY_PREFIX = str(addon_options.get("mqtt_discovery_prefix") or "homeassistant").strip().strip("/")
if not DISCOVERY_PREFIX:
    DISCOVERY_PREFIX = "homeassistant"

# Parámetros de cálculo directo configurables (Batería de Litio 21.6V-27.5V y Potencia W)
VBAT_MIN_LITIO = float(addon_options.get("vbat_min") if addon_options.get("vbat_min") is not None else 21.6)
VBAT_MAX_LITIO = float(addon_options.get("vbat_max") if addon_options.get("vbat_max") is not None else 27.5)
FACTOR_POTENCIA_W = int(addon_options.get("factor_potencia_w") if addon_options.get("factor_potencia_w") is not None else 45)

# Intervalos de sondeo, diagnóstico y depuración serie configurables
POLL_INTERVAL = int(addon_options.get("poll_interval") if addon_options.get("poll_interval") is not None else 1)
DIAGNOSTIC_INTERVAL = int(addon_options.get("diagnostic_interval") if addon_options.get("diagnostic_interval") is not None else 60)
DEBUG_SERIAL = bool(addon_options.get("debug_serial", False))

if not MQTT_HOST or not 1 <= MQTT_PORT <= 65535:
    raise ValueError("Configuración MQTT no válida")
if VBAT_MIN_LITIO >= VBAT_MAX_LITIO:
    raise ValueError(f"Rango de batería no válido: vbat_min ({VBAT_MIN_LITIO}V) debe ser menor que vbat_max ({VBAT_MAX_LITIO}V)")
if FACTOR_POTENCIA_W <= 0:
    raise ValueError("factor_potencia_w debe ser mayor que 0")
if POLL_INTERVAL < 1:
    raise ValueError("poll_interval debe ser al menos 1 segundo")
if DIAGNOSTIC_INTERVAL < 10:
    raise ValueError("diagnostic_interval debe ser al menos 10 segundos")

# TTL dinámico: 30s por defecto con poll_interval=1s; si se sube poll_interval, evita caducidades falsas entre ciclos
TTL_SECONDS = max(30, POLL_INTERVAL * 3 + 15)

TOPIC_ATRIBUTOS = f"{MQTT_BASE_TOPIC}/atributos"
TOPIC_STATUS = f"{MQTT_BASE_TOPIC}/status"

# Valores de respaldo de identidad del dispositivo (se actualizan automáticamente al leer 0xE1, 0xD0 y 0xCF)
DEFAULT_MODEL = "Power Lan 600 (Placa 240134.006)"
DEFAULT_SW_VERSION = "LP970707"
DEFAULT_SERIAL_NUMBER = "UPS00000"

# Definición unificada del dispositivo en Home Assistant (conserva identifiers fijos para no romper historial)
DISPOSITIVO_SAI_CHLORIDE = {
    "identifiers": ["sai_chloride_ondyne_ups"],
    "name": "SAI Chloride Power Lan 600",
    "manufacturer": "Chloride / Ondyne",
    "model": DEFAULT_MODEL,
    "sw_version": DEFAULT_SW_VERSION,
    "serial_number": DEFAULT_SERIAL_NUMBER
}

mqtt_conectado = False
mqtt_session_id = 0
pub_lock = threading.Lock()

# Diccionario estricto para seguimiento de mid: pending_messages[mid] = {"topic": topic, "payload": payload, "retain": retain}
pending_messages = {}

# Registro de PUBACKs tempranos que llegan antes de registrar el mid tras liberar pub_lock
# Formato: early_pubacks[mid] = timestamp_monotonico (evita cualquier deadlock AB-BA con paho-mqtt)
early_pubacks = {}

# Máquina de estados de control
estado_deseado = "offline"
estado_enviado = None
ultimo_payload_atributos = None
atributos_enviados = None

# Control de limpieza de atributos retenidos en el broker
# Inicializado en False para obligar a limpiar posibles datos retenidos antiguos al arrancar en offline
atributos_limpiados_broker = False
limpieza_en_curso = False

# Seguimiento de entidades MQTT Discovery confirmadas por PUBACK
discovery_confirmados = set()

def obtener_catalogo_entidades():
    """Devuelve el catálogo de las 14 entidades MQTT Discovery usando los tópicos y constantes actuales."""
    v_min = VBAT_MIN_LITIO
    v_max = VBAT_MAX_LITIO
    factor_w = FACTOR_POTENCIA_W
    return [
        # --- 3 BINARY SENSORS ---
        (
            "binary_sensor",
            "sai_chloride_dev_en_bateria",
            {
                "name": "Entrada AC",
                "unique_id": "sai_chloride_dev_en_bateria",
                "state_topic": TOPIC_ATRIBUTOS,
                "value_template": "{{ 'ON' if (value_json.en_bateria | bool(false)) else 'OFF' }}",
                "device_class": "problem",
                "icon": "mdi:transmission-tower-off",
            },
        ),
        (
            "binary_sensor",
            "sai_chloride_dev_bateria_baja",
            {
                "name": "Bateria Baja",
                "unique_id": "sai_chloride_dev_bateria_baja",
                "state_topic": TOPIC_ATRIBUTOS,
                "value_template": "{{ 'ON' if (value_json.bateria_baja | bool(false)) else 'OFF' }}",
                "device_class": "battery",
                "icon": "mdi:battery-alert",
            },
        ),
        (
            "binary_sensor",
            "sai_chloride_dev_bypass_activo",
            {
                "name": "Bypass Activo",
                "unique_id": "sai_chloride_dev_bypass_activo",
                "state_topic": TOPIC_ATRIBUTOS,
                "value_template": "{{ 'ON' if (value_json.bypass_activo | bool(false)) else 'OFF' }}",
                "device_class": "running",
                "icon": "mdi:electric-switch",
            },
        ),
        # --- 11 SENSORS ---
        (
            "sensor",
            "sai_chloride_dev_estado",
            {
                "name": "Estado",
                "unique_id": "sai_chloride_dev_estado",
                "state_topic": TOPIC_ATRIBUTOS,
                "value_template": "{{ value_json.estado | string }}",
                "device_class": "enum",
                "options": ["Red OK", "En Bateria", "Bateria Baja", "Bypass Activo"],
                "icon": "mdi:power-plug",
            },
        ),
        (
            "sensor",
            "sai_chloride_dev_v_in",
            {
                "name": "Voltaje Entrada",
                "unique_id": "sai_chloride_dev_v_in",
                "state_topic": TOPIC_ATRIBUTOS,
                "value_template": "{{ value_json.voltaje_entrada | int(0) }}",
                "unit_of_measurement": "V",
                "device_class": "voltage",
                "state_class": "measurement",
                "suggested_display_precision": 0,
                "icon": "mdi:sine-wave",
            },
        ),
        (
            "sensor",
            "sai_chloride_dev_v_out",
            {
                "name": "Voltaje Salida",
                "unique_id": "sai_chloride_dev_v_out",
                "state_topic": TOPIC_ATRIBUTOS,
                "value_template": "{{ value_json.voltaje_salida | int(0) }}",
                "unit_of_measurement": "V",
                "device_class": "voltage",
                "state_class": "measurement",
                "suggested_display_precision": 0,
                "icon": "mdi:power-plug-outline",
            },
        ),
        (
            "sensor",
            "sai_chloride_dev_v_bat",
            {
                "name": "Voltaje Bateria",
                "unique_id": "sai_chloride_dev_v_bat",
                "state_topic": TOPIC_ATRIBUTOS,
                "value_template": "{{ value_json.voltaje_bateria | float(0.0) | round(1) }}",
                "unit_of_measurement": "V",
                "device_class": "voltage",
                "state_class": "measurement",
                "suggested_display_precision": 1,
                "icon": "mdi:car-battery",
            },
        ),
        (
            "sensor",
            "sai_chloride_dev_pct_litio",
            {
                "name": "Porcentaje Bateria Litio",
                "unique_id": "sai_chloride_dev_pct_litio",
                "state_topic": TOPIC_ATRIBUTOS,
                "value_template": (
                    "{% if value_json.porcentaje_bateria_litio is defined %}"
                    "{{ value_json.porcentaje_bateria_litio | int(0) }}"
                    "{% else %}"
                    "{% set v = value_json.voltaje_bateria | float(0.0) %}"
                    f"{{% if v <= {v_min} %}}0{{% elif v >= {v_max} %}}100"
                    f"{{% else %}}{{{{ (((v - {v_min}) / ({v_max} - {v_min})) * 100) | round(0) | int }}}}{{% endif %}}"
                    "{% endif %}"
                ),
                "unit_of_measurement": "%",
                "device_class": "battery",
                "state_class": "measurement",
                "suggested_display_precision": 0,
            },
        ),
        (
            "sensor",
            "sai_chloride_dev_carga_ac",
            {
                "name": "Carga AC",
                "unique_id": "sai_chloride_dev_carga_ac",
                "state_topic": TOPIC_ATRIBUTOS,
                "value_template": "{{ value_json.carga_ac | int(0) }}",
                "unit_of_measurement": "%",
                "state_class": "measurement",
                "suggested_display_precision": 0,
                "icon": "mdi:gauge",
            },
        ),
        (
            "sensor",
            "sai_chloride_dev_potencia_w",
            {
                "name": "Potencia Estimada",
                "unique_id": "sai_chloride_dev_potencia_w",
                "state_topic": TOPIC_ATRIBUTOS,
                "value_template": (
                    "{% if value_json.potencia_estimada is defined %}"
                    "{{ value_json.potencia_estimada | int(0) }}"
                    "{% else %}"
                    f"{{{{ ((value_json.carga_ac | int(0)) * {factor_w}) | int(0) }}}}"
                    "{% endif %}"
                ),
                "unit_of_measurement": "W",
                "device_class": "power",
                "state_class": "measurement",
                "suggested_display_precision": 0,
                "icon": "mdi:flash",
            },
        ),
        (
            "sensor",
            "sai_chloride_dev_esfuerzo_inversor",
            {
                "name": "Esfuerzo Inversor",
                "unique_id": "sai_chloride_dev_esfuerzo_inversor",
                "state_topic": TOPIC_ATRIBUTOS,
                "value_template": "{{ value_json.esfuerzo_inversor | int(0) }}",
                "unit_of_measurement": "%",
                "state_class": "measurement",
                "suggested_display_precision": 0,
                "icon": "mdi:current-dc",
            },
        ),
        (
            "sensor",
            "sai_chloride_dev_cargador",
            {
                "name": "Cargador",
                "unique_id": "sai_chloride_dev_cargador",
                "state_topic": TOPIC_ATRIBUTOS,
                "value_template": "{{ value_json.cargador | int(0) }}",
                "unit_of_measurement": "%",
                "state_class": "measurement",
                "suggested_display_precision": 0,
                "icon": "mdi:battery-charging",
            },
        ),
        (
            "sensor",
            "sai_chloride_dev_cortes_eeprom",
            {
                "name": "Cortes de Red Acumulados",
                "unique_id": "sai_chloride_dev_cortes_eeprom",
                "state_topic": TOPIC_ATRIBUTOS,
                "value_template": "{{ value_json.cortes_acumulados | int(0) }}",
                "state_class": "total_increasing",
                "suggested_display_precision": 0,
                "icon": "mdi:counter",
                "entity_category": "diagnostic",
            },
        ),
        (
            "sensor",
            "sai_chloride_dev_codigo_alarma",
            {
                "name": "Codigo Alarma",
                "unique_id": "sai_chloride_dev_codigo_alarma",
                "state_topic": TOPIC_ATRIBUTOS,
                "value_template": "{{ value_json.alarma | string }}",
                "icon": "mdi:alert-outline",
                "entity_category": "diagnostic",
            },
        ),
    ]

def construir_mensajes_discovery():
    """Genera la lista de tuplas (topic, payload_json) para las 14 entidades de MQTT Discovery."""
    availability_cfg = [
        {
            "topic": TOPIC_STATUS,
            "payload_available": "online",
            "payload_not_available": "offline"
        }
    ]
    mensajes = []
    for comp, object_id, cfg in obtener_catalogo_entidades():
        topic = f"{DISCOVERY_PREFIX}/{comp}/{object_id}/config"
        payload_dict = dict(cfg)
        payload_dict["availability"] = availability_cfg
        payload_dict["device"] = dict(DISPOSITIVO_SAI_CHLORIDE)
        mensajes.append((topic, json.dumps(payload_dict, ensure_ascii=False)))
    return mensajes

DISCOVERY_MESSAGES = construir_mensajes_discovery()
DISCOVERY_TOPICS = {t for t, _ in DISCOVERY_MESSAGES}

def reconstruir_discovery_si_necesario(forzar_republicacion=True):
    """Regenera los mensajes de MQTT Discovery con los tópicos y la identidad actuales del SAI."""
    global DISCOVERY_MESSAGES, DISCOVERY_TOPICS
    nuevos_mensajes = construir_mensajes_discovery()
    nuevos_topics = {t for t, _ in nuevos_mensajes}
    with pub_lock:
        DISCOVERY_MESSAGES = nuevos_mensajes
        DISCOVERY_TOPICS = nuevos_topics
        if forzar_republicacion:
            discovery_confirmados.clear()

def leer_identidad_sai(fd):
    """Consulta una sola vez al arrancar 0xE1 (Serie), 0xD0 (Firmware) y 0xCF (Potencia VA) usando respaldo si falla."""
    global fase_actual
    fase_actual = "leyendo identidad SAI (0xE1, 0xD0, 0xCF)"
    serie_raw = consultar_registro(fd, 0xE1, "SERIAL")
    fw_raw = consultar_registro(fd, 0xD0, "FIRMWARE")
    va_raw = consultar_registro(fd, 0xCF, "POTENCIA_VA")

    cambios = False
    detectados = []
    algun_campo_valido = False

    with pub_lock:
        # Validar número de serie (alfanumérico sin barras, p. ej. UPS00000)
        if serie_raw and "/" not in serie_raw and serie_raw.replace("-", "").replace("_", "").isalnum():
            algun_campo_valido = True
            if DISPOSITIVO_SAI_CHLORIDE["serial_number"] != serie_raw:
                DISPOSITIVO_SAI_CHLORIDE["serial_number"] = serie_raw
                cambios = True
            detectados.append(f"serie={serie_raw}")
        else:
            detectados.append(f"serie={DISPOSITIVO_SAI_CHLORIDE['serial_number']} (respaldo)")

        # Validar firmware ROM (alfanumérico sin barras, p. ej. LP970707)
        if fw_raw and "/" not in fw_raw and fw_raw.replace(".", "").replace("-", "").isalnum():
            algun_campo_valido = True
            if DISPOSITIVO_SAI_CHLORIDE["sw_version"] != fw_raw:
                DISPOSITIVO_SAI_CHLORIDE["sw_version"] = fw_raw
                cambios = True
            detectados.append(f"firmware={fw_raw}")
        else:
            detectados.append(f"firmware={DISPOSITIVO_SAI_CHLORIDE['sw_version']} (respaldo)")

        # Validar potencia nominal (p. ej. 060 -> 600 VA)
        if va_raw and va_raw.isdigit() and int(va_raw) > 0:
            algun_campo_valido = True
            potencia_va = int(va_raw) * 10
            nuevo_modelo = f"Power Lan {potencia_va} (Placa 240134.006)"
            if DISPOSITIVO_SAI_CHLORIDE["model"] != nuevo_modelo:
                DISPOSITIVO_SAI_CHLORIDE["model"] = nuevo_modelo
                cambios = True
            detectados.append(f"potencia={potencia_va}VA")
        else:
            detectados.append(f"modelo={DISPOSITIVO_SAI_CHLORIDE['model']} (respaldo)")

    if cambios:
        reconstruir_discovery_si_necesario(forzar_republicacion=True)

    print(
        f"[IDENTIDAD SAI] {', '.join(detectados)}"
        + (" | Discovery actualizado." if cambios else " | Coincide con valores por defecto."),
        flush=True
    )
    return algun_campo_valido

def calcular_porcentaje_litio(v_bat):
    """Calcula el porcentaje de batería entre vbat_min (0%) y vbat_max (100%)."""
    if v_bat <= VBAT_MIN_LITIO:
        return 0
    if v_bat >= VBAT_MAX_LITIO:
        return 100
    return int(round(((v_bat - VBAT_MIN_LITIO) / (VBAT_MAX_LITIO - VBAT_MIN_LITIO)) * 100))

def _aplicar_confirmacion_puback_unlocked(msg_info):
    """Actualiza el estado interno tras confirmar un PUBACK (debe llamarse con pub_lock adquirido)."""
    global estado_enviado, atributos_enviados, atributos_limpiados_broker, limpieza_en_curso
    topic = msg_info["topic"]
    payload = msg_info["payload"]
    if topic in DISCOVERY_TOPICS:
        discovery_confirmados.add(topic)
    elif topic == TOPIC_STATUS:
        estado_enviado = payload
    elif topic == TOPIC_ATRIBUTOS:
        if payload == "":
            # Confirmación PUBACK exclusiva del mensaje de limpieza de atributos retenidos
            atributos_limpiados_broker = True
            limpieza_en_curso = False
        else:
            atributos_enviados = payload

def _purgar_early_pubacks_unlocked(ahora):
    """Elimina entradas antiguas de early_pubacks (ej. mensajes QoS 0) para mantener memoria acotada."""
    expirados = [m for m, ts in early_pubacks.items() if (ahora - ts) > 60.0]
    for m in expirados:
        early_pubacks.pop(m, None)

def on_connect(client, userdata, flags, rc):
    global mqtt_conectado, mqtt_session_id, estado_enviado, atributos_enviados, atributos_limpiados_broker, limpieza_en_curso
    if rc == 0:
        with pub_lock:
            # Con clean_session=True, la sesión es nueva: reiniciamos primero el estado protegido
            mqtt_session_id += 1
            estado_enviado = None
            atributos_enviados = None
            pending_messages.clear()
            early_pubacks.clear()
            discovery_confirmados.clear()
            limpieza_en_curso = False
            if estado_deseado == "offline":
                atributos_limpiados_broker = False
            # Solo habilitamos mqtt_conectado tras reinicializar todo el estado interno bajo cerrojo
            mqtt_conectado = True
        print("Conectado exitosamente al broker MQTT. Publicando autodescubrimiento de 14 entidades...", flush=True)
    else:
        with pub_lock:
            mqtt_conectado = False
        print(f"Error de conexión MQTT, código de retorno: {rc}", flush=True)

def on_disconnect(client, userdata, rc):
    global mqtt_conectado, mqtt_session_id, limpieza_en_curso
    with pub_lock:
        mqtt_conectado = False
        mqtt_session_id += 1
        # Con clean_session=True, cualquier mensaje en vuelo sin PUBACK al caer la conexión no debe darse por confirmado
        pending_messages.clear()
        early_pubacks.clear()
        discovery_confirmados.clear()
        limpieza_en_curso = False
    print(f"Desconectado del broker MQTT (rc={rc}). Se requerirá reintentar mensajes no confirmados al reconectar.", flush=True)

def on_publish(client, userdata, mid):
    with pub_lock:
        if mid in pending_messages:
            msg_info = pending_messages.pop(mid)
            _aplicar_confirmacion_puback_unlocked(msg_info)
        else:
            # Si el PUBACK llega antes de que publicar_seguro registre el mid (sin bloquear client.publish),
            # lo anotamos aquí para procesarlo de inmediato en publicar_seguro.
            ahora = time.monotonic()
            early_pubacks[mid] = ahora
            if len(early_pubacks) > 128:
                _purgar_early_pubacks_unlocked(ahora)

def publicar_seguro(client, topic, payload, qos=1, retain=True):
    """Publica sin retener pub_lock durante client.publish() para impedir deadlocks AB-BA con paho-mqtt."""
    with pub_lock:
        if not mqtt_conectado:
            return False
        session_actual = mqtt_session_id

    try:
        # Llamada a paho-mqtt estrictamente FUERA de pub_lock (evita interbloqueo con _out_message_mutex de paho)
        info = client.publish(topic, payload=payload, qos=qos, retain=retain)
    except Exception as e:
        print(f"Excepción publicando en {topic}: {e}", flush=True)
        return False

    if info.rc != mqtt.MQTT_ERR_SUCCESS:
        return False

    with pub_lock:
        # Si hubo desconexión/reconexión mientras se publicaba, descartamos el registro de la sesión vieja
        if not mqtt_conectado or mqtt_session_id != session_actual:
            return False

        if qos == 1:
            msg_info = {
                "topic": topic,
                "payload": payload,
                "retain": retain
            }
            if info.mid in early_pubacks:
                early_pubacks.pop(info.mid, None)
                _aplicar_confirmacion_puback_unlocked(msg_info)
            else:
                pending_messages[info.mid] = msg_info
        else:
            # En QoS 0 limpiamos cualquier marca temprana de on_publish para no acumular entradas
            early_pubacks.pop(info.mid, None)

    return True

def evaluar_cache_y_actualizar_estado():
    """Evalúa la caché física respecto al TTL y actualiza las variables de estado deseado bajo cerrojo."""
    global estado_deseado, ultimo_payload_atributos, atributos_limpiados_broker
    current_time = time.time()
    cache_actual = leer_cache_existente()

    validez_cache = False
    if cache_actual:
        file_time = cache_actual.get("timestamp", 0)
        if type(file_time) is not bool and isinstance(file_time, (int, float)) and 0 < file_time <= current_time and (current_time - file_time) <= TTL_SECONDS:
            validez_cache = True

    with pub_lock:
        nuevo_estado = "online" if validez_cache else "offline"
        if nuevo_estado == "offline":
            if estado_deseado != "offline":
                atributos_limpiados_broker = False
            estado_deseado = "offline"
            ultimo_payload_atributos = None
        else:
            estado_deseado = "online"
            ultimo_payload_atributos = json.dumps(cache_actual)

    return validez_cache

def gestionar_mqtt_asincrono(client):
    global atributos_enviados, limpieza_en_curso, atributos_limpiados_broker
    with pub_lock:
        if not mqtt_conectado:
            return

        do_publish_discovery = []
        do_publish_status = False
        status_payload = None
        do_publish_clear = False
        do_publish_attrs = False
        attrs_payload = None

        # 0. Garantizar publicación de las 14 configuraciones de MQTT Discovery (QoS 1, retain=True)
        topics_en_vuelo = {m["topic"] for m in pending_messages.values()}
        for disc_topic, disc_payload in DISCOVERY_MESSAGES:
            if disc_topic not in discovery_confirmados and disc_topic not in topics_en_vuelo:
                do_publish_discovery.append((disc_topic, disc_payload))

        # 1. Determinar si hay una limpieza pendiente de confirmación
        # Aunque estado_deseado haya pasado a "online", si atributos_limpiados_broker es False, primero debe limpiarse
        if not atributos_limpiados_broker:
            limpieza_pendiente = any(m["topic"] == TOPIC_ATRIBUTOS and m["payload"] == "" for m in pending_messages.values())
            if not limpieza_pendiente and not limpieza_en_curso:
                do_publish_clear = True
                limpieza_en_curso = True

        # 2. Gestionar estado online/offline (QoS 1)
        # Mientras atributos_limpiados_broker sea False, el único estado permitido hacia el broker es "offline"
        target_status = "online" if (estado_deseado == "online" and atributos_limpiados_broker) else "offline"
        if target_status != estado_enviado:
            status_pending = any(m["topic"] == TOPIC_STATUS and m["payload"] == target_status for m in pending_messages.values())
            if not status_pending:
                do_publish_status = True
                status_payload = target_status

        # 3. Gestionar atributos normales (QoS 0) solo si estamos online Y la limpieza previa está confirmada por PUBACK
        if estado_deseado == "online" and atributos_limpiados_broker and not limpieza_en_curso:
            if ultimo_payload_atributos and ultimo_payload_atributos != atributos_enviados:
                do_publish_attrs = True
                attrs_payload = ultimo_payload_atributos

    # Ejecución fuera del bloqueo de evaluación y fuera de pub_lock durante client.publish()
    for disc_topic, disc_payload in do_publish_discovery:
        publicar_seguro(client, disc_topic, disc_payload, qos=1, retain=True)

    if do_publish_clear:
        success = publicar_seguro(client, TOPIC_ATRIBUTOS, "", qos=1, retain=True)
        if not success:
            with pub_lock:
                limpieza_en_curso = False

    if do_publish_status:
        publicar_seguro(client, TOPIC_STATUS, status_payload, qos=1, retain=True)

    if do_publish_attrs:
        if publicar_seguro(client, TOPIC_ATRIBUTOS, attrs_payload, qos=0, retain=True):
            with pub_lock:
                atributos_enviados = attrs_payload

def abrir_puerto_serie(port_path):
    """Abre y configura el puerto serie en modo RAW estricto (1200 8N1, sin eco, sin modo canónico ni control de flujo)."""
    fd = os.open(port_path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        attrs = termios.tcgetattr(fd)
        # iflag: desactivar toda traducción de entrada (ICRNL, INLCR, IGNCR) y control de flujo software (IXON, IXOFF, IXANY)
        attrs[0] = 0
        # oflag: desactivar procesado de salida (OPOST, ONLCR, OCRNL)
        attrs[1] = 0
        # cflag: 8N1, lectura habilitada (CREAD), ignorar líneas de control de módem (CLOCAL), sin control de flujo hardware
        cflag = attrs[2]
        cflag &= ~(termios.CSIZE | termios.PARENB | termios.PARODD | termios.CSTOPB)
        if hasattr(termios, "CRTSCTS"):
            cflag &= ~termios.CRTSCTS
        cflag |= (termios.CS8 | termios.CREAD | termios.CLOCAL)
        attrs[2] = cflag
        # lflag: modo no canónico (raw), desactivar eco (ECHO) y señales (ISIG, IEXTEN)
        attrs[3] = 0
        # Velocidad de entrada y salida: 1200 baudios
        attrs[4] = termios.B1200
        attrs[5] = termios.B1200
        # Lecturas puramente no bloqueantes gobernadas por temporización en Python
        attrs[6][termios.VMIN] = 0
        attrs[6][termios.VTIME] = 0

        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        termios.tcflush(fd, termios.TCIOFLUSH)
        os.set_blocking(fd, False)
        time.sleep(0.1)
        return fd
    except Exception:
        try:
            os.close(fd)
        except Exception:
            pass
        raise

def vaciar_buffer_entrada(fd, nombre_registro):
    """Limpia los bytes residuales del búfer serie con un límite estricto de tiempo y tamaño."""
    try:
        termios.tcflush(fd, termios.TCIFLUSH)
    except Exception:
        pass

    inicio = time.monotonic()
    descartados = bytearray()
    while (time.monotonic() - inicio) < SERIAL_DRAIN_MAX_TIME and len(descartados) < SERIAL_MAX_BUFFER_BYTES:
        try:
            chunk = os.read(fd, 256)
            if not chunk:
                break
            descartados.extend(chunk)
        except BlockingIOError:
            break
        except OSError as e:
            if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                break
            print(f"[SERIE][{nombre_registro}] Aviso al vaciar búfer de entrada: {e}", flush=True)
            break

    if descartados:
        hex_desc = " ".join(f"{b:02X}" for b in descartados)
        print(f"[SERIE][{nombre_registro}] Descartados {len(descartados)} bytes residuales previos: [{hex_desc}]", flush=True)

def consultar_registro(fd, cmd_byte, nombre_registro="REG"):
    """Envía comando [cmd_byte, 0x0D] con ventana rápida de fin de trama (120 ms tras recibir datos) y espera inicial de hasta 600 ms."""
    global ultima_actividad_bucle
    ultima_actividad_bucle = time.monotonic()
    os.set_blocking(fd, False)
    vaciar_buffer_entrada(fd, nombre_registro)

    trama_tx = bytes([cmd_byte, 0x0D])
    escritos = os.write(fd, trama_tx)
    if escritos != len(trama_tx):
        raise OSError(f"Escritura serie incompleta en {nombre_registro}: {escritos}/{len(trama_tx)} bytes")

    time.sleep(SERIAL_POST_WRITE_DELAY)

    response = bytearray()
    inicio_absoluto = time.monotonic()
    ultima_recepcion = inicio_absoluto
    limite_alcanzado = False

    while True:
        ahora = time.monotonic()
        if (ahora - inicio_absoluto) >= SERIAL_MAX_READ_TIME:
            limite_alcanzado = True
            break
        # Si ya hemos recibido bytes, cerramos la lectura tras 120 ms de silencio; si aún no llegó nada, esperamos hasta 600 ms
        ventana_silencio = SERIAL_IDLE_TIMEOUT if response else SERIAL_FIRST_BYTE_TIMEOUT
        if (ahora - ultima_recepcion) >= ventana_silencio:
            break
        if len(response) >= SERIAL_MAX_BUFFER_BYTES:
            limite_alcanzado = True
            break

        try:
            chunk = os.read(fd, 64)
            if chunk:
                response.extend(chunk)
                ultima_recepcion = time.monotonic()
            else:
                time.sleep(0.015)
        except BlockingIOError:
            time.sleep(0.015)
        except OSError as e:
            if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                time.sleep(0.015)
            else:
                raise

    time.sleep(SERIAL_INTER_CMD_DELAY)

    caracteres = []
    for b in response:
        if b == 0x0D:
            caracteres.append("/")
        elif 32 <= b <= 126:
            caracteres.append(chr(b))
    resultado = "".join(caracteres).strip("/")

    rx_hex = " ".join(f"{b:02X}" for b in response) if response else "SIN BYTES"
    duracion_ms = int((time.monotonic() - inicio_absoluto) * 1000)
    ultimas_tramas_hex[nombre_registro] = f"[{rx_hex}]->{resultado!r}"

    # En modo punto medio, solo imprimimos el detalle individual si hay anomalía, o siempre si debug_serial está activo
    if not response or limite_alcanzado:
        motivo = "LÍMITE ABSOLUTO ALCANZADO" if limite_alcanzado else "SIN RESPUESTA"
        print(
            f"[SERIE][ANOMALÍA] {nombre_registro} (0x{cmd_byte:02X}) [{motivo}] en {duracion_ms}ms | "
            f"RX ({len(response)} bytes): [{rx_hex}] -> Decodificado: {resultado!r}",
            flush=True
        )
    elif DEBUG_SERIAL:
        print(
            f"[SERIE][DEBUG] {nombre_registro} (0x{cmd_byte:02X}) en {duracion_ms}ms | "
            f"TX: [{cmd_byte:02X} 0D] | RX ({len(response)} bytes): [{rx_hex}] -> Decodificado: {resultado!r}",
            flush=True
        )
    return resultado

def validar_ciclo_estricto(est, byp, vin, vout, vbat, load, inv, chg, alm, eep):
    if est not in ("0/0", "0/1", "1/1"):
        return False
    if not byp:
        return False
    if not vin.isdigit() or not vout.isdigit() or not vbat.isdigit():
        return False
    if not load.isdigit() or not inv.isdigit() or not chg.isdigit():
        return False
    if not alm:
        return False

    partes_eep = eep.split("/")
    if len(partes_eep) < 3:
        return False
    if not partes_eep[2].isdigit():
        return False

    return True

def write_cache_atomic(data):
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(TEMP_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(TEMP_FILE, CACHE_FILE)
        return True
    except Exception as e:
        print(f"Error en escritura atómica de caché: {e}", flush=True)
        return False

def leer_cache_existente():
    if os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return None

def main():
    global fase_actual, ultima_actividad_bucle
    if not PORT:
        raise ValueError("No se ha seleccionado ningún puerto serie")

    # Crear la carpeta desde el propio worker, incluso antes de la primera lectura válida.
    os.makedirs(CACHE_DIR, exist_ok=True)
    print("Iniciando Worker persistente de Ondyne SAI (Versión 2.8.1 - Aislado en /data + Configurable + MQTT Discovery)...", flush=True)
    print(f"Carpeta de caché preparada: {CACHE_DIR}", flush=True)
    print(f"Archivo de caché: {CACHE_FILE} (TTL={TTL_SECONDS}s)", flush=True)
    print(f"Puerto serie configurado: {PORT}", flush=True)
    print(f"Tópico base MQTT: {MQTT_BASE_TOPIC} (Discovery prefix: {DISCOVERY_PREFIX})", flush=True)
    print(
        f"Parámetros de cálculo: vbat_min={VBAT_MIN_LITIO}V, vbat_max={VBAT_MAX_LITIO}V, "
        f"factor_potencia={FACTOR_POTENCIA_W}W/u | poll={POLL_INTERVAL}s, diag={DIAGNOSTIC_INTERVAL}s, debug_serial={DEBUG_SERIAL}",
        flush=True
    )
    print(f"Entidades MQTT Discovery integradas: {len(DISCOVERY_MESSAGES)}", flush=True)

    fd = None
    consecutive_errors = 0
    ultimo_diagnostico = time.monotonic()
    ciclos_correctos = 0
    ciclos_fallidos = 0
    ultimo_resultado = "Aún no se ha completado ninguna lectura."
    primera_lectura_completada = False
    identidad_leida = False
    estado_operativo_anterior = None

    # Vigía independiente: solo emite alerta si el bucle principal lleva más de 30s (o poll_interval + 25s) sin avanzar de fase
    umbral_vigia = max(30.0, POLL_INTERVAL + 25.0)
    def hilo_latido():
        while True:
            time.sleep(15)
            inactividad = time.monotonic() - ultima_actividad_bucle
            if inactividad >= umbral_vigia:
                with pub_lock:
                    mqtt_ok = mqtt_conectado
                print(
                    f"[ALERTA VIGÍA] El bucle lleva {int(inactividad)}s detenido en fase={fase_actual} | "
                    f"MQTT={'conectado' if mqtt_ok else 'desconectado'} | "
                    f"cache={'presente' if os.path.isfile(CACHE_FILE) else 'NO creada'}",
                    flush=True
                )

    threading.Thread(target=hilo_latido, name="ondyne-heartbeat", daemon=True).start()

    client = mqtt.Client(client_id="ondyne_sai_worker", clean_session=True)
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_publish = on_publish
    client.will_set(TOPIC_STATUS, payload="offline", qos=1, retain=True)

    if MQTT_USER and MQTT_PASS:
        client.username_pw_set(MQTT_USER, MQTT_PASS)

    try:
        client.connect_async(MQTT_HOST, MQTT_PORT, 60)
        client.loop_start()
    except Exception as e:
        print(f"Aviso al iniciar conexión asíncrona MQTT: {e}", flush=True)

    def emitir_diagnostico_si_corresponde():
        nonlocal ultimo_diagnostico, ciclos_correctos, ciclos_fallidos, ultimo_resultado
        ahora = time.monotonic()
        if ahora - ultimo_diagnostico < DIAGNOSTIC_INTERVAL:
            return
        with pub_lock:
            mqtt_ok = mqtt_conectado
            disc_ok = len(discovery_confirmados)
            st_env = estado_enviado or "ninguno"
        cache_ok = os.path.isfile(CACHE_FILE)
        print(
            f"DIAGNÓSTICO ({DIAGNOSTIC_INTERVAL}s) | "
            f"OK={ciclos_correctos}, fallos={ciclos_fallidos} | "
            f"cache={'OK' if cache_ok else 'NO'} | "
            f"MQTT={'OK' if mqtt_ok else 'OFF'} (status={st_env}, Discovery={disc_ok}/{len(DISCOVERY_MESSAGES)}) | "
            f"{ultimo_resultado}",
            flush=True
        )
        ultimo_diagnostico = ahora
        ciclos_correctos = 0
        ciclos_fallidos = 0

    while True:
        try:
            inicio_ciclo = time.monotonic()
            ultima_actividad_bucle = inicio_ciclo
            evaluar_cache_y_actualizar_estado()
            gestionar_mqtt_asincrono(client)

            if fd is None:
                if os.path.exists(PORT):
                    fase_actual = f"abriendo puerto serie {PORT}"
                    fd = abrir_puerto_serie(PORT)
                    print(f"Puerto serie {PORT} abierto y configurado en modo RAW (1200 8N1) correctamente.", flush=True)
                    if not identidad_leida:
                        identidad_leida = leer_identidad_sai(fd)
                        gestionar_mqtt_asincrono(client)
                else:
                    fase_actual = f"esperando aparición del puerto {PORT}"
                    print(f"Aviso: El puerto serie {PORT} no existe todavía. Reintentando en 5s...", flush=True)
                    time.sleep(5)
                    continue

            ultimas_tramas_hex.clear()

            # 10 comandos originales en orden estricto.
            fase_actual = "leyendo EST (0xDD)"
            est_raw  = consultar_registro(fd, 0xDD, "EST")
            fase_actual = "leyendo BYP (0x93)"
            byp_raw  = consultar_registro(fd, 0x93, "BYP")
            fase_actual = "leyendo VIN (0xE9)"
            vin_raw  = consultar_registro(fd, 0xE9, "VIN")
            fase_actual = "leyendo VOUT (0xA5)"
            vout_raw = consultar_registro(fd, 0xA5, "VOUT")
            fase_actual = "leyendo VBAT (0xD3)"
            vbat_raw = consultar_registro(fd, 0xD3, "VBAT")
            fase_actual = "leyendo LOAD (0xE7)"
            load_raw = consultar_registro(fd, 0xE7, "LOAD")
            fase_actual = "leyendo INV (0xD1)"
            inv_raw  = consultar_registro(fd, 0xD1, "INV")
            fase_actual = "leyendo CHG (0xEE)"
            chg_raw  = consultar_registro(fd, 0xEE, "CHG")
            fase_actual = "leyendo ALM (0xD2)"
            alm_raw  = consultar_registro(fd, 0xD2, "ALM")
            fase_actual = "leyendo EEPROM (0xCB)"
            eep_raw  = consultar_registro(fd, 0xCB, "EEPROM")
            fase_actual = "validando y guardando lectura"

            if not validar_ciclo_estricto(est_raw, byp_raw, vin_raw, vout_raw, vbat_raw, load_raw, inv_raw, chg_raw, alm_raw, eep_raw):
                consecutive_errors += 1
                ciclos_fallidos += 1
                resumen_hex = ", ".join(f"{k}={v}" for k, v in ultimas_tramas_hex.items())
                ultimo_resultado = f"lectura serie inválida (fallo consecutivo #{consecutive_errors})"
                print(
                    f"[VALIDACIÓN] Advertencia: {ultimo_resultado} | Tramas RX: {resumen_hex}",
                    flush=True
                )
                emitir_diagnostico_si_corresponde()

                if consecutive_errors >= 3:
                    print("Reiniciando descriptor de puerto por 3 fallos físicos consecutivos...", flush=True)
                    if fd is not None:
                        try:
                            os.close(fd)
                        except Exception:
                            pass
                        fd = None
                    consecutive_errors = 0

                fase_actual = "esperando reintento tras lectura inválida"
                time.sleep(2)
                continue

            errores_previos = consecutive_errors
            consecutive_errors = 0

            if est_raw == "1/1":
                estado_texto = "Bateria Baja"
            elif est_raw == "0/1":
                estado_texto = "En Bateria"
            elif byp_raw == "024":
                estado_texto = "Bypass Activo"
            elif est_raw == "0/0":
                estado_texto = "Red OK"
            else:
                estado_texto = est_raw

            v_bat = round(int(vbat_raw) / 10.0, 1)
            v_in  = int(vin_raw)
            v_out = int(vout_raw)
            carga = int(load_raw)
            inv   = int(inv_raw)
            chg   = int(chg_raw)

            partes_eep = eep_raw.split("/")
            cortes_eeprom = int(partes_eep[2])

            pct_litio = calcular_porcentaje_litio(v_bat)
            potencia_w = int(carga * FACTOR_POTENCIA_W)

            datos = {
                "estado": estado_texto,
                "en_bateria": est_raw in ("0/1", "1/1"),
                "bateria_baja": est_raw == "1/1",
                "bypass_activo": byp_raw == "024",
                "voltaje_entrada": v_in,
                "voltaje_salida": v_out,
                "voltaje_bateria": v_bat,
                "porcentaje_bateria_litio": pct_litio,
                "carga_ac": carga,
                "potencia_estimada": potencia_w,
                "esfuerzo_inversor": inv,
                "cargador": chg,
                "cortes_acumulados": cortes_eeprom,
                "alarma": alm_raw,
                "estado_crudo": est_raw,
                "timestamp": time.time()
            }

            duracion_ciclo = round(time.monotonic() - inicio_ciclo, 2)
            if write_cache_atomic(datos):
                ciclos_correctos += 1
                ultimo_resultado = (
                    f"ciclo={duracion_ciclo}s | estado={estado_texto}, entrada={v_in}V, "
                    f"salida={v_out}V, batería={v_bat}V ({pct_litio}%), carga={carga}% ({potencia_w}W), cortes={cortes_eeprom}"
                )
                estado_operativo_actual = (estado_texto, cortes_eeprom, alm_raw)
                if not primera_lectura_completada:
                    print(f"[INICIO OK] Primera lectura válida registrada ({duracion_ciclo}s): {ultimo_resultado}", flush=True)
                    primera_lectura_completada = True
                elif errores_previos > 0:
                    print(f"[RECUPERACIÓN] Lectura válida recuperada tras {errores_previos} fallo(s): {ultimo_resultado}", flush=True)
                elif estado_operativo_actual != estado_operativo_anterior:
                    print(f"[EVENTO SAI] Cambio detectado -> {ultimo_resultado} (alarma={alm_raw})", flush=True)
                estado_operativo_anterior = estado_operativo_actual

                evaluar_cache_y_actualizar_estado()
                gestionar_mqtt_asincrono(client)
            else:
                ciclos_fallidos += 1
                ultimo_resultado = "lectura válida, pero falló la escritura de la caché"
                print("Error crítico: Escritura atómica fallida. Se descarta el ciclo para proteger la caché.", flush=True)

            emitir_diagnostico_si_corresponde()
            fase_actual = "esperando siguiente ciclo"
            ultima_actividad_bucle = time.monotonic()

        except Exception as e:
            ciclos_fallidos += 1
            ultimo_resultado = f"excepción en el bucle principal ({type(e).__name__}): {e}"
            print(f"Excepción en bucle principal del worker: {e}", flush=True)
            emitir_diagnostico_si_corresponde()
            if fd is not None:
                try:
                    os.close(fd)
                except Exception:
                    pass
                fd = None
            fase_actual = "recuperando tras excepción"
            time.sleep(5)

        time.sleep(POLL_INTERVAL)

if __name__ == "__main__":
    main()

# Changelog

## 2.8.2
- Actualizacion de la imagen base de `alpine3.18` (Python 3.11, EOL) a `python:3.12-alpine` oficial multi-arquitectura (`amd64` y `aarch64`) declarada directamente en `Dockerfile`, eliminando el archivo obsoleto `build.yaml` (resuelve el aviso de Supervisor) y manteniendo `paho-mqtt==1.6.1`.
- Optimizacion del `Dockerfile`: eliminacion de `gcc`, `musl-dev` y `python3-dev` (innecesarios al ser `paho-mqtt` Python puro), reduciendo drasticamente el tamano final de la imagen.
- Verificacion de compatibilidad con Python 3.12 y de los 13 escenarios de prueba unitaria (`test_ondyne_worker.py`).

## 2.8.1
- Aislamiento completo del complemento: la cache atomica pasa de `/config/ondyne_sai/sai_cache.json` al almacenamiento privado `/data/sai_cache.json`, sin dejar ningun archivo externo en `/config`.
- Eliminacion del bloque `map:` en `config.yaml` (resuelve la advertencia de Supervisor sobre la opcion obsoleta `config` y mejora la puntuacion de seguridad del complemento).
- Eliminacion de la arquitectura obsoleta `armv7` en `config.yaml` y `build.yaml`, manteniendo soporte nativo `amd64` y `aarch64` sin warnings de validacion.
- Nuevo escenario de prueba unitaria #13 que verifica el aislamiento de la cache en `/data`.

## 2.8.0
- Nuevas opciones configurables desde la interfaz de Home Assistant (con los valores actuales como predeterminados): `mqtt_base_topic` (`sai/chloride_ups`), `mqtt_discovery_prefix` (`homeassistant`), `vbat_min` (`21.6`), `vbat_max` (`27.5`), `factor_potencia_w` (`45`), `poll_interval` (`1`), `diagnostic_interval` (`60`) y `debug_serial` (`false`).
- Autodeteccion automatica de identidad hardware al arrancar consultando una sola vez `0xE1` (numero de serie), `0xD0` (firmware ROM) y `0xCF` (potencia nominal VA), con respaldo seguro a los valores del Chloride Power Lan 600 y conservando los `identifiers` y `unique_id` fijos.
- Ajuste dinamico de TTL y del vigia en funcion de `poll_interval` (manteniendo 30 s exactos con la configuracion por defecto).
- Modo de depuracion serie (`debug_serial`) que muestra en el registro cada trama TX/RX en hexadecimal bajo demanda sin ensuciar el log normal.
- Ampliacion de la suite a 12 pruebas unitarias verificadas (incluyendo configuracion dinamica, autodeteccion de identidad por PTY y registro debug).

## 2.7.1
- Correccion critica de interbloqueo (deadlock AB-BA) con paho-mqtt 1.6.1 al publicar en rafaga los 14 mensajes QoS 1 de MQTT Discovery: `client.publish()` se ejecuta ahora siempre fuera de `pub_lock` con soporte seguro para PUBACKs tempranos (`early_pubacks`).
- Incorporacion del estado de disponibilidad (`status=online/offline`) en la linea de `DIAGNOSTICO (60s)`.
- Nuevo escenario de prueba unitaria #10 que simula contencion de `_out_message_mutex` de paho-mqtt y confirma la transicion a `online`.

## 2.7.0
- Integracion completa de MQTT Discovery dentro del propio worker: creacion automatica del dispositivo "SAI Chloride Power Lan 600" y sus 14 entidades en Home Assistant con confirmacion PUBACK (QoS 1, retain=True), conservando los mismos unique_id para mantener el historial y las tarjetas Lovelace.
- Calculo directo en Python de Porcentaje Bateria Litio (21.6 V a 27.5 V) y Potencia Estimada (W) incluidos en el payload JSON y en la cache atomica.
- Eliminacion de la dependencia de `/config/packages/sai.yaml` y de `ondyne_reader.py`: el complemento es ahora 100 % autonomo.

## 2.6.6
- Optimizacion de lectura serie RS-232 a 1200 baudios: reduccion del ciclo completo de 10 comandos a ~3 segundos mediante doble ventana de silencio (120 ms tras recepcion) y pausa entre ciclos de 1 s.
- Incorporacion de iconos del complemento (icon.png y logo.png), ayuda detallada integrada (DOCS.md), historial de cambios (CHANGELOG.md) y traducciones de interfaz (translations/es.yaml y translations/en.yaml).

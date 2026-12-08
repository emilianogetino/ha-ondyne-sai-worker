# Documentacion del Add-on: Ondyne SAI RS-232 Worker (v2.8.2)

Este complemento es **100 % autonomo y configurable**: se comunica por puerto serie RS-232 (1200 baudios, 8N1, modo RAW) con un SAI Chloride Power Lan (placa electronica Ondyne LP970707), autodetecta su numero de serie, firmware y potencia nominal al arrancar, mantiene su cache atomica de forma totalmente aislada dentro del almacenamiento privado del complemento (`/data/sai_cache.json`, sin escribir ningun archivo en `/config`) y **crea automaticamente el dispositivo y sus 14 entidades en Home Assistant mediante MQTT Discovery**, sin necesidad de archivos YAML externos (`/config/packages/sai.yaml`) ni scripts `command_line`.

## 1. Configuracion del complemento

Todos los parametros adicionales llevan por defecto los valores ya calibrados y probados en el Chloride Power Lan 600:

| Parametro | Valor por defecto | Descripcion |
| :--- | :--- | :--- |
| **device** | *(seleccionar)* | Adaptador USB-RS232 conectado al SAI (ej. `/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_XXXXXXXX-if00-port0`). |
| **mqtt_host** | `core-mosquitto` | Direccion del broker MQTT. |
| **mqtt_port** | `1883` | Puerto TCP del broker MQTT. |
| **mqtt_user** | *(tu usuario)* | Usuario configurado en Home Assistant para autenticar en Mosquitto. |
| **mqtt_password** | *(tu contrasena)* | Contrasena del usuario MQTT. |
| **mqtt_base_topic** | `sai/chloride_ups` | Ruta base MQTT. El worker genera automaticamente `<base>/atributos` y `<base>/status`. |
| **mqtt_discovery_prefix** | `homeassistant` | Prefijo de autodescubrimiento configurado en tu integracion MQTT de Home Assistant. |
| **vbat_min** | `21.6` | Tension de bateria (V) equivalente al `0 %` (umbral de bateria baja en EEPROM). |
| **vbat_max** | `27.5` | Tension de bateria (V) equivalente al `100 %` (flotacion completa). |
| **factor_potencia_w** | `45` | Vatios estimados por cada unidad entera del registro `LOAD` (`0xE7`). |
| **poll_interval** | `1` | Pausa en segundos entre ciclos completos de lectura serie (10 comandos). |
| **diagnostic_interval** | `60` | Cada cuantos segundos imprime la linea `DIAGNOSTICO` en el registro del add-on. |
| **debug_serial** | `false` | Desactivado mantiene el registro limpio; activado vuelca en hexadecimal cada trama TX/RX del puerto serie. |

## 2. Autodeteccion de identidad al arrancar

Al abrir el puerto serie por primera vez, el worker consulta una sola vez los registros `0xE1` (numero de serie), `0xD0` (version de firmware ROM) y `0xCF` (potencia nominal en decenas de VA, por ejemplo `060` = `600 VA`) para rellenar automaticamente la ficha del dispositivo en Home Assistant. Si alguno no responde, aplica como respaldo `UPS00000`, `LP970707` y `Power Lan 600 (Placa 240134.006)`. Los `unique_id` e `identifiers` permanecen fijos para no duplicar entidades ni perder historiales.

## 3. Referencia completa de las 14 entidades creadas por MQTT Discovery

### 3.1. Sensores de estado general y alertas binarias (`binary_sensor` y `enum`)

| Entidad en Home Assistant | Tipo y `device_class` | Comando RS-232 y Valor Crudo | Estados posibles en pantalla (y valor interno HA) | Significado exacto y comportamiento |
| :--- | :--- | :--- | :--- | :--- |
| **Estado** | `sensor` (`device_class: enum`) | `EST` (`0xDD`) + `BYP` (`0x93`) -> Crudo: `0/0`, `0/1`, `1/1` y `000` o `024` | **`Red OK`**, **`En Bateria`**, **`Bateria Baja`** o **`Bypass Activo`** | Sensor principal de texto con lista cerrada de opciones (`enum`). Muestra **`Red OK`** si hay red normal (`EST=0/0` y `BYP=000`), **`En Bateria`** durante un corte (`EST=0/1`), **`Bateria Baja`** si la bateria se agota (`EST=1/1`) y **`Bypass Activo`** si `BYP=024`. |
| **Entrada AC** | `binary_sensor` (`device_class: problem`) | `EST` (`0xDD`) -> Crudo: `0/0` (normal), `0/1` o `1/1` (corte) | **`OK`** (interno `OFF`) / **`Problema`** (interno `ON`) | Al tener `device_class: problem`, Home Assistant traduce `OFF` como **`OK`** y `ON` como **`Problema`**. Muestra **`OK`** cuando hay red electrica en la entrada (`EST=0/0`). Pasa a **`Problema`** (`ON`) cuando se corta la luz (`EST=0/1` o `1/1`) y el SAI alimenta desde la bateria. |
| **Bateria Baja** | `binary_sensor` (`device_class: battery`) | `EST` (`0xDD`) -> Crudo: `0/0` o `0/1` (normal), `1/1` (baja) | **`Normal`** (interno `OFF`) / **`Baja`** (interno `ON`) | Al tener `device_class: battery`, Home Assistant traduce `OFF` como **`Normal`** y `ON` como **`Baja`**. Muestra **`Normal`** tanto con red (`0/0`) como al inicio de un corte (`0/1`). Solo pasa a **`Baja`** (`ON`) cuando `EST` devuelve `1/1`, indicando reserva critica y apagado inminente. |
| **Bypass Activo** | `binary_sensor` (`device_class: running`) | `BYP` (`0x93`) -> Crudo: `000` (inversor) o `024` (bypass) | **`No en ejecucion`** (interno `OFF`) / **`En ejecucion`** (interno `ON`) | Al tener `device_class: running`, muestra **`No en ejecucion`** (`OFF`) cuando el SAI filtra y protege la salida normalmente (`BYP=000`). Pasa a **`En ejecucion`** (`ON`) cuando `BYP` devuelve `024`, indicando que la corriente de entrada pasa directa a la salida sin pasar por el inversor. |

### 3.2. Sensores numericos de tension, bateria y potencia (`sensor`)

| Entidad en Home Assistant | Tipo, `device_class` y `state_class` | Comando RS-232 y Valor Crudo | Unidad y precision en pantalla | Significado exacto y comportamiento |
| :--- | :--- | :--- | :--- | :--- |
| **Voltaje Entrada** | `sensor` (`device_class: voltage`, `state_class: measurement`) | `VIN` (`0xE9`) -> Crudo: entero ASCII (ej. `237`) | **`V`** (entero, `0` decimales, ej. `237 V`) | Tension alterna (AC) que entra desde la red electrica de la vivienda al SAI. Durante un corte electrico cae a `0 V` (`010`). |
| **Voltaje Salida** | `sensor` (`device_class: voltage`, `state_class: measurement`) | `VOUT` (`0xA5`) -> Crudo: entero ASCII (ej. `224`) | **`V`** (entero, `0` decimales, ej. `224 V`) | Tension alterna (AC) estabilizada que entrega el SAI en sus enchufes de salida hacia las cargas protegidas, tanto con red como en bateria. |
| **Voltaje Bateria** | `sensor` (`device_class: voltage`, `state_class: measurement`) | `VBAT` (`0xD3`) -> Crudo: decimas de voltio (ej. `277`) | **`V`** (`1` decimal, ej. `27.7 V`) | Tension continua (DC) real del banco de baterias de 24 V (el worker divide el valor crudo entre 10). En carga de flotacion normal se mantiene entre `27.4 V` y `27.8 V`. |
| **Porcentaje Bateria Litio** | `sensor` (`device_class: battery`, `state_class: measurement`) | Calculado en Python desde `Voltaje Bateria` (`VBAT` `0xD3`) | **`%`** (entero de `0 %` a `100 %`, `0` decimales) | Nivel de carga estimado interpolando entre `vbat_min` (`21.6 V` = `0 %`) y `vbat_max` (`27.5 V` = `100 %`). Al tener `device_class: battery`, su icono cambia segun el nivel. |
| **Carga AC** | `sensor` (sin `device_class`, `state_class: measurement`) | `LOAD` (`0xE7`) -> Crudo: entero de 3 digitos (ej. `000`) | **`%`** (entero, `0` decimales, ej. `0 %`) | Nivel de consumo exigido a la salida del SAI. Con cargas muy pequenas (como un router o mini-PC de pocos vatios), el convertidor de la placa no alcanza el primer escalon y muestra `0 %`. |
| **Potencia Estimada** | `sensor` (`device_class: power`, `state_class: measurement`) | Calculado en Python desde `Carga AC` (`LOAD` `0xE7`) | **`W`** (entero, `0` decimales, ej. `0 W`, `45 W`...) | Potencia activa aproximada consumida en la salida del SAI, calculada mediante `carga_ac * factor_potencia_w` (por defecto `45 W`). |
| **Esfuerzo Inversor** | `sensor` (sin `device_class`, `state_class: measurement`) | `INV` (`0xD1`) -> Crudo: entero de 3 digitos (ej. `005`) | **`%`** (entero, `0` decimales, ej. `5 %`) | Lectura del sensor interno de corriente de la etapa inversora (DC -> AC). Con red electrica normal marca un valor residual de reposo (`4 % - 6 %`); en modo bateria sube segun la potencia demandada. |
| **Cargador** | `sensor` (sin `device_class`, `state_class: measurement`) | `CHG` (`0xEE`) -> Crudo: entero de 3 digitos (ej. `018`) | **`%`** (entero, `0` decimales, ej. `18 %`) | Indice de actividad y corriente del circuito cargador de baterias. En flotacion normal marca alrededor de `18 %` y varia al recargar tras un corte. |

### 3.3. Sensores de diagnostico y memoria interna (`entity_category: diagnostic`)

| Entidad en Home Assistant | Tipo, categoria y `state_class` | Comando RS-232 y Valor Crudo | Formato en pantalla | Significado exacto y comportamiento |
| :--- | :--- | :--- | :--- | :--- |
| **Cortes de Red Acumulados** | `sensor` (`entity_category: diagnostic`, `state_class: total_increasing`) | `EEPROM` (`0xCB`) -> Crudo: 7 bloques `225/129/038/014/154/189/096` (3er bloque `038`) | Numero entero creciente (`0` decimales, ej. `38`) | Contador historico almacenado en la memoria no volatil EEPROM del SAI. Al ser `total_increasing`, Home Assistant lo trata como contador acumulativo que sube cada vez que ocurre un apagon. |
| **Codigo Alarma** | `sensor` de texto (`entity_category: diagnostic`) | `ALM` (`0xD2`) -> Crudo: 3 bloques separados por retornos de carro | Cadena de texto **`000/000/000`** | Registro interno de fallos de hardware de la placa Ondyne. Muestra **`000/000/000`** cuando no existe ninguna averia. Si algun bloque cambia a un valor distinto de `000`, indica alarma interna (sobrecarga, temperatura o fallo de inversor). |

## 4. Disponibilidad MQTT, Autodescubrimiento y Registro de Punto Medio

- **MQTT Discovery integrado (`QoS 1`, `retain=True`)**: Al conectar con Mosquitto, el worker publica y verifica mediante `PUBACK` los 14 topicos de configuracion bajo `<mqtt_discovery_prefix>/binary_sensor/.../config` y `<mqtt_discovery_prefix>/sensor/.../config`, conservando los mismos `unique_id` historicos para no perder graficas ni estadisticas.
- **Disponibilidad (`online` / `offline`) y TTL dinamico (30 s por defecto)**: Si el SAI deja de responder o la cache supera el TTL, el worker publica inmediatamente `offline` (`QoS 1`, `retain=True`) en `<mqtt_base_topic>/status` (dejando todas las entidades como *No disponible*) y limpia el topic retenido `<mqtt_base_topic>/atributos` enviando un payload vacio con confirmacion `PUBACK` (`QoS 1`).
- **Registro inteligente (Punto Medio) y `debug_serial`**: En operacion normal solo registra el arranque, la identidad detectada, los cambios de estado (`[EVENTO SAI]`) y un resumen cada `diagnostic_interval` segundos (`DIAGNOSTICO`). Si falla una lectura serie o activas `debug_serial`, vuelca las tramas en hexadecimal.

## 5. Aislamiento completo (sin archivos en `/config`)

Desde la version **2.8.1**, el complemento no monta ni escribe en `/config`: su cache interna se guarda exclusivamente en `/data/sai_cache.json` (almacenamiento privado del propio add-on gestionado por Supervisor). Si actualizas desde una version anterior (`<= 2.8.0`), puedes borrar sin riesgo la antigua carpeta `/config/ondyne_sai`.

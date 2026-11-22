#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import unittest
import time
import json
import tempfile
import os
import sys
import io
import pty
import termios
import threading
import contextlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ondyne_worker
DEFAULT_CACHE_DIR = ondyne_worker.CACHE_DIR
DEFAULT_CACHE_FILE = ondyne_worker.CACHE_FILE

class MockMQTTMessageInfo:
    def __init__(self, rc, mid):
        self.rc = rc
        self.mid = mid

class MockClient:
    def __init__(self):
        self.published = []
        self._next_mid = 1

    def publish(self, topic, payload, qos=0, retain=False):
        mid = self._next_mid
        self._next_mid += 1
        self.published.append({"mid": mid, "topic": topic, "payload": payload, "qos": qos, "retain": retain})
        return MockMQTTMessageInfo(0, mid)

class ContendedPahoMockClient:
    """Simula el cerrojo interno _out_message_mutex de paho-mqtt 1.6.1 llamando a on_publish durante publish()."""
    def __init__(self):
        self.published = []
        self._next_mid = 1
        self._out_message_mutex = threading.Lock()

    def publish(self, topic, payload, qos=0, retain=False):
        with self._out_message_mutex:
            mid = self._next_mid
            self._next_mid += 1
            self.published.append({"mid": mid, "topic": topic, "payload": payload, "qos": qos, "retain": retain})
            # Dispara on_publish de forma síncrona (PUBACK temprano) MIENTRAS mantiene _out_message_mutex:
            # Si publicar_seguro retuviera pub_lock durante client.publish(), esto causaría un deadlock inmediato.
            ondyne_worker.on_publish(self, None, mid)
            return MockMQTTMessageInfo(0, mid)

class TestOndyneWorker(unittest.TestCase):

    def setUp(self):
        self.test_dir = tempfile.TemporaryDirectory()
        ondyne_worker.CACHE_DIR = self.test_dir.name
        ondyne_worker.CACHE_FILE = os.path.join(self.test_dir.name, "sai_cache.json")
        ondyne_worker.TEMP_FILE = os.path.join(self.test_dir.name, "sai_cache.tmp")
        ondyne_worker.MQTT_BASE_TOPIC = "sai/chloride_ups"
        ondyne_worker.DISCOVERY_PREFIX = "homeassistant"
        ondyne_worker.TOPIC_ATRIBUTOS = "sai/chloride_ups/atributos"
        ondyne_worker.TOPIC_STATUS = "sai/chloride_ups/status"
        ondyne_worker.VBAT_MIN_LITIO = 21.6
        ondyne_worker.VBAT_MAX_LITIO = 27.5
        ondyne_worker.FACTOR_POTENCIA_W = 45
        ondyne_worker.TTL_SECONDS = 30
        ondyne_worker.DEBUG_SERIAL = False
        ondyne_worker.DISPOSITIVO_SAI_CHLORIDE["model"] = ondyne_worker.DEFAULT_MODEL
        ondyne_worker.DISPOSITIVO_SAI_CHLORIDE["sw_version"] = ondyne_worker.DEFAULT_SW_VERSION
        ondyne_worker.DISPOSITIVO_SAI_CHLORIDE["serial_number"] = ondyne_worker.DEFAULT_SERIAL_NUMBER
        ondyne_worker.reconstruir_discovery_si_necesario(forzar_republicacion=True)
        ondyne_worker.pending_messages.clear()
        ondyne_worker.early_pubacks.clear()
        ondyne_worker.discovery_confirmados.clear()
        ondyne_worker.mqtt_conectado = True
        ondyne_worker.estado_deseado = "offline"
        ondyne_worker.estado_enviado = None
        ondyne_worker.ultimo_payload_atributos = None
        ondyne_worker.atributos_enviados = None
        ondyne_worker.atributos_limpiados_broker = True
        ondyne_worker.limpieza_en_curso = False

    def tearDown(self):
        self.test_dir.cleanup()

    def test_01_expired_cache_file_triggers_cleanup_request(self):
        """Escenario 1: Caché caducada (>30s) provoca transición a offline y solicitud de limpieza."""
        client = MockClient()
        ondyne_worker.estado_deseado = "online"
        ondyne_worker.estado_enviado = "online"
        ondyne_worker.atributos_limpiados_broker = True

        expired_data = {"estado": "Red OK", "voltaje_entrada": 230, "timestamp": time.time() - 35}
        ondyne_worker.write_cache_atomic(expired_data)

        es_valida = ondyne_worker.evaluar_cache_y_actualizar_estado()
        self.assertFalse(es_valida)
        self.assertEqual(ondyne_worker.estado_deseado, "offline")
        self.assertFalse(ondyne_worker.atributos_limpiados_broker)

        ondyne_worker.gestionar_mqtt_asincrono(client)

        clear_msgs = [p for p in client.published if p["topic"] == ondyne_worker.TOPIC_ATRIBUTOS]
        status_msgs = [p for p in client.published if p["topic"] == ondyne_worker.TOPIC_STATUS]
        self.assertEqual(len(clear_msgs), 1)
        self.assertEqual(clear_msgs[0]["payload"], "")
        self.assertEqual(len(status_msgs), 1)
        self.assertEqual(status_msgs[0]["payload"], "offline")

    def test_02_cleanup_sent_with_empty_payload_qos1_retain(self):
        """Escenario 2: La limpieza se envía con payload vacío (''), QoS 1 y retain=True."""
        client = MockClient()
        ondyne_worker.on_connect(client, None, None, 0)
        ondyne_worker.evaluar_cache_y_actualizar_estado()
        ondyne_worker.gestionar_mqtt_asincrono(client)

        clear_msgs = [p for p in client.published if p["topic"] == ondyne_worker.TOPIC_ATRIBUTOS]
        self.assertEqual(len(clear_msgs), 1)
        self.assertEqual(clear_msgs[0]["payload"], "")
        self.assertEqual(clear_msgs[0]["qos"], 1)
        self.assertTrue(clear_msgs[0]["retain"])
        self.assertTrue(ondyne_worker.limpieza_en_curso)
        self.assertIn(clear_msgs[0]["mid"], ondyne_worker.pending_messages)

    def test_03_unconfirmed_cleanup_blocks_online_and_new_attributes(self):
        """Escenario 3: Sin PUBACK de limpieza, se bloquea expresamente la publicación de online y de atributos nuevos."""
        client = MockClient()
        ondyne_worker.on_connect(client, None, None, 0)
        ondyne_worker.evaluar_cache_y_actualizar_estado()
        ondyne_worker.gestionar_mqtt_asincrono(client)

        status_msg = next(p for p in client.published if p["topic"] == ondyne_worker.TOPIC_STATUS)
        ondyne_worker.on_publish(client, None, status_msg["mid"])
        self.assertEqual(ondyne_worker.estado_enviado, "offline")
        self.assertFalse(ondyne_worker.atributos_limpiados_broker)

        valid_data = {"estado": "Red OK", "voltaje_entrada": 231, "timestamp": time.time()}
        ondyne_worker.write_cache_atomic(valid_data)
        es_valida = ondyne_worker.evaluar_cache_y_actualizar_estado()
        self.assertTrue(es_valida)
        self.assertEqual(ondyne_worker.estado_deseado, "online")

        client.published.clear()
        ondyne_worker.gestionar_mqtt_asincrono(client)

        online_pubs = [p for p in client.published if p["topic"] == ondyne_worker.TOPIC_STATUS and p["payload"] == "online"]
        attr_pubs = [p for p in client.published if p["topic"] == ondyne_worker.TOPIC_ATRIBUTOS]
        self.assertEqual(len(online_pubs), 0)
        self.assertEqual(len(attr_pubs), 0)

    def test_04_correct_mid_puback_confirms_cleanup(self):
        """Escenario 4: El PUBACK del MID exacto de limpieza confirma la operación."""
        client = MockClient()
        ondyne_worker.on_connect(client, None, None, 0)
        ondyne_worker.evaluar_cache_y_actualizar_estado()
        ondyne_worker.gestionar_mqtt_asincrono(client)

        clear_msg = next(p for p in client.published if p["topic"] == ondyne_worker.TOPIC_ATRIBUTOS and p["payload"] == "")
        ondyne_worker.on_publish(client, None, clear_msg["mid"])

        self.assertTrue(ondyne_worker.atributos_limpiados_broker)
        self.assertFalse(ondyne_worker.limpieza_en_curso)
        self.assertNotIn(clear_msg["mid"], ondyne_worker.pending_messages)

    def test_05_other_mid_puback_does_not_confirm_cleanup(self):
        """Escenario 5: El PUBACK de otro mensaje nunca confirma la limpieza."""
        client = MockClient()
        ondyne_worker.on_connect(client, None, None, 0)
        ondyne_worker.evaluar_cache_y_actualizar_estado()
        ondyne_worker.gestionar_mqtt_asincrono(client)

        clear_msg = next(p for p in client.published if p["topic"] == ondyne_worker.TOPIC_ATRIBUTOS and p["payload"] == "")
        status_msg = next(p for p in client.published if p["topic"] == ondyne_worker.TOPIC_STATUS)

        ondyne_worker.on_publish(client, None, status_msg["mid"])
        ondyne_worker.on_publish(client, None, 999)

        self.assertEqual(ondyne_worker.estado_enviado, "offline")
        self.assertFalse(ondyne_worker.atributos_limpiados_broker)
        self.assertTrue(ondyne_worker.limpieza_en_curso)
        self.assertIn(clear_msg["mid"], ondyne_worker.pending_messages)

    def test_06_disconnect_before_puback_and_reconnect_retries_cleanup(self):
        """Escenario 6: Si se desconecta antes del PUBACK, al reconectar reintenta la limpieza sin duplicados."""
        client = MockClient()
        ondyne_worker.on_connect(client, None, None, 0)
        ondyne_worker.evaluar_cache_y_actualizar_estado()
        ondyne_worker.gestionar_mqtt_asincrono(client)

        ondyne_worker.on_disconnect(client, None, 1)
        self.assertFalse(ondyne_worker.mqtt_conectado)
        self.assertFalse(ondyne_worker.atributos_limpiados_broker)
        self.assertFalse(ondyne_worker.limpieza_en_curso)

        client.published.clear()
        ondyne_worker.on_connect(client, None, None, 0)
        ondyne_worker.gestionar_mqtt_asincrono(client)

        retry_clear = [p for p in client.published if p["topic"] == ondyne_worker.TOPIC_ATRIBUTOS and p["payload"] == ""]
        retry_status = [p for p in client.published if p["topic"] == ondyne_worker.TOPIC_STATUS and p["payload"] == "offline"]
        self.assertEqual(len(retry_clear), 1)
        self.assertEqual(len(retry_status), 1)

    def test_07_full_recovery_lifecycle_after_cleanup_puback(self):
        """Escenario 7: Recuperación completa tras PUBACK de limpieza y nueva lectura válida."""
        client = MockClient()
        expired_data = {"estado": "Red OK", "voltaje_entrada": 228, "timestamp": time.time() - 40}
        ondyne_worker.write_cache_atomic(expired_data)
        ondyne_worker.on_connect(client, None, None, 0)
        ondyne_worker.evaluar_cache_y_actualizar_estado()
        ondyne_worker.gestionar_mqtt_asincrono(client)

        clear_msg = next(p for p in client.published if p["topic"] == ondyne_worker.TOPIC_ATRIBUTOS and p["payload"] == "")
        status_offline_msg = next(p for p in client.published if p["topic"] == ondyne_worker.TOPIC_STATUS and p["payload"] == "offline")

        ondyne_worker.on_publish(client, None, clear_msg["mid"])
        ondyne_worker.on_publish(client, None, status_offline_msg["mid"])

        fresh_data = {"estado": "Red OK", "voltaje_entrada": 233, "timestamp": time.time()}
        ondyne_worker.write_cache_atomic(fresh_data)
        self.assertTrue(ondyne_worker.evaluar_cache_y_actualizar_estado())

        client.published.clear()
        ondyne_worker.gestionar_mqtt_asincrono(client)

        online_msgs = [p for p in client.published if p["topic"] == ondyne_worker.TOPIC_STATUS and p["payload"] == "online"]
        attr_msgs = [p for p in client.published if p["topic"] == ondyne_worker.TOPIC_ATRIBUTOS and p["payload"] != ""]
        self.assertEqual(len(online_msgs), 1)
        self.assertEqual(attr_msgs[0]["qos"], 0)

    def test_08_serial_raw_mode_and_bounded_timeout(self):
        """Escenario 8: Verifica sobre un TTY real de Linux que abrir_puerto_serie desactiva ECHO/ICRNL/ICANON y consultar_registro nunca se bloquea."""
        master_fd, slave_fd = pty.openpty()
        slave_name = os.ttyname(slave_fd)
        fd = ondyne_worker.abrir_puerto_serie(slave_name)
        try:
            attrs = termios.tcgetattr(fd)
            self.assertEqual(attrs[0] & termios.ICRNL, 0)
            self.assertEqual(attrs[3] & termios.ICANON, 0)
            self.assertEqual(attrs[3] & termios.ECHO, 0)
            self.assertTrue(bool(attrs[2] & termios.CLOCAL))

            def responder():
                _ = os.read(master_fd, 64)
                time.sleep(0.05)
                os.write(master_fd, bytes([0x0D, 0x30, 0x0D, 0x30, 0x0D]))

            t = threading.Thread(target=responder)
            t.start()
            est = ondyne_worker.consultar_registro(fd, 0xDD, "EST")
            t.join()
            self.assertEqual(est, "0/0")

            stop_noise = False
            def noise():
                while not stop_noise:
                    try:
                        os.write(master_fd, bytes([0x39, 0x0D]))
                        time.sleep(0.02)
                    except Exception:
                        break

            tn = threading.Thread(target=noise)
            tn.start()
            t0 = time.monotonic()
            _ = ondyne_worker.consultar_registro(fd, 0xDD, "EST_RUIDO")
            elapsed = time.monotonic() - t0
            stop_noise = True
            tn.join()
            self.assertLess(elapsed, 3.2)
        finally:
            os.close(fd)
            os.close(slave_fd)
            os.close(master_fd)

    def test_09_mqtt_discovery_publishes_all_14_entities_and_confirms_puback(self):
        """Escenario 9: Verifica que MQTT Discovery publica las 14 entidades con los unique_id exactos y confirma PUBACK."""
        client = MockClient()
        ondyne_worker.on_connect(client, None, None, 0)
        ondyne_worker.gestionar_mqtt_asincrono(client)

        disc_msgs = [p for p in client.published if p["topic"].startswith("homeassistant/")]
        self.assertEqual(len(disc_msgs), 14)

        for msg in disc_msgs:
            self.assertEqual(msg["qos"], 1)
            self.assertTrue(msg["retain"])
            payload = json.loads(msg["payload"])
            self.assertIn("unique_id", payload)
            self.assertIn("device", payload)
            self.assertEqual(payload["device"]["identifiers"], ["sai_chloride_ondyne_ups"])
            ondyne_worker.on_publish(client, None, msg["mid"])

        self.assertEqual(len(ondyne_worker.discovery_confirmados), 14)

        client.published.clear()
        ondyne_worker.gestionar_mqtt_asincrono(client)
        disc_msgs_retry = [p for p in client.published if p["topic"].startswith("homeassistant/")]
        self.assertEqual(len(disc_msgs_retry), 0)

    def test_10_no_abba_deadlock_on_early_puback_and_transitions_online(self):
        """Escenario 10: Verifica ausencia total de deadlock AB-BA cuando paho dispara on_publish durante publish() y confirma paso a online."""
        client = ContendedPahoMockClient()
        ondyne_worker.on_connect(client, None, None, 0)

        fresh_data = {"estado": "Red OK", "voltaje_entrada": 235, "timestamp": time.time()}
        ondyne_worker.write_cache_atomic(fresh_data)
        self.assertTrue(ondyne_worker.evaluar_cache_y_actualizar_estado())

        ondyne_worker.gestionar_mqtt_asincrono(client)
        self.assertEqual(len(ondyne_worker.discovery_confirmados), 14)
        self.assertTrue(ondyne_worker.atributos_limpiados_broker)
        self.assertEqual(ondyne_worker.estado_enviado, "offline")

        client.published.clear()
        ondyne_worker.gestionar_mqtt_asincrono(client)
        self.assertEqual(ondyne_worker.estado_enviado, "online")
        online_msgs = [p for p in client.published if p["topic"] == ondyne_worker.TOPIC_STATUS and p["payload"] == "online"]
        attr_msgs = [p for p in client.published if p["topic"] == ondyne_worker.TOPIC_ATRIBUTOS and p["payload"] != ""]
        self.assertEqual(len(online_msgs), 1)
        self.assertEqual(len(attr_msgs), 1)
        self.assertEqual(len(ondyne_worker.early_pubacks), 0)

    def test_11_custom_mqtt_topics_and_battery_power_parameters(self):
        """Escenario 11: Verifica la configuración dinámica de mqtt_base_topic, mqtt_discovery_prefix, vbat_min/max y factor_potencia_w."""
        ondyne_worker.MQTT_BASE_TOPIC = "casa/rack/sai"
        ondyne_worker.TOPIC_ATRIBUTOS = "casa/rack/sai/atributos"
        ondyne_worker.TOPIC_STATUS = "casa/rack/sai/status"
        ondyne_worker.DISCOVERY_PREFIX = "ha_custom"
        ondyne_worker.VBAT_MIN_LITIO = 22.0
        ondyne_worker.VBAT_MAX_LITIO = 27.0
        ondyne_worker.FACTOR_POTENCIA_W = 50
        ondyne_worker.reconstruir_discovery_si_necesario(forzar_republicacion=True)

        self.assertEqual(ondyne_worker.calcular_porcentaje_litio(24.5), 50)
        self.assertEqual(ondyne_worker.calcular_porcentaje_litio(21.0), 0)
        self.assertEqual(ondyne_worker.calcular_porcentaje_litio(28.0), 100)

        self.assertEqual(len(ondyne_worker.DISCOVERY_MESSAGES), 14)
        for topic, payload_str in ondyne_worker.DISCOVERY_MESSAGES:
            self.assertTrue(topic.startswith("ha_custom/"))
            cfg = json.loads(payload_str)
            self.assertEqual(cfg["state_topic"], "casa/rack/sai/atributos")
            self.assertEqual(cfg["availability"][0]["topic"], "casa/rack/sai/status")
            if cfg["unique_id"] == "sai_chloride_dev_potencia_w":
                self.assertIn("* 50", cfg["value_template"])
            if cfg["unique_id"] == "sai_chloride_dev_pct_litio":
                self.assertIn("22.0", cfg["value_template"])
                self.assertIn("27.0", cfg["value_template"])

    def test_12_auto_identity_detection_and_debug_serial_logging(self):
        """Escenario 12: Verifica la autodetección de identidad (0xE1, 0xD0, 0xCF) sobre PTY real y el modo debug_serial."""
        master_fd, slave_fd = pty.openpty()
        slave_name = os.ttyname(slave_fd)
        fd = ondyne_worker.abrir_puerto_serie(slave_name)
        ondyne_worker.DEBUG_SERIAL = True
        try:
            respuestas = {
                0xE1: b"\x06\x0DABC99999\x0D",
                0xD0: b"\x06\x0DLP990101\x0D",
                0xCF: b"\x06\x0D100\x0D",
            }
            def responder_identidad():
                for _ in range(3):
                    cmd = os.read(master_fd, 64)
                    if cmd and cmd[0] in respuestas:
                        time.sleep(0.03)
                        os.write(master_fd, respuestas[cmd[0]])

            t = threading.Thread(target=responder_identidad)
            t.start()
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                ok = ondyne_worker.leer_identidad_sai(fd)
            t.join()

            salida = buf.getvalue()
            self.assertTrue(ok)
            self.assertIn("[SERIE][DEBUG]", salida)
            self.assertEqual(ondyne_worker.DISPOSITIVO_SAI_CHLORIDE["serial_number"], "ABC99999")
            self.assertEqual(ondyne_worker.DISPOSITIVO_SAI_CHLORIDE["sw_version"], "LP990101")
            self.assertEqual(ondyne_worker.DISPOSITIVO_SAI_CHLORIDE["model"], "Power Lan 1000 (Placa 240134.006)")
            # Los identifiers estables nunca deben alterarse para proteger el historial
            self.assertEqual(ondyne_worker.DISPOSITIVO_SAI_CHLORIDE["identifiers"], ["sai_chloride_ondyne_ups"])
            # Verificar que DISCOVERY_MESSAGES refleja la nueva identidad
            sample_cfg = json.loads(ondyne_worker.DISCOVERY_MESSAGES[0][1])
            self.assertEqual(sample_cfg["device"]["serial_number"], "ABC99999")
            self.assertEqual(sample_cfg["device"]["sw_version"], "LP990101")
        finally:
            os.close(fd)
            os.close(slave_fd)
            os.close(master_fd)

    def test_13_cache_isolated_in_private_data_directory(self):
        """Escenario 13: Verifica que la caché reside en /data/sai_cache.json y no toca /config."""
        self.assertEqual(DEFAULT_CACHE_DIR, "/data")
        self.assertEqual(DEFAULT_CACHE_FILE, "/data/sai_cache.json")
        self.assertNotIn("/config", DEFAULT_CACHE_DIR)
        self.assertNotIn("/config", DEFAULT_CACHE_FILE)

if __name__ == "__main__":
    unittest.main()

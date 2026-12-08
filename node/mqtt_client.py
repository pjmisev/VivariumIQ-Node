# MQTT publisher for the VivariumIQ node.
#
# Every message is published to vivariumiq/<node_id>/<kind> and carries the owner's
# JWT in the "token" field. The backend drops anything with a missing, expired,
# or wrong token, so keep the node account in sync with the account that
# registered this node.
#
# The connection to the broker uses TLS by default. tls_set() with no arguments
# trusts the Pi's system CA store and verifies the broker's Let's Encrypt
# certificate, including the hostname, so the broker address must be the DNS-only
# (grey cloud) hostname vivariumiq.pjmisev.com pointing straight at the EC2 IP.
# The record must stay un-proxied: Cloudflare only proxies HTTP(S), so with the
# proxy on, port 8883 never reaches Mosquitto. Set VIVARIUMIQ_MQTT_TLS=false to
# talk to a plaintext local broker (for example the Docker Compose broker on
# 127.0.0.1:1883). TLS is transport-level only; payload format, topics and the
# JWT-in-payload auth are unchanged.
#
# Settings are read from the repository-root .env:
#   VIVARIUMIQ_MQTT_BROKER   -- the broker hostname (vivariumiq.pjmisev.com)
#   VIVARIUMIQ_MQTT_PORT     -- the Mosquitto port (8883 with TLS, 1883 without)
#   VIVARIUMIQ_MQTT_TLS      -- "true" (default) to connect over TLS, "false" for a plaintext broker
#   VIVARIUMIQ_MQTT_USERNAME -- the broker username (the node id), required once
#                              the broker sets allow_anonymous false
#   VIVARIUMIQ_MQTT_PASSWORD -- the broker password for that username
#   VIVARIUMIQ_NODE_ID       -- the id returned by registration
#   VIVARIUMIQ_NODE_TOKEN    -- the JWT from /api/auth/login; auth_client refreshes it
#                            automatically before it expires

import json
import time

import paho.mqtt.client as mqtt

from . import auth_client, config

_STARTED_AT = time.monotonic()
_client = None
_connected = False


def _on_connect(client, userdata, flags, reason_code, properties=None):
    # surface the CONNACK so a broker auth failure is reported instead of the
    # message being quietly queued and dropped
    global _connected
    _connected = reason_code == 0
    if reason_code == 0:
        print("mqtt broker connection accepted")
    else:
        print(f"mqtt broker connection refused: {reason_code}")


def _settings():
    broker = config.get_str("VIVARIUMIQ_MQTT_BROKER", config.DEFAULT_MQTT_BROKER)
    port = config.get_int(
        "VIVARIUMIQ_MQTT_PORT",
        config.DEFAULT_MQTT_PORT,
        minimum=1,
        maximum=65535,
    )
    node_id = config.get_int("VIVARIUMIQ_NODE_ID", required=True, minimum=1)
    username = config.get_str("VIVARIUMIQ_MQTT_USERNAME")
    password = config.get_str("VIVARIUMIQ_MQTT_PASSWORD")
    tls = config.get_bool("VIVARIUMIQ_MQTT_TLS", config.DEFAULT_MQTT_TLS)
    return broker, port, node_id, username, password, tls


def _new_client():
    try:
        return mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    except AttributeError:
        # paho-mqtt older than 2.0 has no CallbackAPIVersion
        return mqtt.Client()


def _drop_client():
    global _client, _connected
    _connected = False
    if _client is not None:
        try:
            _client.loop_stop()
            _client.disconnect()
        except Exception:
            pass
        _client = None


def _get_client(broker, port, username=None, password=None, use_tls=True):
    global _client, _connected
    if _client is not None and _client.is_connected() and _connected:
        return _client

    _drop_client()
    _client = _new_client()
    _client.on_connect = _on_connect
    # Broker authentication, when the broker requires it (allow_anonymous false).
    if username:
        _client.username_pw_set(username, password)
    if use_tls:
        # System CA store + hostname verification against the broker certificate.
        _client.tls_set()
    _connected = False
    _client.connect(broker, port, 60)
    _client.loop_start()
    # wait for the CONNACK so we know the broker accepted us before publishing
    deadline = time.time() + 5
    while not _connected and time.time() < deadline:
        time.sleep(0.05)
    return _client


def _publish(kind, fields):
    try:
        broker, port, node_id, username, password, use_tls = _settings()
        token = auth_client.get_token()
    except (config.ConfigError, auth_client.AuthError) as error:
        print(f"could not send {kind}: {error}")
        return False

    payload = dict(fields)
    payload["token"] = token
    topic = f"vivariumiq/{node_id}/{kind}"

    try:
        client = _get_client(broker, port, username, password, use_tls)
        if not _connected:
            raise RuntimeError(
                "broker refused the connection; check VIVARIUMIQ_MQTT_USERNAME/"
                "VIVARIUMIQ_MQTT_PASSWORD"
            )
        result = client.publish(topic, json.dumps(payload))
        if result.rc != mqtt.MQTT_ERR_SUCCESS:
            raise RuntimeError(f"publish returned code {result.rc}")
        return True
    except Exception as error:
        _drop_client()
        print(f"could not send {kind} (TLS connection to broker failed): {error}")
        return False


def send_reading(temperature, humidity, pressure, motion_detected):
    return _publish(
        "reading",
        {
            "temperature": temperature,
            "humidity": humidity,
            "pressure": pressure,
            "motion_detected": motion_detected,
        },
    )


def send_diagnostic(pir_ok, air_ok, pressure_ok):
    return _publish(
        "diagnostic",
        {
            "uptime": int(time.monotonic() - _STARTED_AT),
            "pir_status": pir_ok,
            "dht22_status": air_ok,
            "pressure_sensor_status": pressure_ok,
        },
    )


def send_heartbeat():
    return _publish("heartbeat", {})


def close():
    _drop_client()

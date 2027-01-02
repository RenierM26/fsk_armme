"""Constants for the ArmME integration."""

from datetime import timedelta

from homeassistant.const import Platform

DOMAIN = "fsk_armme"

CONF_PANEL_CODE = "panel_code"
CONF_DEVICE_ID = "device_id"
CONF_DEVICE_NAME = "device_name"
CONF_DEVICE_SERIAL = "device_serial"
CONF_UPDATE_INTERVAL = "update_interval"
CONF_PARTITION = "partition"
CONF_PENDING_ASSIGNMENT = "pending_assignment"
CONF_EXTRA_PARTITIONS = "extra_partitions"
CONF_ALLOW_ZONE_BYPASS = "allow_zone_bypass"
CONF_READ_ONLY = "read_only"
CONF_STAY_ONLY = "stay_only"  # compatibility with existing entries
CONF_AUTOMATIC = "automatic_discovery"
CONF_POLICY = "control_policy"
POLICIES = ("monitor", "arm_only", "full")
CONF_COM_INTERVAL = "communicator_interval"
CONF_WIFI = "wifi_diagnostics"
CONF_MQTT = "armme_mqtt"
CONF_MQTT_BLOCK = "mqtt_blocked"
# Read only to retire unreleased transport overrides, never to start MQTT.
CONF_MQTT_PREVIEW = "force_mqtt"
CONF_MQTT_REPORTS = "mqtt_reports"
# Do not inherit consent from the retired transport override or event preview.
CONF_MQTT_LISTENER = "mqtt_listener"
CONF_MQTT_LISTENER_TOPICS = "mqtt_listener_topics"
CONF_MQTT_LISTENER_FILTER = "mqtt_listener_filter"
CONF_MQTT_LISTENER_REQUEST_SETTINGS = "mqtt_listener_request_settings"
CONF_SIM_SUFFIX = "include_sim_suffix"
WIFI_MODES = ("off", "status", "network", "signal", "full")
CONF_SESSION_UNCONFIRMED = "session_unconfirmed"
CONF_REVIEWED_SESSION_ID = "reviewed_session_id"
CONF_SESSION_ENDED = "session_ended"
CONF_SESSION_TIMEOUT = "session_timeout"
CONF_OPEN_REJECTED = "open_rejected"

SESSION_TIMEOUT_30S = "30s"
DEFAULT_PARTITION = 1
DEFAULT_UPDATE_INTERVAL = timedelta(seconds=30)
MIN_UPDATE_INTERVAL = timedelta(seconds=15)
COMMUNICATOR_INTERVAL = timedelta(minutes=5)

PLATFORMS: list[Platform] = [
    Platform.ALARM_CONTROL_PANEL,
    Platform.BINARY_SENSOR,
    Platform.SENSOR,
    Platform.SWITCH,
]

"""Constants for the local Pomp MP integration."""

DOMAIN = "pompmp_local"
DEVICE_NAME = "Pomp MP Local"
ENTITY_PREFIX = "pomp_mp_local"

CONF_PRIVATE_KEY = "private_key"
CONF_KNOWN_HOSTS = "known_hosts"
DEFAULT_PORT = 22
DEFAULT_USERNAME = "pompmp-ha"
DEFAULT_PRIVATE_KEY = ".pompmp-original/id_ed25519"
DEFAULT_KNOWN_HOSTS = ".pompmp-original/known_hosts"

MODES = ("Heat", "Cool", "Off")
REPORTED_MODES = {1: "Cool", 2: "Heat"}
BINARY_METRICS = ("enabled", "defrost_active", "fault_active")
NUMERIC_METRICS = (
    "electric_power",
    "electric_energy",
    "thermal_power",
    "thermal_energy",
    "flow",
    "supply_temperature",
    "return_temperature",
    "outdoor_temperature",
    "compressor_frequency",
    "heating_supply_target",
    "cooling_supply_target",
)
MAX_SAMPLE_AGE = 75.0
MAX_CLOCK_SKEW = 5.0

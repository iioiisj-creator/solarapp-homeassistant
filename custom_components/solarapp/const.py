"""Constants of the SolarApp integration."""
DOMAIN = "solarapp"

CONF_URL = "url"
CONF_TOKEN = "token"
CONF_EXTRA_ENTITIES = "extra_entities"
CONF_PICKED = "picked_entities"      # options page 1: tick boxes (saved into extra_entities)
CONF_EXTRA_OTHER = "other_entities"   # options page 1: anything not in the tick list
CONF_QUICK = "quick_action"
CONF_INTERVAL = "interval"
CONF_CONTROL = "control"
CONF_CONTROL_ENTITIES = "control_entities"
CONF_COMMAND_POLL = "command_poll"
CONF_MAX_AGE = "max_age_minutes"

DEFAULT_INTERVAL = 60          # seconds between telemetry pushes (the server recommends 60)
MIN_INTERVAL = 30
MAX_INTERVAL = 300             # keep well inside SolarApp's 10-minute "gateway is live" window
DEFAULT_COMMAND_POLL = 30      # seconds between "any command for me?" requests
MIN_COMMAND_POLL = 10
MAX_COMMAND_POLL = 300
DEFAULT_MAX_AGE = 30           # minutes; a state not reported for longer is not sent (0 = always send)
PING_REFRESH_SECONDS = 600     # refresh the mapped entity list from SolarApp
PING_RETRY_SECONDS = 60        # after a failed ping, retry this soon
PLATFORMS_EVERY_SECONDS = 600  # send which integration owns each entity this often (SolarApp keeps the last)
READ_BACK_WAIT_SECONDS = 20    # wait for the entity to show a commanded value
SERVICE_TIMEOUT_SECONDS = 30   # a service call that takes longer is reported as failed
COMMANDS_PER_POLL = 5          # carry out queued commands back to back, up to this many
REPORT_RETRY_MINUTES = 30      # SolarApp accepts a late result for 30 minutes
BACKLOG_CAP = 50_000           # samples kept while SolarApp is unreachable (oldest dropped first)
BACKLOG_BATCHES_PER_TICK = 4   # at most 4 × 5000 samples sent per push tick when catching up
CLOCK_SKEW_WARN_SECONDS = 120

PING_PATH = "/api/ingest/v1/ping"
TELEMETRY_PATH = "/api/ingest/v1/telemetry"
COMMANDS_PATH = "/api/ingest/v1/commands"

SIGNAL_UPDATE = f"{DOMAIN}_update_{{}}"
STORAGE_VERSION = 1

"""Constants for System One Assist."""

DOMAIN = "systemone_assist"

CONF_DECISION_URLS = "decision_urls"
CONF_DECISION_MODEL = "decision_model"
CONF_DECISION_API_KEY = "decision_api_key"
CONF_DECISION_PARAMS = "decision_params"
CONF_LLM_URLS = "llm_urls"
CONF_LLM_MODEL = "llm_model"
CONF_LLM_API_KEY = "llm_api_key"
CONF_PROMPT = "prompt"
CONF_HISTORY_MESSAGES = "history_messages"

DEFAULT_DECISION_MODEL = "ha-assist"
DEFAULT_DECISION_PARAMS = '{"max_len": 768, "head_max_len": 384}' # extra fields sent with every /v1/systemone request
DEFAULT_PROMPT = (
    "You are the voice of a smart home assistant. Answer in one or two short, friendly spoken "
    "sentences. Plain text only: no markdown, lists or emoji. Never claim an action happened "
    "unless the facts below say it did."
)
DEFAULT_HISTORY_MESSAGES = 6  # earlier user/assistant messages sent to the LLM for conversation replies

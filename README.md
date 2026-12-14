# System One Assist

A Home Assistant conversation agent that uses a **System One decision model** to make the heavy decisions before passing off requests to an LLM. The decision model is any server that speaks the System One protocol (`POST /v1/systemone`), such as Jev, Kev, Laya, etc.

Each request is sent through a pipeline. A decision model decides which devices are relevant to the request, and what actions should be taken on them. The attached LLM is used to decide the values of any action parameters. Home Assistant runs the actions. The request is then passed off to the LLM for a conversational response.

This makes a local setup much more achievable, since System One models (like Laya) can run on more limited hardware, and the LLM needs much less context to complete a conversational request than to make the actionable decisions.

## How a request is decided

The decision model answers a short series of multiple-choice questions, each built from the set of Assist-exposed devices. The model is given "bailout" options as needed, such as "unsure" or "the system cannot handle this request."

1. **Device type:** lights, switches, speakers and TVs, thermostats, ...
2. **Area:** rooms including devices of the chosen type, plus "not specified" and "the whole home".
3. **Device:** the devices of the chosen type, in the chosen room. If the model rejects all devices in the list, it may choose from the wider list of all devices.
4. **Action:** the chosen device's available actions, as described by Home Assistant describes them. The model is also given the option to choose a different device if it realizes the needed action is not available.
5. **Settings:** for an action with optional settings (brightness, color, volume, ...). The decision model chooses which settings are necessary; the LLM provides the values for those settings.

Every stage can select several answers, so "turn off the TV and water the basil", "the lights in
the bedroom and the office" and "turn on the lamp and make it blue" all work. A request takes about
1 s and 4 decision-model calls with Laya on a desktop CPU.

Supported device types (Home Assistant domains): `light`, `switch`, `media_player`, `climate`,
`fan`, `cover`, `lock`, `valve`, `vacuum`, `scene`, `script`, `binary_sensor`, `sensor` and `weather`.
Only entities exposed to Assist are offered. Questions about a device's state ("is the door open",
"how bright is the kitchen light") read it from Home Assistant, and the LLM words the answer.

## Aliases

Entity and area **aliases** from Home Assistant are replaced by the device's or area's real name before the request reaches the decision model. Rules:

- Names and aliases compete together and the longest wins, so a real name is never rewritten and an
  alias like "light" cannot damage "overhead light".
- Devices are matched to aliases using Home Assistant's own matcher.
- Only the decision model sees the rewritten text. The reply LLM gets the original wording.

## Requirements

- Home Assistant 2026.12 or newer.
- A **decision-model server** with `POST /v1/systemone`. The tested one is `laya-serve` from
  [laya](https://github.com/NandhaKishorM/laya) serving a checkpoint fine-tuned on this integration's
  questions, registered under a name, for example:
  `LAYA_EXTRA_MODELS='{"ha-assist": "/models/ha-assist"}' LAYA_MODELS=ha-assist laya-serve`.
  CPU is fine.
- An **OpenAI-compatible LLM server**, for example the llama.cpp server. A small instruct model is
  enough, because the prompts are short.

## Installation (HACS)

1. HACS → Integrations → ⋮ → Custom repositories → add this repository's URL as an *Integration*.
2. Install **System One Assist** and restart Home Assistant.
3. Settings → Devices & services → Add integration → **System One Assist**.
4. Settings → Voice assistants → choose **System One Assist** as the conversation agent of a pipeline.
5. Expose the devices it may control under Settings → Voice assistants → Expose.

## Configuration

| Field | Meaning |
|---|---|
| Decision model servers | One URL per line, tried in order. |
| Decision model name | The model's name on the server (default `ha-assist`). Every server in the list must serve the same model. |
| Decision model API key | Optional bearer token. |
| Extra request parameters | A JSON object added to every decision request. The default (`{"max_len": 768, "head_max_len": 384}`) suits Laya; clear it for servers that reject unknown fields. |
| LLM servers | One URL per line, tried in order (OpenAI-compatible `/v1/chat/completions`). |
| LLM model name | Optional (llama.cpp serves whatever it has loaded). |
| LLM API key | Optional bearer token. |
| Conversation history | How many earlier messages (default 6, 0 to 50) the LLM sees when it chats instead of controlling a device. 0 sends only the current message. Device requests never use history. |
| Reply style | System prompt for the reply-writing LLM. |

Setup checks both kinds of server before the entry is saved: the decision model with a one-question
test request for the configured model name, and the LLM at `/v1/models`. A wrong URL, API key or model
name is reported in the form. The settings can be changed later from the integration's options.

**Failover.** Each list is tried in order with a 2 s connect timeout. A connection error, timeout or
5xx moves on to the next server, and that server is skipped for 60 s. A 4xx is a bad request, so it
does not fail over. All decision-model calls of one request stay on the same server whenever possible. If no
decision-model server answers, nothing is done, and the assistant says so. If no LLM answers, the reply falls
back to the plain list of what happened.

## Seeing what it did

A **System One** entry appears in the sidebar for administrators. It lists the last 100 requests, each
as one box per step: the alias rewrite (if any), every decision-model question with a probability bar
per option (the options picked are marked), every LLM prompt and answer, every Home Assistant service
call, and the time each took. You can also type a request there, choosing the room it comes from. It
acts for real, and the page updates live.

Each request is also fired as the event `systemone_assist_request` (watch it under Developer tools →
Events) and logged at DEBUG level.

## Limitations

- The decision model reads only the current request, not earlier turns, so follow-ups like "turn it off" are
  not resolved yet. Conversation replies do see the recent history.
- English only (the Laya checkpoint was fine-tuned on English).
- Accuracy is that of the decision model. When it is unsure it asks, but it can still pick the wrong
  device; the sidebar panel shows why.

## Repository layout

- `custom_components/systemone_assist/`: the integration (HACS installs this).
  - `catalog.py`: the exact question wording and list rules. A model fine-tuned for this integration
    must be trained on the same wording.
  - `pipeline.py`: the decision pipeline (no Home Assistant imports).
  - `aliases.py`: the alias rewrite (no Home Assistant imports).
  - `services.py`: each device's actions and settings as Home Assistant describes them.
  - `actions.py`: turns the decision into service calls, with the LLM filling in setting values, and reads device state.
  - `display.py`: shows attributes the way Home Assistant's UI does.
  - `servers.py`, `llm.py`: the failover client and the LLM client.
  - `conversation.py`, `config_flow.py`: the conversation agent and its setup and options.
  - `record.py`, `history.py`, `panel.py`, `panel/`: the per-request record and the sidebar panel.
- `tests/`:
  - `test_servers.py`, `test_request.py`, `test_aliases.py`, `test_history.py`, `test_display.py`: unit tests.
  - `harness.py`: a fake decision model and LLM.
  - `ha_smoke.py`: boots Home Assistant with the demo home and talks to the agent through its conversation API.
  - `dev_ha.py`: a local Home Assistant with the same fakes, for trying the integration by hand.

"""The decision-model request body and the extra-parameters setting (no Home Assistant needed)."""

import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from custom_components.systemone_assist.const import DEFAULT_DECISION_PARAMS  # noqa: E402
from custom_components.systemone_assist.pipeline import parse_params, request_body  # noqa: E402

Q = {"type": "choice", "instructions": "?", "criteria": ["a", "b"]}


def test_default_params_are_a_json_object():
    assert parse_params(DEFAULT_DECISION_PARAMS) == {"max_len": 768, "head_max_len": 384}


def test_empty_params_mean_none():
    assert parse_params("") == parse_params("  \n") == {}


@pytest.mark.parametrize("text", ["max_len=1", "[1]", "3", '"x"'])
def test_params_must_be_a_json_object(text):
    with pytest.raises(ValueError):  # json.JSONDecodeError is a ValueError
        parse_params(text)


def test_body_carries_the_params_and_the_model():
    body = request_body("Request: hi", Q, "ha-assist", {"max_len": 768})
    assert body == {"max_len": 768, "state": "Request: hi", "questions": {"q": Q}, "model": "ha-assist"}
    json.dumps(body)


def test_params_cannot_replace_the_request():
    body = request_body("Request: hi", Q, "ha-assist", {"state": "x", "questions": {}, "model": "other"})
    assert body["state"] == "Request: hi" and body["questions"] == {"q": Q} and body["model"] == "ha-assist"

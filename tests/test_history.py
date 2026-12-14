"""How many earlier messages the reply LLM sees in a conversation (the history_messages setting)."""

import pathlib
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from custom_components.systemone_assist.conversation import AssistConversationEntity  # noqa: E402


def chat(*pairs):
    return SimpleNamespace(content=[SimpleNamespace(role=r, content=c) for r, c in pairs])


LOG = chat(("user", "one"), ("assistant", "two"), ("user", "three"), ("assistant", "four"), ("user", "five"))


def sent(messages_kept):
    messages = AssistConversationEntity._history(None, LOG, "SYSTEM", messages_kept)
    assert messages[0] == {"role": "system", "content": "SYSTEM"}
    return [m["content"] for m in messages[1:]]


@pytest.mark.parametrize("kept, expected", [
    (0, ["five"]),                                    # only the current message
    (2, ["three", "four", "five"]),
    (4, ["one", "two", "three", "four", "five"]),
    (50, ["one", "two", "three", "four", "five"]),    # more than there is
])
def test_history_length(kept, expected):
    assert sent(kept) == expected


def test_empty_and_other_roles_are_skipped():
    log = chat(("user", "a"), ("tool_result", "x"), ("assistant", ""), ("user", "b"))
    assert [m["content"] for m in AssistConversationEntity._history(None, log, "S", 6)[1:]] == ["a", "b"]

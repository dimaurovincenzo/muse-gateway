from muse_gateway.muse import normalize_history, parse_turn_from_history

EVS = [
    {"event_name": "message.user", "message_id": "u0", "display_text": "old"},
    {"event_name": "message.assistant", "message_id": "a0", "display_text": "old answer"},
    {"event_name": "message.user", "message_id": "u1", "display_text": "meteo?"},
    {"event_name": "message.assistant", "message_id": "a1", "display_text": "Checking the weather."},
    {
        "event_name": "delta.presentation",
        "message_id": "a2",
        "payload": {"data": {"audio": {"path": "sandbox://out/voice.mp3"}}},
    },
    {"event_name": "message.assistant", "message_id": "a2", "display_text": "Domani 14 gradi."},
]


def test_final_answer_is_last_message_after_our_user_message():
    msgs, images, audios, done = parse_turn_from_history(EVS, {"u1"})
    assert [m["id"] for m in msgs] == ["a1", "a2"]
    assert msgs[-1]["text"] == "Domani 14 gradi."
    assert audios == ["out/voice.mp3"] and done


def test_unknown_user_message():
    assert parse_turn_from_history(EVS, {"zz"}) is None


def test_not_done_when_text_not_ready():
    evs = EVS[:3] + [
        {"event_name": "message.assistant", "message_id": "a1", "display_text": "parz", "display_text_ready": False}
    ]
    assert parse_turn_from_history(evs, {"u1"})[3] is False


def test_normalize_hides_internal_fields():
    out = normalize_history(EVS)
    assert out[0] == {"id": "u0", "role": "user", "text": "old", "at_ms": None, "reply_to": None}
    assert any(i.get("kind") == "attachment" for i in out)

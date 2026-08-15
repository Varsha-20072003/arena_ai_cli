from arena.streaming import iter_stream_events, stream_text_for


def events(lines):
    return list(iter_stream_events(iter(lines)))

def test_text_event():
    ev = events(['a0:{"text":"Hello"}'])
    assert len(ev) == 1
    assert ev[0].participant == "a"
    assert ev[0].type == "text"
    assert ev[0].value == "Hello"


def test_b_participant_text():
    ev = events(['b0:{"text":"world"}'])
    assert ev[0].participant == "b"
    assert ev[0].type == "text"


def test_finish_event():
    ev = events(['ad:{"finishReason":"stop"}'])
    assert ev[0].type == "finish"
    assert ev[0].is_finish is True


def test_finish_with_usage():
    ev = events(['ad:{"finishReason":"stop","usage":{"promptTokens":10,"completionTokens":5}}'])
    assert ev[0].type == "finish"


def test_error_part():
    ev = events(['a3:{"error":"boom"}'])
    assert ev[0].type == "error"
    assert ev[0].is_error is True


def test_finish_message_with_error_reason():
    ev = events(['ad:{"finishReason":"error"}'])
    assert ev[0].type == "error"


def test_reasoning_event():
    ev = events(['ag:{"reasoning":"thinking..."}'])
    assert ev[0].type == "reasoning"
    assert ev[0].value == "thinking..."


def test_finish_step_is_not_terminal():
    # Mirrors the browser: only finish_message terminates; finish_step does not.
    ev = events(['ae:{"finishReason":"stop"}'])
    assert ev[0].type == "finish_step"
    assert ev[0].is_finish is False
    assert ev[0].is_error is False


def test_finish_step_with_error_reason_is_error():
    ev = events(['ae:{"finishReason":"error"}'])
    assert ev[0].type == "error"
    assert ev[0].is_error is True


def test_hasarenaerror_marker():
    ev = events(['a: hasArenaError somewhere'])
    assert ev[0].type == "error"


def test_data_prefix_tolerance():
    ev = events(['data: a0:{"text":"hi"}'])
    assert ev[0].type == "text"
    assert ev[0].value == "hi"


def test_empty_and_blank_lines_skipped():
    ev = events(["", "   ", "\n"])
    assert ev == []


def test_unparseable_line_skipped():
    ev = events(["zzz-not-a-chunk", "a", ":"])
    assert ev == []


def test_stream_text_for_collects_one_participant():
    lines = [
        'a0:"one "',
        'b0:"other"',
        'a0:"two"',
        'ad:{"finishReason":"stop"}',
    ]
    stream = iter_stream_events(iter(lines))
    assert stream_text_for(stream) == ["one ", "two"]

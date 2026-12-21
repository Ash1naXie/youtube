import json

import pytest
import youtube_crypto.utils.gemini_rest as g_mod


class _Resp:
    status_code = 200
    text = ""

    def __init__(self, chunks):
        self._chunks = chunks

    def iter_lines(self, decode_unicode=True):
        for chunk in self._chunks:
            yield "data: " + json.dumps(chunk)

    def json(self):
        return self._chunks[-1]


def test_generate_text_sends_json_schema(monkeypatch):
    captured = {}

    def fake_post(url, json, timeout, stream=None):
        captured["body"] = json
        return _Resp([
            {"candidates": [{"content": {"parts": [{"text": "{}"}]}, "finishReason": "STOP"}]}
        ])

    monkeypatch.setattr(g_mod.requests, "post", fake_post)

    g_mod.generate_text(
        api_key="k",
        model="m",
        prompt="p",
        response_mime_type="application/json",
        response_schema={"type": "object", "properties": {"claims": {"type": "array"}}},
    )

    config = captured["body"]["generationConfig"]
    assert config["responseMimeType"] == "application/json"
    assert config["responseSchema"]["properties"]["claims"]["type"] == "array"


def test_stream_request_fails_fast_when_output_is_truncated(monkeypatch):
    def fake_post(url, json, timeout, stream=None):
        return _Resp([
            {"candidates": [{"content": {"parts": [{"text": "{\\\"claims\\\": ["}]}, "finishReason": "MAX_TOKENS"}]}
        ])

    monkeypatch.setattr(g_mod.requests, "post", fake_post)

    with pytest.raises(g_mod.GeminiOutputTruncatedError, match="MAX_TOKENS") as error:
        g_mod.generate_text(api_key="k", model="m", prompt="p")
    assert error.value.partial_text == '{\\"claims\\": ['
    assert error.value.usage is None


def test_video_stream_returns_partial_text_when_output_hits_token_limit(monkeypatch):
    def fake_post(url, json, timeout, stream):
        return _Resp([
            {
                "candidates": [
                    {"content": {"parts": [{"text": "[00:00] partial"}]}, "finishReason": "MAX_TOKENS"}
                ],
                "usageMetadata": {"totalTokenCount": 42},
            }
        ])

    monkeypatch.setattr(g_mod.requests, "post", fake_post)

    text, usage = g_mod.generate_from_video(
        api_key="k", model="m", video_url="https://youtube.test/v", prompt="p"
    )

    assert text == "[00:00] partial"
    assert usage == {"totalTokenCount": 42, "finishReason": "MAX_TOKENS"}


def test_video_stream_keeps_complete_lines_after_transport_interruption(monkeypatch):
    def broken_lines(decode_unicode=True):
        yield "data: " + json.dumps({"candidates": [{"content": {"parts": [
            {"text": "[03:00] complete line\n[03:04] cut off"}
        ]}}]})
        raise g_mod.requests.ConnectionError("stream reset")

    def fake_post(url, json, timeout, stream):
        assert json["contents"][0]["parts"][0]["videoMetadata"] == {
            "startOffset": "180s", "endOffset": "222s", "fps": 0.5,
        }
        response = _Resp([])
        response.iter_lines = broken_lines
        return response

    monkeypatch.setattr(g_mod.requests, "post", fake_post)
    text, usage = g_mod.generate_from_video(
        api_key="k", model="m", video_url="https://youtube.test/v", prompt="p",
        start_offset=180, end_offset=222,
    )
    assert text == "[03:00] complete line"
    assert usage["finishReason"] == "INTERRUPTED"

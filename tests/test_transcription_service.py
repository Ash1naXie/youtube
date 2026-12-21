from datetime import datetime, timezone

import youtube_crypto.services.transcription_service as ts_mod
from youtube_crypto.models import YouTubeVideo
from youtube_crypto.models.transcript import VideoTranscript
from youtube_crypto.services.transcription_service import TranscriptionService
from youtube_crypto.utils.gemini_rest import GeminiRetryableError


class _Settings:
    youtube_gemini_api_key = "k"
    transcription_model = "gemini-2.5-flash"
    gemini_model = "gemini-2.5-flash"


def _video(duration=1800):
    return YouTubeVideo(
        video_id="vid1",
        channel_id="c",
        title="t",
        published_at=datetime(2026, 5, 20, tzinfo=timezone.utc),
        duration_seconds=duration,
    )


def test_transcribe_continues_until_covered(monkeypatch):
    calls = []
    responses = [
        ("LANG: en\n[00:00] intro\n[15:00] middle", {"totalTokenCount": 10}),  # covers 900/1800
        ("[15:30] more\n[29:10] end", {"totalTokenCount": 5}),                  # covers 1750/1800
    ]

    def fake(**kwargs):
        calls.append(kwargs)
        return responses[len(calls) - 1]

    monkeypatch.setattr(ts_mod, "generate_from_video", fake)

    transcript = TranscriptionService(settings=_Settings()).transcribe(_video(1800))

    assert len(calls) == 2
    assert transcript.ok is True
    assert transcript.language == "en"
    assert transcript.duration_covered_sec == 1750
    assert "Resume the transcript from" in calls[1]["prompt"]
    # merged, in order, no duplicate of the first-pass segments
    assert [s["start"] for s in transcript.segments] == [0, 900, 930, 1750]


def test_transcribe_marks_failed_when_cannot_cover(monkeypatch):
    def fake(**kwargs):
        return ("LANG: en\n[00:00] only the very beginning", {"totalTokenCount": 3})

    monkeypatch.setattr(ts_mod, "generate_from_video", fake)

    transcript = TranscriptionService(settings=_Settings()).transcribe(_video(1800))

    assert transcript.ok is False
    assert transcript.word_count > 0


def test_transcribe_resumes_after_max_tokens_and_keeps_first_chunk(monkeypatch):
    calls = []
    responses = [
        (
            "LANG: en\n[00:00] first half\n[15:00] still speaking",
            {"finishReason": "MAX_TOKENS", "totalTokenCount": 10},
        ),
        ("[15:30] continued\n[29:10] end", {"totalTokenCount": 5}),
    ]

    def fake(**kwargs):
        calls.append(kwargs)
        return responses[len(calls) - 1]

    monkeypatch.setattr(ts_mod, "generate_from_video", fake)

    transcript = TranscriptionService(settings=_Settings()).transcribe(_video(1800))

    assert transcript.ok is True
    assert len(calls) == 2
    assert [segment["start"] for segment in transcript.segments] == [0, 900, 930, 1750]
    assert "Resume the transcript from [15:00]" in calls[1]["prompt"]


def test_transcribe_marks_recitation_as_terminal_skip(monkeypatch):
    def fake(**kwargs):
        raise RuntimeError("Gemini finished without STOP: finishReason=RECITATION")

    monkeypatch.setattr(ts_mod, "generate_from_video", fake)

    transcript = TranscriptionService(settings=_Settings()).transcribe(_video())

    assert transcript.ok is False
    assert transcript.source == "gemini_skipped_recitation"


def test_transcribe_marks_oversized_input_as_terminal_skip(monkeypatch):
    def fake(**kwargs):
        raise RuntimeError("Gemini HTTP 400: input token count exceeds 1,048,576")

    monkeypatch.setattr(ts_mod, "generate_from_video", fake)

    transcript = TranscriptionService(settings=_Settings()).transcribe(_video())

    assert transcript.ok is False
    assert transcript.source == "gemini_skipped_input_too_large"


def test_transcribe_skips_direct_gemini_for_overlong_video(monkeypatch):
    monkeypatch.setattr(ts_mod, "TRANSCRIBE_MAX_DIRECT_VIDEO_SECONDS", 3600, raising=False)

    def fake(**kwargs):
        raise AssertionError("overlong videos must not be sent to Gemini as one file")

    monkeypatch.setattr(ts_mod, "generate_from_video", fake)

    transcript = TranscriptionService(settings=_Settings()).transcribe(_video(duration=7200))

    assert transcript.ok is False
    assert transcript.word_count == 0
    assert transcript.duration_covered_sec == 0


def test_transcribe_resumes_saved_progress_in_the_original_time_range(monkeypatch):
    calls = []

    def fake(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise GeminiRetryableError("Gemini stream interrupted")
        return "[03:00] repeated sentence\n[03:15] more\n[03:39] closing", None

    monkeypatch.setattr(ts_mod, "generate_from_video", fake)
    saved = VideoTranscript(
        video_id="vid1", full_text="previous transcript", language="en",
        segments=[{"start": 0, "text": "intro"}, {"start": 182, "text": "previous sentence"}],
        duration_covered_sec=182,
    )
    transcript = TranscriptionService(settings=_Settings()).transcribe(_video(222), checkpoint=saved)

    assert transcript.ok
    assert [segment["start"] for segment in transcript.segments] == [0, 182, 195, 219]
    assert [(call["start_offset"], call["end_offset"]) for call in calls] == [(174, 222), (174, 222)]


def test_transcribe_rejects_hallucinated_overrun_and_preserves_partial_progress(monkeypatch):
    responses = iter([
        ("[00:00] opening\n[02:17] last valid sentence", None),
        ("[02:20] text\n[19:40:57] impossible timestamp", None),
    ])

    def fake(**kwargs):
        try:
            return next(responses)
        except StopIteration:
            raise GeminiRetryableError("Gemini stream interrupted") from None

    monkeypatch.setattr(ts_mod, "generate_from_video", fake)
    transcript = TranscriptionService(settings=_Settings()).transcribe(_video(222))

    assert not transcript.ok
    assert transcript.duration_covered_sec == 137
    assert "impossible" not in transcript.full_text

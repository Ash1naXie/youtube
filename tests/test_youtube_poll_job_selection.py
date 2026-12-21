import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from youtube_crypto.jobs import youtube_poll_job as job
from youtube_crypto.jobs.youtube_poll_job import (
    _remaining_transcription_capacity,
    _select_transcription_candidates,
)
from youtube_crypto.models import YouTubeVideo
from youtube_crypto.models.transcript import VideoTranscript
from youtube_crypto.services import VideoValueDecision


def _video(title: str) -> YouTubeVideo:
    return YouTubeVideo(
        video_id=title.lower().replace(" ", "-")[:40],
        channel_id="c",
        title=title,
        description="",
        published_at=datetime(2026, 6, 23, tzinfo=timezone.utc),
        duration_seconds=900,
    )


def test_transcription_batch_uses_value_filter_before_calling_gemini():
    videos = [
        _video("Celebrity gossip funny moments"),
        _video("Fed rates inflation and recession market outlook"),
        _video("MLB betting picks and sportsbook odds"),
        _video("Iran Israel ceasefire sanctions and oil markets"),
    ]

    selected = _select_transcription_candidates(videos, limit=2)

    assert [item.video.title for item in selected] == [
        "Fed rates inflation and recession market outlook",
        "Iran Israel ceasefire sanctions and oil markets",
    ]


def test_daily_transcription_capacity_blocks_extra_loop_batches():
    assert _remaining_transcription_capacity(processed_today=0, daily_limit=50, batch_size=50) == 50
    assert _remaining_transcription_capacity(processed_today=35, daily_limit=50, batch_size=50) == 15
    assert _remaining_transcription_capacity(processed_today=50, daily_limit=50, batch_size=50) == 0


def test_poll_analyses_each_new_transcript_before_starting_the_next(monkeypatch):
    first, second = _video("Market outlook"), _video("Economy outlook")
    events = []
    settings = SimpleNamespace(
        youtube_gemini_api_key="test", youtube_data_api_keys=("test",),
        transcribe_batch_size=2, transcribe_candidate_pool_multiplier=1,
        lookback_days=1, transcribe_max_attempts=3, daily_transcribe_limit=2,
    )
    monkeypatch.setattr(job.YouTubeCryptoSettings, "from_env", lambda: settings)
    monkeypatch.setattr(job, "_get_db_pool", AsyncMock())
    monkeypatch.setattr(job, "_get_tp_strategy_db_pool", AsyncMock(return_value=None))
    monkeypatch.setattr(job, "YouTubeFetchService", lambda **kwargs: None)
    monkeypatch.setattr(job, "ViewpointExtractionService", lambda **kwargs: None)
    monkeypatch.setattr(job, "YouTubeChannelRepository", lambda pool: SimpleNamespace(
        get_active_channels=AsyncMock(return_value=[]),
    ))
    monkeypatch.setattr(job, "YouTubeVideoRepository", lambda pool: SimpleNamespace(
        get_pending_videos=AsyncMock(return_value=[]),
        get_videos_needing_transcription=AsyncMock(return_value=[first, second]),
        count_transcripts_created_today=AsyncMock(return_value=0),
        mark_in_progress=AsyncMock(return_value=True), mark_completed=AsyncMock(),
    ))
    monkeypatch.setattr(job, "TranscriptRepository", lambda pool: SimpleNamespace(
        get_transcript=AsyncMock(return_value=None), upsert_transcript=AsyncMock(),
    ))
    monkeypatch.setattr(job, "VideoAnalysisRepository", lambda pool: SimpleNamespace(
        get_existing_analysis=AsyncMock(return_value=None), insert_analysis=AsyncMock(),
    ))
    monkeypatch.setattr(job, "ResearchViewpointRepository", lambda pool: SimpleNamespace(
        has_youtube_viewpoints=AsyncMock(return_value=False),
    ))
    monkeypatch.setattr(job, "_select_transcription_candidates", lambda videos, limit: [
        VideoValueDecision(video, 75, "analyze", "fixture", "macro_market") for video in videos
    ])

    def transcribe(video, *, checkpoint):
        events.append(("transcript", video.video_id))
        return VideoTranscript(video_id=video.video_id, full_text="fixture", ok=True)

    def analyze_video(**kwargs):
        events.append(("analysis", kwargs["video"].video_id))
        return SimpleNamespace(summary_detailed="fixture")

    async def persist_viewpoints(**kwargs):
        events.append(("viewpoints", kwargs["video"].video_id))

    monkeypatch.setattr(job, "TranscriptionService", lambda **kwargs: SimpleNamespace(transcribe=transcribe))
    monkeypatch.setattr(job, "VideoAnalysisService", lambda **kwargs: SimpleNamespace(analyze_video=analyze_video))
    monkeypatch.setattr(job, "_persist_viewpoints", persist_viewpoints)

    asyncio.run(job.run_polling_iteration())

    assert events == [
        (stage, video.video_id) for video in (first, second)
        for stage in ("transcript", "analysis", "viewpoints")
    ]

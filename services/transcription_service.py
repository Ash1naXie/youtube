import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from ..config.config import YouTubeCryptoSettings, resolve_gemini_api_key
from ..models import YouTubeVideo
from ..models.transcript import VideoTranscript
from ..utils.gemini_rest import GeminiRetryableError, generate_from_video
from ..utils.transcript_coverage import MAX_TIMESTAMP_OVERRUN_SECONDS, compute_coverage
from ..utils.transcript_parse import parse_segments

logger = logging.getLogger(__name__)

MIN_COVERAGE_RATIO = 0.9
MAX_CONTINUATIONS = 3
CONTINUATION_WINDOW_SECONDS = 900
CONTINUATION_OVERLAP_SECONDS = 8
TRANSCRIBE_MAX_OUTPUT_TOKENS = 32768
TRANSCRIBE_MAX_DIRECT_VIDEO_SECONDS = int(os.getenv("YOUTUBE_TRANSCRIBE_MAX_DIRECT_VIDEO_SECONDS", "5400"))


def _nontranscribable_source(error: Exception) -> Optional[str]:
    """Return a terminal skip source for Gemini errors that cannot succeed on retry."""
    message = str(error).upper()
    if "RECITATION" in message:
        return "gemini_skipped_recitation"
    if (
        ("1,048,576" in message or "1048576" in message)
        and any(marker in message for marker in ("TOKEN", "INPUT", "CONTEXT"))
    ):
        return "gemini_skipped_input_too_large"
    return None


def _fmt_ts(seconds: int) -> str:
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    secs = seconds % 60
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _extract_language(raw: str) -> Optional[str]:
    for line in (raw or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.upper().startswith("LANG:"):
            return stripped.split(":", 1)[1].strip() or None
        break
    return None


def _load_prompt() -> str:
    path = Path(__file__).parent.parent / "prompts" / "transcript_prompt.md"
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        logger.warning("Transcript prompt not found at %s, using fallback", path)
        return (
            "Transcribe the video verbatim. First line `LANG: <code>`. Then one line per "
            "segment starting with `[mm:ss]` (or `[hh:mm:ss]` past an hour). Do not "
            "translate, summarise, or skip anything."
        )


@dataclass
class TranscriptionService:
    """Transcribe a YouTube video to a verbatim, timestamped transcript via Gemini."""

    settings: YouTubeCryptoSettings

    def transcribe(
        self, video: YouTubeVideo, *, checkpoint: VideoTranscript | None = None
    ) -> VideoTranscript:
        base_prompt = _load_prompt()
        model = getattr(self.settings, "transcription_model", None) or self.settings.gemini_model
        video_url = f"https://www.youtube.com/watch?v={video.video_id}"
        duration = video.duration_seconds or 0

        if duration > TRANSCRIBE_MAX_DIRECT_VIDEO_SECONDS:
            logger.warning(
                "Skipping direct Gemini video transcription for overlong video_id=%s duration=%ss limit=%ss",
                video.video_id,
                duration,
                TRANSCRIBE_MAX_DIRECT_VIDEO_SECONDS,
            )
            return VideoTranscript(
                video_id=video.video_id,
                full_text="",
                language=None,
                source="gemini_skipped_overlong",
                segments=[],
                word_count=0,
                duration_covered_sec=0,
                ok=False,
                model_name=model,
                elapsed_seconds=0.0,
            )

        segments: List[dict] = []
        language: Optional[str] = None
        prompt_tokens = cand_tokens = total_tokens = 0
        if checkpoint is not None and checkpoint.source == "gemini":
            previous = checkpoint.segments
            # Older data can contain impossible timestamps. Never use those as offsets.
            if previous and (
                not duration
                or max(s["start"] for s in previous) <= duration + MAX_TIMESTAMP_OVERRUN_SECONDS
            ):
                segments = list(previous)
                language = checkpoint.language
                prompt_tokens = checkpoint.prompt_token_count or 0
                cand_tokens = checkpoint.candidates_token_count or 0
                total_tokens = checkpoint.total_token_count or 0

        start_time = time.perf_counter()
        api_key = resolve_gemini_api_key(self.settings)
        last_covered = max((s["start"] for s in segments), default=0)
        stalled = 0
        skip_source = None
        for attempt in range(MAX_CONTINUATIONS + 1):
            prompt = base_prompt
            bounds = {}
            end = duration
            if duration:
                prompt += f"\nThe original video is {_fmt_ts(duration)} long. Use actual source timestamps."
                if attempt or segments:
                    start = max(0, min(last_covered - CONTINUATION_OVERLAP_SECONDS, duration - 1))
                    end = min(start + CONTINUATION_WINDOW_SECONDS, duration)
                    bounds = {"start_offset": start, "end_offset": end}
                    prompt += (
                        f"\nResume the transcript from [{_fmt_ts(last_covered)}]. "
                        f"The supplied excerpt is [{_fmt_ts(start)}] to [{_fmt_ts(end)}] "
                        "on the original video timeline. Transcribe through the last spoken words "
                        "in the excerpt using original video timestamps. Do not restart at zero "
                        "or repeat earlier content."
                    )
            elif segments:
                prompt += f"\nResume the transcript from [{_fmt_ts(last_covered)}] without repeating earlier content."

            try:
                text, usage = generate_from_video(
                    api_key=api_key,
                    model=model,
                    video_url=video_url,
                    prompt=prompt,
                    max_output_tokens=TRANSCRIBE_MAX_OUTPUT_TOKENS,
                    max_retries=2,
                    connect_timeout=10,
                    read_timeout=60,
                    base_url=getattr(self.settings, "gemini_base_url", None),
                    **bounds,
                )
            except GeminiRetryableError as exc:
                stalled += 1
                logger.warning("Transcription request interrupted video_id=%s at=%ss: %s", video.video_id, last_covered, exc)
                if stalled >= 2:
                    break
                continue
            except RuntimeError as exc:
                reason = _nontranscribable_source(exc)
                if reason is None:
                    raise
                if reason == "gemini_skipped_input_too_large" and duration and not bounds:
                    logger.info("Retrying oversized transcription in excerpts video_id=%s", video.video_id)
                    continue
                skip_source = reason
                logger.warning("Skipping non-transcribable video_id=%s source=%s", video.video_id, reason)
                break

            language = language or _extract_language(text)
            if usage:
                prompt_tokens += usage.get("promptTokenCount") or 0
                cand_tokens += usage.get("candidatesTokenCount") or 0
                total_tokens += usage.get("totalTokenCount") or 0

            parsed = [s for s in parse_segments(text) if s["text"]]
            # Reject a timestamp sequence that extends past the interval rather than
            # letting one hallucinated timestamp make the transcript look complete.
            if (end and any(s["start"] > end + MAX_TIMESTAMP_OVERRUN_SECONDS for s in parsed)) or (
                bounds and parsed and parsed[0]["start"] < bounds["start_offset"] - MAX_TIMESTAMP_OVERRUN_SECONDS
            ):
                logger.warning("Ignoring out-of-range timestamps video_id=%s interval=%s", video.video_id, bounds)
                parsed = []
            if segments:
                parsed = [s for s in parsed if s["start"] > last_covered]
            segments.extend(parsed)

            coverage = compute_coverage(segments, duration, MIN_COVERAGE_RATIO)
            interrupted = (usage or {}).get("finishReason") in {"MAX_TOKENS", "INTERRUPTED"}
            if coverage["ok"] and not interrupted:
                break
            next_covered = coverage["duration_covered_sec"]
            stalled = stalled + 1 if next_covered <= last_covered else 0
            if stalled >= 2:
                break
            last_covered = next_covered

        elapsed = time.perf_counter() - start_time
        coverage = compute_coverage(segments, duration, MIN_COVERAGE_RATIO)
        full_text = "\n".join(f"[{_fmt_ts(s['start'])}] {s['text']}" for s in segments)

        if not coverage["ok"]:
            logger.warning(
                "Transcript coverage insufficient for video_id=%s: covered=%ss duration=%ss words=%s",
                video.video_id,
                coverage["duration_covered_sec"],
                duration,
                coverage["word_count"],
            )

        return VideoTranscript(
            video_id=video.video_id,
            full_text=full_text,
            language=language,
            source=skip_source or "gemini",
            segments=segments,
            word_count=coverage["word_count"],
            duration_covered_sec=coverage["duration_covered_sec"],
            ok=coverage["ok"] and skip_source is None,
            model_name=model,
            prompt_token_count=prompt_tokens or None,
            candidates_token_count=cand_tokens or None,
            total_token_count=total_tokens or None,
            elapsed_seconds=elapsed,
        )

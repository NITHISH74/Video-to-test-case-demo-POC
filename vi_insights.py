"""Convert a Video Indexer insights document into a ``TestSuite``.

VI returns an *index*, never test cases - there is no "steps" or "expected result" in
its taxonomy. So the Azure path is necessarily two-stage:

    video -> VI index (transcript + OCR + scenes) -> LLM -> TestSuite

This module owns the "flatten the index into a compact prompt" half. Keeping it separate
from ``video_indexer.py`` means the parsing can be tested with a saved JSON fixture and no
network or credentials.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# VI timestamps come as "PT1M32.4S"; the prompt wants "01:32".
_CHAPTER = 4
MAX_TRANSCRIPT_LINES = 900
MAX_OCR_LINES = 400


@dataclass(slots=True)
class IndexDigest:
    """A compact, LLM-sized view of a VI index."""

    video_id: str
    duration_seconds: float
    transcript: list[tuple[float, str, str]]  # (seconds, speaker, text)
    ocr: list[tuple[float, str]]              # (seconds, text)
    scenes: list[tuple[float, float, str]]    # (start, end, label)
    keywords: list[str]
    topics: list[str]

    def to_prompt(self, *, max_chars: int = 24_000) -> str:
        """Render as timestamped text, trimmed to fit a prompt budget.

        Timestamps are the point: they let the model emit the ``video_timestamp`` field
        that ``schemas.TestCase`` requires.
        """

        lines: list[str] = []
        lines.append(f"VIDEO DURATION: {_mmss(self.duration_seconds)}")

        if self.scenes:
            lines.append("\nSCENES:")
            for start, end, label in self.scenes:
                suffix = f" - {label}" if label else ""
                lines.append(f"  [{_mmss(start)}-{_mmss(end)}]{suffix}")

        if self.transcript:
            lines.append("\nTRANSCRIPT (timestamp | speaker | text):")
            for ts, speaker, text in self.transcript[:MAX_TRANSCRIPT_LINES]:
                who = speaker or "unknown"
                lines.append(f"  [{_mmss(ts)}] {who}: {text}")

        if self.ocr:
            lines.append("\nON-SCREEN TEXT (OCR, timestamp | text):")
            for ts, text in self.ocr[:MAX_OCR_LINES]:
                lines.append(f"  [{_mmss(ts)}] {text}")

        if self.keywords:
            lines.append("\nKEYWORDS: " + ", ".join(self.keywords[:60]))
        if self.topics:
            lines.append("\nTOPICS: " + ", ".join(self.topics[:30]))

        body = "\n".join(lines)
        if len(body) <= max_chars:
            return body
        # Trim the middle rather than the tail: the opening usually sets up the flow and
        # the ending usually contains the confirmation/where it was left.
        head = body[: max_chars // 2]
        tail = body[-(max_chars // 2) :]
        return f"{head}\n\n[...{len(body) - max_chars} characters elided...]\n\n{tail}"


def build_digest(insights: dict[str, Any]) -> IndexDigest:
    """Extract transcript, OCR and scenes from a VI insights document.

    Defensive by design: VI's schema varies by account version and by which preset ran, so
    every section is treated as optional. A missing section degrades the prompt, it does
    not raise.
    """

    video_id = str(insights.get("id", ""))
    duration = _seconds(insights.get("summarizedInsights", {}).get("duration")) or _seconds(
        insights.get("durationInSeconds")
    )

    transcript: list[tuple[float, str, str]] = []
    ocr: list[tuple[float, str]] = []
    scenes: list[tuple[float, float, str]] = []
    keywords: list[str] = []
    topics: list[str] = []

    # --- summarisedInsights is the compact, already-aggregated view -------------
    summary = insights.get("summarizedInsights", {}) or {}

    for kw in summary.get("keywords", []) or []:
        name = kw.get("name") if isinstance(kw, dict) else str(kw)
        if name:
            keywords.append(str(name))

    for topic in summary.get("topics", []) or []:
        name = topic.get("name") if isinstance(topic, dict) else str(topic)
        if name:
            topics.append(str(name))

    for scene in summary.get("scenes", []) or []:
        if isinstance(scene, dict):
            scenes.append(
                (
                    _seconds(scene.get("start")),
                    _seconds(scene.get("end")),
                    str(scene.get("name", "") or ""),
                )
            )

    # --- full insight sections ------------------------------------------------
    for item in _iter_insights(insights, "transcript"):
        text = str(item.get("text", "") or "").strip()
        if not text:
            continue
        transcript.append(
            (
                _seconds(item.get("instances", [{}])[0].get("start")) if item.get("instances") else 0.0,
                str(item.get("speakerName", "") or ""),
                text,
            )
        )

    for item in _iter_insights(insights, "ocr"):
        text = str(item.get("text", "") or "").strip()
        if not text:
            continue
        start = 0.0
        instances = item.get("instances") or []
        if instances:
            start = _seconds(instances[0].get("start"))
        ocr.append((start, text))

    transcript.sort(key=lambda row: row[0])
    ocr.sort(key=lambda row: row[0])

    return IndexDigest(
        video_id=video_id,
        duration_seconds=duration,
        transcript=transcript,
        ocr=ocr,
        scenes=scenes,
        keywords=_dedupe(keywords),
        topics=_dedupe(topics),
    )


def _iter_insights(insights: dict[str, Any], section: str) -> list[dict[str, Any]]:
    """Yield insight entries across the possible shapes VI uses.

    Two shapes exist in the wild: ``insights.<section>`` as a list, and a dict with a
    ``records`` key. Both are handled.
    """

    container = insights.get("insights", {}) or {}
    value = container.get(section)
    if isinstance(value, list):
        return [v for v in value if isinstance(v, dict)]
    if isinstance(value, dict):
        records = value.get("records") or value.get("textualContent") or []
        if isinstance(records, list):
            return [v for v in records if isinstance(v, dict)]
    return []


def _dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for v in values:
        key = v.lower()
        if key not in seen:
            seen.add(key)
            out.append(v)
    return out


def _seconds(value: Any) -> float:
    """Accept ``"PT1M32.4S"``, ``"00:01:32.4"`` or a number."""

    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value:
        return 0.0

    text = value.strip()
    if text.startswith("PT"):
        import re

        m = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?", text)
        if not m:
            return 0.0
        return float(m.group(1) or 0) * 3600 + float(m.group(2) or 0) * 60 + float(
            m.group(3) or 0
        )

    if ":" in text:
        parts = text.split(":")
        try:
            nums = [float(p) for p in parts]
        except ValueError:
            return 0.0
        total = 0.0
        for n in nums:
            total = total * 60 + n
        return total

    try:
        return float(text)
    except ValueError:
        return 0.0


def _mmss(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    minutes, sec = divmod(int(seconds), 60)
    return f"{minutes:02d}:{sec:02d}"

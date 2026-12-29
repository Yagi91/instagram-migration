"""Abstract interface for source content acquisition adapters."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional


@dataclass(slots=True)
class AcquiredVideo:
    """Normalized representation of an acquired or discovered source video."""

    source_account: str
    source_shortcode: str
    source_url: Optional[str]
    original_caption: str
    original_published_at: Optional[datetime]
    local_media_path: Optional[Path] = None
    media_sha256: Optional[str] = None
    media_size: Optional[int] = None
    video_duration: Optional[float] = None
    remote_media_url: Optional[str] = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class AcquisitionResult:
    """Outcome summary of an acquisition or inventory discovery run."""

    videos: list[AcquiredVideo] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class AcquisitionAdapter(ABC):
    """Base contract for all Instagram video acquisition methods."""

    name: str = "base"

    @abstractmethod
    def acquire(
        self,
        *,
        source_account: str,
        staging_dir: Path,
        source_path: Optional[Path] = None,
        max_items: Optional[int] = None,
    ) -> AcquisitionResult:
        """Discover and optionally stage eligible source videos into staging_dir."""

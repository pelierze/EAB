"""Lightweight in-RAM recent-frame evidence exported only on minigame failures."""

from __future__ import annotations

import json
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import cv2
import numpy as np


class MinigameEvidence:
    """Keep bounded recent frames in RAM; encode PNGs only when saving a failure report."""

    def __init__(
        self,
        max_recent: int = 6,
        max_transitions: int = 8,
        sample_interval_sec: float = 3.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.recent: deque[Dict[str, Any]] = deque(maxlen=max(1, int(max_recent)))
        self.transitions: deque[Dict[str, Any]] = deque(maxlen=max(1, int(max_transitions)))
        self.sample_interval_sec = max(0.0, float(sample_interval_sec))
        self.clock = clock
        self.last_sample: float = float("-inf")
        self.last_state: Optional[str] = None
        self.sequence: int = 0

    def clear(self) -> None:
        """Reset buffered frames and transition tracking for a new bot run."""
        self.recent.clear()
        self.transitions.clear()
        self.last_sample = float("-inf")
        self.last_state = None
        self.sequence = 0

    def remember(
        self,
        frame: Any,
        *,
        state: Optional[str] = None,
        label: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Store an in-memory frame copy on transitions, unknown frames, or sample ticks."""
        if not isinstance(frame, np.ndarray) or frame.size == 0:
            return
        now = float(self.clock())
        important = (label is not None) or (state == "unknown") or (state is not None and state != self.last_state)
        if state is not None:
            self.last_state = state
        if not important and (now - self.last_sample) < self.sample_interval_sec:
            return

        self.sequence += 1
        record: Dict[str, Any] = {
            "sequence": self.sequence,
            "time": time.time(),
            "monotonic": now,
            "state": state,
            "label": label,
            "details": dict(details or {}),
            "frame": frame.copy(),
        }
        if important:
            self.transitions.append(record)
        else:
            self.recent.append(record)
            self.last_sample = now

    def export(self, directory: str | Path) -> Dict[str, Any]:
        """Encode buffered frames to PNG and write frames.json inside the report directory."""
        target = Path(directory)
        target.mkdir(parents=True, exist_ok=True)
        records = sorted([*self.recent, *self.transitions], key=lambda item: item["sequence"])
        manifest = []
        for index, record in enumerate(records, 1):
            entry = {k: v for k, v in record.items() if k != "frame"}
            try:
                ok, encoded = cv2.imencode(".png", record["frame"])
                if not ok:
                    raise OSError("PNG encoding failed")
                filename = f"{index:02d}.png"
                encoded.tofile(str(target / filename))
                entry["file"] = filename
            except Exception as exc:
                entry["error"] = str(exc)
            manifest.append(entry)
        (target / "frames.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        return {
            "directory": target.name,
            "frames": len(manifest),
            "manifest": "frames.json",
        }

"""录制会话持久化管理（sessions/<session_id>/）。

让用户随时重新打开历史录制的流程，继续精修、试跑、接管补录或重新导出。
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .analyzer import AnalyzedStep, TaskSegment
from .config import SESSIONS_DIR
from .recorder import RawActionEvent


class SessionStore:
    def __init__(self, root: Path | None = None):
        self.root = (root or SESSIONS_DIR).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def create_session(self, task_name: str = "NewTask", task_label: str = "新建录制任务") -> dict[str, Any]:
        sid = time.strftime("%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:6]
        sdir = self.root / sid
        (sdir / "raw").mkdir(parents=True, exist_ok=True)
        (sdir / "templates").mkdir(parents=True, exist_ok=True)
        meta = {
            "session_id": sid,
            "task_name": task_name,
            "task_label": task_label,
            "task_group": "daily",
            "anti_lag_profile": "standard",
            "pipeline_format": "v1",
            "auto_retry": True,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "summary": {},
        }
        self._save_meta(sdir, meta)
        self.save_tasks(
            sid,
            [TaskSegment(task_id="task_01", order=1, name=task_name, label=task_label, group="daily", enabled=True)],
        )
        self.save_steps(sid, [])
        return meta

    def session_dir(self, session_id: str) -> Path:
        safe = Path(session_id).name
        return self.root / safe

    def _save_meta(self, sdir: Path, meta: dict[str, Any]) -> None:
        meta["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        (sdir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    def get_meta(self, session_id: str) -> dict[str, Any] | None:
        p = self.session_dir(session_id) / "meta.json"
        if not p.exists():
            return None
        return json.loads(p.read_text(encoding="utf-8"))

    def update_meta(self, session_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        sdir = self.session_dir(session_id)
        meta = self.get_meta(session_id) or {"session_id": session_id}
        meta.update(patch)
        self._save_meta(sdir, meta)
        return meta

    def save_tasks(self, session_id: str, tasks: list[TaskSegment]) -> None:
        sdir = self.session_dir(session_id)
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "tasks.json").write_text(
            json.dumps([t.to_dict() for t in tasks], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def load_tasks(self, session_id: str) -> list[TaskSegment]:
        p = self.session_dir(session_id) / "tasks.json"
        if p.exists():
            arr = json.loads(p.read_text(encoding="utf-8"))
            tasks = [TaskSegment.from_dict(x) for x in arr if isinstance(x, dict)]
            if tasks:
                return tasks
        meta = self.get_meta(session_id) or {}
        return [
            TaskSegment(
                task_id="task_01",
                order=1,
                name=str(meta.get("task_name") or "AutoTask"),
                label=str(meta.get("task_label") or "录制任务"),
                group=str(meta.get("task_group") or "daily"),
                enabled=True,
            )
        ]

    def save_steps(self, session_id: str, steps: list[AnalyzedStep], summary: dict[str, Any] | None = None) -> None:
        sdir = self.session_dir(session_id)
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "steps.json").write_text(
            json.dumps([s.to_dict() for s in steps], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        if summary is not None:
            self.update_meta(session_id, {"summary": summary})

    def load_steps(self, session_id: str) -> list[AnalyzedStep]:
        p = self.session_dir(session_id) / "steps.json"
        if not p.exists():
            return []
        arr = json.loads(p.read_text(encoding="utf-8"))
        return [AnalyzedStep.from_dict(x) for x in arr if isinstance(x, dict)]

    def load_raw_events(self, session_id: str) -> list[RawActionEvent]:
        p = self.session_dir(session_id) / "raw" / "raw_events.json"
        if not p.exists():
            return []
        arr = json.loads(p.read_text(encoding="utf-8"))
        out: list[RawActionEvent] = []
        valid = set(RawActionEvent.__dataclass_fields__.keys())
        for x in arr:
            if isinstance(x, dict):
                out.append(RawActionEvent(**{k: v for k, v in x.items() if k in valid}))
        return out

    def list_sessions(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for p in sorted(self.root.iterdir(), reverse=True):
            if p.is_dir() and (p / "meta.json").exists():
                try:
                    meta = json.loads((p / "meta.json").read_text(encoding="utf-8"))
                    items.append(meta)
                except Exception:
                    pass
        return items[:30]

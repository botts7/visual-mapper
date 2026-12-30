"""
Flow Execution History - Track detailed logs for each flow run

This module provides persistent storage for flow execution history:
- Tracks each execution attempt with detailed step-by-step logs
- Stores success/failure status, timestamps, errors
- Provides queryable history for UI display
- Helps debug flow failures and track performance over time
"""

import json
import logging
import os
from pathlib import Path
from datetime import datetime
from typing import List, Optional, Dict, Any, Iterable
from dataclasses import dataclass, asdict
from collections import deque

from utils.atomic_file import write_bytes_atomic

logger = logging.getLogger(__name__)


def due_details(
    not_due: Optional[Iterable[str]],
    due: Optional[Iterable[str]] = None,
    skipped: bool = False,
) -> Optional[Dict[str, Any]]:
    """
    Step details about sensor intervals (#27). They go in `details` because an
    older version can't load a history file with fields it doesn't know.
    """
    details: Dict[str, Any] = {}
    if skipped:
        details["skipped"] = True
    if not_due:
        details["not_due"] = sorted(set(not_due))
    if due:
        details["due"] = sorted(set(due))
    return details or None


@dataclass
class FlowStepLog:
    """Log entry for a single step execution"""

    step_index: int
    step_type: str
    description: Optional[str]
    started_at: str  # ISO format
    completed_at: Optional[str] = None
    success: bool = False
    error: Optional[str] = None
    duration_ms: Optional[int] = None
    details: Optional[Dict[str, Any]] = (
        None  # Additional context (e.g., captured sensor values)
    )


@dataclass
class FlowExecutionLog:
    """Complete log for a single flow execution"""

    execution_id: str  # UUID for this execution
    flow_id: str
    device_id: str
    started_at: str  # ISO format
    completed_at: Optional[str] = None
    success: bool = False
    error: Optional[str] = None
    duration_ms: Optional[int] = None
    triggered_by: str = "scheduler"  # scheduler, manual, api, test
    steps: List[FlowStepLog] = None  # Step-by-step logs
    total_steps: int = 0
    executed_steps: int = 0

    def __post_init__(self):
        if self.steps is None:
            self.steps = []

    @property
    def nothing_due(self) -> bool:
        """No sensor the run came to was due, so it read nothing (#27)."""
        details = [step.details or {} for step in self.steps]
        return (
            self.success
            and any(d.get("not_due") for d in details)
            and not any(d.get("due") for d in details)
        )


class FlowExecutionHistory:
    """
    Manages persistent storage and retrieval of flow execution history

    Storage Strategy:
    - In-memory cache for recent executions (last 100 per flow)
    - The same executions in a JSON file per flow, for after a restart
    """

    def __init__(self, storage_dir: Optional[str] = None):
        # Only DATA_DIR outlives the container of the Home Assistant app
        self.storage_dir = Path(
            storage_dir or Path(os.getenv("DATA_DIR", "./data")) / "flow-history"
        )
        self.storage_dir.mkdir(parents=True, exist_ok=True)

        # In-memory cache: flow_id -> deque of FlowExecutionLog
        self._cache: Dict[str, deque] = {}
        self._cache_size = 100  # Keep last 100 executions per flow in memory
        self._deleted_at: Dict[str, str] = {}

        # Load existing history from disk
        self._load_all_history()

        logger.info(
            f"[FlowExecutionHistory] Initialized with storage: {self.storage_dir}"
        )

    def _get_history_file(self, flow_id: str) -> Path:
        """Get path to history file for a flow"""
        # Use flow_id as filename (safe for filesystem)
        safe_flow_id = flow_id.replace(":", "_").replace("/", "_")
        return self.storage_dir / f"{safe_flow_id}.json"

    def _load_all_history(self):
        """Load all existing flow history files into cache"""
        for history_file in self.storage_dir.glob("*.json"):
            executions = self._read_file(history_file)
            if executions:
                # The file name can't be turned back into the ID: "_" may have
                # been "_", ":" or "/"
                self._cache[executions[-1].flow_id] = executions

    def _load_history(self, flow_id: str):
        """Load history for a specific flow from disk"""
        self._cache[flow_id] = self._read_file(self._get_history_file(flow_id))

    def _read_file(self, history_file: Path) -> deque:
        """The most recent executions in a history file"""
        executions = deque(maxlen=self._cache_size)
        try:
            data = json.loads(history_file.read_text(encoding="utf-8"))
            executions.extend([self._dict_to_log(log_dict) for log_dict in data])
        except FileNotFoundError:
            pass
        except OSError as e:
            logger.error(f"[FlowExecutionHistory] Failed to read {history_file}: {e}")
        except Exception as e:
            # The next run would replace the file, so keep what is in it
            aside = history_file.with_name(f"{history_file.name}.unreadable")
            logger.error(
                f"[FlowExecutionHistory] Failed to load {history_file}, "
                f"keeping it as {aside.name}: {e}"
            )
            try:
                history_file.replace(aside)
            except OSError as move_error:
                logger.error(
                    f"[FlowExecutionHistory] Failed to keep {history_file}: {move_error}"
                )
        return executions

    def _dict_to_log(self, log_dict: Dict) -> FlowExecutionLog:
        """Convert dict to FlowExecutionLog"""
        # Convert step dicts to FlowStepLog objects
        steps = []
        if "steps" in log_dict and log_dict["steps"]:
            steps = [FlowStepLog(**step) for step in log_dict["steps"]]

        log_dict["steps"] = steps
        return FlowExecutionLog(**log_dict)

    def _log_to_dict(self, log: FlowExecutionLog) -> Dict:
        """Convert FlowExecutionLog to dict"""
        log_dict = asdict(log)
        return log_dict

    def _save_history(self, flow_id: str):
        """Save history for a specific flow to disk"""
        if flow_id not in self._cache:
            return

        history_file = self._get_history_file(flow_id)
        try:
            # Convert all logs to dicts
            logs = [self._log_to_dict(log) for log in self._cache[flow_id]]

            write_bytes_atomic(history_file, json.dumps(logs, indent=2).encode("utf-8"))

            logger.debug(
                f"[FlowExecutionHistory] Saved {len(logs)} executions for {flow_id}"
            )
        except Exception as e:
            logger.error(
                f"[FlowExecutionHistory] Failed to save history for {flow_id}: {e}"
            )

    def add_execution(self, log: FlowExecutionLog):
        """Add a new execution log"""
        flow_id = log.flow_id
        if log.started_at <= self._deleted_at.get(flow_id, ""):
            return  # The flow was deleted during this run

        # Saving replaces the file, so start from what is in it
        if flow_id not in self._cache:
            self._load_history(flow_id)

        # Add to cache
        self._cache[flow_id].append(log)

        # Save to disk
        self._save_history(flow_id)

        logger.info(
            f"[FlowExecutionHistory] Logged execution {log.execution_id}: "
            f"{'SUCCESS' if log.success else 'FAILED'} ({log.executed_steps}/{log.total_steps} steps, {log.duration_ms}ms)"
        )

    def delete_history(self, flow_id: str):
        """Forget the executions of a deleted flow"""
        self._deleted_at[flow_id] = datetime.now().isoformat()
        self._cache.pop(flow_id, None)
        try:
            self._get_history_file(flow_id).unlink(missing_ok=True)
        except OSError as e:
            logger.error(
                f"[FlowExecutionHistory] Failed to delete history for {flow_id}: {e}"
            )

    def get_history(self, flow_id: str, limit: int = 50) -> List[FlowExecutionLog]:
        """Get execution history for a flow"""
        if flow_id not in self._cache:
            self._load_history(flow_id)

        if flow_id not in self._cache:
            return []

        # Return most recent executions
        logs = list(self._cache[flow_id])
        return logs[-limit:]

    def get_latest_execution(self, flow_id: str) -> Optional[FlowExecutionLog]:
        """Get the most recent execution log for a flow"""
        if flow_id not in self._cache:
            self._load_history(flow_id)

        if flow_id not in self._cache or not self._cache[flow_id]:
            return None

        return self._cache[flow_id][-1]

    def last_run_had_nothing_due(self, flow_id: str, last_executed) -> bool:
        """
        Whether the run that ended at `last_executed` (aware) had nothing due.
        Combined runs are not in the history, so its latest entry may be older.
        """
        log = self.get_latest_execution(flow_id)
        if not log or not log.nothing_due or not last_executed:
            return False
        try:  # The history has local times without an offset
            start, end = (
                datetime.fromisoformat(t).astimezone()
                for t in (log.started_at, log.completed_at)
            )
            return start <= last_executed <= end
        except (TypeError, ValueError):
            return False

    def get_execution(
        self, flow_id: str, execution_id: str
    ) -> Optional[FlowExecutionLog]:
        """Get a specific execution by ID"""
        history = self.get_history(flow_id, limit=1000)
        for log in history:
            if log.execution_id == execution_id:
                return log
        return None

    def get_stats(self, flow_id: str) -> Dict[str, Any]:
        """Get statistics for a flow"""
        history = self.get_history(flow_id, limit=1000)
        if not history:
            return {
                "total_executions": 0,
                "success_count": 0,
                "failure_count": 0,
                "success_rate": 0.0,
                "avg_duration_ms": 0,
                "last_execution": None,
            }

        success_count = sum(1 for log in history if log.success)
        failure_count = len(history) - success_count
        success_rate = (success_count / len(history)) * 100 if history else 0.0

        # Calculate average duration (only for completed executions)
        completed = [log for log in history if log.duration_ms is not None]
        avg_duration = (
            sum(log.duration_ms for log in completed) / len(completed)
            if completed
            else 0
        )

        latest = history[-1]

        return {
            "total_executions": len(history),
            "success_count": success_count,
            "failure_count": failure_count,
            "success_rate": round(success_rate, 1),
            "avg_duration_ms": round(avg_duration),
            "last_execution": {
                "execution_id": latest.execution_id,
                "started_at": latest.started_at,
                "success": latest.success,
                "error": latest.error,
                "duration_ms": latest.duration_ms,
            },
        }

    def cleanup_old_logs(self, days: int = 30):
        """Delete execution logs older than specified days"""
        from datetime import timedelta

        cutoff_date = datetime.now() - timedelta(days=days)
        deleted_count = 0

        for flow_id in list(self._cache.keys()):
            history = list(self._cache[flow_id])
            # Filter logs newer than cutoff
            kept_logs = [
                log
                for log in history
                if datetime.fromisoformat(log.started_at) > cutoff_date
            ]

            deleted = len(history) - len(kept_logs)
            if deleted > 0:
                self._cache[flow_id] = deque(kept_logs, maxlen=self._cache_size)
                self._save_history(flow_id)
                deleted_count += deleted

        logger.info(
            f"[FlowExecutionHistory] Cleaned up {deleted_count} old execution logs"
        )
        return deleted_count

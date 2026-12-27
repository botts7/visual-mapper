"""
Visual Mapper - Flow File Cleanup

Merges the flow files a device left behind when its IP port changed, for
example flows_192_168_1_100_5555.json and flows_192_168_1_100_5556.json.

Only files that were read completely take part. A file that cannot be parsed,
or that has invalid flows, is neither merged nor deleted.
"""

import logging
from pathlib import Path
from typing import Any, Dict, List

from utils.entry_file_store import EntryFileError, EntryFileStore

from .flow_models import FlowList, SensorCollectionFlow, last_run

logger = logging.getLogger(__name__)


def consolidate_flow_files(storage_dir: Path, store: EntryFileStore) -> Dict[str, Any]:
    """
    Merge the flow files of each IP address into its most recently used one.

    Raises:
        OSError: If a merged file cannot be saved (nothing is deleted for it)
    """
    results: Dict[str, Any] = {
        "files_consolidated": 0,
        "files_removed": 0,
        "flows_deduplicated": 0,
        "files_skipped": [],
        "details": [],
    }
    for ip, files in _group_by_ip(storage_dir).items():
        if len(files) > 1:
            logger.info(f"[FlowFileCleanup] Found {len(files)} flow files for IP {ip}")
            _consolidate(ip, files, store, results)
    return results


def _group_by_ip(storage_dir: Path) -> Dict[str, List[Path]]:
    groups: Dict[str, List[Path]] = {}
    for flow_file in sorted(storage_dir.glob("flows_*.json")):
        # flows_192_168_1_100_5555.json: the first 4 parts are the IP
        parts = flow_file.stem.replace("flows_", "").split("_")
        if len(parts) >= 4:
            groups.setdefault(".".join(parts[:4]), []).append(flow_file)
    return groups


def _consolidate(
    ip: str, files: List[Path], store: EntryFileStore, results: Dict[str, Any]
) -> None:
    readable = _load_complete_files(files, store, results)
    if len(readable) < 2:
        return

    # Keep the copy of each flow that ran last
    flows: Dict[str, SensorCollectionFlow] = {}
    for flow_list in readable.values():
        for flow in flow_list.flows:
            existing = flows.get(flow.flow_id)
            if existing is None:
                flows[flow.flow_id] = flow
            else:
                results["flows_deduplicated"] += 1
                if last_run(flow) > last_run(existing):
                    flows[flow.flow_id] = flow

    # Keep the file with the most recent activity, if there was any
    def last_activity(path: Path) -> float:
        return max((last_run(f)[0] for f in readable[path].flows), default=0.0)

    best_file = max(readable, key=last_activity)
    if not last_activity(best_file):
        return

    merged = readable[best_file]
    merged.flows = list(flows.values())
    for flow in merged.flows:
        flow.device_id = merged.device_id
    store.save(best_file, merged)

    results["files_consolidated"] += 1
    results["details"].append(
        {"ip": ip, "kept_file": best_file.name, "flows_count": len(merged.flows)}
    )

    for flow_file in readable:
        if flow_file == best_file:
            continue
        try:
            flow_file.unlink()
            results["files_removed"] += 1
            logger.info(f"[FlowFileCleanup] Removed duplicate file: {flow_file.name}")
        except OSError as e:
            logger.error(f"[FlowFileCleanup] Failed to remove {flow_file}: {e}")


def _load_complete_files(
    files: List[Path], store: EntryFileStore, results: Dict[str, Any]
) -> Dict[Path, FlowList]:
    """The files without any unreadable content; others are noted as skipped"""
    complete: Dict[Path, FlowList] = {}
    for flow_file in files:
        try:
            loaded = store.load(flow_file)
        except EntryFileError:
            loaded = None  # Already logged by the store
        if loaded and not loaded.invalid:
            complete[flow_file] = loaded.document
        else:
            results["files_skipped"].append(flow_file.name)
            logger.warning(
                f"[FlowFileCleanup] Left {flow_file.name} alone, because not all "
                f"of it can be read"
            )
    return complete

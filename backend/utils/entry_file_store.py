"""
Visual Mapper - Entry File Store

Reads and writes JSON files that hold a list of user-made entries (sensors,
flows, actions) without losing data that cannot be read.

- An entry that fails validation is skipped, logged with its ID and field, and
  written back unchanged on every save.
- A file that cannot be parsed at all is never overwritten. Loading it raises
  EntryFileError until someone fixes the file.
"""

import hashlib
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Type

from pydantic import BaseModel, ValidationError

from utils.atomic_file import write_bytes_atomic

logger = logging.getLogger(__name__)

MAX_LOGGED_VALUE = 80


class EntryFileError(RuntimeError):
    """A file exists but its content cannot be read"""


@dataclass
class InvalidEntry:
    """An entry of the list that does not fit the entry model"""

    index: int
    raw: Any
    problem: str
    entry_id: Optional[str]  # None if missing or not text


@dataclass
class EntryFileContent:
    """The usable part of a file, plus the entries that must be preserved"""

    document: Any  # The list model, or a plain list if the file is just a list
    ids: Set[str] = field(default_factory=set)  # Including invalid entries
    valid_ids: Set[str] = field(default_factory=set)
    invalid: List[InvalidEntry] = field(default_factory=list)
    original: bytes = b""


def _describe_validation_error(error: ValidationError) -> str:
    """One line naming each bad field, the reason and the value found"""
    problems = []
    for item in error.errors():
        location = ".".join(str(part) for part in item["loc"])
        problem = f"{location}: {item['msg']}" if location else item["msg"]
        if item["type"] != "missing":
            value = repr(item["input"])
            if len(value) > MAX_LOGGED_VALUE:
                value = value[:MAX_LOGGED_VALUE] + "..."
            problem += f" (got {value})"
        problems.append(problem)
    return "; ".join(problems)


def _dig(raw: Any, *path: str) -> Any:
    """Value at a path of keys in an unchecked entry, or None"""
    for key in path:
        raw = raw.get(key) if isinstance(raw, dict) else None
    return raw


class EntryFileStore:
    """Loads and saves the files of one kind of entry"""

    def __init__(
        self,
        kind: str,
        entry_model: Type[BaseModel],
        id_key: str,
        name_path: Tuple[str, ...],
        list_model: Optional[Type[BaseModel]] = None,
        entries_key: str = "",
    ):
        """
        Args:
            kind: What an entry is called in messages, e.g. "sensor"
            entry_model: Model of one entry
            id_key: Key of an entry's ID
            name_path: Keys leading to an entry's display name
            list_model: Model of the whole file, with a device_id. Without it
                the file is a plain JSON list of entries.
            entries_key: Key of the entries in list_model
        """
        self.kind = kind
        self.entry_model = entry_model
        self.id_key = id_key
        self.name_path = name_path
        self.list_model = list_model
        self.entries_key = entries_key
        # Files are re-read often, so remember what was already reported and
        # only log a problem again when it changes.
        self._reported: Dict[Path, str] = {}

    def load(self, path: Path, device_id: str = "") -> EntryFileContent:
        """
        Read a file, skipping invalid entries.

        A missing or empty file gives an empty list for device_id.

        Raises:
            EntryFileError: If the file has content that cannot be read
        """
        try:
            content = path.read_bytes()
        except FileNotFoundError:
            content = b""
        except OSError as e:
            raise self._unreadable(path, e) from e

        if not content.strip():
            return EntryFileContent(self._new_document({"device_id": device_id}))

        try:
            loaded = self._parse(content)
        except (ValueError, RecursionError) as e:
            raise self._unreadable(path, e) from e

        if loaded.invalid:
            details = " | ".join(self._describe(e) for e in loaded.invalid)
            self._report(
                path,
                f"[EntryFileStore] Skipped {len(loaded.invalid)} invalid "
                f"{self.kind}(s) in {path.name} (kept in the file, fix and save "
                f"it to use them): {details}",
            )
        else:
            self._reported.pop(path, None)
        return loaded

    def save(self, path: Path, document: Any) -> None:
        """
        Write a document, carrying over the file's invalid entries.

        The file is read again first, so entries the caller never saw survive.
        If it has invalid entries it is also copied to a .bak file, once per
        distinct set of invalid entries.

        An invalid entry is replaced if document has a valid one with its ID,
        for example after importing a corrected copy.

        Raises:
            EntryFileError: If the current file cannot be read
            ValidationError: If an entry was changed to something that could
                not be loaded again
            OSError: If writing fails (the current file is left as it was)
        """
        current = self.load(path)

        entries = [e.model_dump(mode="json") for e in self._entries(document)]
        for entry in entries:
            self.entry_model.model_validate(entry)
        replaced = {e[self.id_key] for e in entries} - current.valid_ids
        for entry in current.invalid:  # Ascending, so original positions hold
            if entry.entry_id not in replaced:
                entries.insert(entry.index, entry.raw)
        data: Any = entries
        if self.list_model:
            data = document.model_dump(mode="json", exclude={self.entries_key})
            data[self.entries_key] = entries
        content = json.dumps(data, indent=2).encode("utf-8")

        if current.invalid:
            self._backup(path, current)
        write_bytes_atomic(path, content)

    def _new_document(self, data: Dict[str, Any]) -> Any:
        """An empty document with the file-level fields of data"""
        if not self.list_model:
            return []
        return self.list_model(**{**data, self.entries_key: []})

    def _entries(self, document: Any) -> List[BaseModel]:
        return getattr(document, self.entries_key) if self.list_model else document

    def _parse(self, content: bytes) -> EntryFileContent:
        """Parse file content. Raises ValueError if it is not a list of entries."""
        data = json.loads(content.decode("utf-8"))
        raw_entries = data
        if self.list_model:
            if not isinstance(data, dict):
                raise ValueError(
                    f"expected a JSON object with device_id and {self.entries_key}"
                )
            raw_entries = data.get(self.entries_key, [])
        if not isinstance(raw_entries, list):
            raise ValueError(f"{self.entries_key or 'the content'} must be a list")
        try:
            document = self._new_document(data)
        except ValidationError as e:
            raise ValueError(_describe_validation_error(e)) from e

        loaded = EntryFileContent(document, original=content)
        entries = self._entries(document)
        for index, raw in enumerate(raw_entries):
            entry_id = _dig(raw, self.id_key)
            if isinstance(entry_id, str):
                loaded.ids.add(entry_id)
            else:
                entry_id = None
            try:
                entries.append(self.entry_model.model_validate(raw))
                loaded.valid_ids.add(entry_id)
            except ValidationError as e:
                problem = _describe_validation_error(e)
                loaded.invalid.append(InvalidEntry(index, raw, problem, entry_id))
        return loaded

    def _describe(self, entry: InvalidEntry) -> str:
        label = f"{self.kind.capitalize()} {_dig(entry.raw, self.id_key)!r}"
        name = _dig(entry.raw, *self.name_path)
        if name:
            label += f" ({name})"
        return f"{label}, entry {entry.index + 1}: {entry.problem}"

    def _backup(self, path: Path, current: EntryFileContent) -> None:
        raw_entries = json.dumps([e.raw for e in current.invalid]).encode("utf-8")
        digest = hashlib.sha256(raw_entries).hexdigest()[:8]
        backup_path = path.with_name(f"{path.name}.{digest}.bak")
        if not backup_path.exists():
            write_bytes_atomic(backup_path, current.original)
            logger.warning(
                f"[EntryFileStore] Copied {path.name} to {backup_path.name} before "
                f"saving, because it has invalid {self.kind}s"
            )

    def _unreadable(self, path: Path, error: Exception) -> EntryFileError:
        message = (
            f"Cannot read {self.kind} file {path.name}, so it will not be changed. "
            f"Fix or remove the file. Reason: {error}"
        )
        self._report(path, f"[EntryFileStore] {message}")
        return EntryFileError(message)

    def _report(self, path: Path, message: str) -> None:
        if self._reported.get(path) != message:
            self._reported[path] = message
            logger.error(message)

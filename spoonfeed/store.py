"""SQLite persistence and task rules for Spoonfeed.

The UI deliberately talks only to :class:`TaskStore`.  That keeps the rules for
visibility, repeating tasks, subtasks, predecessors, due dates and undo
testable without Qt, and gives later work one place to extend the data model.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from itertools import chain
from pathlib import Path
import sqlite3
from typing import Collection, Optional, Sequence, Union


SnapshotTable = tuple[tuple[object, ...], ...]
# One entry per table in ``_SNAPSHOT_TABLES``, in that order.
Snapshot = tuple[SnapshotTable, ...]

# Every table undo/redo saves and restores, with the column order that makes
# two snapshots of the same data compare equal.
_SNAPSHOT_TABLES = (
    ("tags", "id"),
    ("tasks", "id"),
    ("completed_occurrences", "task_id, occurrence_at"),
    ("deleted_occurrences", "task_id, occurrence_at"),
    ("deferred_occurrences", "task_id, occurrence_at"),
    ("occurrence_tags", "task_id, occurrence_at"),
    ("tag_changes", "id"),
    ("daily_task_stars", "task_id, occurrence_at"),
    ("settings", "name"),
)

# The ``settings`` row holding the hotkey of "untagged", which has no row in
# ``tags`` to keep it in.
_UNTAGGED_HOTKEY_SETTING = "untagged_hotkey"

# The ``cause`` of a tag change: the user gave the task another tag, or the
# tag it had was deleted from under it.
TAG_ASSIGNED = "assigned"
TAG_DELETED = "tag_deleted"


class Keep:
    """The type of :data:`KEEP`."""


# Passed for a value that an update should leave as it is, where ``None``
# already means something else (for a tag: untagged).
KEEP = Keep()

# What the interface calls the absence of a tag. No tag may take this name.
UNTAGGED_NAME = "Untagged"


def utc_now() -> datetime:
    """Return an aware UTC timestamp, suitable for unambiguous persistence."""
    return datetime.now(timezone.utc)


def to_storage(value: datetime) -> str:
    """Serialize a datetime as a UTC ISO-8601 value understood by SQLite text order."""
    if value.tzinfo is None:
        raise ValueError("Datetimes stored by Spoonfeed must include a timezone")
    return value.astimezone(timezone.utc).isoformat()


def from_storage(value: Optional[str]) -> Optional[datetime]:
    """Turn a stored ISO timestamp back into an aware datetime."""
    return datetime.fromisoformat(value) if value is not None else None


@dataclass(frozen=True)
class Tag:
    """A user-made label. A task without one is "untagged", which is ``None``."""

    id: int
    name: str
    # The key that switches the list to this tag alone: one of A-Z or 0-9,
    # stored in upper case, or ``None`` when no key is assigned.
    hotkey: Optional[str] = None


@dataclass(frozen=True)
class TagChange:
    """One entry in a task's tag history: its tag went from one tag to another.

    Tags are recorded by name as well as by id, because a tag can be deleted
    later and its history should still say what it was called. A name of
    ``None`` is "untagged". An id is ``None`` for untagged and for a tag that
    no longer exists.
    """

    task_id: int
    # Set when the change was to one occurrence of a repeating series. On a
    # series, ``None`` means its default tag changed.
    occurrence_at: Optional[datetime]
    changed_at: datetime
    from_tag_id: Optional[int]
    from_tag_name: Optional[str]
    to_tag_id: Optional[int]
    to_tag_name: Optional[str]
    # ``TAG_ASSIGNED`` or ``TAG_DELETED``.
    cause: str


@dataclass(frozen=True)
class Task:
    """A persisted task; completed and deleted tasks are kept for the history views."""

    id: int
    title: str
    notes: str
    created_at: datetime
    defer_at: datetime
    completed_at: Optional[datetime]
    deleted_at: Optional[datetime]
    repeat_interval_seconds: Optional[int] = None
    repeat_start_at: Optional[datetime] = None
    # A repeating series becomes a virtual task per visible occurrence.  This
    # is None for an ordinary task and identifies the instance being acted on.
    occurrence_at: Optional[datetime] = None
    # Repeating occurrences form an implicit chain. This is populated only for
    # virtual occurrence rows and points to the preceding scheduled instance.
    occurrence_predecessor_at: Optional[datetime] = None
    # Daily stars are presentation state rather than a permanent task property.
    starred: bool = False
    # Low-energy status is durable task metadata and applies to every instance
    # of a repeating series.
    low_energy: bool = False
    # Which button closed the task is kept for the record. An "Already done"
    # check-off is a completion like any other, and "Won't do" closes a task
    # the way deletion does (``deleted_at`` holds when it happened). These
    # flags are what tells each pair apart afterwards.
    already_done: bool = False
    wont_do: bool = False
    # Every task has exactly one tag; ``None`` is the built-in "untagged".
    # On a repeating series this is the default its occurrences start with,
    # and on an occurrence it is that occurrence's own tag.
    tag_id: Optional[int] = None
    # Where the user dragged the task to among the tasks with the same
    # parent. ``None`` until it or one of those tasks has been moved; such
    # tasks keep their creation order, after any that have a position.
    position: Optional[int] = None
    parent_id: Optional[int] = None
    depth: int = 0
    hidden_child_count: int = 0
    predecessor_id: Optional[int] = None
    due_at: Optional[datetime] = None

    @property
    def is_active(self) -> bool:
        """Whether this task has not been completed or deleted."""
        return self.completed_at is None and self.deleted_at is None

    @property
    def is_repeating(self) -> bool:
        """Whether this task is a series that produces virtual occurrences."""
        return self.repeat_interval_seconds is not None


@dataclass(frozen=True)
class _OccurrenceRecords:
    """What is stored about the individual occurrences of one repeating series.

    A series is one ``tasks`` row; an occurrence gets a row of its own only
    once it is completed, deleted, or given its own display time. Every key is
    the occurrence's scheduled time exactly as :func:`to_storage` writes it.
    """

    completed: frozenset[str] = frozenset()
    # Occurrence key -> when that occurrence was deleted.
    deleted: dict[str, datetime] = field(default_factory=dict)
    # Occurrence key -> the display time that replaces its scheduled time.
    deferred: dict[str, datetime] = field(default_factory=dict)
    # Occurrence key -> the tag given to that occurrence in place of the
    # series' default (``None`` when it was explicitly made untagged).
    tags: dict[str, Optional[int]] = field(default_factory=dict)


def occurrence_index(start: datetime, interval: timedelta, occurrence_key: str) -> Optional[int]:
    """Return which occurrence of a schedule a stored key belongs to.

    Occurrence ``n`` of a series is scheduled at ``start + n * interval``. A
    key that does not sit exactly on that schedule yields ``None``; such rows
    are left behind when a series' start or interval is edited, and they say
    nothing about the occurrences of the new schedule.
    """
    try:
        offset = datetime.fromisoformat(occurrence_key) - start
    except (TypeError, ValueError):
        return None
    index, remainder = divmod(offset, interval)
    if remainder or index < 0:
        return None
    # Only the exact text the store writes for this occurrence counts, so a
    # row is recognized here precisely when a lookup by key would find it.
    if to_storage(start + interval * index) != occurrence_key:
        return None
    return index


class _ScheduleIndexes(dict[str, Optional[int]]):
    """Remembered :func:`occurrence_index` answers for one series schedule.

    The answer for a key depends only on the schedule, never on the database,
    so remembering it cannot go stale. It spares each list refresh from
    parsing again every row a long-lived series has accumulated.
    """

    def __init__(self, start: datetime, interval: timedelta) -> None:
        super().__init__()
        self.start = start
        self.interval = interval

    def __missing__(self, occurrence_key: str) -> Optional[int]:
        index = self[occurrence_key] = occurrence_index(self.start, self.interval, occurrence_key)
        return index


class TaskStore:
    """Own a SQLite connection and apply the core task lifecycle rules."""

    def __init__(self, database_path: str | Path = "spoonfeed.db") -> None:
        # The native app uses one UI thread. Disabling SQLite's creator-thread
        # assertion keeps the store usable by its offscreen GUI integration
        # tests; callers must still serialize database access.
        self.connection = sqlite3.connect(str(database_path), check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self._undo_stack: list[tuple[object, object]] = []
        self._redo_stack: list[tuple[object, object]] = []
        # Series id -> remembered occurrence indexes for its current schedule.
        self._schedule_indexes: dict[int, _ScheduleIndexes] = {}
        self.connection.execute("PRAGMA foreign_keys = ON")
        self._create_schema()

    def close(self) -> None:
        """Release the database handle when the local application stops."""
        self.connection.close()

    def _create_schema(self) -> None:
        """Create or migrate the schema for the currently implemented features."""
        # Tags come first because tasks refer to them. "Untagged" is not a
        # row here: it is the absence of a tag, so it can never be deleted.
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS tags (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL UNIQUE COLLATE NOCASE CHECK(length(trim(name)) > 0),
                created_at TEXT NOT NULL,
                hotkey TEXT
            )
            """
        )
        tag_columns = {row["name"] for row in self.connection.execute("PRAGMA table_info(tags)")}
        if "hotkey" not in tag_columns:
            self.connection.execute("ALTER TABLE tags ADD COLUMN hotkey TEXT")
        # ``position`` (here and on ``tasks``) is the order the user dragged
        # things into. It stays NULL until the first drag, so a database in
        # which nothing was ever moved keeps its original order.
        if "position" not in tag_columns:
            self.connection.execute("ALTER TABLE tags ADD COLUMN position INTEGER")
        # Small per-database values that belong to no single task or tag.
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                name TEXT PRIMARY KEY,
                value TEXT
            )
            """
        )
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL CHECK(length(trim(title)) > 0),
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                defer_at TEXT NOT NULL,
                completed_at TEXT,
                deleted_at TEXT,
                low_energy INTEGER NOT NULL DEFAULT 0 CHECK(low_energy IN (0, 1)),
                already_done INTEGER NOT NULL DEFAULT 0 CHECK(already_done IN (0, 1)),
                wont_do INTEGER NOT NULL DEFAULT 0 CHECK(wont_do IN (0, 1)),
                tag_id INTEGER REFERENCES tags(id),
                repeat_interval_seconds INTEGER,
                repeat_start_at TEXT,
                parent_id INTEGER REFERENCES tasks(id),
                predecessor_id INTEGER REFERENCES tasks(id),
                due_at TEXT
            )
            """
        )
        # Existing local databases predate repeating tasks. SQLite can add the
        # nullable columns in place, preserving every task the user already has.
        columns = {row["name"] for row in self.connection.execute("PRAGMA table_info(tasks)")}
        if "position" not in columns:
            self.connection.execute("ALTER TABLE tasks ADD COLUMN position INTEGER")
        if "repeat_interval_seconds" not in columns:
            self.connection.execute("ALTER TABLE tasks ADD COLUMN repeat_interval_seconds INTEGER")
        if "repeat_start_at" not in columns:
            self.connection.execute("ALTER TABLE tasks ADD COLUMN repeat_start_at TEXT")
        if "parent_id" not in columns:
            self.connection.execute("ALTER TABLE tasks ADD COLUMN parent_id INTEGER REFERENCES tasks(id)")
        if "predecessor_id" not in columns:
            self.connection.execute("ALTER TABLE tasks ADD COLUMN predecessor_id INTEGER REFERENCES tasks(id)")
        if "due_at" not in columns:
            self.connection.execute("ALTER TABLE tasks ADD COLUMN due_at TEXT")
        if "low_energy" not in columns:
            # Additive migration keeps existing tasks in the neutral-energy
            # category rather than unexpectedly tinting or filtering them.
            self.connection.execute("ALTER TABLE tasks ADD COLUMN low_energy INTEGER NOT NULL DEFAULT 0")
        # Tasks closed before these columns existed were closed with Complete
        # or Delete, which is what the default of 0 records.
        if "already_done" not in columns:
            self.connection.execute("ALTER TABLE tasks ADD COLUMN already_done INTEGER NOT NULL DEFAULT 0")
        if "wont_do" not in columns:
            self.connection.execute("ALTER TABLE tasks ADD COLUMN wont_do INTEGER NOT NULL DEFAULT 0")
        if "tag_id" not in columns:
            # Existing tasks start out untagged.
            self.connection.execute("ALTER TABLE tasks ADD COLUMN tag_id INTEGER REFERENCES tags(id)")
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS completed_occurrences (
                task_id INTEGER NOT NULL REFERENCES tasks(id),
                occurrence_at TEXT NOT NULL,
                completed_at TEXT NOT NULL,
                already_done INTEGER NOT NULL DEFAULT 0 CHECK(already_done IN (0, 1)),
                PRIMARY KEY(task_id, occurrence_at)
            )
            """
        )
        occurrence_columns = {row["name"] for row in self.connection.execute("PRAGMA table_info(completed_occurrences)")}
        if "already_done" not in occurrence_columns:
            self.connection.execute(
                "ALTER TABLE completed_occurrences ADD COLUMN already_done INTEGER NOT NULL DEFAULT 0"
            )
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS deleted_occurrences (
                task_id INTEGER NOT NULL REFERENCES tasks(id),
                occurrence_at TEXT NOT NULL,
                deleted_at TEXT NOT NULL,
                wont_do INTEGER NOT NULL DEFAULT 0 CHECK(wont_do IN (0, 1)),
                PRIMARY KEY(task_id, occurrence_at)
            )
            """
        )
        occurrence_columns = {row["name"] for row in self.connection.execute("PRAGMA table_info(deleted_occurrences)")}
        if "wont_do" not in occurrence_columns:
            self.connection.execute("ALTER TABLE deleted_occurrences ADD COLUMN wont_do INTEGER NOT NULL DEFAULT 0")
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS deferred_occurrences (
                task_id INTEGER NOT NULL REFERENCES tasks(id),
                occurrence_at TEXT NOT NULL,
                defer_at TEXT NOT NULL,
                PRIMARY KEY(task_id, occurrence_at)
            )
            """
        )
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS occurrence_tags (
                task_id INTEGER NOT NULL REFERENCES tasks(id),
                occurrence_at TEXT NOT NULL,
                tag_id INTEGER REFERENCES tags(id),
                PRIMARY KEY(task_id, occurrence_at)
            )
            """
        )
        # One row per change of a task's tag, never updated afterwards except
        # to clear the id of a tag that is deleted. ``occurrence_at`` is ''
        # for a task or a series' default and an occurrence key otherwise,
        # as in ``daily_task_stars``. A NULL name means untagged.
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS tag_changes (
                id INTEGER PRIMARY KEY,
                task_id INTEGER NOT NULL REFERENCES tasks(id),
                occurrence_at TEXT NOT NULL DEFAULT '',
                changed_at TEXT NOT NULL,
                from_tag_id INTEGER REFERENCES tags(id),
                from_tag_name TEXT,
                to_tag_id INTEGER REFERENCES tags(id),
                to_tag_name TEXT,
                cause TEXT NOT NULL CHECK(cause IN ('assigned', 'tag_deleted'))
            )
            """
        )
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS daily_task_stars (
                task_id INTEGER NOT NULL REFERENCES tasks(id),
                occurrence_at TEXT NOT NULL DEFAULT '',
                starred_on TEXT NOT NULL,
                PRIMARY KEY(task_id, occurrence_at)
            )
            """
        )
        self.connection.execute(
            "CREATE INDEX IF NOT EXISTS tasks_visible_index "
            "ON tasks(completed_at, deleted_at, defer_at, created_at)"
        )
        self.connection.execute(
            "CREATE INDEX IF NOT EXISTS completed_occurrences_task_index "
            "ON completed_occurrences(task_id, occurrence_at)"
        )
        self.connection.execute(
            "CREATE INDEX IF NOT EXISTS completed_occurrences_completed_index "
            "ON completed_occurrences(completed_at)"
        )
        self.connection.execute(
            "CREATE INDEX IF NOT EXISTS deleted_occurrences_deleted_index "
            "ON deleted_occurrences(deleted_at)"
        )
        self.connection.execute(
            "CREATE INDEX IF NOT EXISTS deferred_occurrences_defer_index "
            "ON deferred_occurrences(defer_at)"
        )
        self.connection.execute(
            "CREATE INDEX IF NOT EXISTS daily_task_stars_date_index "
            "ON daily_task_stars(starred_on)"
        )
        self.connection.execute("CREATE INDEX IF NOT EXISTS tasks_parent_index ON tasks(parent_id, created_at)")
        self.connection.execute("CREATE INDEX IF NOT EXISTS tasks_predecessor_index ON tasks(predecessor_id)")
        self.connection.execute("CREATE INDEX IF NOT EXISTS tasks_tag_index ON tasks(tag_id)")
        self.connection.execute("CREATE INDEX IF NOT EXISTS occurrence_tags_tag_index ON occurrence_tags(tag_id)")
        self.connection.execute(
            "CREATE INDEX IF NOT EXISTS tag_changes_task_index ON tag_changes(task_id, occurrence_at, changed_at)"
        )
        self.connection.commit()

    def create_task(
        self,
        title: str,
        notes: str = "",
        defer_at: Optional[datetime] = None,
        *,
        created_at: Optional[datetime] = None,
        repeat_interval_seconds: Optional[int] = None,
        repeat_start_at: Optional[datetime] = None,
        low_energy: bool = False,
        parent_id: Optional[int] = None,
        predecessor_id: Optional[int] = None,
        due_at: Optional[datetime] = None,
        tag_id: Optional[int] = None,
    ) -> Task:
        """Persist a normal task or a repeating series.

        A series stores one task row and materializes occurrences only when
        querying. This avoids inserting an unbounded number of future rows.
        """
        before = self._snapshot()
        cleaned_title = title.strip()
        if not cleaned_title:
            raise ValueError("A task needs a name")
        created = created_at or utc_now()
        self._validate_repeat(repeat_interval_seconds, repeat_start_at)
        self._validate_parent(parent_id, repeat_interval_seconds is not None)
        self._validate_predecessor(predecessor_id, parent_id)
        self._validate_tag(tag_id)
        visible_after = repeat_start_at if repeat_interval_seconds is not None else (defer_at or created)
        self._validate_deferral(visible_after, due_at)
        cursor = self.connection.execute(
            """
            INSERT INTO tasks(title, notes, created_at, defer_at, low_energy, repeat_interval_seconds, repeat_start_at, parent_id, predecessor_id, due_at, tag_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cleaned_title,
                notes,
                to_storage(created),
                to_storage(visible_after),
                int(low_energy),
                repeat_interval_seconds,
                to_storage(repeat_start_at) if repeat_start_at is not None else None,
                parent_id,
                predecessor_id,
                to_storage(due_at) if due_at is not None else None,
                tag_id,
            ),
        )
        self.connection.commit()
        self._record_action(before)
        return self.get_task(cursor.lastrowid)

    def get_task(self, task_id: int) -> Task:
        """Return one task or raise KeyError when the id no longer exists."""
        row = self.connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(f"No task with id {task_id}")
        return self._task_from_row(row)

    def list_visible(
        self,
        now: Optional[datetime] = None,
        *,
        show_successors: bool = False,
        recent_closed_since: Optional[datetime] = None,
        low_energy: Optional[bool] = None,
        tag_ids: Optional[Collection[Optional[int]]] = None,
    ) -> list[Task]:
        """List tasks for an as-of view, optionally restricted by energy level and tag.

        ``tag_ids`` is the set of tags to show, with ``None`` in it standing
        for untagged tasks; leaving the argument out shows every tag. A task
        whose tag is not in the set is hidden, and so are its subtasks at
        every level, whatever their own tags. The exception is a task that is
        still open and whose due date has arrived: nothing may hide a task
        that is due, so it is shown, and its subtasks are again judged by
        their own tags. See ``_apply_tag_filter``.
        """
        point_in_time = now or utc_now()
        stamp = to_storage(point_in_time)
        active_at_point = "(completed_at IS NULL OR completed_at > ?) AND (deleted_at IS NULL OR deleted_at > ?)"
        predecessor_ready = "1 = 1" if show_successors else """(predecessor_id IS NULL OR EXISTS (
            SELECT 1 FROM tasks predecessor WHERE predecessor.id = tasks.predecessor_id
            AND ((predecessor.completed_at IS NOT NULL AND predecessor.completed_at <= ?)
              OR (predecessor.deleted_at IS NOT NULL AND predecessor.deleted_at <= ?))))"""
        rows = self.connection.execute(
            f"""
            SELECT * FROM tasks
            WHERE {active_at_point}
              AND created_at <= ?
              AND defer_at <= ?
              AND repeat_interval_seconds IS NULL
              AND {predecessor_ready}
            ORDER BY created_at ASC, id ASC
            """,
            (stamp, stamp, stamp, stamp, *(() if show_successors else (stamp, stamp))),
        ).fetchall()
        visible_normal = [self._task_from_row(row) for row in rows]
        series_rows = self.connection.execute(
            f"""
            SELECT * FROM tasks
            WHERE {active_at_point}
              AND created_at <= ?
              AND repeat_interval_seconds IS NOT NULL
              AND repeat_start_at <= ?
              AND {predecessor_ready}
            ORDER BY created_at ASC, id ASC
            """,
            (stamp, stamp, stamp, stamp, *(() if show_successors else (stamp, stamp))),
        ).fetchall()
        visible_repeats: list[Task] = []
        for row in series_rows:
            visible_repeats.extend(
                self._visible_occurrences(self._task_from_row(row), point_in_time, show_successors=show_successors)
            )
        visible = self._order_visible_tasks(visible_normal, visible_repeats)
        if recent_closed_since is not None:
            closed_rows = self.connection.execute(
                """
                SELECT * FROM tasks
                WHERE (completed_at >= ? AND completed_at <= ?)
                   OR (deleted_at >= ? AND deleted_at <= ?)
                ORDER BY COALESCE(completed_at, deleted_at) DESC, id DESC
                """,
                (to_storage(recent_closed_since), stamp, to_storage(recent_closed_since), stamp),
            ).fetchall()
            visible.extend(self._task_from_row(row) for row in closed_rows)
            deleted_occurrence_rows = self.connection.execute(
                """
                SELECT tasks.*, deleted_occurrences.occurrence_at AS occurrence_at,
                       deleted_occurrences.deleted_at AS occurrence_deleted_at,
                       deleted_occurrences.wont_do AS occurrence_wont_do,
                       occurrence_tags.task_id IS NOT NULL AS occurrence_is_tagged,
                       occurrence_tags.tag_id AS occurrence_tag_id
                FROM deleted_occurrences
                JOIN tasks ON tasks.id = deleted_occurrences.task_id
                LEFT JOIN occurrence_tags
                  ON occurrence_tags.task_id = deleted_occurrences.task_id
                 AND occurrence_tags.occurrence_at = deleted_occurrences.occurrence_at
                WHERE deleted_occurrences.deleted_at >= ?
                  AND deleted_occurrences.deleted_at <= ?
                  AND tasks.deleted_at IS NULL
                ORDER BY deleted_occurrences.deleted_at DESC, tasks.id DESC
                """,
                (to_storage(recent_closed_since), stamp),
            ).fetchall()
            for row in deleted_occurrence_rows:
                series = self._task_from_row(row)
                occurrence_at = from_storage(row["occurrence_at"])
                deleted_at = from_storage(row["occurrence_deleted_at"])
                if occurrence_at is not None and deleted_at is not None:
                    visible.append(
                        replace(
                            series,
                            defer_at=occurrence_at,
                            occurrence_at=occurrence_at,
                            deleted_at=deleted_at,
                            wont_do=bool(row["occurrence_wont_do"]),
                            tag_id=row["occurrence_tag_id"] if row["occurrence_is_tagged"] else series.tag_id,
                        )
                    )
        # The tag filter goes first: it works out nesting depths from the
        # parents it finds in the list, before the energy filter thins it.
        if tag_ids is not None:
            visible = self._apply_tag_filter(visible, set(tag_ids), point_in_time)
        if low_energy is not None:
            visible = [task for task in visible if task.low_energy is low_energy]
        return self._with_daily_stars(visible)

    def _apply_tag_filter(
        self, visible: list[Task], shown_tags: set[Optional[int]], point_in_time: datetime
    ) -> list[Task]:
        """Drop the tasks the tag filter hides from an ordered task list.

        A task is hidden by the filter when its own tag is not shown, or when
        its parent is hidden by the filter. A task that is due is never
        hidden. A due task left without its parent is moved out to the left
        margin, with its own subtasks under it, so that it is not drawn as a
        subtask of whichever unrelated task happens to be listed above it.
        """

        def is_due(completed_at: object, deleted_at: object, due_at: Optional[datetime]) -> bool:
            # Only an open task can be late.
            return completed_at is None and deleted_at is None and due_at is not None and due_at <= point_in_time

        # Parents are looked up in the table rather than in ``visible``: the
        # parent of a recently closed task is not always in the list.
        records = {
            row["id"]: row
            for row in self.connection.execute(
                "SELECT id, parent_id, tag_id, due_at, completed_at, deleted_at FROM tasks"
            )
        }
        hidden_by_id: dict[int, bool] = {}

        def is_hidden(task_id: int) -> bool:
            """Whether the filter hides this task (not one occurrence of it)."""
            if task_id not in hidden_by_id:
                record = records[task_id]
                if is_due(record["completed_at"], record["deleted_at"], from_storage(record["due_at"])):
                    hidden_by_id[task_id] = False
                elif record["tag_id"] not in shown_tags:
                    hidden_by_id[task_id] = True
                else:
                    parent_id = record["parent_id"]
                    hidden_by_id[task_id] = parent_id is not None and is_hidden(parent_id)
            return hidden_by_id[task_id]

        kept: list[Task] = []
        # How far each kept task moved left, which its subtasks then follow.
        # Parents come before their subtasks in the list.
        moved_left: dict[int, int] = {}
        for task in visible:
            parent_hidden = task.parent_id is not None and is_hidden(task.parent_id)
            if is_due(task.completed_at, task.deleted_at, task.due_at):
                shift = task.depth if parent_hidden else moved_left.get(task.parent_id, 0)  # type: ignore[arg-type]
            elif task.tag_id not in shown_tags or parent_hidden:
                # ``task.tag_id`` rather than the table: an occurrence of a
                # repeating series carries its own tag.
                continue
            else:
                shift = moved_left.get(task.parent_id, 0)  # type: ignore[arg-type]
            if task.occurrence_at is None:
                moved_left[task.id] = shift
            kept.append(replace(task, depth=task.depth - shift) if shift else task)
        return kept

    def toggle_star(
        self, task_id: int, *, occurrence_at: Optional[datetime] = None, on_date: Optional[date] = None
    ) -> bool:
        """Toggle one task's star for a local calendar day and return its state.

        Repeating instances use their scheduled occurrence timestamp as part of
        the key, so starring one occurrence never stars the entire series.
        """
        task = self.get_task(task_id)
        if not task.is_active:
            raise ValueError("Only active tasks can be starred")
        occurrence_key = to_storage(occurrence_at) if occurrence_at is not None else ""
        day = (on_date or datetime.now().astimezone().date()).isoformat()
        row = self.connection.execute(
            "SELECT starred_on FROM daily_task_stars WHERE task_id = ? AND occurrence_at = ?",
            (task_id, occurrence_key),
        ).fetchone()
        if row is not None and row["starred_on"] == day:
            self.connection.execute(
                "DELETE FROM daily_task_stars WHERE task_id = ? AND occurrence_at = ?",
                (task_id, occurrence_key),
            )
            self.connection.commit()
            return False
        self.connection.execute(
            """
            INSERT INTO daily_task_stars(task_id, occurrence_at, starred_on)
            VALUES (?, ?, ?)
            ON CONFLICT(task_id, occurrence_at) DO UPDATE SET starred_on = excluded.starred_on
            """,
            (task_id, occurrence_key, day),
        )
        self.connection.commit()
        return True

    def is_starred(
        self, task_id: int, *, occurrence_at: Optional[datetime] = None, on_date: Optional[date] = None
    ) -> bool:
        """Whether a task or virtual occurrence is starred on a local day."""
        occurrence_key = to_storage(occurrence_at) if occurrence_at is not None else ""
        day = (on_date or datetime.now().astimezone().date()).isoformat()
        row = self.connection.execute(
            "SELECT 1 FROM daily_task_stars WHERE task_id = ? AND occurrence_at = ? AND starred_on = ?",
            (task_id, occurrence_key, day),
        ).fetchone()
        return row is not None

    def list_completed_since(self, since: datetime) -> list[Task]:
        """Return checked-off, non-deleted tasks since ``since`` newest first.

        Repeating tasks persist each completion in ``completed_occurrences``;
        represent those records as completed virtual occurrences alongside
        ordinary completed tasks so history consumers need only one API.
        """
        stamp = to_storage(since)
        normal_rows = self.connection.execute(
            """
            SELECT * FROM tasks
            WHERE completed_at >= ? AND deleted_at IS NULL
            ORDER BY completed_at DESC, id DESC
            """,
            (stamp,),
        ).fetchall()
        completed = [self._task_from_row(row) for row in normal_rows]

        occurrence_rows = self.connection.execute(
            """
            SELECT tasks.*, completed_occurrences.occurrence_at AS occurrence_at,
                   completed_occurrences.completed_at AS occurrence_completed_at,
                   completed_occurrences.already_done AS occurrence_already_done,
                   occurrence_tags.task_id IS NOT NULL AS occurrence_is_tagged,
                   occurrence_tags.tag_id AS occurrence_tag_id
            FROM completed_occurrences
            JOIN tasks ON tasks.id = completed_occurrences.task_id
            LEFT JOIN occurrence_tags
              ON occurrence_tags.task_id = completed_occurrences.task_id
             AND occurrence_tags.occurrence_at = completed_occurrences.occurrence_at
            WHERE completed_occurrences.completed_at >= ? AND tasks.deleted_at IS NULL
            ORDER BY completed_occurrences.completed_at DESC, tasks.id DESC
            """,
            (stamp,),
        ).fetchall()
        for row in occurrence_rows:
            series = self._task_from_row(row)
            occurrence_at = from_storage(row["occurrence_at"])
            completed_at = from_storage(row["occurrence_completed_at"])
            if occurrence_at is not None and completed_at is not None:
                completed.append(
                    replace(
                        series,
                        defer_at=occurrence_at,
                        occurrence_at=occurrence_at,
                        completed_at=completed_at,
                        already_done=bool(row["occurrence_already_done"]),
                        tag_id=row["occurrence_tag_id"] if row["occurrence_is_tagged"] else series.tag_id,
                    )
                )
        return sorted(completed, key=lambda task: (task.completed_at or task.created_at, task.id), reverse=True)

    def next_deferred_at(self, now: Optional[datetime] = None) -> Optional[datetime]:
        """Return the next active task or recurring occurrence visibility time.

        The native UI uses this to schedule one precise refresh rather than
        polling on an arbitrary interval that can make a newly visible task
        appear late.
        """
        point_in_time = now or utc_now()
        row = self.connection.execute(
            """
            SELECT MIN(defer_at) AS next_defer_at FROM tasks
            WHERE completed_at IS NULL
              AND deleted_at IS NULL
              AND repeat_interval_seconds IS NULL
              AND defer_at > ?
            """,
            (to_storage(point_in_time),),
        ).fetchone()
        next_times = [from_storage(row["next_defer_at"])]
        series_rows = self.connection.execute(
            """
            SELECT * FROM tasks
            WHERE completed_at IS NULL
              AND deleted_at IS NULL
              AND repeat_interval_seconds IS NOT NULL
            """
        ).fetchall()
        for row in series_rows:
            task = self._task_from_row(row)
            next_times.append(self._next_occurrence_after(task, point_in_time))
        candidates = [candidate for candidate in next_times if candidate is not None]
        return min(candidates) if candidates else None

    def update_task(
        self,
        task_id: int,
        title: str,
        notes: str,
        defer_at: datetime,
        *,
        repeat_interval_seconds: Optional[int] = None,
        repeat_start_at: Optional[datetime] = None,
        low_energy: Optional[bool] = None,
        parent_id: Optional[int] = None,
        predecessor_id: Optional[int] = None,
        due_at: Optional[datetime] = None,
        tag_id: Union[Optional[int], Keep] = KEEP,
    ) -> Task:
        """Update an active task or every virtual task in a recurring series.

        ``tag_id`` replaces the task's tag, or a series' default tag, unless
        it is left as :data:`KEEP`. Occurrences that were tagged individually
        keep their own tag either way.
        """
        before = self._snapshot()
        current = self.get_task(task_id)
        cleaned_title = title.strip()
        if not cleaned_title:
            raise ValueError("A task needs a name")
        self._validate_repeat(repeat_interval_seconds, repeat_start_at)
        self._validate_parent(parent_id, repeat_interval_seconds is not None, task_id=task_id)
        self._validate_predecessor(predecessor_id, parent_id, task_id=task_id)
        if repeat_interval_seconds is not None and self._descendant_ids(task_id):
            raise ValueError("A repeating task cannot be a parent task")
        new_tag_id = current.tag_id if isinstance(tag_id, Keep) else tag_id
        self._validate_tag(new_tag_id)
        visible_after = repeat_start_at if repeat_interval_seconds is not None else defer_at
        self._validate_deferral(visible_after, due_at, task_id=task_id)
        result = self.connection.execute(
            """
            UPDATE tasks
            SET title = ?, notes = ?, defer_at = ?, low_energy = ?,
                repeat_interval_seconds = ?, repeat_start_at = ?
                , parent_id = ?, predecessor_id = ?, due_at = ?, tag_id = ?, position = ?
            WHERE id = ? AND completed_at IS NULL AND deleted_at IS NULL
            """,
            (
                cleaned_title,
                notes,
                to_storage(visible_after),
                int(current.low_energy if low_energy is None else low_energy),
                repeat_interval_seconds,
                to_storage(repeat_start_at) if repeat_start_at is not None else None,
                parent_id,
                predecessor_id,
                to_storage(due_at) if due_at is not None else None,
                new_tag_id,
                # A position is a place among one parent's subtasks. Under
                # another parent it means nothing, so the task joins the
                # never-placed tasks there, which follow the placed ones in
                # creation order.
                current.position if parent_id == current.parent_id else None,
                task_id,
            ),
        )
        if result.rowcount == 1 and new_tag_id != current.tag_id:
            self._record_tag_change(task_id, None, current.tag_id, new_tag_id, utc_now())
        self.connection.commit()
        if result.rowcount != 1:
            raise ValueError("Only active tasks can be edited")
        self._record_action(before)
        return self.get_task(task_id)

    def list_tags(self) -> list[Tag]:
        """Return every tag the user has made, in the user's order.

        That is the order they were dragged into (``reorder_tags``). Tags
        never moved, and tags made since the last move, follow in
        alphabetical order.
        """
        rows = self.connection.execute(
            "SELECT id, name, hotkey FROM tags ORDER BY position IS NULL, position, name COLLATE NOCASE, id"
        ).fetchall()
        return [Tag(id=row["id"], name=row["name"], hotkey=row["hotkey"]) for row in rows]

    def reorder_tags(self, tag_ids: Sequence[int]) -> bool:
        """Put the tags in the given order, which must name every tag once.

        Returns whether anything changed; putting the tags in the order they
        already have is not recorded as an undo step.
        """
        current = [tag.id for tag in self.list_tags()]
        wanted = list(tag_ids)
        if sorted(wanted) != sorted(current):
            raise ValueError("The new order must list every tag exactly once")
        if wanted == current:
            return False
        before = self._snapshot()
        self.connection.executemany(
            "UPDATE tags SET position = ? WHERE id = ?",
            [(position, tag_id) for position, tag_id in enumerate(wanted, start=1)],
        )
        self.connection.commit()
        self._record_action(before)
        return True

    def move_task(self, task_id: int, before_task_id: Optional[int] = None) -> bool:
        """Move a task to just before another task with the same parent.

        With ``before_task_id`` left out, the task goes after all of them.
        Tasks are only reordered among the open tasks that share their
        parent (top-level tasks among top-level tasks); this never changes
        whose subtask a task is. A repeating series moves as a whole.

        Returns whether anything changed; a move that leaves the task where
        it is, is not recorded as an undo step.
        """
        task = self.get_task(task_id)
        if not task.is_active:
            raise ValueError("Only active tasks can be moved")
        rows = self.connection.execute(
            """
            SELECT * FROM tasks
            WHERE parent_id IS ? AND completed_at IS NULL AND deleted_at IS NULL
            """,
            (task.parent_id,),
        ).fetchall()
        siblings = sorted((self._task_from_row(row) for row in rows), key=self._sibling_order)
        current = [sibling.id for sibling in siblings]
        wanted = [sibling_id for sibling_id in current if sibling_id != task_id]
        if before_task_id is None:
            wanted.append(task_id)
        elif before_task_id == task_id:
            raise ValueError("A task cannot be moved before itself")
        elif before_task_id not in wanted:
            raise ValueError("A task can only be moved among the open tasks that share its parent")
        else:
            wanted.insert(wanted.index(before_task_id), task_id)
        if wanted == current:
            return False
        before = self._snapshot()
        # Every sibling gets a position, so that the order no longer depends
        # on which of them had one before.
        self.connection.executemany(
            "UPDATE tasks SET position = ? WHERE id = ?",
            [(position, sibling_id) for position, sibling_id in enumerate(wanted, start=1)],
        )
        self.connection.commit()
        self._record_action(before)
        return True

    @staticmethod
    def _sibling_order(task: Task) -> tuple[object, ...]:
        """Sort key for tasks that share a parent.

        Tasks the user has placed come first, in that order. The rest follow
        in the order Spoonfeed has always used: by creation time, and for
        top-level tasks then by when they (or, for a repeating task, this
        occurrence) became visible.
        """
        placed = (task.position is None, task.position or 0, task.created_at)
        if task.parent_id is None:
            return (*placed, task.occurrence_at or task.defer_at, task.id)
        return (*placed, task.id)

    def tag_hotkeys(self) -> dict[str, Optional[int]]:
        """Return every assigned hotkey and the tag it selects.

        Keys are upper-case characters. A value of ``None`` is "untagged",
        which can have a hotkey like any other tag.
        """
        hotkeys: dict[str, Optional[int]] = {
            row["hotkey"]: row["id"]
            for row in self.connection.execute("SELECT id, hotkey FROM tags WHERE hotkey IS NOT NULL")
        }
        untagged = self.connection.execute(
            "SELECT value FROM settings WHERE name = ?", (_UNTAGGED_HOTKEY_SETTING,)
        ).fetchone()
        if untagged is not None and untagged["value"]:
            hotkeys[untagged["value"]] = None
        return hotkeys

    def set_tag_hotkey(self, tag_id: Optional[int], hotkey: Optional[str]) -> Optional[str]:
        """Assign a tag's hotkey, or clear it with ``None`` or an empty string.

        ``tag_id`` of ``None`` is "untagged". A hotkey is one letter or digit;
        letter case does not matter. Two tags cannot share one. Returns the
        hotkey as stored.
        """
        before = self._snapshot()
        self._validate_tag(tag_id)
        cleaned = (hotkey or "").strip().upper()
        if cleaned:
            if len(cleaned) != 1 or not ("A" <= cleaned <= "Z" or "0" <= cleaned <= "9"):
                raise ValueError("A hotkey is a single letter (A to Z) or digit (0 to 9)")
            assigned = self.tag_hotkeys()
            if cleaned in assigned and assigned[cleaned] != tag_id:
                holder = assigned[cleaned]
                names = {tag.id: tag.name for tag in self.list_tags()}
                holder_name = UNTAGGED_NAME if holder is None else names[holder]
                raise ValueError(f'{cleaned} is already the hotkey of "{holder_name}"')
        stored = cleaned or None
        if tag_id is None:
            self.connection.execute(
                """
                INSERT INTO settings(name, value) VALUES (?, ?)
                ON CONFLICT(name) DO UPDATE SET value = excluded.value
                """,
                (_UNTAGGED_HOTKEY_SETTING, stored),
            )
        else:
            self.connection.execute("UPDATE tags SET hotkey = ? WHERE id = ?", (stored, tag_id))
        self.connection.commit()
        self._record_action(before)
        return stored

    def create_tag(self, name: str) -> Tag:
        """Add a tag. Names are unique without regard to letter case."""
        before = self._snapshot()
        cleaned_name = name.strip()
        if not cleaned_name:
            raise ValueError("A tag needs a name")
        if cleaned_name.casefold() == UNTAGGED_NAME.casefold():
            raise ValueError(f'"{UNTAGGED_NAME}" is the built-in tag for tasks without one')
        try:
            cursor = self.connection.execute(
                "INSERT INTO tags(name, created_at) VALUES (?, ?)", (cleaned_name, to_storage(utc_now()))
            )
        except sqlite3.IntegrityError as error:
            raise ValueError(f'There is already a tag named "{cleaned_name}"') from error
        self.connection.commit()
        self._record_action(before)
        return Tag(id=cursor.lastrowid, name=cleaned_name)  # type: ignore[arg-type]

    def delete_tag(self, tag_id: int, at: Optional[datetime] = None) -> None:
        """Remove a tag; everything that carried it becomes untagged.

        That covers open and closed tasks, series defaults and individually
        tagged occurrences alike, so no row is left pointing at a tag that
        no longer exists. Each of them gets a tag-history entry saying its
        tag was deleted. Undo brings the tag and its uses back.
        """
        before = self._snapshot()
        self._validate_tag(tag_id)
        deleted_at = to_storage(at or utc_now())
        tag_name = self.connection.execute("SELECT name FROM tags WHERE id = ?", (tag_id,)).fetchone()["name"]
        # The new entries, like the old ones below, keep the tag's name but
        # not its id: SQLite may hand the id to a tag created later.
        self.connection.execute(
            """
            INSERT INTO tag_changes(task_id, occurrence_at, changed_at, from_tag_name, cause)
            SELECT id, '', ?, ?, ? FROM tasks WHERE tag_id = ?
            UNION ALL
            SELECT task_id, occurrence_at, ?, ?, ? FROM occurrence_tags WHERE tag_id = ?
            """,
            (deleted_at, tag_name, TAG_DELETED, tag_id, deleted_at, tag_name, TAG_DELETED, tag_id),
        )
        self.connection.execute("UPDATE tag_changes SET from_tag_id = NULL WHERE from_tag_id = ?", (tag_id,))
        self.connection.execute("UPDATE tag_changes SET to_tag_id = NULL WHERE to_tag_id = ?", (tag_id,))
        self.connection.execute("UPDATE tasks SET tag_id = NULL WHERE tag_id = ?", (tag_id,))
        self.connection.execute("UPDATE occurrence_tags SET tag_id = NULL WHERE tag_id = ?", (tag_id,))
        self.connection.execute("DELETE FROM tags WHERE id = ?", (tag_id,))
        self.connection.commit()
        self._record_action(before)

    def set_tag(
        self,
        task_id: int,
        tag_id: Optional[int],
        *,
        occurrence_at: Optional[datetime] = None,
        at: Optional[datetime] = None,
    ) -> None:
        """Give a task its one tag (``None`` for untagged).

        With ``occurrence_at``, only that occurrence of a repeating series is
        tagged, and it stops following the series' default. Without it, a
        series' default tag is what changes. A change is added to the tag
        history with the time ``at`` (now, unless given); choosing the tag
        the task already has changes nothing and records nothing.
        """
        before = self._snapshot()
        task = self.get_task(task_id)
        if not task.is_active:
            raise ValueError("Only active tasks can be tagged")
        self._validate_tag(tag_id)
        changed_at = at or utc_now()
        if task.is_repeating and occurrence_at is not None:
            occurrence_key = to_storage(occurrence_at)
            own = self.connection.execute(
                "SELECT tag_id FROM occurrence_tags WHERE task_id = ? AND occurrence_at = ?",
                (task_id, occurrence_key),
            ).fetchone()
            # Until it has a tag of its own, an occurrence has the series' default.
            previous_tag_id = own["tag_id"] if own is not None else task.tag_id
            if tag_id != previous_tag_id:
                # Only a real change gives the occurrence a tag of its own.
                # Picking the tag it already shows leaves it following the
                # default, so every stored occurrence tag has a history entry
                # from the moment it was made.
                self.connection.execute(
                    """
                    INSERT INTO occurrence_tags(task_id, occurrence_at, tag_id)
                    VALUES (?, ?, ?)
                    ON CONFLICT(task_id, occurrence_at) DO UPDATE SET tag_id = excluded.tag_id
                    """,
                    (task_id, occurrence_key, tag_id),
                )
                self._record_tag_change(task_id, occurrence_at, previous_tag_id, tag_id, changed_at)
        else:
            self.connection.execute("UPDATE tasks SET tag_id = ? WHERE id = ?", (tag_id, task_id))
            if tag_id != task.tag_id:
                self._record_tag_change(task_id, None, task.tag_id, tag_id, changed_at)
        self.connection.commit()
        self._record_action(before)

    def tag_history(self, task_id: int, *, occurrence_at: Optional[datetime] = None) -> list[TagChange]:
        """Return every recorded change of a task's tag, oldest first.

        For one occurrence of a repeating series (``occurrence_at`` given),
        this is the history of the tag that occurrence actually had: changes
        of the series' default up to the moment the occurrence was first
        tagged on its own, and the occurrence's own changes from then on.

        Only changes are recorded. A task's first tag is the "from" of its
        oldest entry, or its current tag when there is no entry.
        """
        rows = self.connection.execute(
            "SELECT * FROM tag_changes WHERE task_id = ? AND occurrence_at = '' ORDER BY changed_at, id",
            (task_id,),
        ).fetchall()
        if occurrence_at is not None:
            own_rows = self.connection.execute(
                "SELECT * FROM tag_changes WHERE task_id = ? AND occurrence_at = ? ORDER BY changed_at, id",
                (task_id, to_storage(occurrence_at)),
            ).fetchall()
            if own_rows:
                # Timestamps are UTC ISO text, so comparing them as text
                # compares them in time.
                first_own = own_rows[0]["changed_at"]
                rows = [row for row in rows if row["changed_at"] < first_own] + own_rows
        return [
            TagChange(
                task_id=row["task_id"],
                occurrence_at=from_storage(row["occurrence_at"] or None),
                changed_at=datetime.fromisoformat(row["changed_at"]),
                from_tag_id=row["from_tag_id"],
                from_tag_name=row["from_tag_name"],
                to_tag_id=row["to_tag_id"],
                to_tag_name=row["to_tag_name"],
                cause=row["cause"],
            )
            for row in rows
        ]

    def _record_tag_change(
        self,
        task_id: int,
        occurrence_at: Optional[datetime],
        from_tag_id: Optional[int],
        to_tag_id: Optional[int],
        changed_at: datetime,
    ) -> None:
        """Add a tag-history entry for a tag the user assigned.

        The caller commits, so the entry and the change it describes are
        saved together.
        """
        names = {row["id"]: row["name"] for row in self.connection.execute("SELECT id, name FROM tags")}
        self.connection.execute(
            """
            INSERT INTO tag_changes(
                task_id, occurrence_at, changed_at, from_tag_id, from_tag_name, to_tag_id, to_tag_name, cause
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task_id,
                to_storage(occurrence_at) if occurrence_at is not None else "",
                to_storage(changed_at),
                from_tag_id,
                names.get(from_tag_id),
                to_tag_id,
                names.get(to_tag_id),
                TAG_ASSIGNED,
            ),
        )

    def _validate_tag(self, tag_id: Optional[int]) -> None:
        """Reject a tag id that does not exist; ``None`` (untagged) always does."""
        if tag_id is None:
            return
        if self.connection.execute("SELECT 1 FROM tags WHERE id = ?", (tag_id,)).fetchone() is None:
            raise ValueError("That tag no longer exists")

    def complete_task(
        self,
        task_id: int,
        at: Optional[datetime] = None,
        *,
        occurrence_at: Optional[datetime] = None,
        already_done: bool = False,
    ) -> Task:
        """Complete one task, or exactly one occurrence of a recurring series.

        ``already_done`` records that the task was checked off with the
        **Already done** button instead of **Complete**. It is a completion in
        every other respect.
        """
        before = self._snapshot()
        task = self.get_task(task_id)
        if task.is_repeating:
            if occurrence_at is None:
                raise ValueError("A repeating task needs an occurrence time to be completed")
            if self.connection.execute(
                "SELECT 1 FROM deleted_occurrences WHERE task_id = ? AND occurrence_at = ?",
                (task_id, to_storage(occurrence_at)),
            ).fetchone() is not None:
                raise ValueError("Only active occurrences can be completed")
            completed_at = at or utc_now()
            self.connection.execute(
                """
                INSERT OR IGNORE INTO completed_occurrences(task_id, occurrence_at, completed_at, already_done)
                VALUES (?, ?, ?, ?)
                """,
                (task_id, to_storage(occurrence_at), to_storage(completed_at), int(already_done)),
            )
            # A completed occurrence can no longer need a custom display time.
            self.connection.execute(
                "DELETE FROM deferred_occurrences WHERE task_id = ? AND occurrence_at = ?",
                (task_id, to_storage(occurrence_at)),
            )
            self.connection.commit()
            self._record_action(before)
            return replace(
                task,
                defer_at=occurrence_at,
                occurrence_at=occurrence_at,
                completed_at=completed_at,
                already_done=already_done,
            )
        self._ensure_children_closed(task_id)
        closed = self._close_task(
            task_id, "completed_at", at or utc_now(), flag_column="already_done" if already_done else None
        )
        self._record_action(before)
        return closed

    def delete_task(self, task_id: int, at: Optional[datetime] = None, *, wont_do: bool = False) -> Task:
        """Mark a whole task or repeating series deleted without erasing it.

        ``wont_do`` records that the task was closed with the **Won't do**
        button: the user decided against doing it, as opposed to removing it.
        Such a task is hidden, and unblocks its successors, exactly as a
        deleted one does.
        """
        before = self._snapshot()
        self._ensure_children_closed(task_id)
        deleted = self._close_task(
            task_id, "deleted_at", at or utc_now(), flag_column="wont_do" if wont_do else None
        )
        self._record_action(before)
        return deleted

    def delete_occurrence(
        self, task_id: int, occurrence_at: datetime, at: Optional[datetime] = None, *, wont_do: bool = False
    ) -> Task:
        """Delete one active repeating occurrence while leaving its series intact.

        ``wont_do`` has the meaning it has in :meth:`delete_task`, for this
        one occurrence.
        """
        before = self._snapshot()
        task = self.get_task(task_id)
        if not task.is_active or not task.is_repeating:
            raise ValueError("Only active repeating occurrences can be deleted")
        occurrence_key = to_storage(occurrence_at)
        already_closed = self.connection.execute(
            """
            SELECT 1 FROM completed_occurrences WHERE task_id = ? AND occurrence_at = ?
            UNION ALL
            SELECT 1 FROM deleted_occurrences WHERE task_id = ? AND occurrence_at = ?
            """,
            (task_id, occurrence_key, task_id, occurrence_key),
        ).fetchone()
        if already_closed is not None:
            raise ValueError("Only active repeating occurrences can be deleted")
        deleted_at = at or utc_now()
        self.connection.execute(
            "INSERT INTO deleted_occurrences(task_id, occurrence_at, deleted_at, wont_do) VALUES (?, ?, ?, ?)",
            (task_id, occurrence_key, to_storage(deleted_at), int(wont_do)),
        )
        # A removed occurrence should not keep a stale display-time override.
        self.connection.execute(
            "DELETE FROM deferred_occurrences WHERE task_id = ? AND occurrence_at = ?",
            (task_id, occurrence_key),
        )
        self.connection.commit()
        self._record_action(before)
        return replace(
            task, defer_at=occurrence_at, occurrence_at=occurrence_at, deleted_at=deleted_at, wont_do=wont_do
        )

    def defer_task(self, task_id: int, until: datetime, *, occurrence_at: Optional[datetime] = None) -> Task:
        """Hide a task or move one repeating occurrence's display time."""
        before = self._snapshot()
        task = self.get_task(task_id)
        self._validate_deferral(until, task.due_at, task_id=task_id)
        if task.is_repeating:
            if occurrence_at is None:
                raise ValueError("A repeating task needs an occurrence time to be deferred")
            self.connection.execute(
                """
                INSERT INTO deferred_occurrences(task_id, occurrence_at, defer_at)
                VALUES (?, ?, ?)
                ON CONFLICT(task_id, occurrence_at) DO UPDATE SET defer_at = excluded.defer_at
                """,
                (task_id, to_storage(occurrence_at), to_storage(until)),
            )
            self.connection.commit()
            self._record_action(before)
            return replace(task, defer_at=until, occurrence_at=occurrence_at)
        else:
            result = self.connection.execute(
                """
                UPDATE tasks SET defer_at = ?
                WHERE id = ? AND completed_at IS NULL AND deleted_at IS NULL
                """,
                (to_storage(until), task_id),
            )
        self.connection.commit()
        if result.rowcount != 1:
            raise ValueError("Only active tasks can be deferred")
        self._record_action(before)
        return self.get_task(task_id)

    def undo(self) -> bool:
        """Restore the state before the most recent user-visible mutation."""
        if not self._undo_stack:
            return False
        before, after = self._undo_stack.pop()
        self._restore_snapshot(before)
        self._redo_stack.append((before, after))
        return True

    def redo(self) -> bool:
        """Reapply the most recently undone user-visible mutation."""
        if not self._redo_stack:
            return False
        before, after = self._redo_stack.pop()
        self._restore_snapshot(after)
        self._undo_stack.append((before, after))
        return True

    @property
    def can_undo(self) -> bool:
        """Whether the current application session has an action to undo."""
        return bool(self._undo_stack)

    @property
    def can_redo(self) -> bool:
        """Whether the current application session has an action to redo."""
        return bool(self._redo_stack)

    def _close_task(self, task_id: int, column: str, at: datetime, *, flag_column: Optional[str] = None) -> Task:
        # ``column`` and ``flag_column`` are internal and fixed by the public
        # methods above; they are not user input, so interpolation here cannot
        # construct arbitrary SQL. ``flag_column`` names the 0/1 column that
        # records which button closed the task, when it was not the usual one.
        flag_assignment = f", {flag_column} = 1" if flag_column is not None else ""
        result = self.connection.execute(
            f"UPDATE tasks SET {column} = ?{flag_assignment} "
            "WHERE id = ? AND completed_at IS NULL AND deleted_at IS NULL",
            (to_storage(at), task_id),
        )
        self.connection.commit()
        if result.rowcount != 1:
            raise ValueError("Only active tasks can be closed")
        return self.get_task(task_id)

    def _ensure_children_closed(self, task_id: int) -> None:
        """Prevent closing a parent while any direct or nested child remains active."""
        row = self.connection.execute(
            """
            WITH RECURSIVE descendants(id) AS (
                SELECT id FROM tasks WHERE parent_id = ?
                UNION ALL
                SELECT tasks.id FROM tasks JOIN descendants ON tasks.parent_id = descendants.id
            )
            SELECT 1 FROM tasks JOIN descendants ON tasks.id = descendants.id
            WHERE tasks.completed_at IS NULL AND tasks.deleted_at IS NULL
            LIMIT 1
            """,
            (task_id,),
        ).fetchone()
        if row is not None:
            raise ValueError("A parent cannot be closed until all subtasks are closed")

    def _validate_deferral(self, until: datetime, due_at: Optional[datetime], task_id: Optional[int] = None) -> None:
        """Reject a defer that would hide a task or an active relative past due."""
        due_dates = [due_at] if due_at is not None else []
        if task_id is not None:
            related_ids = self._descendant_ids(task_id) | self._successor_ids(task_id)
            if related_ids:
                placeholders = ", ".join("?" for _ in related_ids)
                # Closed tasks remain in the relationship graph for history,
                # but deferring a task cannot hide those finished relatives.
                rows = self.connection.execute(
                    f"SELECT due_at FROM tasks WHERE id IN ({placeholders}) AND due_at IS NOT NULL "
                    "AND completed_at IS NULL AND deleted_at IS NULL",
                    tuple(related_ids),
                ).fetchall()
                due_dates.extend(from_storage(row["due_at"]) for row in rows)
        if any(due is not None and until >= due for due in due_dates):
            raise ValueError("Cannot defer a task until or past an affected due date")

    def _snapshot(self) -> Snapshot:
        """Capture mutable task tables for in-session undo/redo restoration."""
        return tuple(
            tuple(tuple(row) for row in self.connection.execute(f"SELECT * FROM {table} ORDER BY {order}"))
            for table, order in _SNAPSHOT_TABLES
        )

    def _record_action(self, before: Snapshot) -> None:
        """Store a completed mutation and invalidate redo after a divergent action."""
        after = self._snapshot()
        if after != before:
            self._undo_stack.append((before, after))
            self._redo_stack.clear()

    def _restore_snapshot(self, snapshot: Snapshot) -> None:
        """Replace mutable tables with a prior snapshot while honoring foreign keys."""
        # Rows refer to each other (and tasks to themselves), so foreign keys
        # are checked once, when the whole exchange is committed.
        self.connection.execute("PRAGMA defer_foreign_keys = ON")
        for table, _order in _SNAPSHOT_TABLES:
            self.connection.execute(f"DELETE FROM {table}")
        # Rows are whole table rows in table order, as ``_snapshot`` read
        # them, so the number of placeholders follows the row. A database
        # that gained columns by migration and a new one both restore.
        for (table, _order), rows in zip(_SNAPSHOT_TABLES, snapshot):
            if rows:
                placeholders = ", ".join("?" for _ in rows[0])
                self.connection.executemany(f"INSERT INTO {table} VALUES ({placeholders})", rows)
        self.connection.commit()

    @staticmethod
    def _validate_repeat(repeat_interval_seconds: Optional[int], repeat_start_at: Optional[datetime]) -> None:
        """Require both parts of a repeat schedule and a positive interval."""
        if (repeat_interval_seconds is None) != (repeat_start_at is None):
            raise ValueError("Repeating tasks need both an interval and a start time")
        if repeat_interval_seconds is not None and repeat_interval_seconds <= 0:
            raise ValueError("A repeat interval must be greater than zero")

    def _occurrence_records(self, task_id: int) -> _OccurrenceRecords:
        """Load every stored occurrence row of one repeating series."""
        completed_rows = self.connection.execute(
            "SELECT occurrence_at FROM completed_occurrences WHERE task_id = ?",
            (task_id,),
        ).fetchall()
        deleted_rows = self.connection.execute(
            "SELECT occurrence_at, deleted_at FROM deleted_occurrences WHERE task_id = ?",
            (task_id,),
        ).fetchall()
        deferred_rows = self.connection.execute(
            "SELECT occurrence_at, defer_at FROM deferred_occurrences WHERE task_id = ?",
            (task_id,),
        ).fetchall()
        tag_rows = self.connection.execute(
            "SELECT occurrence_at, tag_id FROM occurrence_tags WHERE task_id = ?",
            (task_id,),
        ).fetchall()
        return _OccurrenceRecords(
            completed=frozenset(row["occurrence_at"] for row in completed_rows),
            deleted={row["occurrence_at"]: datetime.fromisoformat(row["deleted_at"]) for row in deleted_rows},
            deferred={row["occurrence_at"]: datetime.fromisoformat(row["defer_at"]) for row in deferred_rows},
            tags={row["occurrence_at"]: row["tag_id"] for row in tag_rows},
        )

    def _visible_occurrences(self, task: Task, now: datetime, *, show_successors: bool = False) -> list[Task]:
        """Materialize due repeat instances, chaining each one after the prior one.

        The occurrences due by ``now`` are numbered ``0 .. last_index``. Each
        is either closed (completed, or deleted by ``now``) or open, and an
        open occurrence waits for the one directly before it to be closed.
        So the open occurrences form runs separated by closed ones: normally
        only the first of each run is shown, and ``show_successors`` shows
        all of them.

        The runs are derived from the stored closed rows rather than by
        visiting every occurrence since the series began. The work therefore
        grows with the number of stored rows and of rows returned, not with
        how long ago the series started or how short its interval is.
        """
        if not task.is_repeating or task.repeat_start_at is None or task.repeat_interval_seconds is None:
            return []
        start = task.repeat_start_at
        if now < start:
            return []
        interval = timedelta(seconds=task.repeat_interval_seconds)
        last_index = (now - start) // interval
        records = self._occurrence_records(task.id)

        closed_keys = set(records.completed)
        # A deletion made after the viewed moment has not happened yet in an
        # as-of view, so that occurrence still counts as open there.
        closed_keys.update(key for key, deleted_at in records.deleted.items() if deleted_at <= now)
        indexes = self._schedule_indexes.get(task.id)
        if indexes is None or indexes.start != start or indexes.interval != interval:
            # First look at this series, or its schedule was edited.
            indexes = self._schedule_indexes[task.id] = _ScheduleIndexes(start, interval)
        closed_indexes = sorted(
            index for index in map(indexes.__getitem__, closed_keys) if index is not None and index <= last_index
        )

        # Walk the gaps between consecutive closed occurrences; each non-empty
        # gap is one run of open occurrences. The sentinel just past
        # ``last_index`` closes the final run.
        open_runs: list[range] = []
        previous_closed = -1
        for closed_index in (*closed_indexes, last_index + 1):
            if closed_index > previous_closed + 1:
                open_runs.append(range(previous_closed + 1, closed_index))
            previous_closed = closed_index

        shown_indexes = chain.from_iterable(open_runs) if show_successors else (run.start for run in open_runs)
        occurrences: list[Task] = []
        for index in shown_indexes:
            occurrence_at = start + interval * index
            occurrence_key = to_storage(occurrence_at)
            # A deferred occurrence keeps its place in the chain; only the
            # time at which it may appear moves.
            display_at = records.deferred.get(occurrence_key, occurrence_at)
            if display_at <= now:
                occurrences.append(
                    replace(
                        task,
                        defer_at=display_at,
                        occurrence_at=occurrence_at,
                        occurrence_predecessor_at=occurrence_at - interval if index > 0 else None,
                        # An occurrence carries the series' default tag until
                        # it is given one of its own.
                        tag_id=records.tags.get(occurrence_key, task.tag_id),
                    )
                )
        return occurrences

    def _next_occurrence_after(self, task: Task, now: datetime) -> Optional[datetime]:
        """Find when this series may next add a row to the live view.

        That is the earlier of the next scheduled occurrence with no stored
        row of its own and the earliest pending per-occurrence display time.
        """
        if not task.is_repeating or task.repeat_start_at is None or task.repeat_interval_seconds is None:
            return None
        elapsed_seconds = (now - task.repeat_start_at).total_seconds()
        next_index = 0 if elapsed_seconds < 0 else int(elapsed_seconds // task.repeat_interval_seconds) + 1
        records = self._occurrence_records(task.id)
        delayed_candidates = [
            display_at
            for occurrence_key, display_at in records.deferred.items()
            if occurrence_key not in records.completed
            and occurrence_key not in records.deleted
            and display_at > now
        ]
        # The next occurrence is normally the next index. One that already has
        # a stored row (closed ahead of time through Show successor tasks, or
        # deferred and so covered by ``delayed_candidates``) is skipped; only
        # finitely many rows exist, so the search always ends.
        while True:
            candidate = task.repeat_start_at + timedelta(seconds=task.repeat_interval_seconds * next_index)
            candidate_key = to_storage(candidate)
            if (
                candidate_key not in records.completed
                and candidate_key not in records.deleted
                and candidate_key not in records.deferred
            ):
                scheduled_candidate = candidate
                break
            next_index += 1
        return min([scheduled_candidate, *delayed_candidates])

    def _with_daily_stars(self, tasks: list[Task]) -> list[Task]:
        """Decorate visible tasks with stars belonging to today's local date."""
        day = datetime.now().astimezone().date().isoformat()
        rows = self.connection.execute(
            "SELECT task_id, occurrence_at FROM daily_task_stars WHERE starred_on = ?",
            (day,),
        ).fetchall()
        starred_keys = {(row["task_id"], row["occurrence_at"]) for row in rows}
        return [
            replace(
                task,
                starred=(task.id, to_storage(task.occurrence_at) if task.occurrence_at is not None else "") in starred_keys,
            )
            for task in tasks
        ]

    def _order_visible_tasks(self, visible_normal: list[Task], visible_repeats: list[Task]) -> list[Task]:
        """Nest visible children under visible parents and count hidden children.

        A child is omitted when its parent is not currently visible. This makes
        a parent's defer/close state authoritative for every descendant.
        """
        active_rows = self.connection.execute(
            """
            SELECT * FROM tasks
            WHERE completed_at IS NULL AND deleted_at IS NULL
              AND repeat_interval_seconds IS NULL
            """
        ).fetchall()
        active_normal = [self._task_from_row(row) for row in active_rows]
        visible_by_id = {task.id: task for task in visible_normal}
        children: dict[Optional[int], list[Task]] = {}
        for task in visible_normal:
            children.setdefault(task.parent_id, []).append(task)
        for task_list in children.values():
            task_list.sort(key=self._sibling_order)
        hidden_counts: dict[int, int] = {}
        for task in active_normal:
            if task.parent_id is not None and task.id not in visible_by_id:
                hidden_counts[task.parent_id] = hidden_counts.get(task.parent_id, 0) + 1

        def append_branch(task: Task, depth: int, output: list[Task]) -> None:
            output.append(replace(task, depth=depth, hidden_child_count=hidden_counts.get(task.id, 0)))
            for child in children.get(task.id, []):
                append_branch(child, depth + 1, output)

        roots: list[Task] = [task for task in visible_normal if task.parent_id is None]
        roots.extend(visible_repeats)
        roots.sort(key=self._sibling_order)
        ordered: list[Task] = []
        for root in roots:
            append_branch(root, 0, ordered)
        return ordered

    def list_parent_candidates(self, task_id: Optional[int] = None) -> list[Task]:
        """Return active non-repeating tasks that can be selected as a parent."""
        excluded_ids = self._descendant_ids(task_id) if task_id is not None else set()
        if task_id is not None:
            excluded_ids.add(task_id)
        rows = self.connection.execute(
            """
            SELECT * FROM tasks
            WHERE completed_at IS NULL AND deleted_at IS NULL
              AND repeat_interval_seconds IS NULL
            ORDER BY created_at ASC, id ASC
            """
        ).fetchall()
        return [self._task_from_row(row) for row in rows if row["id"] not in excluded_ids]

    def list_predecessor_candidates(self, task_id: Optional[int] = None) -> list[Task]:
        """Return tasks that cannot introduce a predecessor cycle for ``task_id``."""
        excluded_ids = self._successor_ids(task_id) if task_id is not None else set()
        if task_id is not None:
            excluded_ids.add(task_id)
        rows = self.connection.execute(
            """
            SELECT * FROM tasks
            WHERE completed_at IS NULL AND deleted_at IS NULL
            ORDER BY created_at ASC, id ASC
            """
        ).fetchall()
        return [self._task_from_row(row) for row in rows if row["id"] not in excluded_ids]

    def _descendant_ids(self, task_id: int) -> set[int]:
        """Return every nested child id, used to prevent parent cycles in the UI."""
        rows = self.connection.execute(
            """
            WITH RECURSIVE descendants(id) AS (
                SELECT id FROM tasks WHERE parent_id = ?
                UNION ALL
                SELECT tasks.id FROM tasks JOIN descendants ON tasks.parent_id = descendants.id
            )
            SELECT id FROM descendants
            """,
            (task_id,),
        ).fetchall()
        return {row["id"] for row in rows}

    def _validate_parent(self, parent_id: Optional[int], repeating: bool, task_id: Optional[int] = None) -> None:
        """Enforce the parent rules before changing a task relationship."""
        if parent_id is None:
            return
        if repeating:
            raise ValueError("Repeating tasks cannot be subtasks")
        if parent_id == task_id:
            raise ValueError("A task cannot be its own parent")
        parent = self.get_task(parent_id)
        if not parent.is_active or parent.is_repeating:
            raise ValueError("A parent must be an active, non-repeating task")
        if task_id is not None and parent_id in self._descendant_ids(task_id):
            raise ValueError("A task cannot be placed under one of its descendants")

    def _validate_predecessor(
        self, predecessor_id: Optional[int], parent_id: Optional[int], task_id: Optional[int] = None
    ) -> None:
        """Reject predecessor cycles and dependencies on a task's parent tree."""
        if predecessor_id is None:
            return
        if predecessor_id == task_id:
            raise ValueError("A task cannot be its own predecessor")
        predecessor = self.get_task(predecessor_id)
        if not predecessor.is_active:
            raise ValueError("A predecessor must be active")
        if task_id is not None and predecessor_id in self._successor_ids(task_id):
            raise ValueError("Predecessor relationships must remain acyclic")
        if parent_id is not None and predecessor_id in {parent_id, *self._successor_ids(parent_id)}:
            raise ValueError("A task cannot depend on its parent or its parent's successors")

    def _successor_ids(self, task_id: int) -> set[int]:
        """Find dependency descendants for cycle validation."""
        rows = self.connection.execute(
            """
            WITH RECURSIVE successors(id) AS (
                SELECT id FROM tasks WHERE predecessor_id = ?
                UNION ALL
                SELECT tasks.id FROM tasks JOIN successors ON tasks.predecessor_id = successors.id
            ) SELECT id FROM successors
            """,
            (task_id,),
        ).fetchall()
        return {row["id"] for row in rows}

    @staticmethod
    def _task_from_row(row: sqlite3.Row) -> Task:
        return Task(
            id=row["id"],
            title=row["title"],
            notes=row["notes"],
            created_at=from_storage(row["created_at"]),  # type: ignore[arg-type]
            defer_at=from_storage(row["defer_at"]),  # type: ignore[arg-type]
            completed_at=from_storage(row["completed_at"]),
            deleted_at=from_storage(row["deleted_at"]),
            low_energy=bool(row["low_energy"]),
            already_done=bool(row["already_done"]),
            wont_do=bool(row["wont_do"]),
            tag_id=row["tag_id"],
            position=row["position"],
            repeat_interval_seconds=row["repeat_interval_seconds"],
            repeat_start_at=from_storage(row["repeat_start_at"]),
            parent_id=row["parent_id"],
            predecessor_id=row["predecessor_id"],
            due_at=from_storage(row["due_at"]),
        )


# The columns every Spoonfeed ``tasks`` table has had since its first version.
# Later columns are added on open by ``TaskStore._create_schema``.
_CORE_TASK_COLUMNS = frozenset({"id", "title", "notes", "created_at", "defer_at", "completed_at", "deleted_at"})


def check_database_file(database_path: str | Path) -> None:
    """Raise ``ValueError`` unless the path can serve as a Spoonfeed database.

    Opening a database creates Spoonfeed's tables in it and adds any columns
    it lacks, which must not happen to some other program's file. Callers that
    let the user pick a file run this first. It only reads.

    Accepted: a path where no file exists yet, inside an existing folder (a
    new database will be created there); an empty file or a database without
    tables; and a database that already holds Spoonfeed's ``tasks`` table.
    The message of the raised error is written for the user.
    """
    path = Path(database_path)
    if not path.exists():
        if not path.parent.is_dir():
            raise ValueError(f"The folder {path.parent} does not exist.")
        return
    if path.is_dir():
        raise ValueError(f"{path} is a folder, not a database file.")
    try:
        # A read-only URI connection cannot create or change the file.
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            task_columns = {row[1] for row in connection.execute("PRAGMA table_info(tasks)")}
        finally:
            connection.close()
    except sqlite3.Error as error:
        raise ValueError(f"{path} is not a database file ({error}).") from error
    if tables and not _CORE_TASK_COLUMNS <= task_columns:
        raise ValueError(f"{path} is a database, but not one made by Spoonfeed.")

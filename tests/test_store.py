"""Behavior tests for the SQLite task lifecycle."""

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import random
import sqlite3
from tempfile import TemporaryDirectory
from typing import Optional
import unittest

from spoonfeed.store import KEEP, TAG_ASSIGNED, TAG_DELETED, Tag, TagChange, TaskStore, check_database_file


NOW = datetime(2026, 8, 21, 18, 0, tzinfo=timezone.utc)


def walk_every_occurrence(
    start: datetime,
    interval: timedelta,
    completed: set[datetime],
    deleted: dict[datetime, datetime],
    deferred: dict[datetime, datetime],
    now: datetime,
    show_successors: bool,
) -> list[tuple[datetime, datetime, Optional[datetime]]]:
    """Spell out the repeating-task rules by visiting every occurrence in turn.

    This is the plain reading of the rules: an occurrence is shown once it is
    due, still open, past any display time of its own, and (unless successors
    are shown) directly preceded by a closed occurrence. The store reaches the
    same answer without the walk; the tests compare the two.

    Returns ``(scheduled time, display time, previous scheduled time)`` rows.
    """

    def is_closed(occurrence: datetime) -> bool:
        return occurrence in completed or (occurrence in deleted and deleted[occurrence] <= now)

    shown: list[tuple[datetime, datetime, Optional[datetime]]] = []
    previous: Optional[datetime] = None
    occurrence = start
    while occurrence <= now:
        if not is_closed(occurrence):
            display_at = deferred.get(occurrence, occurrence)
            if display_at <= now and (show_successors or previous is None or is_closed(previous)):
                shown.append((occurrence, display_at, previous))
        previous = occurrence
        occurrence += interval
    return shown


class TaskStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = TemporaryDirectory()
        self.store = TaskStore(Path(self.directory.name) / "tasks.db")

    def tearDown(self) -> None:
        self.store.close()
        self.directory.cleanup()

    def test_create_records_name_notes_and_timestamps(self) -> None:
        task = self.store.create_task("  Buy milk  ", "Oat milk", created_at=NOW)

        self.assertEqual(task.title, "Buy milk")
        self.assertEqual(task.notes, "Oat milk")
        self.assertEqual(task.created_at, NOW)
        self.assertEqual(task.defer_at, NOW)

    def test_visible_tasks_are_oldest_first_and_hide_future_deferred(self) -> None:
        later = self.store.create_task("Later", defer_at=NOW + timedelta(hours=1), created_at=NOW)
        first = self.store.create_task("First", created_at=NOW - timedelta(minutes=2))
        second = self.store.create_task("Second", created_at=NOW - timedelta(minutes=1))

        self.assertEqual([task.id for task in self.store.list_visible(NOW)], [first.id, second.id])
        self.assertNotIn(later.id, [task.id for task in self.store.list_visible(NOW)])

    def test_edit_updates_notes_and_defer_time(self) -> None:
        task = self.store.create_task("Draft", created_at=NOW)
        updated = self.store.update_task(task.id, "Publish", "Review links", NOW + timedelta(days=1))

        self.assertEqual(updated.title, "Publish")
        self.assertEqual(updated.notes, "Review links")
        self.assertEqual(updated.defer_at, NOW + timedelta(days=1))

    def test_low_energy_status_persists_and_filters_visible_tasks(self) -> None:
        low = self.store.create_task("Easy win", created_at=NOW, low_energy=True)
        other = self.store.create_task("Deep work", created_at=NOW)
        repeating = self.store.create_task(
            "Daily stretch",
            created_at=NOW,
            repeat_interval_seconds=3_600,
            repeat_start_at=NOW,
            low_energy=True,
        )

        self.assertTrue(self.store.get_task(low.id).low_energy)
        self.assertFalse(self.store.get_task(other.id).low_energy)
        self.assertEqual(
            {task.id for task in self.store.list_visible(NOW, low_energy=True)},
            {low.id, repeating.id},
        )
        self.assertEqual(
            [task.id for task in self.store.list_visible(NOW, low_energy=False)],
            [other.id],
        )

        # Callers that do not yet know about energy keep the existing setting.
        preserved = self.store.update_task(low.id, "Still easy", "", NOW)
        changed = self.store.update_task(other.id, "Now easy", "", NOW, low_energy=True)
        self.assertTrue(preserved.low_energy)
        self.assertTrue(changed.low_energy)

    def test_low_energy_migration_leaves_existing_tasks_non_low_energy(self) -> None:
        legacy_path = Path(self.directory.name) / "legacy.db"
        connection = sqlite3.connect(legacy_path)
        connection.execute(
            """
            CREATE TABLE tasks (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                defer_at TEXT NOT NULL,
                completed_at TEXT,
                deleted_at TEXT,
                repeat_interval_seconds INTEGER,
                repeat_start_at TEXT,
                parent_id INTEGER REFERENCES tasks(id),
                predecessor_id INTEGER REFERENCES tasks(id),
                due_at TEXT
            )
            """
        )
        connection.execute(
            "INSERT INTO tasks(title, notes, created_at, defer_at) VALUES (?, ?, ?, ?)",
            ("Existing task", "", NOW.isoformat(), NOW.isoformat()),
        )
        connection.commit()
        connection.close()

        migrated = TaskStore(legacy_path)
        self.addCleanup(migrated.close)
        self.assertIn("low_energy", {row["name"] for row in migrated.connection.execute("PRAGMA table_info(tasks)")})
        self.assertFalse(migrated.get_task(1).low_energy)

    def test_already_done_and_wont_do_record_which_button_closed_a_task(self) -> None:
        completed = self.store.create_task("Completed", created_at=NOW)
        already_done = self.store.create_task("Already done", created_at=NOW)
        deleted = self.store.create_task("Deleted", created_at=NOW)
        wont_do = self.store.create_task("Won't do", created_at=NOW)
        blocked = self.store.create_task("After the won't-do task", created_at=NOW, predecessor_id=wont_do.id)

        self.store.complete_task(completed.id, NOW)
        returned = self.store.complete_task(already_done.id, NOW, already_done=True)
        self.store.delete_task(deleted.id, NOW)
        self.assertTrue(self.store.delete_task(wont_do.id, NOW, wont_do=True).wont_do)

        self.assertTrue(returned.already_done)
        self.assertEqual(
            {task.title: (task.already_done, task.wont_do) for task in map(self.store.get_task, range(1, 5))},
            {
                "Completed": (False, False),
                "Already done": (True, False),
                "Deleted": (False, False),
                "Won't do": (False, True),
            },
        )
        # An already-done task is a completed one, and a won't-do task is
        # closed the way a deleted one is: hidden, out of the checked-off
        # history, and no longer holding back its successor.
        self.assertEqual(self.store.get_task(already_done.id).completed_at, NOW)
        self.assertEqual(self.store.get_task(wont_do.id).deleted_at, NOW)
        self.assertEqual([task.id for task in self.store.list_visible(NOW)], [blocked.id])
        self.assertEqual(
            {task.title for task in self.store.list_completed_since(NOW)}, {"Completed", "Already done"}
        )
        with self.assertRaises(ValueError):
            self.store.complete_task(wont_do.id, NOW, already_done=True)

        # Undo and redo carry the record along with the close itself.
        self.assertTrue(self.store.undo())
        self.assertTrue(self.store.get_task(wont_do.id).is_active)
        self.assertFalse(self.store.get_task(wont_do.id).wont_do)
        self.assertTrue(self.store.redo())
        self.assertTrue(self.store.get_task(wont_do.id).wont_do)

    def test_already_done_and_wont_do_are_recorded_per_repeating_occurrence(self) -> None:
        start = NOW - timedelta(hours=3)
        hour = timedelta(hours=1)
        series = self.store.create_task(
            "Series", repeat_interval_seconds=3_600, repeat_start_at=start, created_at=start
        )

        self.store.complete_task(series.id, NOW, occurrence_at=start)
        self.store.complete_task(series.id, NOW, occurrence_at=start + hour, already_done=True)
        self.store.delete_occurrence(series.id, start + 2 * hour, NOW, wont_do=True)
        self.store.delete_occurrence(series.id, start + 3 * hour, NOW)

        self.assertEqual(
            {task.occurrence_at: task.already_done for task in self.store.list_completed_since(start)},
            {start: False, start + hour: True},
        )
        closed = self.store.list_visible(NOW, recent_closed_since=start)
        self.assertEqual(
            {task.occurrence_at: task.wont_do for task in closed}, {start + 2 * hour: True, start + 3 * hour: False}
        )
        # The series itself stays open and unmarked.
        self.assertTrue(self.store.get_task(series.id).is_active)
        self.assertFalse(self.store.get_task(series.id).wont_do)

    def test_database_from_before_the_close_records_is_migrated_in_place(self) -> None:
        legacy_path = Path(self.directory.name) / "legacy.db"
        connection = sqlite3.connect(legacy_path)
        # The schema as it was before already_done and wont_do existed.
        connection.executescript(
            """
            CREATE TABLE tasks (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL CHECK(length(trim(title)) > 0),
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                defer_at TEXT NOT NULL,
                completed_at TEXT,
                deleted_at TEXT,
                low_energy INTEGER NOT NULL DEFAULT 0 CHECK(low_energy IN (0, 1)),
                repeat_interval_seconds INTEGER,
                repeat_start_at TEXT,
                parent_id INTEGER REFERENCES tasks(id),
                predecessor_id INTEGER REFERENCES tasks(id),
                due_at TEXT
            );
            CREATE TABLE completed_occurrences (
                task_id INTEGER NOT NULL REFERENCES tasks(id),
                occurrence_at TEXT NOT NULL,
                completed_at TEXT NOT NULL,
                PRIMARY KEY(task_id, occurrence_at)
            );
            CREATE TABLE deleted_occurrences (
                task_id INTEGER NOT NULL REFERENCES tasks(id),
                occurrence_at TEXT NOT NULL,
                deleted_at TEXT NOT NULL,
                PRIMARY KEY(task_id, occurrence_at)
            );
            """
        )
        stamp = NOW.isoformat()
        start = NOW - timedelta(hours=3)
        connection.executemany(
            "INSERT INTO tasks(title, created_at, defer_at, completed_at, deleted_at) VALUES (?, ?, ?, ?, ?)",
            [("Old completed", stamp, stamp, stamp, None), ("Old deleted", stamp, stamp, None, stamp)],
        )
        connection.execute(
            "INSERT INTO tasks(title, created_at, defer_at, repeat_interval_seconds, repeat_start_at) "
            "VALUES ('Old series', ?, ?, 3600, ?)",
            (start.isoformat(), start.isoformat(), start.isoformat()),
        )
        connection.execute("INSERT INTO completed_occurrences VALUES (3, ?, ?)", (start.isoformat(), stamp))
        connection.execute(
            "INSERT INTO deleted_occurrences VALUES (3, ?, ?)", ((start + timedelta(hours=1)).isoformat(), stamp)
        )
        connection.commit()
        connection.close()

        migrated = TaskStore(legacy_path)
        self.addCleanup(migrated.close)
        # Everything closed before the migration counts as Complete or Delete.
        self.assertEqual(
            [(task.already_done, task.wont_do) for task in map(migrated.get_task, (1, 2, 3))], [(False, False)] * 3
        )
        self.assertEqual([task.already_done for task in migrated.list_completed_since(start)], [False, False])
        closed = migrated.list_visible(NOW, recent_closed_since=start)
        self.assertEqual([task.wont_do for task in closed if not task.is_active], [False, False, False])

        # New closes are recorded, and undo/redo rebuild the migrated tables,
        # whose new columns sit at the end instead of where a new database
        # has them.
        migrated.complete_task(3, NOW, occurrence_at=start + timedelta(hours=2), already_done=True)
        migrated.delete_occurrence(3, start + timedelta(hours=3), NOW, wont_do=True)
        self.assertTrue(migrated.undo())
        self.assertTrue(migrated.undo())
        self.assertEqual(len(migrated.list_completed_since(start)), 2)
        self.assertTrue(migrated.redo())
        self.assertTrue(migrated.redo())
        self.assertEqual(
            sorted(task.already_done for task in migrated.list_completed_since(start)), [False, False, True]
        )
        self.assertEqual(
            sorted(task.wont_do for task in migrated.list_visible(NOW, recent_closed_since=start) if not task.is_active),
            [False, False, False, True],
        )

        # The same old database had no tags: its tasks are untagged, and
        # tagging works on it, including through undo.
        self.assertEqual([task.tag_id for task in map(migrated.get_task, (1, 2, 3))], [None, None, None])
        tag = migrated.create_tag("Home")
        migrated.set_tag(3, tag.id)
        self.assertEqual(migrated.get_task(3).tag_id, tag.id)
        self.assertTrue(migrated.undo())
        self.assertIsNone(migrated.get_task(3).tag_id)

    def test_check_database_file_accepts_only_new_empty_or_spoonfeed_files(self) -> None:
        folder = Path(self.directory.name)
        # A database Spoonfeed made, a file that does not exist yet, and an
        # empty file are all usable.
        check_database_file(folder / "tasks.db")
        check_database_file(folder / "not-created-yet.db")
        (folder / "empty.db").touch()
        check_database_file(folder / "empty.db")
        self.assertFalse((folder / "not-created-yet.db").exists())

        (folder / "notes.txt").write_text("Plain text that is certainly not a database. " * 8)
        foreign = sqlite3.connect(folder / "foreign.db")
        foreign.execute("CREATE TABLE recipes (name TEXT)")
        foreign.commit()
        foreign.close()
        lookalike = sqlite3.connect(folder / "lookalike.db")
        lookalike.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY, summary TEXT)")
        lookalike.commit()
        lookalike.close()
        unusable = {
            "notes.txt": "not a database file",
            "foreign.db": "not one made by Spoonfeed",
            "lookalike.db": "not one made by Spoonfeed",
            "missing-folder/tasks.db": "does not exist",
            ".": "is a folder",
        }
        for name, reason in unusable.items():
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, reason):
                check_database_file(folder / name)

        # Checking only reads: the other program's database gained no tables.
        foreign = sqlite3.connect(folder / "foreign.db")
        self.addCleanup(foreign.close)
        self.assertEqual(
            [row[0] for row in foreign.execute("SELECT name FROM sqlite_master WHERE type = 'table'")], ["recipes"]
        )

    def test_tags_are_created_listed_and_deleted(self) -> None:
        self.assertEqual(self.store.list_tags(), [])
        work = self.store.create_tag("  Work ")
        home = self.store.create_tag("home")
        self.assertEqual(work, Tag(id=work.id, name="Work"))
        # Alphabetical without regard to case.
        self.assertEqual(self.store.list_tags(), [home, work])

        for bad_name in ("", "   ", "WORK", "untagged"):
            with self.subTest(name=bad_name), self.assertRaises(ValueError):
                self.store.create_tag(bad_name)

        self.store.delete_tag(home.id)
        self.assertEqual(self.store.list_tags(), [work])
        with self.assertRaises(ValueError):
            self.store.delete_tag(home.id)
        # A deleted tag's name is free again.
        self.assertEqual(self.store.create_tag("Home").name, "Home")

    def test_tag_hotkeys_are_single_unique_letters_or_digits(self) -> None:
        work = self.store.create_tag("Work")
        home = self.store.create_tag("Home")
        self.assertEqual(self.store.tag_hotkeys(), {})

        self.assertEqual(self.store.set_tag_hotkey(work.id, "w"), "W")
        self.assertEqual(self.store.set_tag_hotkey(None, "0"), "0")
        self.assertEqual(self.store.tag_hotkeys(), {"W": work.id, "0": None})
        self.assertEqual([(tag.name, tag.hotkey) for tag in self.store.list_tags()], [("Home", None), ("Work", "W")])

        for bad_hotkey in ("ww", "-", "é", " w w "):
            with self.subTest(hotkey=bad_hotkey), self.assertRaisesRegex(ValueError, "single letter"):
                self.store.set_tag_hotkey(home.id, bad_hotkey)
        # A key belongs to one tag at a time, untagged included.
        with self.assertRaisesRegex(ValueError, 'already the hotkey of "Work"'):
            self.store.set_tag_hotkey(home.id, "W")
        with self.assertRaisesRegex(ValueError, 'already the hotkey of "Untagged"'):
            self.store.set_tag_hotkey(home.id, "0")
        with self.assertRaisesRegex(ValueError, 'already the hotkey of "Work"'):
            self.store.set_tag_hotkey(None, "w")
        with self.assertRaises(ValueError):
            self.store.set_tag_hotkey(home.id + 100, "x")
        # Giving a tag the key it already has is fine, and a tag can move to
        # another key, which frees the old one.
        self.assertEqual(self.store.set_tag_hotkey(work.id, "W"), "W")
        self.assertEqual(self.store.set_tag_hotkey(work.id, "k"), "K")
        self.assertEqual(self.store.set_tag_hotkey(home.id, "w"), "W")
        self.assertEqual(self.store.tag_hotkeys(), {"K": work.id, "W": home.id, "0": None})

        # Clearing, by None or by an empty string.
        self.assertIsNone(self.store.set_tag_hotkey(home.id, None))
        self.assertIsNone(self.store.set_tag_hotkey(None, ""))
        self.assertEqual(self.store.tag_hotkeys(), {"K": work.id})
        # Undo and redo cover hotkeys, the one for untagged included.
        self.assertTrue(self.store.undo())
        self.assertEqual(self.store.tag_hotkeys(), {"K": work.id, "0": None})
        self.assertTrue(self.store.redo())
        self.assertEqual(self.store.tag_hotkeys(), {"K": work.id})

        # A deleted tag gives its key back.
        self.store.delete_tag(work.id)
        self.assertEqual(self.store.tag_hotkeys(), {})
        self.assertEqual(self.store.set_tag_hotkey(home.id, "k"), "K")

    def test_database_with_tags_from_before_hotkeys_is_migrated(self) -> None:
        legacy_path = Path(self.directory.name) / "tags-without-hotkeys.db"
        connection = sqlite3.connect(legacy_path)
        connection.execute(
            """
            CREATE TABLE tags (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL UNIQUE COLLATE NOCASE CHECK(length(trim(name)) > 0),
                created_at TEXT NOT NULL
            )
            """
        )
        connection.execute("INSERT INTO tags(name, created_at) VALUES ('Work', ?)", (NOW.isoformat(),))
        connection.commit()
        connection.close()

        migrated = TaskStore(legacy_path)
        self.addCleanup(migrated.close)
        self.assertEqual(migrated.list_tags(), [Tag(id=1, name="Work", hotkey=None)])
        migrated.set_tag_hotkey(1, "w")
        migrated.set_tag_hotkey(None, "u")
        self.assertEqual(migrated.tag_hotkeys(), {"W": 1, "U": None})
        self.assertTrue(migrated.undo())
        self.assertTrue(migrated.undo())
        self.assertEqual(migrated.tag_hotkeys(), {})

    def test_every_task_has_one_tag_and_untagged_is_the_default(self) -> None:
        work = self.store.create_tag("Work")
        home = self.store.create_tag("Home")
        plain = self.store.create_task("Plain", created_at=NOW)
        tagged = self.store.create_task("Tagged", created_at=NOW, tag_id=work.id)
        self.assertIsNone(plain.tag_id)
        self.assertEqual(tagged.tag_id, work.id)

        # An edit leaves the tag alone unless it names one; None means untagged.
        self.assertEqual(self.store.update_task(tagged.id, "Tagged", "", NOW).tag_id, work.id)
        self.assertEqual(self.store.update_task(tagged.id, "Tagged", "", NOW, tag_id=KEEP).tag_id, work.id)
        self.assertEqual(self.store.update_task(tagged.id, "Tagged", "", NOW, tag_id=home.id).tag_id, home.id)
        self.assertIsNone(self.store.update_task(tagged.id, "Tagged", "", NOW, tag_id=None).tag_id)

        self.store.set_tag(plain.id, home.id)
        self.assertEqual(self.store.get_task(plain.id).tag_id, home.id)
        self.store.set_tag(plain.id, None)
        self.assertIsNone(self.store.get_task(plain.id).tag_id)

        missing_tag = home.id + 100
        with self.assertRaises(ValueError):
            self.store.set_tag(plain.id, missing_tag)
        with self.assertRaises(ValueError):
            self.store.create_task("Bad tag", tag_id=missing_tag)
        with self.assertRaises(ValueError):
            self.store.update_task(plain.id, "Plain", "", NOW, tag_id=missing_tag)
        self.store.complete_task(tagged.id, NOW)
        with self.assertRaises(ValueError):
            self.store.set_tag(tagged.id, work.id)

    def test_deleting_a_tag_leaves_its_tasks_untagged_and_undo_restores_both(self) -> None:
        work = self.store.create_tag("Work")
        start = NOW - timedelta(hours=1)
        open_task = self.store.create_task("Open", created_at=NOW, tag_id=work.id)
        closed_task = self.store.create_task("Closed", created_at=NOW, tag_id=work.id)
        self.store.complete_task(closed_task.id, NOW)
        series = self.store.create_task(
            "Series", repeat_interval_seconds=3_600, repeat_start_at=start, created_at=start
        )
        self.store.set_tag(series.id, work.id, occurrence_at=start)

        self.store.delete_tag(work.id)

        self.assertEqual(self.store.list_tags(), [])
        self.assertIsNone(self.store.get_task(open_task.id).tag_id)
        self.assertIsNone(self.store.get_task(closed_task.id).tag_id)
        self.assertEqual([task.tag_id for task in self.store.list_visible(NOW)], [None, None])

        self.assertTrue(self.store.undo())
        self.assertEqual(self.store.list_tags(), [work])
        self.assertEqual(self.store.get_task(open_task.id).tag_id, work.id)
        self.assertEqual(self.store.get_task(closed_task.id).tag_id, work.id)
        occurrence = next(task for task in self.store.list_visible(NOW) if task.id == series.id)
        self.assertEqual(occurrence.tag_id, work.id)
        self.assertTrue(self.store.redo())
        self.assertEqual(self.store.list_tags(), [])

    def test_repeating_occurrences_start_with_the_series_tag_and_are_tagged_separately(self) -> None:
        work = self.store.create_tag("Work")
        home = self.store.create_tag("Home")
        start = NOW - timedelta(hours=2)
        hour = timedelta(hours=1)
        series = self.store.create_task(
            "Series", repeat_interval_seconds=3_600, repeat_start_at=start, created_at=start, tag_id=work.id
        )

        def occurrence_tags() -> dict[datetime, object]:
            listed = self.store.list_visible(NOW, show_successors=True)
            return {task.occurrence_at: task.tag_id for task in listed}

        # Every occurrence starts with the series' default tag.
        self.assertEqual(occurrence_tags(), {start: work.id, start + hour: work.id, start + 2 * hour: work.id})

        # Tagging one occurrence changes that occurrence only.
        self.store.set_tag(series.id, home.id, occurrence_at=start + hour)
        self.store.set_tag(series.id, None, occurrence_at=start + 2 * hour)
        self.assertEqual(occurrence_tags(), {start: work.id, start + hour: home.id, start + 2 * hour: None})
        self.assertEqual(self.store.get_task(series.id).tag_id, work.id)

        # A new default reaches the occurrences that were not tagged themselves.
        self.store.set_tag(series.id, home.id)
        self.assertEqual(occurrence_tags(), {start: home.id, start + hour: home.id, start + 2 * hour: None})
        self.store.update_task(
            series.id, "Series", "", start, repeat_interval_seconds=3_600, repeat_start_at=start, tag_id=None
        )
        self.assertEqual(occurrence_tags(), {start: None, start + hour: home.id, start + 2 * hour: None})

        # A closed occurrence keeps the tag it had.
        self.store.complete_task(series.id, NOW, occurrence_at=start)
        self.store.delete_occurrence(series.id, start + hour, NOW)
        self.assertEqual([task.tag_id for task in self.store.list_completed_since(start)], [None])
        closed = [task for task in self.store.list_visible(NOW, recent_closed_since=start) if not task.is_active]
        self.assertEqual([(task.occurrence_at, task.tag_id) for task in closed], [(start + hour, home.id)])

    def test_tag_history_records_when_and_how_each_tag_change_happened(self) -> None:
        work = self.store.create_tag("Work")
        home = self.store.create_tag("Home")
        task = self.store.create_task("Tracked", created_at=NOW, tag_id=work.id)
        hour = timedelta(hours=1)
        # Creating a task with a tag is its starting point, not a change.
        self.assertEqual(self.store.tag_history(task.id), [])

        self.store.set_tag(task.id, home.id, at=NOW + hour)
        self.store.set_tag(task.id, home.id, at=NOW + 2 * hour)  # Same tag: nothing happened.
        self.store.set_tag(task.id, None, at=NOW + 3 * hour)
        self.store.update_task(task.id, "Tracked", "", NOW)  # Tag left alone.
        self.store.update_task(task.id, "Tracked", "", NOW, tag_id=KEEP)
        self.store.update_task(task.id, "Tracked", "", NOW, tag_id=None)  # Already untagged.

        self.assertEqual(
            self.store.tag_history(task.id),
            [
                TagChange(task.id, None, NOW + hour, work.id, "Work", home.id, "Home", TAG_ASSIGNED),
                TagChange(task.id, None, NOW + 3 * hour, home.id, "Home", None, None, TAG_ASSIGNED),
            ],
        )

        # A tag chosen in the edit form is recorded like one chosen on the row.
        self.store.update_task(task.id, "Tracked", "", NOW, tag_id=work.id)
        latest = self.store.tag_history(task.id)[-1]
        self.assertEqual(
            (latest.from_tag_name, latest.to_tag_id, latest.to_tag_name, latest.cause),
            (None, work.id, "Work", TAG_ASSIGNED),
        )
        self.assertGreater(latest.changed_at, NOW + 3 * hour)

        # Undoing a change takes its history entry with it; redoing restores it.
        self.assertTrue(self.store.undo())
        self.assertEqual(len(self.store.tag_history(task.id)), 2)
        self.assertTrue(self.store.redo())
        self.assertEqual(len(self.store.tag_history(task.id)), 3)
        # Other tasks' histories are separate.
        self.assertEqual(self.store.tag_history(self.store.create_task("Other", created_at=NOW).id), [])

    def test_tag_history_keeps_a_deleted_tags_name_and_notes_the_deletion(self) -> None:
        work = self.store.create_tag("Work")
        home = self.store.create_tag("Home")
        hour = timedelta(hours=1)
        moved = self.store.create_task("Moved from Work to Home", created_at=NOW, tag_id=work.id)
        closed = self.store.create_task("Closed with Home", created_at=NOW, tag_id=home.id)
        bystander = self.store.create_task("Stays on Work", created_at=NOW, tag_id=work.id)
        self.store.set_tag(moved.id, home.id, at=NOW + hour)
        self.store.complete_task(closed.id, NOW + hour)

        self.store.delete_tag(home.id, at=NOW + 2 * hour)

        # The earlier entry still names the tag, but no longer points at its
        # id, which a later tag could be given.
        self.assertEqual(
            self.store.tag_history(moved.id),
            [
                TagChange(moved.id, None, NOW + hour, work.id, "Work", None, "Home", TAG_ASSIGNED),
                TagChange(moved.id, None, NOW + 2 * hour, None, "Home", None, None, TAG_DELETED),
            ],
        )
        # Closed tasks lose the tag too, so they get the entry as well.
        self.assertEqual(
            self.store.tag_history(closed.id),
            [TagChange(closed.id, None, NOW + 2 * hour, None, "Home", None, None, TAG_DELETED)],
        )
        self.assertEqual(self.store.tag_history(bystander.id), [])

        reused = self.store.create_tag("Garden")
        self.assertEqual(reused.id, home.id)  # SQLite reuses the freed id, hence the care above.
        self.assertEqual(self.store.tag_history(moved.id)[0].to_tag_name, "Home")

        self.store.delete_tag(reused.id)
        self.assertTrue(self.store.undo())
        self.assertTrue(self.store.undo())
        self.assertTrue(self.store.undo())
        # Back before Home was deleted: its entries point at the tag again.
        self.assertEqual(len(self.store.tag_history(moved.id)), 1)
        self.assertEqual(self.store.tag_history(moved.id)[0].to_tag_id, home.id)
        self.assertEqual(self.store.tag_history(closed.id), [])

    def test_tag_history_of_a_repeating_occurrence_follows_the_tag_it_actually_had(self) -> None:
        work = self.store.create_tag("Work")
        home = self.store.create_tag("Home")
        garden = self.store.create_tag("Garden")
        start = NOW - timedelta(hours=2)
        hour = timedelta(hours=1)
        series = self.store.create_task(
            "Series", repeat_interval_seconds=3_600, repeat_start_at=start, created_at=start
        )

        self.store.set_tag(series.id, work.id, at=NOW + hour)  # Series default.
        # Picking the tag an occurrence already shows does not set it apart.
        self.store.set_tag(series.id, work.id, occurrence_at=start, at=NOW + 2 * hour)
        self.store.set_tag(series.id, home.id, occurrence_at=start + hour, at=NOW + 3 * hour)
        self.store.set_tag(series.id, garden.id, at=NOW + 4 * hour)  # Default again.
        self.store.set_tag(series.id, None, occurrence_at=start + hour, at=NOW + 5 * hour)

        def summary(occurrence_at: object = None) -> list[tuple[object, ...]]:
            changes = self.store.tag_history(series.id, occurrence_at=occurrence_at)  # type: ignore[arg-type]
            return [
                (change.occurrence_at, change.changed_at - NOW, change.from_tag_name, change.to_tag_name)
                for change in changes
            ]

        # The series' own history is the history of its default tag.
        self.assertEqual(summary(), [(None, hour, None, "Work"), (None, 4 * hour, "Work", "Garden")])
        # The first occurrence never got its own tag, so it followed both.
        self.assertEqual(summary(start), summary())
        current = {task.occurrence_at: task.tag_id for task in self.store.list_visible(NOW, show_successors=True)}
        self.assertEqual(current[start], garden.id)
        # The second followed the default until it was tagged on its own;
        # the later change of the default passed it by.
        self.assertEqual(
            summary(start + hour),
            [
                (None, hour, None, "Work"),
                (start + hour, 3 * hour, "Work", "Home"),
                (start + hour, 5 * hour, "Home", None),
            ],
        )

        # Deleting a tag reaches defaults and individually tagged occurrences.
        self.store.set_tag(series.id, home.id, occurrence_at=start + hour, at=NOW + 6 * hour)
        self.store.delete_tag(home.id, at=NOW + 7 * hour)
        self.store.delete_tag(garden.id, at=NOW + 8 * hour)
        self.assertEqual(summary(start + hour)[-1], (start + hour, 7 * hour, "Home", None))
        self.assertEqual(summary()[-1], (None, 8 * hour, "Garden", None))
        self.assertEqual(self.store.tag_history(series.id)[-1].cause, TAG_DELETED)

    def test_tag_filter_hides_other_tags_except_tasks_that_are_due(self) -> None:
        work = self.store.create_tag("Work")
        home = self.store.create_tag("Home")
        created = NOW - timedelta(days=1)
        untagged = self.store.create_task("Untagged", created_at=created)
        work_task = self.store.create_task("Work task", created_at=created, tag_id=work.id)
        home_task = self.store.create_task("Home task", created_at=created, tag_id=home.id)
        due_later = self.store.create_task(
            "Home, due later", created_at=created, tag_id=home.id, due_at=NOW + timedelta(hours=1)
        )
        due_now = self.store.create_task("Home, due now", created_at=created, tag_id=home.id, due_at=NOW)
        closed_due = self.store.create_task("Home, closed", created_at=created, tag_id=home.id, due_at=NOW)
        self.store.complete_task(closed_due.id, NOW)

        def shown(tag_ids: object, at: datetime = NOW) -> list[str]:
            listed = self.store.list_visible(at, tag_ids=tag_ids, recent_closed_since=created)  # type: ignore[arg-type]
            return [task.title for task in listed]

        everything = ["Untagged", "Work task", "Home task", "Home, due later", "Home, due now", "Home, closed"]
        self.assertEqual(shown(None), everything)
        self.assertEqual(shown({None, work.id, home.id}), everything)
        # Home is filtered out, but the open task that is due stays; the
        # closed one has nothing left to be late for.
        self.assertEqual(shown({work.id}), ["Work task", "Home, due now"])
        self.assertEqual(shown({None}), ["Untagged", "Home, due now"])
        self.assertEqual(shown(set()), ["Home, due now"])
        self.assertEqual(shown({home.id}), ["Home task", "Home, due later", "Home, due now", "Home, closed"])
        # Once the later due date arrives, that task comes back as well.
        self.assertEqual(
            shown({work.id}, NOW + timedelta(hours=1)), ["Work task", "Home, due later", "Home, due now"]
        )
        self.assertEqual({untagged.tag_id, work_task.tag_id, home_task.tag_id, due_later.tag_id, due_now.tag_id},
                         {None, work.id, home.id})

    def test_tag_filter_hides_the_subtasks_of_a_hidden_task(self) -> None:
        work = self.store.create_tag("Work")
        home = self.store.create_tag("Home")
        minute = timedelta(minutes=1)
        created = NOW - timedelta(days=1)

        def add(title: str, order: int, tag: Optional[Tag], parent: object = None, **more: object) -> int:
            return self.store.create_task(
                title,
                created_at=created + order * minute,
                tag_id=tag.id if tag is not None else None,
                parent_id=parent,  # type: ignore[arg-type]
                **more,  # type: ignore[arg-type]
            ).id

        kitchen = add("Kitchen", 0, home)
        add("Kitchen: paint", 1, work, kitchen)
        tiles = add("Kitchen: tiles", 2, home, kitchen)
        add("Kitchen: tiles: grout", 3, work, tiles)
        invoice = add("Kitchen: pay invoice", 4, home, kitchen, due_at=NOW)
        add("Kitchen: pay invoice: find it", 5, work, invoice)
        add("Kitchen: pay invoice: file it", 6, home, invoice)
        report = add("Report", 7, work)
        add("Report: draft", 8, work, report)
        add("Report: buy coffee", 9, home, report)
        closed = add("Kitchen: measured", 10, work, kitchen)
        self.store.complete_task(closed, NOW)

        def shown(tag_ids: object, **more: object) -> list[tuple[str, int]]:
            listed = self.store.list_visible(NOW, tag_ids=tag_ids, recent_closed_since=created, **more)  # type: ignore[arg-type]
            return [(task.title, task.depth) for task in listed]

        # No filter: everything, nested as usual.
        self.assertEqual(len(shown(None)), 11)
        self.assertEqual(shown(None)[:2], [("Kitchen", 0), ("Kitchen: paint", 1)])
        # Showing Work hides Kitchen (Home), and with it every subtask below
        # it, the Work ones and the closed one included. The invoice is due,
        # so it stays, at the margin now that its parent is gone, and its own
        # subtasks are judged by their own tags again.
        self.assertEqual(
            shown({work.id}),
            [
                ("Kitchen: pay invoice", 0),
                ("Kitchen: pay invoice: find it", 1),
                ("Report", 0),
                ("Report: draft", 1),
            ],
        )
        # Showing Home: a subtask with another tag is hidden by its own tag,
        # and nothing below a hidden subtask is shown.
        self.assertEqual(
            shown({home.id}),
            [
                ("Kitchen", 0),
                ("Kitchen: tiles", 1),
                ("Kitchen: pay invoice", 1),
                ("Kitchen: pay invoice: file it", 2),
            ],
        )
        # Nothing shown at all: only what is due.
        self.assertEqual(shown(set()), [("Kitchen: pay invoice", 0)])
        # The energy filter still works alongside.
        self.assertEqual(shown({work.id}, low_energy=True), [])
        self.assertEqual(len(shown({work.id}, low_energy=False)), 4)

        # A parent that is due is shown, so its subtasks are not hidden with it.
        self.store.update_task(kitchen, "Kitchen", "", created, due_at=NOW)
        self.assertEqual(
            shown({work.id}),
            [
                ("Kitchen", 0),
                ("Kitchen: paint", 1),
                ("Kitchen: pay invoice", 1),
                ("Kitchen: pay invoice: find it", 2),
                ("Report", 0),
                ("Report: draft", 1),
                ("Kitchen: measured", 0),
            ],
        )

    def test_tasks_can_be_moved_among_the_tasks_that_share_their_parent(self) -> None:
        minute = timedelta(minutes=1)
        created = NOW - timedelta(days=1)

        def add(title: str, order: int, parent: object = None, **more: object) -> int:
            return self.store.create_task(
                title, created_at=created + order * minute, parent_id=parent, **more  # type: ignore[arg-type]
            ).id

        a = add("A", 0)
        a1 = add("A1", 1, a)
        a2 = add("A2", 2, a)
        a3 = add("A3", 3, a)
        b = add("B", 4)
        c = add("C", 5)
        later = add("Deferred", 6, defer_at=NOW + timedelta(days=1))

        def shown(at: datetime = NOW) -> list[str]:
            return [("  " * task.depth) + task.title for task in self.store.list_visible(at)]

        # Never moved: creation order, as before.
        self.assertEqual(shown(), ["A", "  A1", "  A2", "  A3", "B", "C"])
        self.assertIsNone(self.store.get_task(a).position)

        # A parent moves with its subtasks.
        self.assertTrue(self.store.move_task(a, c))
        self.assertEqual(shown(), ["B", "A", "  A1", "  A2", "  A3", "C"])
        # Left out, the target is the end.
        self.assertTrue(self.store.move_task(b))
        self.assertEqual(shown(), ["A", "  A1", "  A2", "  A3", "C", "Deferred"][:5] + ["B"])
        # Subtasks are reordered among themselves.
        self.assertTrue(self.store.move_task(a3, a1))
        self.assertTrue(self.store.move_task(a1))
        self.assertEqual(shown(), ["A", "  A3", "  A2", "  A1", "C", "B"])

        # Moving a task to where it already is changes nothing and is not an
        # undo step.
        self.assertFalse(self.store.move_task(b))
        self.assertFalse(self.store.move_task(a3, a2))
        self.assertFalse(self.store.move_task(a, c))
        # A task hidden for now keeps its place in the order: it was last
        # before B went to the end, so it now sits between C and B.
        self.assertEqual(
            shown(NOW + timedelta(days=2)), ["A", "  A3", "  A2", "  A1", "C", "Deferred", "B"]
        )
        self.assertTrue(self.store.move_task(later, a))

        # Not across parents, not before itself, and not a closed task.
        for task_id, target in ((a1, b), (b, a1), (b, b), (b, 999)):
            with self.subTest(task=task_id, target=target), self.assertRaises(ValueError):
                self.store.move_task(task_id, target)
        self.store.complete_task(c, NOW)
        with self.assertRaisesRegex(ValueError, "Only active tasks"):
            self.store.move_task(c)
        with self.assertRaises(ValueError):
            self.store.move_task(b, c)

        # New tasks go after the placed ones. So does a task given another
        # parent: its old place means nothing there, so it joins the tasks
        # that were never placed, which are in creation order.
        d = add("D", 7)
        a4 = add("A4", 8, a)
        self.assertEqual(shown(), ["A", "  A3", "  A2", "  A1", "  A4", "B", "D"])
        self.store.update_task(a3, "A3", "", created, parent_id=None)
        self.assertEqual(shown(), ["A", "  A2", "  A1", "  A4", "B", "A3", "D"])
        self.store.update_task(b, "B", "", created, parent_id=a)
        self.assertEqual(shown(), ["A", "  A2", "  A1", "  B", "  A4", "A3", "D"])
        # An edit that leaves the parent alone leaves the place alone.
        self.store.update_task(a2, "A2 renamed", "", created, parent_id=a)
        self.assertEqual(shown()[1:3], ["  A2 renamed", "  A1"])

        # Each move is one undo step.
        self.assertTrue(self.store.move_task(d, a))
        self.assertEqual(shown()[0], "D")
        self.assertTrue(self.store.undo())
        self.assertEqual(shown()[0], "A")
        self.assertTrue(self.store.redo())
        self.assertEqual(shown()[0], "D")
        self.assertEqual({a4, d} & {task.id for task in self.store.list_visible(NOW)}, {a4, d})

    def test_a_repeating_series_moves_as_a_whole(self) -> None:
        created = NOW - timedelta(days=1)
        first = self.store.create_task("First", created_at=created)
        series = self.store.create_task(
            "Hourly",
            created_at=created + timedelta(minutes=1),
            repeat_interval_seconds=3_600,
            repeat_start_at=NOW - timedelta(hours=1, minutes=30),
        )
        last = self.store.create_task("Last", created_at=created + timedelta(minutes=2))

        def shown() -> list[str]:
            return [task.title for task in self.store.list_visible(NOW, show_successors=True)]

        self.assertEqual(shown(), ["First", "Hourly", "Hourly", "Last"])
        self.assertTrue(self.store.move_task(series.id, first.id))
        self.assertEqual(shown(), ["Hourly", "Hourly", "First", "Last"])
        occurrences = [
            task.occurrence_at
            for task in self.store.list_visible(NOW, show_successors=True)
            if task.id == series.id
        ]
        self.assertEqual(len(occurrences), 2)
        self.assertEqual(occurrences, sorted(occurrences))  # Still oldest first.
        self.assertTrue(self.store.move_task(last.id, series.id))
        self.assertEqual(shown(), ["Last", "Hourly", "Hourly", "First"])

    def test_tags_can_be_put_in_any_order(self) -> None:
        work = self.store.create_tag("Work")
        home = self.store.create_tag("Home")
        garden = self.store.create_tag("Garden")

        def names() -> list[str]:
            return [tag.name for tag in self.store.list_tags()]

        self.assertEqual(names(), ["Garden", "Home", "Work"])  # Alphabetical until moved.
        self.assertFalse(self.store.reorder_tags([garden.id, home.id, work.id]))
        self.assertTrue(self.store.reorder_tags([work.id, garden.id, home.id]))
        self.assertEqual(names(), ["Work", "Garden", "Home"])

        # Tags made after that go to the end, alphabetically among themselves.
        self.store.create_tag("Zoo")
        errands = self.store.create_tag("Errands")
        self.assertEqual(names(), ["Work", "Garden", "Home", "Errands", "Zoo"])

        for bad_order in ([work.id], [work.id, work.id, garden.id, home.id, errands.id], [*range(900, 905)]):
            with self.subTest(order=bad_order), self.assertRaisesRegex(ValueError, "every tag exactly once"):
                self.store.reorder_tags(bad_order)

        # Deleting a tag leaves the others in order; undo restores the order.
        self.store.delete_tag(garden.id)
        self.assertEqual(names(), ["Work", "Home", "Errands", "Zoo"])
        self.assertTrue(self.store.reorder_tags([tag.id for tag in reversed(self.store.list_tags())]))
        self.assertEqual(names(), ["Zoo", "Errands", "Home", "Work"])
        self.assertTrue(self.store.undo())
        self.assertEqual(names(), ["Work", "Home", "Errands", "Zoo"])
        # Hotkeys and names are untouched by reordering.
        self.store.set_tag_hotkey(work.id, "w")
        self.store.reorder_tags([home.id, work.id, errands.id, self.store.list_tags()[-1].id])
        self.assertEqual([(tag.name, tag.hotkey) for tag in self.store.list_tags()][:2], [("Home", None), ("Work", "W")])

    def test_next_deferred_time_ignores_closed_and_already_visible_tasks(self) -> None:
        visible = self.store.create_task("Visible", created_at=NOW)
        first_future = self.store.create_task("First future", defer_at=NOW + timedelta(minutes=2), created_at=NOW)
        closed_future = self.store.create_task("Closed future", defer_at=NOW + timedelta(minutes=1), created_at=NOW)
        self.store.complete_task(closed_future.id, NOW)

        self.assertEqual(self.store.next_deferred_at(NOW), first_future.defer_at)
        self.assertNotEqual(self.store.next_deferred_at(NOW), visible.defer_at)

    def test_complete_and_delete_preserve_records_but_hide_them(self) -> None:
        complete = self.store.create_task("Complete", created_at=NOW)
        deleted = self.store.create_task("Delete", created_at=NOW)

        self.store.complete_task(complete.id, NOW + timedelta(minutes=1))
        self.store.delete_task(deleted.id, NOW + timedelta(minutes=2))

        self.assertEqual(self.store.list_visible(NOW + timedelta(days=1)), [])
        self.assertEqual(self.store.get_task(complete.id).completed_at, NOW + timedelta(minutes=1))
        self.assertEqual(self.store.get_task(deleted.id).deleted_at, NOW + timedelta(minutes=2))

    def test_completed_history_includes_repeating_occurrences_but_not_deleted_tasks(self) -> None:
        normal = self.store.create_task("Normal", created_at=NOW)
        deleted = self.store.create_task("Deleted", created_at=NOW)
        series = self.store.create_task(
            "Recurring",
            repeat_interval_seconds=3_600,
            repeat_start_at=NOW,
            created_at=NOW,
        )
        self.store.complete_task(normal.id, NOW + timedelta(minutes=1))
        self.store.delete_task(deleted.id, NOW + timedelta(minutes=2))
        self.store.complete_task(series.id, NOW + timedelta(minutes=3), occurrence_at=NOW)

        completed = self.store.list_completed_since(NOW)

        self.assertEqual([task.title for task in completed], ["Recurring", "Normal"])
        self.assertEqual(completed[0].occurrence_at, NOW)
        self.assertEqual(completed[0].completed_at, NOW + timedelta(minutes=3))

    def test_daily_stars_toggle_per_task_or_occurrence_and_reset_on_a_new_date(self) -> None:
        day = date(2026, 8, 21)
        task = self.store.create_task("Daily star", created_at=NOW)
        series = self.store.create_task(
            "Recurring star",
            repeat_interval_seconds=3_600,
            repeat_start_at=NOW,
            created_at=NOW,
        )

        self.assertTrue(self.store.toggle_star(task.id, on_date=day))
        self.assertTrue(self.store.is_starred(task.id, on_date=day))
        self.assertFalse(self.store.toggle_star(task.id, on_date=day))
        self.assertFalse(self.store.is_starred(task.id, on_date=day))

        self.assertTrue(self.store.toggle_star(series.id, occurrence_at=NOW, on_date=day))
        self.assertTrue(self.store.is_starred(series.id, occurrence_at=NOW, on_date=day))
        self.assertFalse(self.store.is_starred(series.id, occurrence_at=NOW + timedelta(hours=1), on_date=day))
        self.assertFalse(self.store.is_starred(series.id, occurrence_at=NOW, on_date=day + timedelta(days=1)))

    def test_closed_tasks_cannot_be_edited_or_closed_again(self) -> None:
        task = self.store.create_task("One-shot", created_at=NOW)
        self.store.complete_task(task.id, NOW)

        with self.assertRaises(ValueError):
            self.store.update_task(task.id, "Changed", "", NOW)
        with self.assertRaises(ValueError):
            self.store.delete_task(task.id, NOW)

    def test_repeating_task_materializes_due_occurrences_and_completes_one_at_a_time(self) -> None:
        series = self.store.create_task(
            "Drink water",
            repeat_interval_seconds=3_600,
            repeat_start_at=NOW - timedelta(hours=2),
            created_at=NOW - timedelta(hours=3),
        )

        visible = self.store.list_visible(NOW)
        self.assertEqual([task.occurrence_at for task in visible], [NOW - timedelta(hours=2)])
        self.assertTrue(all(task.id == series.id and task.is_repeating for task in visible))

        successors = self.store.list_visible(NOW, show_successors=True)
        self.assertEqual([task.occurrence_at for task in successors], [
            NOW - timedelta(hours=2),
            NOW - timedelta(hours=1),
            NOW,
        ])
        self.assertEqual(successors[1].occurrence_predecessor_at, NOW - timedelta(hours=2))

        self.store.complete_task(series.id, NOW, occurrence_at=visible[0].occurrence_at)
        remaining = self.store.list_visible(NOW)
        self.assertEqual([task.occurrence_at for task in remaining], [NOW - timedelta(hours=1)])

    def test_deleting_a_repeating_occurrence_keeps_the_series_and_unblocks_the_next(self) -> None:
        series = self.store.create_task(
            "Medication",
            repeat_interval_seconds=3_600,
            repeat_start_at=NOW - timedelta(hours=2),
            created_at=NOW - timedelta(hours=3),
        )
        first = self.store.list_visible(NOW)[0]

        deleted = self.store.delete_occurrence(series.id, first.occurrence_at, at=NOW)
        self.assertEqual(deleted.deleted_at, NOW)
        self.assertTrue(self.store.get_task(series.id).is_active)
        self.assertEqual(
            [task.occurrence_at for task in self.store.list_visible(NOW)],
            [NOW - timedelta(hours=1)],
        )
        recent = self.store.list_visible(NOW, recent_closed_since=NOW - timedelta(minutes=1))
        self.assertTrue(any(task.occurrence_at == first.occurrence_at and task.deleted_at == NOW for task in recent))

        self.assertTrue(self.store.undo())
        self.assertEqual([task.occurrence_at for task in self.store.list_visible(NOW)], [first.occurrence_at])
        self.assertTrue(self.store.redo())
        self.assertEqual([task.occurrence_at for task in self.store.list_visible(NOW)], [NOW - timedelta(hours=1)])

        self.store.delete_task(series.id, NOW)
        self.assertEqual(self.store.list_visible(NOW), [])

    def test_deferring_one_repeating_occurrence_preserves_the_series_schedule(self) -> None:
        series = self.store.create_task(
            "Water plants",
            repeat_interval_seconds=3_600,
            repeat_start_at=NOW - timedelta(hours=2),
            created_at=NOW - timedelta(hours=3),
        )
        occurrence = self.store.list_visible(NOW)[-1]
        target = NOW + timedelta(minutes=30)

        self.store.defer_task(series.id, target, occurrence_at=occurrence.occurrence_at)

        self.assertEqual(self.store.get_task(series.id).repeat_start_at, NOW - timedelta(hours=2))
        self.assertEqual(self.store.list_visible(NOW), [])
        self.assertEqual(self.store.next_deferred_at(NOW), target)
        moved = self.store.list_visible(target)
        self.assertEqual([task.occurrence_at for task in moved], [NOW - timedelta(hours=2)])
        self.assertEqual(moved[0].defer_at, target)

        self.assertTrue(self.store.undo())
        self.assertEqual([task.occurrence_at for task in self.store.list_visible(NOW)], [NOW - timedelta(hours=2)])
        self.assertTrue(self.store.redo())
        self.assertEqual(self.store.list_visible(NOW), [])

    def test_editing_or_deleting_a_repeating_occurrence_changes_the_whole_series(self) -> None:
        series = self.store.create_task(
            "Old title",
            repeat_interval_seconds=60,
            repeat_start_at=NOW - timedelta(minutes=1),
            created_at=NOW - timedelta(minutes=2),
        )
        occurrence = self.store.list_visible(NOW)[0]
        self.store.update_task(
            occurrence.id,
            "New title",
            "Series notes",
            NOW - timedelta(minutes=1),
            repeat_interval_seconds=60,
            repeat_start_at=NOW - timedelta(minutes=1),
        )

        self.assertEqual({task.title for task in self.store.list_visible(NOW)}, {"New title"})
        self.assertEqual({task.notes for task in self.store.list_visible(NOW)}, {"Series notes"})
        self.store.delete_task(series.id, NOW)
        self.assertEqual(self.store.list_visible(NOW + timedelta(days=1)), [])

    def test_repeating_series_contributes_its_next_occurrence_to_refresh_schedule(self) -> None:
        self.store.create_task(
            "Future series",
            repeat_interval_seconds=3_600,
            repeat_start_at=NOW - timedelta(minutes=30),
            created_at=NOW,
        )

        self.assertEqual(self.store.next_deferred_at(NOW), NOW + timedelta(minutes=30))

    def test_occurrence_closed_out_of_turn_leaves_an_open_one_on_each_side(self) -> None:
        start = NOW - timedelta(hours=3)
        series = self.store.create_task(
            "Stretch", repeat_interval_seconds=3_600, repeat_start_at=start, created_at=start
        )
        # Show successor tasks lets a later occurrence be closed first.
        self.store.complete_task(series.id, NOW, occurrence_at=start + timedelta(hours=1))

        # The first occurrence is still open, and the third now follows a
        # closed one, so both are shown; the fourth waits for the third.
        visible = self.store.list_visible(NOW)
        self.assertEqual([task.occurrence_at for task in visible], [start, start + timedelta(hours=2)])
        self.assertEqual(
            [task.occurrence_predecessor_at for task in visible], [None, start + timedelta(hours=1)]
        )
        successors = self.store.list_visible(NOW, show_successors=True)
        self.assertEqual(
            [task.occurrence_at for task in successors],
            [start, start + timedelta(hours=2), start + timedelta(hours=3)],
        )

    def test_old_series_with_a_short_interval_lists_only_its_next_occurrence(self) -> None:
        # Ten years of one-second occurrences is over 300 million of them.
        # Listing has to work from the stored rows; visiting each occurrence
        # would not finish in any reasonable time.
        start = NOW - timedelta(days=3_650)
        second = timedelta(seconds=1)
        series = self.store.create_task(
            "Breathe", repeat_interval_seconds=1, repeat_start_at=start, created_at=start
        )

        self.assertEqual([task.occurrence_at for task in self.store.list_visible(NOW)], [start])

        self.store.complete_task(series.id, NOW, occurrence_at=start)
        self.store.delete_occurrence(series.id, start + second, NOW)
        visible = self.store.list_visible(NOW)
        self.assertEqual([task.occurrence_at for task in visible], [start + 2 * second])
        self.assertEqual(visible[0].occurrence_predecessor_at, start + second)

        # Deferring the next occurrence hides it without letting a later one
        # jump the queue, and the refresh timer is aimed at its new time.
        self.store.defer_task(series.id, NOW + timedelta(minutes=5), occurrence_at=start + 2 * second)
        self.assertEqual(self.store.list_visible(NOW), [])
        self.assertEqual(self.store.next_deferred_at(NOW), NOW + second)
        self.assertEqual(
            [task.occurrence_at for task in self.store.list_visible(NOW + timedelta(minutes=5))],
            [start + 2 * second],
        )

    def test_rows_left_by_a_schedule_edit_only_count_where_they_fit_the_new_schedule(self) -> None:
        start = NOW - timedelta(hours=4)
        series = self.store.create_task(
            "Water plants", repeat_interval_seconds=3_600, repeat_start_at=start, created_at=start
        )
        self.store.complete_task(series.id, NOW, occurrence_at=start)
        self.store.complete_task(series.id, NOW, occurrence_at=start + timedelta(hours=1))

        # Moving the start by a whole interval keeps the old second occurrence
        # on the schedule, where it is now the first and is already closed.
        self.store.update_task(
            series.id, "Water plants", "", start,
            repeat_interval_seconds=3_600, repeat_start_at=start + timedelta(hours=1),
        )
        self.assertEqual(
            [task.occurrence_at for task in self.store.list_visible(NOW)], [start + timedelta(hours=2)]
        )

        # Moving it by half an interval leaves no stored row on the schedule,
        # so the series starts again from its first occurrence.
        self.store.update_task(
            series.id, "Water plants", "", start,
            repeat_interval_seconds=3_600, repeat_start_at=start + timedelta(minutes=30),
        )
        self.assertEqual(
            [task.occurrence_at for task in self.store.list_visible(NOW)], [start + timedelta(minutes=30)]
        )

    def test_occurrence_listing_matches_a_walk_over_every_occurrence(self) -> None:
        # Drive several series through a long random history of completions,
        # deletions, deferrals and schedule edits, mirroring each accepted
        # action in plain sets and dicts. After every action the store's
        # listing must equal the occurrence-by-occurrence walk over that
        # mirror, at past, present and future view times, in both modes.
        rng = random.Random(20261231)
        created = NOW - timedelta(days=30)
        series_models = []
        for number in range(4):
            start = NOW + timedelta(minutes=rng.randint(-600, 60), microseconds=rng.choice([0, 250_000]))
            interval = timedelta(minutes=rng.choice([30, 60, 90]))
            task = self.store.create_task(
                f"Series {number}",
                repeat_interval_seconds=int(interval.total_seconds()),
                repeat_start_at=start,
                created_at=created,
            )
            series_models.append(
                {"id": task.id, "start": start, "interval": interval, "completed": set(), "deleted": {}, "deferred": {}}
            )

        comparisons = 0
        for step in range(120):
            model = rng.choice(series_models)
            start, interval = model["start"], model["interval"]
            occurrence = start + interval * rng.randint(0, 24)
            moment = start + interval * rng.uniform(-1, 26)
            action = rng.random()
            if action < 0.40:
                if occurrence in model["deleted"]:
                    with self.assertRaises(ValueError):
                        self.store.complete_task(model["id"], moment, occurrence_at=occurrence)
                else:
                    self.store.complete_task(model["id"], moment, occurrence_at=occurrence)
                    model["completed"].add(occurrence)
                    model["deferred"].pop(occurrence, None)
            elif action < 0.65:
                if occurrence in model["completed"] or occurrence in model["deleted"]:
                    with self.assertRaises(ValueError):
                        self.store.delete_occurrence(model["id"], occurrence, moment)
                else:
                    self.store.delete_occurrence(model["id"], occurrence, moment)
                    model["deleted"][occurrence] = moment
                    model["deferred"].pop(occurrence, None)
            elif action < 0.92:
                self.store.defer_task(model["id"], moment, occurrence_at=occurrence)
                model["deferred"][occurrence] = moment
            else:
                # Edit the schedule. Rows stored for the old schedule stay in
                # the database and matter only where they land on the new one.
                model["start"] = start + rng.choice([timedelta(0), interval, -interval, timedelta(seconds=13)])
                model["interval"] = rng.choice([interval, timedelta(minutes=45), timedelta(hours=2)])
                self.store.update_task(
                    model["id"], f"Series edited at step {step}", "", model["start"],
                    repeat_interval_seconds=int(model["interval"].total_seconds()),
                    repeat_start_at=model["start"],
                )

            view_times = [
                model["start"] - timedelta(seconds=1),
                model["start"],
                model["start"] + model["interval"] * rng.randint(0, 26),
                model["start"] + model["interval"] * rng.uniform(0, 26),
                moment,
            ]
            for view_time in view_times:
                for show_successors in (False, True):
                    listed = self.store.list_visible(view_time, show_successors=show_successors)
                    for checked in series_models:
                        expected = walk_every_occurrence(
                            checked["start"], checked["interval"], checked["completed"],
                            checked["deleted"], checked["deferred"], view_time, show_successors,
                        )
                        actual = [
                            (task.occurrence_at, task.defer_at, task.occurrence_predecessor_at)
                            for task in listed
                            if task.id == checked["id"]
                        ]
                        self.assertEqual(actual, expected, f"step {step}, view {view_time}, successors {show_successors}")
                        comparisons += 1
        # Guard against the loop silently comparing nothing.
        self.assertEqual(comparisons, 120 * 5 * 2 * 4)

    def test_repeating_task_requires_positive_interval_and_start_time(self) -> None:
        with self.assertRaises(ValueError):
            self.store.create_task("Invalid", repeat_interval_seconds=60)
        with self.assertRaises(ValueError):
            self.store.create_task("Invalid", repeat_interval_seconds=0, repeat_start_at=NOW)

    def test_subtasks_are_nested_and_hidden_with_their_parent(self) -> None:
        parent = self.store.create_task("Parent", created_at=NOW - timedelta(minutes=3))
        child = self.store.create_task("Child", parent_id=parent.id, created_at=NOW - timedelta(minutes=2))
        grandchild = self.store.create_task("Grandchild", parent_id=child.id, created_at=NOW - timedelta(minutes=1))

        visible = self.store.list_visible(NOW)
        self.assertEqual([task.title for task in visible], ["Parent", "Child", "Grandchild"])
        self.assertEqual([task.depth for task in visible], [0, 1, 2])

        self.store.defer_task(parent.id, NOW + timedelta(hours=1))
        self.assertEqual(self.store.list_visible(NOW), [])

    def test_parent_reports_hidden_direct_children_at_bottom_of_visible_branch(self) -> None:
        parent = self.store.create_task("Parent", created_at=NOW)
        shown = self.store.create_task("Shown", parent_id=parent.id, created_at=NOW)
        self.store.create_task("Later", parent_id=parent.id, defer_at=NOW + timedelta(hours=1), created_at=NOW)

        visible = self.store.list_visible(NOW)
        self.assertEqual([task.id for task in visible], [parent.id, shown.id])
        self.assertEqual(visible[0].hidden_child_count, 1)

    def test_parent_cannot_be_completed_or_deleted_before_its_subtasks(self) -> None:
        parent = self.store.create_task("Parent", created_at=NOW)
        child = self.store.create_task("Child", parent_id=parent.id, created_at=NOW)

        with self.assertRaisesRegex(ValueError, "subtasks"):
            self.store.complete_task(parent.id, NOW)
        with self.assertRaisesRegex(ValueError, "subtasks"):
            self.store.delete_task(parent.id, NOW)

        self.store.complete_task(child.id, NOW)
        self.store.complete_task(parent.id, NOW)
        self.assertIsNotNone(self.store.get_task(parent.id).completed_at)

    def test_subtask_relationships_reject_repeating_parents_children_and_cycles(self) -> None:
        parent = self.store.create_task("Parent", created_at=NOW)
        child = self.store.create_task("Child", parent_id=parent.id, created_at=NOW)
        repeating = self.store.create_task(
            "Repeating",
            repeat_interval_seconds=60,
            repeat_start_at=NOW,
            created_at=NOW,
        )

        with self.assertRaises(ValueError):
            self.store.create_task("Repeated child", parent_id=parent.id, repeat_interval_seconds=60, repeat_start_at=NOW)
        with self.assertRaises(ValueError):
            self.store.create_task("Child of series", parent_id=repeating.id)
        with self.assertRaises(ValueError):
            self.store.update_task(parent.id, "Parent", "", NOW, parent_id=child.id)
        with self.assertRaises(ValueError):
            self.store.update_task(
                parent.id,
                "Parent",
                "",
                NOW,
                repeat_interval_seconds=60,
                repeat_start_at=NOW,
            )

    def test_predecessor_hides_successor_until_predecessor_is_closed(self) -> None:
        first = self.store.create_task("First", created_at=NOW)
        second = self.store.create_task("Second", predecessor_id=first.id, created_at=NOW)

        self.assertEqual([task.id for task in self.store.list_visible(NOW)], [first.id])
        self.store.complete_task(first.id, NOW)
        self.assertEqual([task.id for task in self.store.list_visible(NOW)], [second.id])

    def test_predecessor_relationships_cannot_cycle_or_depend_on_parent_successor(self) -> None:
        parent = self.store.create_task("Parent", created_at=NOW)
        child = self.store.create_task("Child", parent_id=parent.id, created_at=NOW)
        other = self.store.create_task("Other", predecessor_id=parent.id, created_at=NOW)
        successor = self.store.create_task("Successor", predecessor_id=child.id, created_at=NOW)

        with self.assertRaises(ValueError):
            self.store.update_task(child.id, "Child", "", NOW, parent_id=parent.id, predecessor_id=successor.id)
        with self.assertRaises(ValueError):
            self.store.update_task(child.id, "Child", "", NOW, parent_id=parent.id, predecessor_id=other.id)

    def test_closed_tasks_cannot_be_selected_as_predecessors(self) -> None:
        completed = self.store.create_task("Completed", created_at=NOW)
        deleted = self.store.create_task("Deleted", created_at=NOW)
        target = self.store.create_task("Target", created_at=NOW)
        self.store.complete_task(completed.id, NOW)
        self.store.delete_task(deleted.id, NOW)

        with self.assertRaisesRegex(ValueError, "predecessor must be active"):
            self.store.update_task(target.id, "Target", "", NOW, predecessor_id=completed.id)
        with self.assertRaisesRegex(ValueError, "predecessor must be active"):
            self.store.update_task(target.id, "Target", "", NOW, predecessor_id=deleted.id)
        self.assertNotIn(completed.id, [task.id for task in self.store.list_predecessor_candidates()])
        self.assertNotIn(deleted.id, [task.id for task in self.store.list_predecessor_candidates()])

    def test_undo_and_redo_restore_task_and_repeating_occurrence_changes(self) -> None:
        task = self.store.create_task("Undo me", created_at=NOW)
        self.store.complete_task(task.id, NOW)
        self.assertEqual(self.store.list_visible(NOW), [])

        self.assertTrue(self.store.undo())
        self.assertEqual([item.id for item in self.store.list_visible(NOW)], [task.id])
        self.assertTrue(self.store.redo())
        self.assertEqual(self.store.list_visible(NOW), [])

        series = self.store.create_task("Series", repeat_interval_seconds=60, repeat_start_at=NOW, created_at=NOW)
        self.store.complete_task(series.id, NOW, occurrence_at=NOW)
        self.assertEqual([item.title for item in self.store.list_visible(NOW)], [])
        self.assertTrue(self.store.undo())
        self.assertEqual([item.title for item in self.store.list_visible(NOW)], ["Series"])

    def test_view_options_support_as_of_successors_and_recently_closed(self) -> None:
        first = self.store.create_task("First", created_at=NOW)
        successor = self.store.create_task("Successor", predecessor_id=first.id, created_at=NOW)
        closed = self.store.create_task("Closed", created_at=NOW)
        self.store.complete_task(closed.id, NOW + timedelta(minutes=5))

        self.assertEqual([item.title for item in self.store.list_visible(NOW)], ["First", "Closed"])
        self.assertEqual({item.title for item in self.store.list_visible(NOW, show_successors=True)}, {"First", "Successor", "Closed"})
        recent = self.store.list_visible(NOW + timedelta(minutes=10), recent_closed_since=NOW)
        self.assertEqual([item.title for item in recent if not item.is_active], ["Closed"])

    def test_rescheduled_overdue_task_ignores_closed_related_deadlines(self) -> None:
        """Historical related deadlines must not prevent a fresh display time."""
        for relationship in ("parent_id", "predecessor_id"):
            for close_method in ("complete_task", "delete_task"):
                for method in ("defer_task", "update_task"):
                    with self.subTest(relationship=relationship, closed=close_method, method=method):
                        created = NOW - timedelta(days=2)
                        old_due = NOW - timedelta(days=1)
                        new_due = NOW + timedelta(days=1)
                        task = self.store.create_task("Rescheduled", created_at=created, due_at=old_due)
                        related = self.store.create_task(
                            "Historical deadline", created_at=created, due_at=old_due,
                            **{relationship: task.id},
                        )
                        getattr(self.store, close_method)(related.id, old_due - timedelta(hours=1))
                        task = self.store.update_task(
                            task.id, task.title, task.notes, task.defer_at, due_at=new_due,
                        )

                        def defer(until: datetime):
                            if method == "defer_task":
                                return self.store.defer_task(task.id, until)
                            return self.store.update_task(
                                task.id, task.title, task.notes, until, due_at=new_due,
                            )

                        until = NOW + timedelta(hours=1)
                        deferred = defer(until)
                        self.assertEqual(deferred.defer_at, until)
                        self.assertEqual(deferred.due_at, new_due)
                        self.assertNotIn(task.id, [item.id for item in self.store.list_visible(NOW)])
                        self.assertIn(task.id, [item.id for item in self.store.list_visible(until)])
                        # The replacement deadline still protects the task itself.
                        with self.assertRaisesRegex(ValueError, "due date"):
                            defer(new_due)
                        self.assertEqual(self.store.get_task(task.id), deferred)

    def test_rescheduled_overdue_task_still_respects_active_related_deadlines(self) -> None:
        for relationship in ("parent_id", "predecessor_id"):
            for method in ("defer_task", "update_task"):
                with self.subTest(relationship=relationship, method=method):
                    created = NOW - timedelta(days=2)
                    old_due = NOW - timedelta(days=1)
                    new_due = NOW + timedelta(days=1)
                    task = self.store.create_task("Rescheduled", created_at=created, due_at=old_due)
                    self.store.create_task(
                        "Still active", created_at=created, due_at=old_due,
                        **{relationship: task.id},
                    )
                    task = self.store.update_task(
                        task.id, task.title, task.notes, task.defer_at, due_at=new_due,
                    )

                    with self.assertRaisesRegex(ValueError, "due date"):
                        if method == "defer_task":
                            self.store.defer_task(task.id, NOW + timedelta(hours=1))
                        else:
                            self.store.update_task(
                                task.id, task.title, task.notes, NOW + timedelta(hours=1), due_at=new_due,
                            )
                    self.assertEqual(self.store.get_task(task.id), task)

    def test_due_dates_block_deferring_task_parent_or_predecessor_past_deadline(self) -> None:
        own_due = self.store.create_task("Own due", due_at=NOW + timedelta(hours=1), created_at=NOW)
        with self.assertRaisesRegex(ValueError, "due date"):
            self.store.defer_task(own_due.id, NOW + timedelta(hours=1))

        parent = self.store.create_task("Parent", created_at=NOW)
        self.store.create_task("Child due", parent_id=parent.id, due_at=NOW + timedelta(hours=1), created_at=NOW)
        with self.assertRaisesRegex(ValueError, "due date"):
            self.store.defer_task(parent.id, NOW + timedelta(hours=1))

        predecessor = self.store.create_task("Predecessor", created_at=NOW)
        self.store.create_task("Successor due", predecessor_id=predecessor.id, due_at=NOW + timedelta(hours=1), created_at=NOW)
        with self.assertRaisesRegex(ValueError, "due date"):
            self.store.defer_task(predecessor.id, NOW + timedelta(hours=1))


if __name__ == "__main__":
    unittest.main()

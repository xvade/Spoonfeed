"""Behavior tests for the SQLite task lifecycle."""

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from spoonfeed.store import TaskStore


NOW = datetime(2026, 8, 21, 18, 0, tzinfo=timezone.utc)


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
